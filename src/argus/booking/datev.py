"""Book every approved incoming invoice and credit note in DATEV (#41, #44, #45, BK-01, BK-02,
BK-03, BK-04, BK-05, BK-06, BK-07).

As soon as an invoice is approved, the next live sweep books it in DATEV through the gateway
(ADR 0002): on the vendor account, to the G/L account and tax key of the case's current
proposal (#37), with invoice date, invoice number, net, VAT and gross amounts, due date and a
voucher link to the stored invoice. DATEV's booking reference goes on the case (BK-07) and the
case moves to Booked, where it waits in the payment pool (#46).

**Never twice.** Before anything is sent, ARGUS writes the attempt (``datev_booking``,
migration 0025) and commits it. The database allows one open or booked attempt per case, so a
second worker, a second sweep or a restart cannot send the same case again. DATEV's answer is
then recorded on the attempt in a short unit of work, never with DATEV called inside one
(review of PR 79).

**Look before every send.** Before any new attempt, also the first, ARGUS reads the vendor
account's postings from the start of the invoice's fiscal year to today and looks for the
document number (compliance review of PR 226). A person may have booked it by hand, for example
after DATEV refused a closed period, and then picked "Fixed in DATEV, carry on". ARGUS does not
rely on DATEV to refuse a repeated number (IN-10):

- the number is there with the same gross amount on the same G/L account: ARGUS records it as
  booked, found before sending (event ``booked_in_datev``), and sends nothing;
- the number is there with another amount or G/L account (or it is a payment): nothing is
  sent, the case goes to the exception queue;
- the number is not there: ARGUS sends it.

**A lost answer.** When the gateway raises ``BookingOutcomeUnknown`` (DATEV may have booked it),
or an attempt is still open from a run that stopped in between, ARGUS does not send again. It
reads ``list_postings`` for the vendor account on the document date first (ADR 0002):

- the document number is there with the same gross amount on the same G/L account: the case
  is booked. Postings carry
  no booking ID in the assumed API, so the reference is ``found:<fiscal year>:<account>:<document
  number>``, which names the booking in DATEV just as well (account and number are unique);
- the number is there with another amount or G/L account: the case goes to the exception queue
  (a person checks in DATEV);
- the number is not there: DATEV may have taken it and not show it yet, for example while it
  works through a batch (#228). The attempt stays open, so nothing can send the case, and ARGUS
  looks again on every sweep (event ``datev_booking_not_found`` each time). Once one working day
  has passed since it was sent, ARGUS still sends nothing by itself: the attempt ends as unclear
  and the case goes to the exception queue (``booking_not_found``). A person checks DATEV. "Fixed
  in DATEV, carry on" means the booking is there: ARGUS looks again (from the start of the
  fiscal year) and takes it as booked, and if it still finds nothing it asks the person again
  rather than send. "Not in DATEV, send it" means it is not: ARGUS sends it once more. The
  database refuses a new attempt without that choice (migration 0031).
  When DATEV cannot be reached to look (DATEV down, a network or sign in failure), the lookup
  is recorded as failed (event ``datev_unreachable``) and counts for the hourly limit like any
  other. If no lookup reached DATEV in the working day, the case goes to the exception queue in
  the same way, with a sentence that says DATEV could not be reached and the same two choices
  (#245, migration 0041). So a long outage cannot silently hold invoices back.

**What stops a booking.** Each goes to the exception queue with a sentence for Benjamin, who
sees it on the queue page and in the daily digest (BK-06, EX-03):

- DATEV refuses it: a closed period, an unknown vendor or G/L account, a document number it
  already holds, anything else it calls invalid (``booking_error``);
- there is no stored invoice to link as the voucher (``booking_error``; BK-03, GoBD). The
  gateway refuses such a booking too, before sending;
- the case has no current account proposal, or it is not the one the newest approval saw, or
  invoice date, net or VAT cannot be read (``booking_error``). The database refuses these too;
- a person left the tax key blank without ticking "no tax key on purpose"
  (``tax_key_unconfirmed``). Once a person confirms it in the exception queue, ARGUS books it
  with no tax key. A blank key copied from the booking history (for example rent) is booked as
  it is.

**Credit notes** (#45, BK-05) are booked the same way, as a credit note on the vendor account:
DATEV gets the amounts above zero with the side of the account that marks a credit note
(``BookingKind.CREDIT_NOTE``), and lists the posting below zero. ARGUS keeps the case's own sign
in ``datev_booking`` (a credit note's amounts are below zero there) and looks for the negative
gross in DATEV, before sending and after a lost answer. Once booked, a credit note waits in the
payment pool, and the next run offsets it against an invoice of the same vendor (#47, #48).
Texts for the exception queue say "credit note" for these cases.

**Another currency** (#44, BK-04). DATEV books in EUR. Right before booking an invoice or
credit note in another currency, ARGUS reads the Wise rate of now (ADR 0004) and converts gross
and VAT with :func:`argus.booking.currency.to_eur` (half up to cents; net is gross minus VAT).
The attempt keeps the original currency, net, VAT and gross, the rate and its time, and the case
trail shows them. The look before sending compares the EUR gross of this conversion; the lookup
after a lost answer compares the EUR gross stored on the attempt, never a new conversion at a
newer rate. The approval amount of #39 keeps the rate of the first approval, and the payment
stays in the invoice's currency (#48).

When Wise gives no rate (Wise down, a currency Wise does not know), nothing is sent and the case
stays in Approved; the next sweep tries again. One working day after the case became Approved
it goes to the exception queue (``wise_rate_missing``) with a sentence for Benjamin. ARGUS keeps
trying on every sweep, ends that exception itself once Wise gives a rate, and books the case in
the same pass. A person can only reject it from there. Shadow mode reads no rate.

**One pass at a time.** An open attempt from a pass that is still waiting for DATEV looks the
same as one left by a crash. Only the sweep calls ``book_approved``, and the sweep lock lets one
sweep run at a time; do not call it from anywhere else (code review of PR 226).

DATEV is only called in live mode (#72): the pass checks the mode right before each booking.
Logs name case and attempt IDs only (NF-03).
"""

import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Connection, Engine, text

from argus.booking.currency import WiseRate, rate_now, to_eur
from argus.cases.model import Actor, CaseKind, CaseStatus, ExceptionReason, Outcome
from argus.cases.money import from_cents, to_cents
from argus.cases.store import (
    DuplicateRefused,
    get_case,
    move_case,
    open_exception,
    resolve_exception,
    unit_of_work,
)
from argus.datev.datevconnect import fiscal_year_id
from argus.datev.gateway import (
    BookingOutcomeUnknown,
    BookingRejected,
    DatevError,
    DatevGateway,
    DatevUnavailable,
    RejectionReason,
)
from argus.datev.models import Booking, BookingKind, Posting
from argus.einvoice.parser import READER as EINVOICE_READER
from argus.intake.accounts import ProposalSource, current_proposal
from argus.intake.approvals import rate_missing_from
from argus.intake.mode import is_live
from argus.reading.text_rules import parse_amount
from argus.wise.rates import RateSource
from argus.working_days import berlin_date, working_days_later

