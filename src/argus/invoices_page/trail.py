"""The audit trail of one case, to read on the invoices page and to export as a file (#63, NF-01,
AP-08, AC-8).

Anyone checking the books, a tax auditor too, must see what happened to an invoice: every step
from the email it came in with to its last status, each with its time and who did it. This
module only reads. The steps come from the append only audit log (``case_trace``, ADR 0005), and
the page offers no way to change them; the database refuses any change to the audit log anyway.

What each step shows:

- **When**: the database clock of the event, in Berlin time on the page and in the file.
- **Who**: a job of ARGUS (``system:intake``) or a person by Entra object ID, the way the audit
  log records them. A correction carries the name the person gave at that moment, and the
  trail shows that one. For other steps the name comes from the approver table, labelled as the
  name ARGUS knows now: it is today's name, not the one at the time of the step, until #38 and
  #180 keep that.
- **What**: a plain sentence for the event, the status before and after, and the recorded
  details.
- **Why**: the comment a person gave. The audit log keeps no free text (ADR 0005), so the
  comment of a resolved exception comes from the exception. A correction carries its reason in
  the audit log itself (migration 0013). An approval comment (AP-08) comes from the decision
  (``approval_decision``, #38); the audit log holds its hash.
- **Chain number and hash**: so an auditor can match each step with the nightly copy of the
  audit log (#83). The file also says whether the whole hash chain was intact when it was made,
  and that the comment of a resolved exception and the name are not covered by the hash.
- **Payment pool**: a booked incoming invoice or credit note says whether it waits in the payment
  pool or is left out because it is paid by direct debit (#46). Nothing is logged when a case
  enters the pool, so this is read from the case as it is now, next to its status.
- **Bank transactions**: their receipt is the bank statement, so the trail also holds the
  statement's own events and those of the email that brought it.

Nothing here logs. Names and comments are personal data and stay out of the log (NF-03).
"""

import csv
import io
import json
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, text

from argus.cases.model import CaseKind, CaseStatus, ExceptionReason, Outcome
from argus.invoices_page.views import STATUS_TEXT, CaseRow, case_row
from argus.payments.run import LEFT_OUT_TEXT, TAKEN_TEXT
from argus.payments.run_calendar import PaymentRunDate, RunKind
from argus.queue_page.views import REASON_TEXT

BERLIN = ZoneInfo("Europe/Berlin")

# The most steps one answer holds. A case gathers a few dozen at most; this only keeps a broken
# loop from filling the page. The answer says when it stopped.
MAX_STEPS = 2000

