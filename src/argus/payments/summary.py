"""The summary to Benjamin before a payment run goes to Wise (#49, PY-09, NF-01, NF-03).

On the hand over day, once the transfers of the run are prepared (#48), the sweep sends
Benjamin one plain text email with what is about to be paid: per vendor and currency the
vendor's name and account, the invoice and credit note numbers, the amount and the payment
reference; then the total per currency and the number of transfers. Vendors paid nothing
because their credit notes are not smaller than their invoices, and invoices taken out because
DATEV holds no usable IBAN, are listed under their own headings. He can then hold an invoice
back in time (PY-10) or check the batch in Wise against it before funding.

- **IBANs are masked**: only the last four characters (NF-03). No token, no full IBAN.
- **Recorded before it is sent**: the text and a SHA 256 of it are stored with the run
  (``payment_run_summary``, migration 0033) and the database checks that it lists exactly the
  live transfers. Then it is marked ``sending``, sent, and marked ``sent``; the database logs
  ``payment_run_summary_sent``. When Graph refuses, it goes back to ``pending`` and the next
  sweep tries again. A summary left in ``sending`` (the job stopped in the middle) is never sent
  again, so Benjamin never gets two for one run.
- **Summary first**: the database hands a run to Wise (#50) only once its summary is sent.
- **Shadow mode**: the summary is still sent, with "Shadow mode: nothing will be handed to
  Wise" at the top, the same as the daily digest (Arita, 16 Nov on #61).
- **Not sent by the end of the hand over day**: the run goes to the exception queue
  (``payment_summary_not_sent``), once per run, and nothing goes to Wise. The run then goes
  back to the pool (#50).
- **The mail** goes through the notice call the sweep already has (#56, #168): one plain text
  email to the reminder address (``ARGUS_REMINDER_FORWARD_TO``, Benjamin). No new Graph call.
  Without that address the summary waits.

Nothing here calls Wise or can release a payment (NF-04).
"""

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import Connection, Engine, Row, text

from argus.bank.notices import Notifier
from argus.cases.model import ExceptionReason
from argus.cases.store import open_exception, unit_of_work
from argus.intake.mode import is_live
from argus.payments.notices import german_amount
from argus.payments.run import RUN_ACTOR
from argus.working_days import berlin_date

log = logging.getLogger("argus.payments.summary")

SHADOW_LINE = "Shadow mode: nothing will be handed to Wise."
NO_NUMBER = "(no number)"


def mask_iban(iban: str) -> str:
    """Only the last four characters of an IBAN (NF-03)."""
    return f"…{iban[-4:]}"


def money(minor: int, currency: str) -> str:
    return f"{german_amount(minor)} {currency}"


@dataclass(frozen=True)
class TransferLine:
    transfer_id: int
    vendor_account: str
    vendor_name: str | None
    currency: str
    amount_minor: int
    iban: str
    reference: str
    invoices: tuple[str, ...]
    credit_notes: tuple[str, ...]


@dataclass(frozen=True)
class NothingPaidLine:
    """A vendor and currency whose credit notes are not smaller than its invoices (#48)."""

    vendor_account: str
    vendor_name: str | None
    currency: str
    invoices_minor: int
    credits_minor: int
    invoices: tuple[str, ...]
    credit_notes: tuple[str, ...]


@dataclass(frozen=True)
class NoIbanLine:
    """An invoice or credit note taken out because DATEV holds no usable IBAN (#48)."""

    vendor_account: str | None
    currency: str
    number: str
    credit_note: bool