log = logging.getLogger("argus.booking")

BOOKING_ACTOR = Actor.system("datev-booking")
# What a voucher link names: the stored original in ARGUS's locked document store, by its
# SHA-256 (ADR 0002: DATEV points to the one original ARGUS keeps). With the address of the ARGUS
# app the link opens the original after Microsoft sign in (#42): ``<app>/vouchers/<sha256>``.
# Without it, only in tests and stand ins, the link names the original without an address.
VOUCHER_PREFIX = "argus-document:sha256:"
VOUCHER_PATH = "/vouchers/"
# The e-invoice XML of a voucher (#42, NF-02): the XML file itself for an XRechnung, the XML
# embedded in the PDF for a ZUGFeRD or Factur-X invoice.
XML_SUFFIX = "/xml"
# Rejecting in the exception queue closes the case for good (code review of PR 226).
REJECT_ONLY = (
    "Reject the invoice only if it must never be paid: that closes it for good, unbooked and "
    "unpaid."
)
REJECT_ONLY_CREDIT_NOTE = (
    "Reject the credit note only if it must never count: that closes it for good, unbooked and "
    "never offset against a payment."
)
# A missing or changed G/L account goes back to the approver (#229).
SEND_BACK = (
    "Pick “Send back for approval” and say why: the approver of the vendor gets it again, sets "
    "or confirms the G/L account and tax key, and ARGUS books it once it is approved again. "
)
# The DATEV booking text holds at most 60 characters.
DESCRIPTION_MAX = 60
# How long ARGUS looks for a booking after a lost answer before a person checks DATEV (#228;
# Arita, 12 Dec 2026: a person checks before anything is sent again).
LOOK_FOR_WORKING_DAYS = 1
# How often ARGUS looks again while it waits: one lookup per hour of waiting at most, so the
# case trail does not fill with one line per sweep (code review of PR 244).
LOOK_EVERY = timedelta(hours=1)


# ------------------------------------------------------------------------- the voucher


_VOUCHER_SHA = """
    select coalesce(
      (select d.sha256 from invoice_reading r
       join stored_document d on d.id = r.document_id
       where r.case_id = :id and r.role = 'invoice'),
      (select d.sha256 from case_document l
       join stored_document d on d.id = l.document_id
       where l.case_id = :id and d.kind = 'attachment'
         and not exists (select 1 from invoice_reading r
                         where r.case_id = :id and r.role = 'invoice'
                           and r.document_id is null)
       order by d.id limit 1),
      (select d.sha256 from invoice_case c
       join invoice_reading r on r.case_id = c.id and r.role = 'invoice'
                             and r.document_id is null
       join stored_document d on d.email_id = c.source_email_id and d.kind = 'email'
       where c.id = :id))
"""


def voucher_sha256(connection: Connection, case_id: int) -> str | None:
    """The SHA-256 of the stored original that is the case's voucher (BK-03), or None when
    ARGUS holds nothing to link. The invoice file the reading stands on (#30), else a file
    linked to the case, else, for an invoice written in the email itself, the stored email."""
    sha: str | None = connection.execute(text(_VOUCHER_SHA), {"id": case_id}).scalar_one_or_none()
    return sha


def voucher_address(sha256: str, app_url: str | None = None, *, xml: bool = False) -> str:
    """The link for a stored original: ``<app>/vouchers/<sha256>``, which opens it after sign in
    (#42), with ``/xml`` for its e-invoice XML. Without the app's address, the link names the
    original only (``argus-document:sha256:<sha256>``)."""
    suffix = XML_SUFFIX if xml else ""
    if app_url:
        return f"{app_url.rstrip('/')}{VOUCHER_PATH}{sha256}{suffix}"
    return f"{VOUCHER_PREFIX}{sha256}{suffix}"


def voucher_link(connection: Connection, case_id: int, app_url: str | None = None) -> str | None:
    """The link to the stored original of the invoice, for the booking's voucher (BK-03), or
    None when ARGUS holds nothing to link (see :func:`voucher_sha256`). The one place the link
    is made, so the outgoing invoices (AR-06) reuse it. ``app_url`` is the address of the ARGUS
    app (``ARGUS_APP_URL``); with it the link opens the original after sign in (#42)."""
    sha = voucher_sha256(connection, case_id)
    return voucher_address(sha, app_url) if sha else None


def is_einvoice(connection: Connection, case_id: int) -> bool:
    """Whether the case was read from an e-invoice XML (XRechnung, ZUGFeRD, Factur-X), which
    then is part of its voucher (NF-02)."""
    return bool(
        connection.execute(
            text(
                "select exists (select 1 from invoice_reading where case_id = :id"
                " and role = 'invoice' and document_id is not null"
                " and reading ->> 'reader' = :reader)"
            ),
            {"id": case_id, "reader": EINVOICE_READER},
        ).scalar_one()
    )


def xml_link(connection: Connection, case_id: int, app_url: str | None = None) -> str | None:
    """The link to the e-invoice XML of the case's voucher (#42, NF-02), or None when the case
    is not an e-invoice. For an XRechnung the voucher is the XML file itself; for a ZUGFeRD or
    Factur-X PDF it is the XML embedded in it. Both open at the voucher's address plus
    ``/xml``."""
    sha = voucher_sha256(connection, case_id)
    if sha is None or not is_einvoice(connection, case_id):
        return None
    return voucher_address(sha, app_url, xml=True)


# ----------------------------------------------------------------- what gets booked


def _what(kind: CaseKind | str) -> str:
    """ "credit note" or "invoice", for the texts a person reads (#45)."""
    return "credit note" if CaseKind(kind) is CaseKind.INCOMING_CREDIT_NOTE else "invoice"


def _reject_only(kind: CaseKind | str) -> str:
    return REJECT_ONLY_CREDIT_NOTE if _what(kind) == "credit note" else REJECT_ONLY


def _posted_gross(kind: CaseKind | str, gross: Decimal) -> Decimal:
    """The gross amount as DATEV lists the posting: a credit note below zero, an invoice above
    (#45). The case may carry a credit note's amount either way, as its document shows it."""
    return -abs(gross) if _what(kind) == "credit note" else gross


@dataclass(frozen=True)
class Original:
    """An invoice or credit note in another currency than EUR, as its document shows it, and
    the Wise rate it was converted at (#44). Amounts in cents with the case's sign."""

    currency: str
    net_minor: int
    vat_minor: int
    gross_minor: int
    rate: WiseRate