# A plain sentence for each kind of event. A kind missing here shows its name in words, so a
# new event never hides from the trail.
EVENT_TEXT: dict[str, str] = {
    "email_seen": "ARGUS found the email in the accounts inbox",
    "email_stored": "ARGUS stored the original email unchanged",
    "email_classified": "ARGUS sorted the email",
    "email_routed": "ARGUS sent the email on its way",
    "email_filed": "ARGUS filed the email",
    "email_moved": "The email was moved to another folder",
    "email_proposed": "ARGUS proposed where the email goes",
    "email_sorted_by_person": "A person sorted the email",
    "email_deleted": "The email was deleted from the mailbox",
    "document_stored": "ARGUS stored a document of the email unchanged",
    "document_linked": "A stored document was linked to the case",
    "invoice_read": "ARGUS read the invoice",
    "case_created": "ARGUS opened the case",
    "case_changed": "The case data changed",
    "case_corrected": "A person corrected the invoice number, amount or currency",
    "account_proposed": "A G/L account and tax key were proposed",
    "status_changed": "The status changed",
    "exception_opened": "An exception stopped the case",
    "exception_resolved": "The exception was resolved",
    "bank_transaction_imported": "ARGUS imported the bank transaction from Wise",
    "reminder_forward_drafted": "ARGUS drafted the forward of a payment reminder",
    "reminder_forwarded": "ARGUS forwarded a payment reminder",
    "bank_import_refused": "ARGUS refused a bank statement",
    "bank_import_from_folder": "ARGUS imported a bank statement from the folder",
    "approval_requested": "ARGUS sent the case for approval",
    "approval_request_sent": "ARGUS emailed the approval request",
    "approval_decided": "A person decided on the invoice",
    "payment_run_case_added": "ARGUS took the invoice into a payment run",
    "payment_run_case_left_out": "A payment run left the invoice in the pool",
    "payment_run_case_removed": "The invoice was taken out of its payment run",
    "payment_choice_made": "A person changed whether the invoice is paid in a run",
    "payment_stop_notice_sent": "ARGUS emailed Benjamin to remove the transfer in Wise",
    "payment_transfer_prepared": "ARGUS prepared the transfer for the invoice",
    "payment_transfer_withdrawn": "ARGUS withdrew the prepared transfer for the invoice",
    # The hand over to Wise (#50): the transfer is in a batch in Wise, unfunded.
    "wise_transfer_added": "ARGUS added the transfer for the invoice to a batch in Wise, unfunded",
    # What Wise did with the transfer after Benjamin funded it (#51).
    "wise_transfer_status_changed": "Wise reported a new status for the transfer of the invoice",
    # Held after the hand over, but Wise sent the money anyway (#248).
    "paid_after_hold": "Wise paid the invoice after it was held",
    "payment_stop_notice_not_sent": (
        "ARGUS did not email Benjamin to remove the transfer in Wise (shadow mode)"
    ),
    "approval_amount_checked": "ARGUS compared the invoice with EUR 5,000",
    "second_approver_set": "An admin set the second approver",
    "second_approver_removed": "An admin removed the second approver",
    # Booking in DATEV (#41).
    "datev_booking_sent": "ARGUS sent the booking to DATEV",
    "booked_in_datev": "DATEV confirmed the booking",
    "datev_booking_refused": "DATEV refused the booking",
    "datev_booking_not_sent": "The booking did not reach DATEV, ARGUS sends it again",
    "datev_booking_unclear": (
        "DATEV holds the invoice number with another amount, or does not show it a working day"
        " after the answer got lost"
    ),
    # The answer got lost and DATEV does not show the booking yet; ARGUS looks again (#228).
    "datev_booking_not_found": "ARGUS looked in DATEV and did not find the booking yet",
    # DATEV could not be reached for that lookup (#245).
    "datev_unreachable": "ARGUS could not reach DATEV to look for the booking",
    # The voucher link of a booking opened (#42, NF-01).
    "voucher_opened": "A person opened the voucher",
}

REFUSAL_TEXT = {
    "period_closed": "the period is closed",
    "unknown_account": "it does not know the vendor or G/L account",
    "duplicate_document_number": "it already holds the {what} number",
    "invalid": "it called the booking invalid",
    "no_voucher_link": "there was no voucher link",
}

OUTCOME_TEXT: dict[Outcome, str] = {
    Outcome.FIXED_IN_DATEV: "fixed in DATEV",
    Outcome.SENT_BACK_FOR_APPROVAL: "sent back for approval",
    Outcome.DATA_CORRECTED: "data corrected",
    Outcome.RETRIED: "tried again",
    Outcome.CONFIRMED_DUPLICATE: "confirmed as a duplicate",
    Outcome.NOT_A_DUPLICATE: "not a duplicate",
    Outcome.REJECTED: "rejected",
    Outcome.ACCEPTED_WITH_COMMENT: "checked, carry on",
    Outcome.ANSWERED: "answered",
    Outcome.RULE_SAVED: "rule saved",
    Outcome.CATEGORY_CHOSEN: "category chosen",
    Outcome.PUT_BACK_IN_POOL: "put back in the pool",
    Outcome.PAID_ANYWAY: "paid by Wise anyway",
}

# What the hash does not cover (compliance review of PR 181). Names come from the approver table
# and corrections as they are today; ARGUS does not yet keep the name at the time of the step
# (#38, #180).
NOT_HASHED = (
    "The comment of a resolved exception or of an approval decision and the column Name known"
    " to ARGUS now are read from other ARGUS tables, not from the audit log, so the hash does"
    " not cover them; the audit log holds a hash of each comment. Names are as ARGUS knows them"
    " today, not as they were at the time of the step, unless the step recorded the name."
)

# The columns of the exported file, in order.
FILE_COLUMNS = (
    "Step",
    "Time (Berlin)",
    "What happened",
    "Event",
    "Actor kind",
    "Actor",
    "Name known to ARGUS now",
    "Status before",
    "Status after",
    "Details",
    "Comment",
    "Chain number",
    "Hash",
)