@dataclass(frozen=True)
class RunSummary:
    run_id: int
    planned_on: date
    handover_on: date
    shadow: bool
    transfers: tuple[TransferLine, ...] = ()
    nothing_paid: tuple[NothingPaidLine, ...] = ()
    no_iban: tuple[NoIbanLine, ...] = ()

    @property
    def transfer_ids(self) -> list[int]:
        return sorted(t.transfer_id for t in self.transfers)

    @property
    def totals(self) -> dict[str, int]:
        """The total per currency, in minor units, currencies in alphabetical order."""
        found: dict[str, int] = defaultdict(int)
        for t in self.transfers:
            found[t.currency] += t.amount_minor
        return dict(sorted(found.items()))

    @property
    def subject(self) -> str:
        count = len(self.transfers)
        noun = "transfer" if count == 1 else "transfers"
        shadow = " (shadow mode)" if self.shadow else ""
        return (
            f"ARGUS: payment run of {self.planned_on:%d.%m.%Y}, {count} {noun} before Wise{shadow}"
        )

    @property
    def body(self) -> str:
        lines: list[str] = []
        if self.shadow:
            lines += [SHADOW_LINE, ""]
        lines += [
            "Hello Benjamin,",
            "",
            f"this is what ARGUS is about to hand over to Wise for the payment run planned"
            f" {self.planned_on:%d.%m.%Y} (hand over {self.handover_on:%d.%m.%Y}).",
            "To keep an invoice back, hold it in ARGUS before the hand over. The vendor's other"
            " invoices in the run then wait for the next run too. IBANs show only their last"
            " four characters.",
            "",
            "TRANSFERS",
        ]
        if not self.transfers:
            lines.append("No transfers in this run.")
        for t in self.transfers:
            lines += [
                "",
                f"{_vendor(t.vendor_name, t.vendor_account)}, {t.currency}",
                f"  Amount: {money(t.amount_minor, t.currency)}",
                f"  IBAN: {mask_iban(t.iban)}",
                f"  Reference: {t.reference}",
                f"  Invoices: {', '.join(t.invoices)}",
            ]
            if t.credit_notes:
                lines.append(f"  Credit notes offset: {', '.join(t.credit_notes)}")
        lines += ["", "TOTALS"]
        for currency, total in self.totals.items():
            lines.append(f"  {money(total, currency)}")
        if not self.totals:
            lines.append("  Nothing to pay.")
        lines.append(f"  Transfers: {len(self.transfers)}")
        if self.nothing_paid:
            lines += [
                "",
                "NOTHING PAID: CREDIT NOTES NOT SMALLER THAN INVOICES",
                "These invoices and credit notes went back to the payment pool for a later run.",
            ]
            for n in self.nothing_paid:
                lines += [
                    "",
                    f"{_vendor(n.vendor_name, n.vendor_account)}, {n.currency}",
                    f"  Invoices: {money(n.invoices_minor, n.currency)}"
                    f" ({', '.join(n.invoices) or 'none'})",
                    f"  Credit notes: {money(n.credits_minor, n.currency)}"
                    f" ({', '.join(n.credit_notes) or 'none'})",
                ]
        if self.no_iban:
            lines += [
                "",
                "TAKEN OUT: NO USABLE IBAN IN DATEV",
                "These are in the exception queue. Once the bank details are fixed in DATEV and"
                " the exception is ended, a later run takes them.",
                "",
            ]
            for x in self.no_iban:
                what = "Credit note" if x.credit_note else "Invoice"
                account = f"vendor account {x.vendor_account}" if x.vendor_account else "no vendor"
                lines.append(f"  {what} {x.number}, {account}, {x.currency}")
        lines += ["", "ARGUS", ""]
        return "\n".join(lines)


def _vendor(name: str | None, account: str) -> str:
    return f"{name} (vendor account {account})" if name else f"Vendor account {account}"


def _number(number: str | None, case_id: int) -> str:
    return number.strip() if number and number.strip() else f"ARGUS-{case_id}"


# --- reading what the summary says --------------------------------------------------------

# Runs not handed over yet, without a summary sent, whose hand over day is today or past.
_DUE = """
    select r.id, r.planned_on, r.handover_on, s.status
    from payment_run r left join payment_run_summary s on s.run_id = r.id
    where r.handed_over_at is null and r.released_at is null and r.handover_on <= :today
      and (s.status is null or s.status <> 'sent')
    order by r.id
"""

_TRANSFERS = """
    select t.id, t.vendor_account, t.vendor_name, t.currency, t.amount_minor, t.iban,
           t.reference, c.id as case_id, c.kind, c.document_number
    from payment_transfer t
    join payment_transfer_case l on l.transfer_id = t.id
    join invoice_case c on c.id = l.case_id
    where t.run_id = :run and t.withdrawn_at is null
    order by t.vendor_account, t.currency, t.id, c.id
"""

_NOTES = """
    select n.vendor_account, n.vendor_name, n.currency, n.invoices_minor, n.credits_minor,
           c.id as case_id, c.kind, c.document_number
    from payment_run_note n
    join invoice_case c on c.id = any(n.case_ids)
    where n.run_id = :run and n.kind = 'credit_exceeds_invoices'
    order by n.vendor_account, n.currency, c.id
"""

_NO_IBAN = """
    select c.id as case_id, c.partner_account, c.currency, c.kind, c.document_number
    from payment_run_item i join invoice_case c on c.id = i.case_id
    where i.run_id = :run and i.removed_why = 'no_iban'
    order by c.partner_account nulls first, c.currency, c.id
"""