@dataclass(frozen=True)
class Prepared:
    """A booking ready to send, with the proposal and decision it rests on. ``sign`` is the
    sign of the case's amounts, which ``datev_booking`` keeps (a credit note is mostly below
    zero); the booking itself is always above zero (#45). ``original`` is set for a case in
    another currency, which is booked converted to EUR (#44)."""

    booking: Booking
    proposal_id: int
    decision_id: int
    sign: int = 1
    original: Original | None = None


@dataclass(frozen=True)
class Problem:
    """Why a case cannot be booked as it is. Goes to the exception queue."""

    reason: ExceptionReason
    detail: str  # for the person in the exception queue
    facts: dict[str, Any]  # for the audit log: codes and numbers, no names (NF-03)


_CASE = """
    select c.id, c.kind, c.status, c.partner_account, c.document_number, c.gross_minor,
           c.currency, r.reading -> 'fields' as fields
    from invoice_case c
    left join invoice_reading r on r.case_id = c.id and r.role = 'invoice'
    where c.id = :id
"""


def _value(fields: dict[str, Any], name: str) -> str | None:
    found = fields.get(name)
    if not isinstance(found, dict) or found.get("value") is None:
        return None
    return str(found["value"])


def _day(value: str | None) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _cents(value: str | None) -> int | None:
    amount = parse_amount(value) if value is not None else None
    if amount is None:
        return None
    try:
        return to_cents(Decimal(amount))
    except ValueError:
        return None


def _booking_error(detail: str, problem: str, **facts: Any) -> Problem:
    return Problem(ExceptionReason.BOOKING_ERROR, detail, {"problem": problem, **facts})


def prepare(
    connection: Connection,
    case_id: int,
    rate: WiseRate | None = None,
    app_url: str | None = None,
) -> Prepared | Problem:
    """What ARGUS would send to DATEV for this approved invoice or credit note, or why it
    cannot. Reads only. A case in another currency than EUR needs ``rate``, the Wise rate of
    now, and is converted to EUR at it (#44). ``app_url`` is the address of the ARGUS app, for
    voucher links that open the original (#42)."""
    row = connection.execute(text(_CASE), {"id": case_id}).mappings().one()
    currency = (row["currency"] or "").strip().upper()
    if currency != "EUR" and (rate is None or rate.currency != currency):
        raise ValueError(f"case {case_id} is in another currency and needs its Wise rate")
    fields: dict[str, Any] = row["fields"] or {}
    kind = CaseKind(row["kind"])
    credit_note = kind is CaseKind.INCOMING_CREDIT_NOTE
    what = _what(kind)
    reject_only = _reject_only(kind)
    proposal = current_proposal(connection, case_id)
    if proposal is None:
        return _booking_error(
            f"ARGUS cannot book this {what}: it has no G/L account and tax key proposal for its "
            "vendor account. Nothing was sent to DATEV. " + SEND_BACK + reject_only,
            "no_account_proposal",
        )
    decision = connection.execute(
        text(
            "select id, proposal_id from approval_decision"
            " where case_id = :id and decision = 'approved' order by id desc limit 1"
        ),
        {"id": case_id},
    ).one_or_none()
    if decision is None or decision.proposal_id != proposal.id:
        return _booking_error(
            f"ARGUS cannot book this {what}: its G/L account and tax key are not the ones the "
            "approver saw. Nothing was sent to DATEV. " + SEND_BACK + reject_only,
            "account_not_approved",
            proposal_id=proposal.id,
        )
    if (
        proposal.source is ProposalSource.PERSON
        and proposal.tax_key == ""
        and not proposal.no_tax_key_confirmed
        and not _confirmed_in_queue(connection, case_id, proposal.id)
    ):
        return Problem(
            ExceptionReason.TAX_KEY_UNCONFIRMED,
            f"{proposal.proposed_by_name or 'A person'} entered G/L account "
            f"{proposal.gl_account} with no tax key, but did not confirm that this {what} has "
            f"none. ARGUS does not book an empty tax key by default. If the {what} really has no "
            'tax key (no input VAT is reclaimed then), pick "No tax key is right, carry on" and '
            "ARGUS books it. If it needs a tax key, ask Arita: the account cannot change after "
            "approval yet. Nothing was sent to DATEV. " + reject_only,
            {"proposal_id": proposal.id, "gl_account": proposal.gl_account},
        )
    link = voucher_link(connection, case_id, app_url)
    if link is None:
        return _booking_error(
            f"ARGUS cannot book this {what}: it holds no stored {what} file to attach as the "
            "voucher, and a booking without its voucher is not allowed (GoBD). Nothing was sent "
            "to DATEV.",
            "no_voucher_link",
        )
    document_date = _day(_value(fields, "invoice_date"))
    net = _cents(_value(fields, "net_amount"))
    vat = _cents(_value(fields, "vat_amount"))
    gross = row["gross_minor"]
    missing = [
        words
        for words, value in (
            (f"the {what} date", document_date),
            ("the net amount", net),
            ("the VAT amount", vat),
            ("the gross amount", gross),
        )
        if value is None
    ]
    if missing:
        return _booking_error(
            f"ARGUS cannot book this {what}: it cannot read {_listed(missing)} of the {what}. "
            "Nothing was sent to DATEV.",
            "values_missing",
            missing=[
                m.removeprefix("the ").replace("credit note", "invoice").replace(" ", "_")
                for m in missing
            ],
        )
    if document_date is None or net is None or vat is None:  # listed as missing above
        raise AssertionError("unreachable")
    # A credit note may show its amounts above or below zero; DATEV gets them above zero and
    # the side of the account marks the credit note (#45). Net and VAT must agree in sign.
    sign = -1 if credit_note and gross < 0 else 1
    adds_up = (
        (abs(net + vat) == abs(gross) and net * vat >= 0) if credit_note else net + vat == gross
    )
    if not adds_up:
        return _booking_error(
            f"ARGUS cannot book this {what}: net {_eur(net)} plus VAT {_eur(vat)} is not the "
            f"gross amount {_eur(gross)}. Nothing was sent to DATEV.",
            "amounts_do_not_add_up",
            net_minor=net,
            vat_minor=vat,
            gross_minor=gross,
        )
    original: Original | None = None
    if rate is not None and currency != "EUR":
        # As the document shows it, with the case's sign; net is gross minus VAT, so the three
        # add up as the database wants them. Converted half up to cents (#44).
        vat = sign * abs(vat)
        original = Original(currency, gross - vat, vat, gross, rate)
        converted = to_eur(vat, gross, rate.rate)
        net, vat, gross = converted.net_minor, converted.vat_minor, converted.gross_minor
    if credit_note:
        net, vat, gross = abs(net), abs(vat), abs(gross)
    try:
        booking = Booking(
            case_id=str(case_id),
            kind=BookingKind.CREDIT_NOTE if credit_note else BookingKind.INVOICE,
            account=int(row["partner_account"]),
            contra_account=int(proposal.gl_account),
            tax_key=proposal.tax_key,
            document_date=document_date,
            document_number=row["document_number"],
            net=from_cents(net),
            vat=from_cents(vat),
            gross=from_cents(gross),
            due_date=_day(_value(fields, "due_date")),
            voucher_link=link,
            xml_link=xml_link(connection, case_id, app_url),
            description=(_value(fields, "issuer_name") or "")[:DESCRIPTION_MAX],
            original_currency=original.currency if original else None,
            original_gross=from_cents(abs(original.gross_minor)) if original else None,
        )
    except (ValueError, TypeError):
        # The document number is too long for DATEV, or a value is out of range. No values in
        # the detail's place of the log, only the case ID.
        return _booking_error(
            f"ARGUS cannot book this {what}: DATEV takes at most 36 characters as the {what} "
            "number, and the amounts must not be zero. Nothing was sent to DATEV."
            if credit_note
            else "ARGUS cannot book this invoice: DATEV takes at most 36 characters as the "
            "invoice number, and the amounts must be above zero. Nothing was sent to DATEV.",
            "not_bookable",
        )
    return Prepared(booking, proposal.id, decision.id, sign, original)