@dataclass(frozen=True)
class TrailStep:
    chain_seq: int
    occurred_at: datetime
    event_type: str
    what: str  # a plain sentence
    actor_kind: str  # "system" or "user"
    actor: str  # the job name or the Entra object ID
    actor_name: str | None  # the person's name, when ARGUS knows it
    from_status: CaseStatus | None
    to_status: CaseStatus | None
    facts: list[str]  # the recorded details as short lines
    details: dict[str, Any]  # the recorded details as stored
    comment: str | None  # what a person wrote, from the exception or correction
    hash_hex: str


@dataclass(frozen=True)
class CaseTrail:
    case: CaseRow
    steps: list[TrailStep]
    truncated: bool


def _words(name: str) -> str:
    return name.replace("_", " ")


def _status_text(value: Any) -> str:
    try:
        return STATUS_TEXT[CaseStatus(value)]
    except ValueError:
        return _words(str(value))


def _reason_text(value: Any) -> str:
    try:
        return REASON_TEXT[ExceptionReason(value)]
    except ValueError:
        return _words(str(value))


def _outcome_text(value: Any) -> str:
    try:
        return OUTCOME_TEXT[Outcome(value)]
    except ValueError:
        return _words(str(value))


def _plain(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(", ", ": "))


def _run_text(details: dict[str, Any]) -> str | None:
    """ "the Mid month run, November 2026 (planned 15.11.2026, hand over to Wise on 13.11.2026)",
    from the run facts the database writes with every run event (#47)."""
    try:
        run = PaymentRunDate(
            RunKind(details["run_kind"]),
            date.fromisoformat(details["planned_on"]),
            date.fromisoformat(details["handover_on"]),
        )
    except (KeyError, TypeError, ValueError):
        return None
    return (
        f"the {run.label[0].lower()}{run.label[1:]} (planned {run.planned:%d.%m.%Y},"
        f" hand over to Wise on {run.handover:%d.%m.%Y})"
    )


CHOICE_TEXT = {
    "hold": "held the invoice back from payment runs",
    "release": "released the hold, so payment runs may take the invoice again",
    "add": "added the invoice to the next payment run by hand",
}


def _payment_text(event_type: str, details: dict[str, Any], what: str) -> str | None:
    """A sentence for the payment run events (#47), or None to fall back to EVENT_TEXT.
    ``what`` is "invoice" or "credit note" (#45)."""
    if event_type == "payment_choice_made" and details.get("choice") in CHOICE_TEXT:
        return f"{details.get('name') or 'A person'} {CHOICE_TEXT[details['choice']]}"
    run = _run_text(details)
    if run is None:
        return None
    if event_type == "payment_run_case_added":
        why = TAKEN_TEXT.get(str(details.get("reason")))
        return f"ARGUS took the {what} into {run}" + (f": {why}" if why else "")
    if event_type == "payment_run_case_left_out":
        why = LEFT_OUT_TEXT.get(str(details.get("why")))
        return f"ARGUS left the {what} out of {run}" + (f": {why}" if why else "")
    if event_type == "payment_run_case_removed":
        why = REMOVED_TEXT.get(str(details.get("why")))
        return f"The {what} was taken out of {run}" + (f": {why}" if why else "")
    if event_type == "payment_transfer_prepared" and isinstance(details.get("amount_minor"), int):
        invoices = details.get("invoices")
        what = (
            f"{invoices} invoices" if isinstance(invoices, int) and invoices != 1 else "1 invoice"
        )
        return (
            f"ARGUS prepared a transfer of {_euros(details['amount_minor'])}"
            f" {details.get('currency')} to vendor account {details.get('vendor_account')}"
            f" (IBAN ending {details.get('iban_last4')}) for {what} in {run}"
        )
    if event_type == "wise_transfer_status_changed":
        status = str(details.get("new_status"))
        # A bounce after sent takes the Paid status back (#242).
        after_sent = (
            ", after it was sent, so the vendor was not paid after all"
            if details.get("old_status") == "outgoing_payment_sent"
            and status != "outgoing_payment_sent"
            else ""
        )
        return (
            f"Wise reported transfer {details.get('wise_transfer_id')} in {run} as"
            f" {WISE_STATUS_TEXT.get(status, f'{_words(status)} (a status ARGUS does not know)')}"
            + after_sent
        )
    if event_type == "payment_transfer_withdrawn":
        why = WITHDRAWN_TEXT.get(str(details.get("why")))
        return f"ARGUS withdrew the prepared transfer in {run}" + (f": {why}" if why else "")
    return None