# Every open item of the run is in a live transfer: the transfers exist (#48).
_READY = """
    select not exists (select 1 from payment_run_item i
                       where i.run_id = :run and i.removed_at is null
                         and not exists (select 1 from payment_transfer_case l
                                         join payment_transfer t on t.id = l.transfer_id
                                         where t.run_id = :run and t.withdrawn_at is null
                                           and l.case_id = i.case_id))
       and not exists (select 1 from payment_transfer t
                       join payment_transfer_case l on l.transfer_id = t.id
                       where t.run_id = :run and t.withdrawn_at is null
                         and not exists (select 1 from payment_run_item i
                                         where i.run_id = :run and i.case_id = l.case_id
                                           and i.removed_at is null))
"""

CREDIT_NOTE_KIND = "incoming_credit_note"


def _split(rows: list[Row[Any]]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The invoice numbers and the credit note numbers of these rows."""
    invoices = tuple(
        _number(r.document_number, r.case_id) for r in rows if r.kind != CREDIT_NOTE_KIND
    )
    credits = tuple(
        _number(r.document_number, r.case_id) for r in rows if r.kind == CREDIT_NOTE_KIND
    )
    return invoices, credits


def read_summary(
    connection: Connection, run_id: int, planned_on: date, handover_on: date, *, shadow: bool
) -> RunSummary:
    """What the summary of a run says, from its live transfers and notes as stored now."""
    by_transfer: dict[int, list[Row[Any]]] = defaultdict(list)
    for r in connection.execute(text(_TRANSFERS), {"run": run_id}):
        by_transfer[r.id].append(r)
    by_note: dict[tuple[str, str], list[Row[Any]]] = defaultdict(list)
    for r in connection.execute(text(_NOTES), {"run": run_id}):
        by_note[(r.vendor_account, r.currency)].append(r)
    transfers = []
    for rows in by_transfer.values():
        t = rows[0]
        invoices, credits = _split(rows)
        transfers.append(
            TransferLine(
                transfer_id=t.id,
                vendor_account=t.vendor_account,
                vendor_name=t.vendor_name,
                currency=t.currency,
                amount_minor=t.amount_minor,
                iban=t.iban,
                reference=t.reference,
                invoices=invoices,
                credit_notes=credits,
            )
        )
    nothing_paid = []
    for rows in by_note.values():
        n = rows[0]
        invoices, credits = _split(rows)
        nothing_paid.append(
            NothingPaidLine(
                vendor_account=n.vendor_account,
                vendor_name=n.vendor_name,
                currency=n.currency,
                invoices_minor=n.invoices_minor,
                credits_minor=n.credits_minor,
                invoices=invoices,
                credit_notes=credits,
            )
        )
    no_iban = tuple(
        NoIbanLine(
            vendor_account=r.partner_account,
            currency=r.currency,
            number=_number(r.document_number, r.case_id),
            credit_note=r.kind == CREDIT_NOTE_KIND,
        )
        for r in connection.execute(text(_NO_IBAN), {"run": run_id})
    )
    return RunSummary(
        run_id=run_id,
        planned_on=planned_on,
        handover_on=handover_on,
        shadow=shadow,
        transfers=tuple(transfers),
        nothing_paid=tuple(nothing_paid),
        no_iban=no_iban,
    )


# --- recording and sending ----------------------------------------------------------------


@dataclass
class SummaryPass:
    recorded: int = 0
    sent: int = 0
    waiting: int = 0  # transfers not ready, no notifier, sending failed, or left in sending
    not_sent_by_day_end: int = 0  # runs put in the exception queue
    failed: int = 0
    run_ids: list[int] = field(default_factory=list)  # runs whose summary was sent


def _record(engine: Engine, run_id: int, planned_on: date, handover_on: date) -> bool:
    """Store the summary of a run whose transfers exist. False when they do not (yet)."""
    shadow = not is_live(engine)
    with unit_of_work(engine, RUN_ACTOR) as db:
        # The same lock as the transfers (#48), so they do not change while this reads them.
        db.execute(text("select pg_advisory_xact_lock(hashtext('argus_payment_run'))"))
        if db.execute(
            text("select 1 from payment_run_summary where run_id = :run"), {"run": run_id}
        ).first():
            return True
        if not db.execute(text(_READY), {"run": run_id}).scalar_one():
            return False
        summary = read_summary(db, run_id, planned_on, handover_on, shadow=shadow)
        db.execute(
            text(
                "insert into payment_run_summary (run_id, shadow, subject, body, transfer_ids)"
                " values (:run, :shadow, :subject, :body, :transfers)"
            ),
            {
                "run": run_id,
                "shadow": summary.shadow,
                "subject": summary.subject,
                "body": summary.body,
                "transfers": summary.transfer_ids,
            },
        )
    return True


def _set_status(engine: Engine, run_id: int, old: str, new: str) -> bool:
    with unit_of_work(engine, RUN_ACTOR) as db:
        changed = db.execute(
            text(
                "update payment_run_summary set status = :new where run_id = :run and status = :old"
            ),
            {"run": run_id, "old": old, "new": new},
        ).rowcount
    return changed == 1


def _stored(engine: Engine, run_id: int) -> tuple[str, str, str]:
    with engine.connect() as connection:
        row = connection.execute(
            text("select status, subject, body from payment_run_summary where run_id = :run"),
            {"run": run_id},
        ).one()
    return row.status, row.subject, row.body


def _not_sent_text(planned_on: date, handover_on: date, status: str | None) -> str:
    why = {
        None: "ARGUS could not write it, because the transfers of the run were not ready.",
        "pending": "Sending it failed until the end of the day.",
        "sending": (
            "ARGUS stopped while sending it, so it does not know whether Benjamin got it, and"
            " does not send it a second time."
        ),
    }[status]
    return (
        f"The summary of the payment run planned {planned_on:%d.%m.%Y} was not sent to Benjamin"
        f" by the end of its hand over day ({handover_on:%d.%m.%Y}). {why} Nothing of this run"
        " went to Wise. Its invoices go back to the payment pool, and the next run takes them."
        " Check why the summary did not go out, then end this exception."
    )


def _day_ended(
    engine: Engine, run_id: int, planned_on: date, handover_on: date, status: str | None
) -> bool:
    """Put a run whose summary was not sent on its day in the exception queue, once."""
    fingerprint = f"payment_run:{run_id}"
    with unit_of_work(engine, RUN_ACTOR) as db:
        db.execute(text("select pg_advisory_xact_lock(hashtext('argus_payment_run'))"))
        if db.execute(
            text(
                "select 1 from exception_item where reason::text = 'payment_summary_not_sent'"
                " and facts ->> 'fingerprint' = :fp"
            ),
            {"fp": fingerprint},
        ).first():
            return False
        open_exception(
            db,
            ExceptionReason.PAYMENT_SUMMARY_NOT_SENT,
            _not_sent_text(planned_on, handover_on, status),
            facts={
                "run_id": run_id,
                "fingerprint": fingerprint,
                "summary": status or "not_recorded",
            },
        )
    return True


def send_summaries(
    engine: Engine,
    notifier: Notifier | None,
    today: date | None = None,
    *,
    runs: list[int] | None = None,
) -> SummaryPass:
    """One pass over the runs not handed over whose hand over day is today or past and whose
    summary is not sent. ``runs`` limits the pass to these run IDs (tests share a database).
    Each run on its own, so one failure leaves the others alone."""
    day = today if today is not None else berlin_date(datetime.now(UTC))
    result = SummaryPass()
    with engine.connect() as connection:
        due = [
            r
            for r in connection.execute(text(_DUE), {"today": day})
            if runs is None or r.id in runs
        ]
    for run in due:
        try:
            if run.handover_on < day:
                if _day_ended(engine, run.id, run.planned_on, run.handover_on, run.status):
                    result.not_sent_by_day_end += 1
                continue
            if run.status is None:
                if not _record(engine, run.id, run.planned_on, run.handover_on):
                    result.waiting += 1  # the transfers are not ready yet (#48)
                    continue
                result.recorded += 1
            status, subject, body = _stored(engine, run.id)
            if status == "sending":
                log.warning(
                    "The summary of payment run %s was left while sending; it is not sent again",
                    run.id,
                )
                result.waiting += 1
                continue
            if notifier is None:
                result.waiting += 1
                continue
            if not _set_status(engine, run.id, "pending", "sending"):
                result.waiting += 1
                continue
            try:
                notifier.send_notice(subject, body)
            except Exception:
                log.exception("The summary of payment run %s could not be sent", run.id)
                _set_status(engine, run.id, "sending", "pending")
                result.waiting += 1
                result.failed += 1
                continue
            _set_status(engine, run.id, "sending", "sent")
            result.sent += 1
            result.run_ids.append(run.id)
        except Exception:
            # The run ID only: no vendor, IBAN or amount in the log (NF-03).
            log.exception(
                "The summary of payment run %s failed, the next sweep tries again", run.id
            )
            result.failed += 1
    if result.waiting and notifier is None:
        log.warning("Payment run summaries wait: ARGUS_REMINDER_FORWARD_TO is not set")
    return result