def _confirmed_in_queue(connection: Connection, case_id: int, proposal_id: int) -> bool:
    """A person confirmed this blank tax key in the exception queue (``tax_key_unconfirmed``
    ended as "No tax key is right"). The database checks the same before an attempt starts."""
    found: bool = connection.execute(
        text(
            """
            select exists (
              select 1 from exception_item
              where case_id = :case_id and reason = 'tax_key_unconfirmed'
                and outcome = 'accepted_with_comment' and resolved_by like 'user:%'
                and facts ->> 'proposal_id' = :proposal_id)
            """
        ),
        {"case_id": case_id, "proposal_id": str(proposal_id)},
    ).scalar_one()
    return found


def _listed(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _eur(cents: int) -> str:
    return f"EUR {from_cents(cents):,.2f}"


# ----------------------------------------------------------------------- the pass


@dataclass
class BookingPass:
    """What one pass did. ``failed`` counts cases that hit an error; the next pass retries."""

    booked: int = 0
    found_by_lookup: int = 0
    refused: int = 0  # DATEV refused it, the case is in the exception queue
    stopped: int = 0  # not sent, the case is in the exception queue (see Problem)
    not_sent: int = 0  # DATEV did not answer; the next pass sends it
    # After a lost answer DATEV does not show the booking yet; ARGUS looks again next pass (#228)
    waiting_for_datev: int = 0
    # Still not shown a working day after a lost answer, or after a person's "fixed in DATEV":
    # in the exception queue, a person checks DATEV (#228)
    not_found: int = 0
    # Lookups after a lost answer that could not reach DATEV (down, network, sign in; #245).
    # Recorded like a lookup that found nothing; a working day of them goes to a person.
    unreachable: int = 0
    unclear: int = 0  # after a lost answer DATEV holds another amount; exception queue
    waiting: int = 0  # another currency than EUR and no Wise rate yet; the next pass retries
    rate_flagged: int = 0  # no Wise rate for a working day, now in the exception queue
    rate_unflagged: int = 0  # Wise gave a rate again, ARGUS ended its own exception
    found_before_sending: int = 0  # DATEV held it already, nothing sent (also counted in booked)
    failed: int = 0


@dataclass(frozen=True)
class _Work:
    case_id: int
    kind: CaseKind
    currency: str | None
    open_attempt: int | None  # sent, no answer recorded
    booked_attempt: str | None  # the reference of a booked attempt
    approved_at: datetime | None = None  # when the case last became Approved
    rate_exception: int | None = None  # an open wise_rate_missing exception of this job (#44)
    # The newest attempt was not found in DATEV a working day after a lost answer, and a person
    # did not pick "Not in DATEV, send it" (#228): ARGUS only looks, it never sends.
    only_look: int | None = None  # that attempt


def _work(connection: Connection, cases: Collection[int] | None) -> list[_Work]:
    only = list(cases) if cases is not None else None
    rows = connection.execute(
        text(
            """
            select c.id, c.kind, c.currency,
                   (select b.id from datev_booking b
                    where b.case_id = c.id and b.outcome is null) as open_attempt,
                   (select b.reference from datev_booking b
                    where b.case_id = c.id and b.outcome = 'booked') as booked_attempt,
                   (select max(e.occurred_at) from audit_event e
                    where e.case_id = c.id and e.event_type = 'status_changed'
                      and e.to_status = 'approved') as approved_at,
                   (select x.id from exception_item x
                    where x.case_id = c.id and x.reason::text = 'wise_rate_missing'
                      and x.resolved_at is null) as rate_exception,
                   (select x.outcome::text from exception_item x
                    where x.case_id = c.id and x.reason::text = 'booking_not_found'
                      and x.facts ->> 'booking_id' = (select max(b.id) from datev_booking b
                                                      where b.case_id = c.id)::text
                    order by x.id desc limit 1) as not_found_outcome,
                   (select max(b.id) from datev_booking b where b.case_id = c.id)
                     as newest_attempt
            from invoice_case c
            where (c.status = 'approved'
                   -- Waiting for the Wise rate in the exception queue (#44): the pass ends
                   -- the exception itself once Wise gives a rate.
                   or (c.status = 'exception' and c.resume_status = 'approved'
                       and exists (select 1 from exception_item x
                                   where x.case_id = c.id
                                     and x.reason::text = 'wise_rate_missing'
                                     and x.resolved_at is null)))
              and c.kind in ('incoming_invoice', 'incoming_credit_note')
              and (cast(:only as bigint[]) is null or c.id = any(cast(:only as bigint[])))
            order by c.id
            """
        ),
        {"only": only},
    )
    return [
        _Work(
            case_id=r.id,
            kind=CaseKind(r.kind),
            currency=r.currency.strip().upper() if r.currency else None,
            open_attempt=r.open_attempt,
            booked_attempt=r.booked_attempt,
            approved_at=r.approved_at,
            rate_exception=r.rate_exception,
            only_look=(
                r.newest_attempt
                if r.not_found_outcome is not None and r.not_found_outcome != Outcome.RETRIED
                else None
            ),
        )
        for r in rows
    ]


def book_approved(
    engine: Engine,
    datev: DatevGateway,
    *,
    cases: Collection[int] | None = None,
    live: Callable[[Engine], bool] = is_live,
    today: Callable[[], date] = date.today,
    rates: RateSource | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    app_url: str | None = None,
) -> BookingPass:
    """Book every approved incoming invoice and credit note once (#41, #44, #45). Runs at the
    end of every live sweep, after the approval requests. A case that fails is logged and
    retried by the next pass. ``cases`` limits the pass to these case IDs (tests share one
    database). ``rates`` reads the Wise rate for a case in another currency than EUR; without
    it such cases wait (#44). ``app_url`` is the address of the ARGUS app (``ARGUS_APP_URL``):
    with it every voucher link opens the stored original after sign in (#42)."""
    result = BookingPass()
    with engine.connect() as connection:
        work = _work(connection, cases)
    for item in work:
        try:
            _book_one(engine, datev, item, result, live, today, rates, now, app_url)
        except Exception:
            # The case ID only (NF-03).
            log.exception("Booking case %s failed, the next sweep retries", item.case_id)
            result.failed += 1
    if work:
        log.info(
            "DATEV booking: %d booked (%d found after a lost answer, %d found before sending),"
            " %d refused, %d stopped before sending, %d not sent, %d unclear, %d waiting for"
            " DATEV to show a booking (%d lookups could not reach DATEV), %d not found in DATEV"
            " for a person to check, %d waiting"
            " for a Wise rate (%d sent to the exception queue, %d back from it), %d failed",
            result.booked,
            result.found_by_lookup - result.found_before_sending,
            result.found_before_sending,
            result.refused,
            result.stopped,
            result.not_sent,
            result.unclear,
            result.waiting_for_datev,
            result.unreachable,
            result.not_found,
            result.waiting,
            result.rate_flagged,
            result.rate_unflagged,
            result.failed,
        )
    return result


def _book_one(
    engine: Engine,
    datev: DatevGateway,
    item: _Work,
    result: BookingPass,
    live: Callable[[Engine], bool],
    today: Callable[[], date],
    rates: RateSource | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    app_url: str | None = None,
) -> None:
    if item.booked_attempt is not None:
        # DATEV booked it, but the case was elsewhere when the answer came in.
        with unit_of_work(engine, BOOKING_ACTOR) as db:
            if _mark_booked(db, item.case_id, item.booked_attempt):
                result.booked += 1
        return
    if item.open_attempt is not None:
        _look_up(engine, datev, item.open_attempt, result, now())
        return
    rate: WiseRate | None = None
    if item.currency != "EUR":
        if not live(engine):
            # Shadow mode reads no rate and sends nothing (#44).
            log.info("Case %s not booked, ARGUS runs in shadow mode", item.case_id)
            return
        rate = _read_rate(engine, item, result, rates, now)
        if rate is None:
            return
        if item.rate_exception is not None and not _rate_came(engine, item, result):
            return
    with engine.connect() as connection:
        prepared = prepare(connection, item.case_id, rate, app_url)
    if isinstance(prepared, Problem):
        with unit_of_work(engine, BOOKING_ACTOR) as db:
            open_exception(
                db, prepared.reason, prepared.detail, case_id=item.case_id, facts=prepared.facts
            )
        log.info("Case %s not booked: %s", item.case_id, prepared.facts.get("problem", "tax key"))
        result.stopped += 1
        return
    if not live(engine):
        log.info("Case %s not booked, ARGUS runs in shadow mode", item.case_id)
        return
    if _held_by_datev(
        engine, datev, item.case_id, prepared, result, today(), only_look=item.only_look
    ):
        return
    if item.only_look is not None:
        return  # _held_by_datev never lets this through; the database would refuse it too
    attempt = _start(engine, item.case_id, prepared)
    if attempt is None:
        return  # another worker started it first
    _send(engine, datev, attempt, prepared.booking, result, now())


def _read_rate(
    engine: Engine,
    item: _Work,
    result: BookingPass,
    rates: RateSource | None,
    now: Callable[[], datetime],
) -> WiseRate | None:
    """The Wise rate of now for a case in another currency, or None: the case waits, and after
    a working day goes to the exception queue (#44)."""
    currency = item.currency or ""
    if rates is None:
        log.info("Case %s waits for the Wise rate, Wise is not set", item.case_id)
    else:
        try:
            return rate_now(rates, currency, now)
        except Exception:
            # Never a guessed rate: the case waits and the next sweep tries again.
            log.warning("Wise rate for case %s not read, the next sweep retries", item.case_id)
    result.waiting += 1
    _flag_if_due(engine, item, result, now())
    return None


def _flag_if_due(engine: Engine, item: _Work, result: BookingPass, at: datetime) -> None:
    """Send an approved case to the exception queue once Wise has given no rate for a working
    day since it became Approved (#44). The database allows one such exception per case."""
    if item.rate_exception is not None or item.approved_at is None:
        return
    if at < rate_missing_from(item.approved_at):
        return
    what = _what(item.kind)
    day = berlin_date(item.approved_at)
    try:
        with unit_of_work(engine, BOOKING_ACTOR) as db:
            db.execute(
                text("select id from invoice_case where id = :id for update"),
                {"id": item.case_id},
            )
            if get_case(db, item.case_id).status is not CaseStatus.APPROVED:
                return  # moved on since the work was listed
            open_exception(
                db,
                ExceptionReason.WISE_RATE_MISSING,
                f"ARGUS could not read the Wise rate for this {what} in {item.currency} since "
                f"it was approved on {day.strftime('%d.%m.%Y')}. Without it ARGUS cannot book "
                f"the {what} in EUR in DATEV. Nothing was sent to DATEV. ARGUS keeps trying on "
                "every sweep and books it by itself once it has the rate. If this stays, ask the "
                f"admin to check the Wise connection and whether Wise knows {item.currency}. "
                + _reject_only(item.kind),
                case_id=item.case_id,
                facts={"currency": item.currency, "approved_on": day.isoformat()},
            )
        result.rate_flagged += 1
        log.info(
            "Case %s has no Wise rate for a working day, now in the exception queue", item.case_id
        )
    except Exception:
        log.exception("Missing Wise rate for case %s not queued, next sweep retries", item.case_id)
        result.failed += 1


def _rate_came(engine: Engine, item: _Work, result: BookingPass) -> bool:
    """Wise gave a rate again for a case waiting in the exception queue: end ARGUS's own
    exception (#44). True when the case is back in Approved and can be booked now."""
    exception_id = item.rate_exception
    if exception_id is None:
        return True
    with unit_of_work(engine, BOOKING_ACTOR) as db:
        db.execute(
            text("select id from invoice_case where id = :id for update"), {"id": item.case_id}
        )
        open_now: bool = db.execute(
            text("select resolved_at is null from exception_item where id = :id"),
            {"id": exception_id},
        ).scalar_one()
        if not open_now:
            return False  # a person rejected it since the work was listed
        resolve_exception(
            db,
            exception_id,
            Outcome.RETRIED,
            resolution="ARGUS read the Wise rate and carried on with the booking.",
        )
        result.rate_unflagged += 1
        return get_case(db, item.case_id).status is CaseStatus.APPROVED


def _held_by_datev(
    engine: Engine,
    datev: DatevGateway,
    case_id: int,
    prepared: Prepared,
    result: BookingPass,
    today: date,
    *,
    only_look: int | None = None,
) -> bool:
    """Look in DATEV before sending (compliance review of PR 226). True when nothing may be
    sent now: DATEV holds the number already, or could not be asked. ``only_look`` names the
    attempt a person said is in DATEV after it was not found (#228): then nothing is ever sent,
    and if DATEV still does not show it the case goes back to that person."""
    booking = prepared.booking
    kind = _kind_of(booking)
    what = _what(kind)
    day = booking.document_date
    try:
        postings = datev.list_postings(booking.account, date(day.year, 1, 1), max(day, today))
    except DatevError:
        log.warning("Case %s: DATEV could not be asked before sending, not sent", case_id)
        result.failed += 1
        return True
    same_number = [p for p in postings if p.document_number == booking.document_number]
    if not same_number and only_look is not None:
        _still_not_found(engine, case_id, prepared, only_look, result)
        return True
    if not same_number:
        return False
    match = next(
        (
            p
            for p in same_number
            if _is_this_booking(p, _posted_gross(kind, booking.gross), booking.contra_account)
        ),
        None,
    )
    if match is not None:
        reference = (
            f"found:{fiscal_year_id(match.date)}:{booking.account}:{booking.document_number}"
        )
        if _record_found(engine, case_id, prepared, reference):
            result.booked += 1
            result.found_by_lookup += 1
            result.found_before_sending += 1
            log.info("Case %s was in DATEV already, recorded as booked, nothing sent", case_id)
        return True
    with unit_of_work(engine, BOOKING_ACTOR) as db:
        open_exception(
            db,
            ExceptionReason.BOOKING_ERROR,
            f"DATEV already holds {what} number {booking.document_number} on vendor account "
            f"{booking.account}, but with another amount or G/L account than "
            f"{_eur(to_cents(booking.gross))} on {str(booking.contra_account).zfill(4)}. It may "
            "also be a payment under the same number. ARGUS sent nothing. Check in DATEV what "
            f"was booked. If this {what} was booked by hand, correct the amount or account "
            "there; if it was never booked, book it by hand. Then pick “Fixed in DATEV, carry "
            "on”: ARGUS looks again and takes it as booked once amount and G/L account match. "
            + _reject_only(kind),
            case_id=case_id,
            facts={"problem": "found_other_amount_before_sending"},
        )
    log.warning("Case %s: DATEV holds its number, other amount or account, not sent", case_id)
    result.unclear += 1
    return True


def _record_found(engine: Engine, case_id: int, prepared: Prepared, reference: str) -> bool:
    """Record that DATEV holds the invoice or credit note already, and move the case to
    Booked."""
    try:
        with unit_of_work(engine, BOOKING_ACTOR) as db:
            db.execute(
                text(
                    """
                    insert into datev_booking (case_id, proposal_id, decision_id, vendor_account,
                                               gl_account, tax_key, document_number,
                                               document_date, net_minor, vat_minor, gross_minor,
                                               due_date, voucher_link, xml_link, outcome,
                                               reference,
                                               found_by_lookup, found_before_sending,
                                               original_currency, original_net_minor,
                                               original_vat_minor, original_gross_minor,
                                               wise_rate, wise_rate_time)
                    values (:case_id, :proposal_id, :decision_id, :vendor, :gl, :tax_key,
                            :number, :day, :net, :vat, :gross, :due, :voucher, :xml, 'booked',
                            :reference, true, true, :original_currency, :original_net,
                            :original_vat, :original_gross, :wise_rate, :wise_rate_time)
                    """
                ),
                {**_attempt_values(case_id, prepared), "reference": reference},
            )
            _mark_booked(db, case_id, reference)
    except DuplicateRefused:
        log.info("Case %s already has a booking attempt", case_id)
        return False
    return True


def _attempt_values(case_id: int, prepared: Prepared) -> dict[str, Any]:
    """What ``datev_booking`` keeps: the case's own sign, so a credit note's amounts are below
    zero there (#45)."""
    booking = prepared.booking
    sign = prepared.sign
    original = prepared.original
    return {
        "case_id": case_id,
        "proposal_id": prepared.proposal_id,
        "decision_id": prepared.decision_id,
        "vendor": str(booking.account),
        "gl": str(booking.contra_account).zfill(4),
        "tax_key": booking.tax_key,
        "number": booking.document_number,
        "day": booking.document_date,
        "net": sign * to_cents(booking.net),
        "vat": sign * to_cents(booking.vat),
        "gross": sign * to_cents(booking.gross),
        "due": booking.due_date,
        "voucher": booking.voucher_link,
        "xml": booking.xml_link,
        "original_currency": original.currency if original else None,
        "original_net": original.net_minor if original else None,
        "original_vat": original.vat_minor if original else None,
        "original_gross": original.gross_minor if original else None,
        "wise_rate": original.rate.rate if original else None,
        "wise_rate_time": original.rate.at if original else None,
    }


def _start(engine: Engine, case_id: int, prepared: Prepared) -> int | None:
    """Write the attempt and commit it, before anything is sent. None when the case already
    has an open or booked attempt (another worker)."""
    try:
        with unit_of_work(engine, BOOKING_ACTOR) as db:
            attempt: int = db.execute(
                text(
                    """
                    insert into datev_booking (case_id, proposal_id, decision_id, vendor_account,
                                               gl_account, tax_key, document_number,
                                               document_date, net_minor, vat_minor, gross_minor,
                                               due_date, voucher_link, xml_link,
                                               original_currency,
                                               original_net_minor, original_vat_minor,
                                               original_gross_minor, wise_rate, wise_rate_time)
                    values (:case_id, :proposal_id, :decision_id, :vendor, :gl, :tax_key,
                            :number, :day, :net, :vat, :gross, :due, :voucher, :xml,
                            :original_currency, :original_net, :original_vat, :original_gross,
                            :wise_rate, :wise_rate_time)
                    returning id
                    """
                ),
                _attempt_values(case_id, prepared),
            ).scalar_one()
    except DuplicateRefused:
        log.info("Case %s already has a booking attempt", case_id)
        return None
    return attempt


def _still_not_found(
    engine: Engine, case_id: int, prepared: Prepared, attempt: int, result: BookingPass
) -> None:
    """A person picked "Fixed in DATEV, carry on" after a booking was not found, but DATEV still
    does not show it (#228). Nothing is sent: the case goes back to a person."""
    booking = prepared.booking
    kind = _kind_of(booking)
    what = _what(kind)
    with unit_of_work(engine, BOOKING_ACTOR) as db:
        open_exception(
            db,
            ExceptionReason.BOOKING_NOT_FOUND,
            f"“Fixed in DATEV, carry on” was picked for this {what}, but ARGUS still cannot find "
            f"{what} number {booking.document_number} on vendor account {booking.account} in "
            f"DATEV with {_eur(to_cents(booking.gross))} on G/L account "
            f"{str(booking.contra_account).zfill(4)}, so it sent nothing. Check in DATEV again. "
            f"If it is booked there under another number or vendor account, ask Arita. If it is "
            "not in DATEV, pick “Not in DATEV, send it” and ARGUS sends it once more. "
            + _reject_only(kind),
            case_id=case_id,
            facts={"problem": "not_found_after_fixed_in_datev", "booking_id": attempt},
        )
    log.warning("Case %s: still not in DATEV after a person's check, not sent", case_id)
    result.not_found += 1


def _send(
    engine: Engine,
    datev: DatevGateway,
    attempt: int,
    booking: Booking,
    result: BookingPass,
    now: datetime | None = None,
) -> None:
    """Send the booking and record DATEV's answer. Outside any unit of work."""
    case_id = int(booking.case_id)
    try:
        record = datev.submit_booking(booking)
    except BookingRejected as refusal:
        with unit_of_work(engine, BOOKING_ACTOR) as db:
            _end(db, attempt, "refused", refusal=refusal.reason.value)
            open_exception(
                db,
                ExceptionReason.BOOKING_ERROR,
                _refusal_detail(refusal, booking, _what(_kind_of(booking))),
                case_id=case_id,
                facts={
                    "problem": "datev_refused",
                    "refusal": refusal.reason.value,
                    "booking_id": attempt,
                },
            )
        log.info("DATEV refused case %s (attempt %s): %s", case_id, attempt, refusal.reason)
        result.refused += 1
        return
    except BookingOutcomeUnknown:
        log.warning("DATEV answer for case %s lost (attempt %s), looking it up", case_id, attempt)
        _look_up(engine, datev, attempt, result, now or datetime.now(UTC))
        return
    except DatevUnavailable:
        _not_sent(engine, attempt)
        log.info("DATEV did not answer for case %s, the next sweep tries again", case_id)
        result.not_sent += 1
        return
    except DatevError:
        # DATEV answered with an error that is no refusal of the booking itself, for example a
        # wrong client. Nothing was booked; the next sweep tries again.
        _not_sent(engine, attempt)
        log.exception("DATEV could not take case %s (attempt %s)", case_id, attempt)
        result.failed += 1
        return
    with unit_of_work(engine, BOOKING_ACTOR) as db:
        _end(db, attempt, "booked", reference=record.reference)
        if _mark_booked(db, case_id, record.reference):
            result.booked += 1
    log.info("Case %s booked in DATEV (attempt %s)", case_id, attempt)


def _look_up(
    engine: Engine, datev: DatevGateway, attempt: int, result: BookingPass, now: datetime
) -> None:
    """An attempt was sent, but its answer got lost. Never send again before looking: read the
    vendor account's postings on the document date and look for the document number. Not found
    yet: the attempt stays open and ARGUS looks again, for one working day after it was sent;
    then a person checks DATEV (#228).

    While it waits ARGUS looks at most once per hour of waiting, counted from when the attempt
    was sent, so a working day adds about 24 lines to the case trail, not one per sweep (code
    review of PR 244). The last look, once the working day has passed, is never held back."""
    with engine.connect() as connection:
        sent = connection.execute(
            text(
                "select b.case_id, b.vendor_account, b.gl_account, b.document_number,"
                " b.document_date, b.gross_minor, b.sent_at, c.kind,"
                " (select count(*) from datev_booking_lookup l where l.booking_id = b.id)"
                " as lookups"
                " from datev_booking b join invoice_case c on c.id = b.case_id"
                " where b.id = :id and b.outcome is null"
            ),
            {"id": attempt},
        ).one_or_none()
    if sent is None:
        return
    until = working_days_later(sent.sent_at, LOOK_FOR_WORKING_DAYS)
    if now < until and now < sent.sent_at + LOOK_EVERY * sent.lookups:
        result.waiting_for_datev += 1  # looked within this hour already
        return
    try:
        postings = datev.list_postings(
            int(sent.vendor_account), sent.document_date, sent.document_date
        )
    except DatevError:
        # DATEV down, network or sign in failure (#245): recorded like a lookup that found
        # nothing, so a long outage reaches a person too.
        log.warning("Case %s: DATEV could not be asked about attempt %s", sent.case_id, attempt)
        result.unreachable += 1
        _not_found(engine, attempt, sent, result, now, until, reached=False)
        return
    same_number = [p for p in postings if p.document_number == sent.document_number]
    gross = _posted_gross(sent.kind, from_cents(sent.gross_minor))
    what = _what(sent.kind)
    if any(_is_this_booking(p, gross, int(sent.gl_account)) for p in same_number):
        reference = (
            f"found:{fiscal_year_id(sent.document_date)}:{sent.vendor_account}"
            f":{sent.document_number}"
        )
        with unit_of_work(engine, BOOKING_ACTOR) as db:
            _end(db, attempt, "booked", reference=reference, found_by_lookup=True)
            _mark_booked(db, sent.case_id, reference)
        log.info("Case %s was booked in DATEV after all (attempt %s)", sent.case_id, attempt)
        result.booked += 1
        result.found_by_lookup += 1
        return
    if same_number:
        with unit_of_work(engine, BOOKING_ACTOR) as db:
            _end(db, attempt, "unclear")
            open_exception(
                db,
                ExceptionReason.BOOKING_ERROR,
                f"ARGUS sent this {what} to DATEV, but the answer got lost. DATEV now holds "
                f"{what} number {sent.document_number} on vendor account "
                f"{sent.vendor_account}, but with another amount or G/L account than "
                f"{_eur(abs(sent.gross_minor))} on {sent.gl_account}. It may also be a payment "
                "under the same number. Check in DATEV what was "
                "booked and correct it there. Then pick “Fixed in DATEV, carry on”: ARGUS looks "
                "again and takes it as booked once amount and G/L account match, so it is never "
                "booked twice. " + _reject_only(sent.kind),
                case_id=sent.case_id,
                facts={"problem": "found_other_amount", "booking_id": attempt},
            )
        log.warning("Case %s: DATEV holds its number with another amount", sent.case_id)
        result.unclear += 1
        return
    _not_found(engine, attempt, sent, result, now, until)


def _not_found(
    engine: Engine,
    attempt: int,
    sent: Any,
    result: BookingPass,
    now: datetime,
    until: datetime,
    *,
    reached: bool = True,
) -> None:
    """DATEV does not show the booking after a lost answer (#228), or could not be reached to
    look (``reached`` false, #245). It may still come, so ARGUS records the lookup and keeps the
    attempt open, which keeps every other path from sending the case. Once a working day has
    passed since it was sent (``until``), a person checks DATEV: as "not found" when a lookup
    reached DATEV in that time, else as "DATEV could not be reached"."""
    with unit_of_work(engine, BOOKING_ACTOR) as db:
        db.execute(
            text(
                "insert into datev_booking_lookup (booking_id, looked_from, looked_to, reached)"
                " values (:id, :day, :day, :reached)"
            ),
            {"id": attempt, "day": sent.document_date, "reached": reached},
        )
        if now < until:
            result.waiting_for_datev += 1
            log.info(
                "Case %s is not in DATEV yet after a lost answer (attempt %s), the next sweep"
                " looks again",
                sent.case_id,
                attempt,
            )
            return
        what = _what(sent.kind)
        sent_on = berlin_date(sent.sent_at).strftime("%d.%m.%Y")
        ever_reached: bool = db.execute(
            text(
                "select exists (select 1 from datev_booking_lookup where booking_id = :id"
                " and reached)"
            ),
            {"id": attempt},
        ).scalar_one()
        _end(db, attempt, "unclear")
        if ever_reached:
            open_exception(
                db,
                ExceptionReason.BOOKING_NOT_FOUND,
                f"ARGUS sent this {what} to DATEV on {sent_on}, but the answer got lost, and a "
                f"working day later DATEV still does not show it. ARGUS sent nothing again, so "
                f"it is never booked twice. Check in DATEV whether {what} number "
                f"{sent.document_number} is booked on vendor account {sent.vendor_account}. If "
                "it is, correct nothing and pick “Fixed in DATEV, carry on”: ARGUS looks again "
                "and takes it as booked. If it is not, pick “Not in DATEV, send it” and ARGUS "
                "sends it once more. " + _reject_only(sent.kind),
                case_id=sent.case_id,
                facts={"problem": "not_found_after_lost_answer", "booking_id": attempt},
            )
        else:
            open_exception(
                db,
                ExceptionReason.BOOKING_NOT_FOUND,
                f"ARGUS sent this {what} to DATEV on {sent_on}, but the answer got lost. For a "
                f"working day ARGUS could not reach DATEV to check whether {what} number "
                f"{sent.document_number} is booked on vendor account {sent.vendor_account} "
                "(DATEV down, or a network or sign in failure). ARGUS sent nothing again, so it "
                "is never booked twice. Check in DATEV yourself. If it is booked, correct "
                "nothing and pick “Fixed in DATEV, carry on”: ARGUS looks again once it can "
                "reach DATEV and takes it as booked. If it is not, pick “Not in DATEV, send it” "
                "and ARGUS sends it once more. If DATEV does not open for you either, tell "
                "Arita. " + _reject_only(sent.kind),
                case_id=sent.case_id,
                facts={"problem": "datev_unreachable", "booking_id": attempt},
            )
    log.warning(
        "Case %s: %s a working day after a lost answer, a person checks",
        sent.case_id,
        "still not in DATEV" if ever_reached else "DATEV could not be reached",
    )
    result.not_found += 1


def _is_this_booking(posting: Posting, gross: Decimal, gl_account: int) -> bool:
    """A posting in DATEV is this invoice's booking only with the same gross amount on the same
    G/L account. ``gross`` is as DATEV lists it (:func:`_posted_gross`), so a credit note only
    matches a posting below zero (#45). A payment under the same number and amount goes to the
    bank account, so it is never taken for the booking (compliance re-check of PR 226)."""
    return posting.gross == gross and posting.contra_account == gl_account


def _not_sent(engine: Engine, attempt: int) -> None:
    with unit_of_work(engine, BOOKING_ACTOR) as db:
        _end(db, attempt, "not_sent")


def _end(
    db: Connection,
    attempt: int,
    outcome: str,
    *,
    reference: str | None = None,
    refusal: str | None = None,
    found_by_lookup: bool = False,
) -> None:
    db.execute(
        text(
            """
            update datev_booking
            set outcome = :outcome, reference = :reference, refusal = :refusal,
                found_by_lookup = :found
            where id = :id
            """
        ),
        {
            "id": attempt,
            "outcome": outcome,
            "reference": reference,
            "refusal": refusal,
            "found": found_by_lookup,
        },
    )


def _mark_booked(db: Connection, case_id: int, reference: str) -> bool:
    """Approved to Booked with DATEV's reference (BK-07). False when the case is not in
    Approved right now, for example in the exception queue; the next pass moves it once it is
    back."""
    return move_case(
        db, case_id, expected=CaseStatus.APPROVED, to=CaseStatus.BOOKED, datev_booking_ref=reference
    )


_REFUSAL_TEXT: dict[RejectionReason, str] = {
    RejectionReason.PERIOD_CLOSED: (
        "DATEV refused the booking: the period of the {what} date {day} is closed. Book it by "
        "hand in the right period, or have the period opened in DATEV. Then pick “Fixed in "
        "DATEV, carry on”. ARGUS looks in DATEV before it sends again: {a_what} booked by "
        "hand is taken as booked and not sent twice."
    ),
    RejectionReason.UNKNOWN_ACCOUNT: (
        "DATEV refused the booking: it does not know vendor account {account} or G/L account "
        "{gl}. Create or fix the account in DATEV, then pick “Fixed in DATEV, carry on” "
        "and ARGUS books it again."
    ),
    RejectionReason.DUPLICATE_DOCUMENT_NUMBER: (
        "DATEV refused the booking: it already holds {what} number {number} on vendor account "
        "{account}. Check in DATEV whether this {what} is booked already. If it is and the "
        "amount is right, pick “Fixed in DATEV, carry on” and ARGUS links that booking. If the "
        "amount is wrong, correct it in DATEV first, then pick the same."
    ),
    RejectionReason.NO_VOUCHER_LINK: (
        "ARGUS refused to send the booking: it has no voucher link to the stored invoice, and a "
        "booking without its voucher is not allowed (GoBD). Nothing was sent to DATEV."
    ),
    RejectionReason.INVALID: (
        "DATEV refused the booking as invalid: {message}. Check the {what} and the accounts in "
        "DATEV, then pick “Fixed in DATEV, carry on” and ARGUS books it again."
    ),
}


def _kind_of(booking: Booking) -> CaseKind:
    return (
        CaseKind.INCOMING_CREDIT_NOTE
        if booking.kind is BookingKind.CREDIT_NOTE
        else CaseKind.INCOMING_INVOICE
    )


def _refusal_detail(refusal: BookingRejected, booking: Booking, what: str = "invoice") -> str:
    return _REFUSAL_TEXT[refusal.reason].format(
        what=what,
        a_what=f"a {what}" if what == "credit note" else f"an {what}",
        day=booking.document_date.strftime("%d.%m.%Y"),
        account=booking.account,
        gl=str(booking.contra_account).zfill(4),
        number=booking.document_number,
        message=refusal.message[:200],
    )