# Wise's transfer statuses in plain words (#51).
WISE_STATUS_TEXT = {
    "outgoing_payment_sent": "sent to the vendor",
    "cancelled": "cancelled",
    "funds_refunded": "cancelled, money refunded",
    "bounced_back": "bounced back from the vendor's bank",
    "incoming_payment_waiting": "waiting for funding",
    "incoming_payment_initiated": "funding started",
    "processing": "processing",
    "funds_converted": "money converted",
    "waiting_recipient_input_to_proceed": "waiting for the vendor's details",
}


WITHDRAWN_TEXT = {
    "cases_changed": "the invoices of the vendor in the run changed, so it prepares a new one",
    "case_left_run": "an invoice of the transfer left the run",
}


# Why a case was stopped after the hand over to Wise (#47), for the paid after hold event (#248).
HOLD_WHY_TEXT = {
    "payment_hold": "held back",
    "direct_debit": "marked as paid by direct debit",
}

REMOVED_TEXT = {
    "payment_hold": "held back, back in the pool",
    "direct_debit": "paid by direct debit, back in the pool",
    "back_to_pool": "back in the pool",
    "run_released": "the run was not handed over on its day, back in the pool",
    "no_iban": "DATEV gave no IBAN for the vendor, see the exception",
    "credit_exceeds_invoices": (
        "the vendor's credit notes are not smaller than its invoices, so nothing was paid;"
        " back in the pool"
    ),
    "rejected": "rejected after its payment failed, out of the run",
}


def _euros(cents: int) -> str:
    whole, part = divmod(abs(cents), 100)
    return f"{whole:,}.{part:02d}"


def _conversion(details: dict[str, Any]) -> str:
    """How a booking in another currency was converted to EUR (#44), or nothing."""
    currency = details.get("original_currency")
    if not currency or details.get("gross_minor") is None:
        return ""
    when = ""
    if details.get("wise_rate_time"):
        try:
            at = datetime.fromisoformat(str(details["wise_rate_time"])).astimezone(BERLIN)
            when = f" of {at.strftime('%d.%m.%Y %H:%M')}"
        except ValueError:
            when = ""
    return (
        f", EUR {_euros(int(details['gross_minor']))} converted from {currency} "
        f"{_euros(int(details.get('original_gross_minor') or 0))} at the Wise rate "
        f"{details.get('wise_rate')}{when}"
    )


def _booking_text(event_type: str, details: dict[str, Any], what: str) -> str | None:
    """A sentence for the DATEV booking events (#41), or None to fall back to EVENT_TEXT.
    ``what`` is "invoice" or "credit note" (#45)."""
    if event_type == "booked_in_datev" and details.get("reference"):
        how = ""
        if details.get("found_before_sending"):
            how = ", found in DATEV before sending, so nothing was sent"
        elif details.get("found_by_lookup"):
            how = ", found in DATEV after the answer got lost"
        return (
            f"DATEV confirmed the booking with reference {details['reference']}{how}"
            f"{_conversion(details)}"
        )
    if event_type == "datev_booking_sent" and details.get("document_number"):
        gl = details.get("gl_account")
        key = f"tax key {details['tax_key']}" if details.get("tax_key") else "no tax key"
        return (
            f"ARGUS sent the booking of {what} {details['document_number']} to DATEV: vendor "
            f"account {details.get('vendor_account')}, G/L account {gl} with {key}"
            f"{_conversion(details)}"
        )
    if event_type == "datev_booking_refused" and details.get("refusal") in REFUSAL_TEXT:
        return f"DATEV refused the booking: {REFUSAL_TEXT[details['refusal']].format(what=what)}"
    if event_type == "datev_booking_not_found" and details.get("looked_from"):
        # #228: the answer got lost, ARGUS looked and sends nothing again by itself.
        days = _day_text(details["looked_from"])
        if details.get("looked_to") and details["looked_to"] != details["looked_from"]:
            days = f"from {days} to {_day_text(details['looked_to'])}"
        else:
            days = f"on {days}"
        return (
            f"ARGUS looked in DATEV for the booking of the {what} {days} and did not find it"
            " yet. It sends nothing again by itself"
        )
    if event_type == "datev_unreachable" and details.get("looked_from"):
        # #245: DATEV down, or a network or sign in failure.
        return (
            f"ARGUS could not reach DATEV to look for the booking of the {what} on"
            f" {_day_text(details['looked_from'])}. It sends nothing again by itself"
        )
    return None


def _day_text(value: Any) -> str:
    try:
        return date.fromisoformat(str(value)[:10]).strftime("%d.%m.%Y")
    except ValueError:
        return str(value)


def describe(
    event_type: str,
    from_status: Any,
    to_status: Any,
    details: dict[str, Any],
    *,
    credit_note: bool = False,
) -> str:
    """One plain sentence for an event of the trail. For a credit note the booking and payment
    run sentences say "credit note", not "invoice" (#45)."""
    what = "credit note" if credit_note else "invoice"
    if event_type.startswith(("payment_", "wise_transfer_status")) and (
        said := _payment_text(event_type, details, what)
    ):
        return said
    if event_type == "paid_after_hold" and (run := _run_text(details)):
        why = HOLD_WHY_TEXT.get(str(details.get("why")), "stopped")
        return (
            f"Wise paid the {what} in {run} (Wise transfer {details.get('wise_transfer_id')})"
            f" although it was {why} after the hand over, so ARGUS marked it Paid"
        )
    if event_type.startswith(("datev_booking_", "booked_in_datev", "datev_unreachable")) and (
        said := _booking_text(event_type, details, what)
    ):
        return said
    if event_type.startswith(("datev_booking_", "payment_run_case_")) and event_type in EVENT_TEXT:
        return EVENT_TEXT[event_type].replace("invoice", what)
    if event_type == "account_proposed" and details.get("gl_account"):
        key = f"tax key {details['tax_key']}" if details.get("tax_key") else "no tax key"
        if not details.get("tax_key") and details.get("no_tax_key_confirmed"):
            # The tick "No tax key on purpose" (#41) shows without opening the details.
            key += ", confirmed on purpose"
        if details.get("at_approval") and details.get("name"):
            # The approver changed it on the approval page (#38); the reason is the comment.
            return (
                f"Changed by {details['name']} at approval: G/L account "
                f"{details['gl_account']} with {key}"
            )
        who = "A person entered" if details.get("source") == "person" else "ARGUS proposed"
        return f"{who} G/L account {details['gl_account']} with {key}"
    if event_type == "voucher_opened" and details.get("name"):
        what_opened = (
            "the e-invoice XML of the voucher" if details.get("part") == "xml" else ("the voucher")
        )
        return f"{details['name']} opened {what_opened}"
    if event_type == "approval_decided" and details.get("name") and details.get("decision"):
        verb = "approved" if details["decision"] == "approved" else "rejected"
        deputy = (
            f", as deputy of {details['on_behalf_of_name']}"
            if details.get("on_behalf_of_name")
            else ""
        )
        step = " as the second approval" if details.get("step") == "second" else ""
        # Arita on #39: both approvals by one person must stand out at once.
        same = (
            ', marked "same person": they also gave the first approval'
            if details.get("same_person")
            else ""
        )
        return f"{details['name']} {verb} the invoice{step}{deputy}{same}"
    if event_type == "approval_requested" and details.get("name"):
        deputy = (
            f", as deputy of {details['on_behalf_of_name']}"
            if details.get("on_behalf_of_name")
            else ""
        )
        if details.get("step") == "second":
            same = ", the same person as the first approval" if details.get("same_person") else ""
            return f"ARGUS sent the case for the second approval to {details['name']}{same}"
        return f"ARGUS sent the case for approval to {details['name']}{deputy}"
    if event_type == "approval_amount_checked" and isinstance(details.get("eur_minor"), int):
        eur = _euros(details["eur_minor"])
        side = "above" if details.get("above_line") else "at or below"
        rate = (
            f" at the Wise rate {details.get('rate')} of {details.get('rate_time')}"
            if details.get("source") == "wise"
            else ""
        )
        return f"Gross EUR {eur}{rate}, {side} EUR 5,000"
    if event_type == "approval_request_sent" and details.get("name"):
        return f"Sent to {details['name']} for approval"
    if event_type == "status_changed" and from_status and to_status:
        return f"The status changed from {_status_text(from_status)} to {_status_text(to_status)}"
    if event_type == "case_created" and to_status:
        return f"ARGUS opened the case as {_status_text(to_status)}"
    if event_type == "exception_opened" and details.get("reason"):
        return f"An exception stopped the case: {_reason_text(details['reason'])}"
    if event_type == "exception_resolved" and details.get("reason"):
        ending = _outcome_text(details["outcome"]) if details.get("outcome") else "resolved"
        return f"The exception was resolved as {ending}: {_reason_text(details['reason'])}"
    text_ = EVENT_TEXT.get(event_type)
    if text_:
        return text_
    return _words(event_type).capitalize()


def fact_lines(details: dict[str, Any]) -> list[str]:
    """The recorded details as short lines. A change shows its old and new value."""
    lines: list[str] = []
    for key in sorted(details):
        value = details[key]
        if isinstance(value, dict) and set(value) == {"old", "new"}:
            lines.append(f"{_words(key)}: {_plain(value['old'])} → {_plain(value['new'])}")
        else:
            lines.append(f"{_words(key)}: {_plain(value)}")
    return lines


# The steps of a case: its own events and those of its email (``case_trace``). A bank
# transaction case has no email of its own; its receipt is the bank statement it was imported
# from, so its trail also holds the statement's events and those of the email that brought the
# statement (compliance review of PR 181). Events of other cases on the same statement stay out.
_STEPS = """
    with statement as (
      select s.id, s.source_email_id
      from bank_transaction b join bank_statement s on s.id = b.statement_id
      where b.case_id = :id
    )
    select t.chain_seq, t.occurred_at, t.event_type, t.actor_type, t.actor,
           t.from_status, t.to_status, t.details, t.statement_id,
           encode(t.hash, 'hex') as hash_hex,
           case when t.event_type = 'exception_resolved' then x.resolution
                when t.event_type in ('case_corrected', 'account_proposed',
                                      'payment_choice_made')
                  then t.details ->> 'reason'
                when t.event_type = 'approval_decided'
                  then (select d.comment from approval_decision d
                        where d.id = (t.details ->> 'decision_id')::bigint) end as comment
    from audit_event t
    left join exception_item x on x.id = t.exception_id
    where t.id in (
      select id from case_trace where trace_case_id = :id
      union
      select e.id from audit_event e join statement s
        on e.case_id is null
       and (e.statement_id = s.id or e.email_id = s.source_email_id)
    )
    order by t.chain_seq
    limit :limit
"""

# The names ARGUS knows for the people in the trail: the approver table, and the name a person
# had with a correction or an approval decision (the newest one wins).
_NAMES = """
    select 1 as rank, object_id as who, name from approver where object_id = any(:ids)
    union all
    select * from (
      select distinct on (corrected_by) 2, substr(corrected_by, 6), corrected_by_name
      from case_correction where corrected_by = any(:users)
      order by corrected_by, id desc
    ) newest
    union all
    select * from (
      select distinct on (decided_by) 3, substr(decided_by, 6), decided_by_name
      from approval_decision where decided_by = any(:users)
      order by decided_by, id desc
    ) decided
    order by rank
"""


def _name_of(
    event_type: str, actor_type: str, actor: str, details: dict[str, Any], names: dict[str, str]
) -> str | None:
    """The name of the person behind a step. The name the step itself carries comes first: a
    correction keeps the name the person gave at that moment (migration 0013, ADR 0008). Only
    a step without one falls back to the name ARGUS knows today (code review of PR 181)."""
    if actor_type != "user":
        return None
    if event_type in (
        "case_corrected",
        "account_proposed",
        "approval_decided",
        "payment_choice_made",
    ) and isinstance(details.get("name"), str):
        return str(details["name"])
    return names.get(actor)


def case_trail(connection: Connection, case_id: int) -> CaseTrail | None:
    """Every step of the case, oldest first, or None when there is no such case."""
    case = case_row(connection, case_id)
    if case is None:
        return None
    rows = list(
        connection.execute(text(_STEPS), {"id": case_id, "limit": MAX_STEPS + 1}).mappings()
    )
    people = sorted({r["actor"] for r in rows if r["actor_type"] == "user"})
    names: dict[str, str] = {}
    if people:
        for known in connection.execute(
            text(_NAMES), {"ids": people, "users": [f"user:{p}" for p in people]}
        ).mappings():
            names.setdefault(str(known["who"]), str(known["name"]))
    steps = []
    for r in rows[:MAX_STEPS]:
        details = r["details"] or {}
        steps.append(
            TrailStep(
                chain_seq=r["chain_seq"],
                occurred_at=r["occurred_at"],
                event_type=r["event_type"],
                what=describe(
                    r["event_type"],
                    r["from_status"],
                    r["to_status"],
                    details,
                    credit_note=case.kind is CaseKind.INCOMING_CREDIT_NOTE,
                ),
                actor_kind=r["actor_type"],
                actor=r["actor"],
                actor_name=_name_of(r["event_type"], r["actor_type"], r["actor"], details, names),
                from_status=CaseStatus(r["from_status"]) if r["from_status"] else None,
                to_status=CaseStatus(r["to_status"]) if r["to_status"] else None,
                facts=([f"bank statement: {r['statement_id']}"] if r["statement_id"] else [])
                + fact_lines(details),
                details=details,
                comment=r["comment"],
                hash_hex=r["hash_hex"],
            )
        )
    return CaseTrail(case=case, steps=steps, truncated=len(rows) > MAX_STEPS)


def berlin(moment: datetime) -> str:
    """A time as ISO 8601 in Berlin time, with its offset, to the second."""
    return moment.astimezone(BERLIN).isoformat(timespec="seconds")


def _cell(value: Any) -> str:
    """A value for a spreadsheet cell. Text that a spreadsheet would run as a formula gets a
    leading apostrophe, so a comment or a value read from an invoice can never run there."""
    out = "" if value is None else str(value)
    if out and out[0] in "=+-@\t\r":
        return "'" + out
    return out


def status_now(case: CaseRow) -> str:
    """The status in words, with where a booked incoming case stands for payment (#46), for
    example "Booked, in the payment pool". The pool is read, not logged, so this is where the
    trail shows it."""
    if case.payment_text:
        return f"{case.status_text}, {case.payment_text[0].lower()}{case.payment_text[1:]}"
    return case.status_text


def _steps(count: int) -> str:
    return "1 step" if count == 1 else f"{count} steps"


def trail_file(
    trail: CaseTrail, *, chain_broken_at: int | None, exported_at: datetime, exported_by: str
) -> str:
    """The trail as a CSV file for a spreadsheet: a few lines saying what it is, then one row
    per step. Semicolons, because German Excel expects them; the page sends it as UTF-8 with a
    byte order mark so umlauts open correctly."""
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    case = trail.case
    writer.writerow([_cell(f"ARGUS audit trail of case {case.case_id}")])
    writer.writerow(
        [_cell(f"Exported {berlin(exported_at)} by {exported_by}, read from the audit log")]
    )
    writer.writerow(
        [
            _cell(
                "Hash chain of the whole audit log: intact"
                if chain_broken_at is None
                else f"Hash chain of the whole audit log: BROKEN at chain number {chain_broken_at}"
            )
        ]
    )
    writer.writerow([_cell(NOT_HASHED)])
    writer.writerow(
        [_cell(f"Status now: {status_now(case)}, {_steps(len(trail.steps))}")]
        + ([_cell(f"Only the first {MAX_STEPS} steps are in this file")] if trail.truncated else [])
    )
    writer.writerow([])
    writer.writerow(FILE_COLUMNS)
    for number, step in enumerate(trail.steps, start=1):
        writer.writerow(
            [
                number,
                berlin(step.occurred_at),
                _cell(step.what),
                step.event_type,
                step.actor_kind,
                _cell(step.actor),
                _cell(step.actor_name),
                step.from_status.value if step.from_status else "",
                step.to_status.value if step.to_status else "",
                _cell(json.dumps(step.details, ensure_ascii=False, sort_keys=True)),
                _cell(step.comment),
                step.chain_seq,
                step.hash_hex,
            ]
        )
    return out.getvalue()
