"""Mark invoices as paid once Wise has sent the money (#51, PY-11, NF-01, NF-05).

After the hand over (#50) Benjamin funds and releases the batch in Wise, and Wise sends the
money. On every sweep ARGUS reads the status of each transfer it handed over and that Wise has
not given its last word on yet, with ``GET /v1/transfers/{id}`` (on the allowlist since #43),
outside any unit of work. Then, for each transfer whose status changed, in one unit of work:

- the new status is recorded (``wise_transfer_status``); the database logs it on the trail of
  every case of the transfer with the Wise transfer ID, the old and the new status;
- **sent** (``outgoing_payment_sent``): every invoice and credit note of the transfer that is
  still In payment run moves to Paid. The database allows that only after Wise said sent;
- **cancelled, refunded or bounced back**: each invoice goes to the exception queue as
  ``payment_failed`` with a plain sentence for Benjamin; he puts it back in the pool for the
  next run. Each credit note goes straight back to Booked (the pool), so it is offset again
  next time;
- **still waiting** (not funded yet, processing): nothing changes;
- **a status ARGUS does not know** is recorded and logged, never guessed: the cases stay as
  they are. The database puts it in the next daily digest, once per transfer and status
  (migration 0040).

Only the cases still in the transfer's run are moved. A case that left the run (removed in Wise
after a hold, #47, or back in the pool) may be in a later run with a transfer of its own, so a
late status of the old transfer leaves it alone. If Wise says the old transfer was **sent**,
the vendor may be paid twice: the run goes to the exception queue
(``payment_handover_failed``, problem ``sent_after_leaving_run``) so Benjamin checks the later
run before he funds it (review of PR 238).

While a transfer waits for funding, ARGUS reads it at most once an hour. Once Wise reports
failed, ARGUS stops reading that transfer. After sent it reads the transfer
once a day for 30 calendar days more, because the vendor's bank can still send the money back
(#242). A bounce or refund after sent takes the Paid status back: each invoice of the transfer
still in its run goes from Paid to the exception queue as ``payment_failed`` with a sentence
that the money came back, each credit note from Paid back to Booked. The trail keeps the paid
event; the bounce is a new one. A case that left the run before is not touched. Any other status
after sent is logged and not recorded. In shadow mode, or without Wise, nothing is read.

A case held after the hand over (or flagged as paid by direct debit) waits in the exception
queue as ``transfer_to_remove`` for Benjamin to remove its transfer in Wise (#47). If Wise sends
the money anyway, the vendor was paid: ARGUS ends that exception as ``paid_anyway`` and marks
the case Paid in the same unit of work (#248, Arita's choice on 17 Dec 2026). The database adds
``paid_after_hold`` to the trail and a line for the next daily digest (migration 0042). If the
case has another open exception too, it waits for that one; each daily read after sent tries
again. A later bounce takes the Paid status back as for any paid case.

Any other case that is not In payment run any more is left alone; its trail still shows the
status. Logs hold IDs and counts only (NF-03).
"""

import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any

from sqlalchemy import Connection, Engine, text

from argus.cases.model import CaseKind, CaseStatus, ExceptionReason, Outcome
from argus.cases.store import move_case, open_exception, resolve_exception, unit_of_work
from argus.intake.mode import is_live
from argus.payments.handover import LOCK
from argus.payments.run import RUN_ACTOR
from argus.wise.client import WiseClient

log = logging.getLogger("argus.payments.paid")

SENT = "outgoing_payment_sent"
FAILED = frozenset({"cancelled", "funds_refunded", "bounced_back"})
# What Wise can still report after sent: the money came back (#242, migration 0039).
BOUNCED = frozenset({"bounced_back", "funds_refunded"})
# How long and how often ARGUS reads a transfer after sent (PO defaults on #242).
READ_SENT_FOR = timedelta(days=30)
READ_SENT_EVERY = timedelta(days=1)
# While a transfer waits for funding, at most one read an hour (PO default on #242).
READ_WAITING_EVERY = timedelta(hours=1)
WAITING = frozenset(
    {
        "incoming_payment_waiting",
        "incoming_payment_initiated",
        "processing",
        "funds_converted",
        "waiting_recipient_input_to_proceed",
    }
)


def status_kind(status: str) -> str:
    """sent, failed, waiting or unknown. The same list as the database's wise_status_kind
    (migration 0035); a test compares them."""
    if status == SENT:
        return "sent"
    if status in FAILED:
        return "failed"
    if status in WAITING:
        return "waiting"
    return "unknown"


# What happened, for the sentence to Benjamin.
FAILED_TEXT = {
    "cancelled": "was cancelled in Wise",
    "funds_refunded": "was cancelled in Wise and the money went back to Max ASP's balance",
    "bounced_back": "bounced back from the vendor's bank",
}


BOUNCED_TEXT = {
    "bounced_back": "the vendor's bank sent the money back",
    "funds_refunded": "Wise refunded the money to Max ASP's balance",
}


def bounced_text(status: str, wise_transfer_id: int, planned_on: date) -> str:
    return (
        f"Wise first reported the transfer for this invoice (Wise transfer {wise_transfer_id},"
        f" payment run planned {planned_on:%d.%m.%Y}) as sent, but then {BOUNCED_TEXT[status]}."
        " So the vendor was not paid after all, and the invoice is no longer Paid. Check why in"
        " Wise. Then put the invoice back in the pool, and the next payment run pays it. To keep"
        " it from being paid, hold it once it is back in the pool."
    )


def failed_text(status: str, wise_transfer_id: int, planned_on: date) -> str:
    return (
        f"Wise reports that the transfer for this invoice (Wise transfer {wise_transfer_id},"
        f" payment run planned {planned_on:%d.%m.%Y}) {FAILED_TEXT[status]}, so the vendor"
        " was not paid. Check why in Wise. Then put the invoice back in the pool, and the next"
        " payment run pays it. To keep it from being paid, hold it once it is back in the pool."
    )


@dataclass
class PaidPass:
    read: int = 0  # transfers whose status ARGUS read
    changed: int = 0  # transfers whose status changed
    paid: int = 0  # cases marked paid
    failed_cases: int = 0  # invoices to the exception queue, credit notes back to the pool
    unknown: int = 0  # transfers with a status ARGUS does not know
    left_run: int = 0  # cases Wise paid after they had left the run
    bounced: int = 0  # cases whose Paid status the bounce took back
    paid_after_hold: int = 0  # held cases Wise paid anyway, now Paid (#248)
    held_waiting: int = 0  # held cases Wise paid anyway that wait for another exception
    held_refused: int = 0  # held cases Wise paid anyway that the database refused to mark paid
    ignored: int = 0  # transfers with a status after sent that is not a bounce
    failed: int = 0  # transfers ARGUS could not read or record


# Transfers handed over whose last word from Wise is still to come, at most once an hour while
# they wait for funding, and sent transfers that may still bounce: once a day for 30 days after
# sent (#242).
_OPEN = """
    select w.id, w.wise_transfer_id, w.run_id, r.planned_on, last.status as last_status
    from wise_payment w
    join payment_run r on r.id = w.run_id
    left join lateral (
      select s.status, s.seen_at from wise_transfer_status s
      where s.wise_payment_id = w.id order by s.id desc limit 1
    ) last on true
    left join lateral (
      select s.seen_at from wise_transfer_status s
      where s.wise_payment_id = w.id and s.status = 'outgoing_payment_sent'
    ) sent on true
    left join wise_transfer_read rd on rd.wise_payment_id = w.id
    where r.handed_over_at is not null and w.wise_transfer_id is not null
      and ((not wise_transfer_final(w.id)
            and (wise_status_kind(last.status) is distinct from 'waiting'
                 or greatest(last.seen_at, rd.read_at) <= :now - :read_waiting))
           or (last.status = 'outgoing_payment_sent'
               and sent.seen_at > :now - :read_for
               and greatest(sent.seen_at, rd.read_at) <= :now - :read_every))
    order by w.id
"""


def track_transfers(
    engine: Engine,
    wise: WiseClient | None,
    *,
    runs: Collection[int] | None = None,
    now: datetime | None = None,
) -> PaidPass:
    """One pass over every open transfer. ``runs`` limits it to these run IDs (tests share one
    database); ``now`` is for tests of the daily reads after sent."""
    result = PaidPass()
    if wise is None or not is_live(engine):
        return result
    moment = now or datetime.now(UTC)
    with engine.connect() as connection:
        open_ = [
            r
            for r in connection.execute(
                text(_OPEN),
                {
                    "now": moment,
                    "read_for": READ_SENT_FOR,
                    "read_every": READ_SENT_EVERY,
                    "read_waiting": READ_WAITING_EVERY,
                },
            )
            if runs is None or r.run_id in runs
        ]
    for payment in open_:
        try:
            status = str(wise.get_transfer(payment.wise_transfer_id).get("status") or "")
        except Exception:
            log.exception(
                "The status of Wise transfer %s could not be read, the next sweep tries again",
                payment.wise_transfer_id,
            )
            result.failed += 1
            continue
        result.read += 1
        after_sent = payment.last_status == SENT
        if after_sent and status not in BOUNCED:
            # No bounce: only note the read, so the next one waits a day. Another status after
            # sent is not something Wise should report; it is logged, never guessed.
            if status and status != SENT:
                log.warning(
                    "Wise reports a status after sent for transfer %s that is not a bounce;"
                    " it is not recorded",
                    payment.wise_transfer_id,
                )
                result.ignored += 1
            step = partial(_read_after_sent, at=moment, result=result)
        elif status and status != payment.last_status:
            step = partial(_record, status=status, result=result)
        elif status_kind(status) == "waiting":
            # Still waiting for funding: note the read, so the next one waits an hour.
            step = partial(_read, at=moment)
        else:
            continue
        try:
            with unit_of_work(engine, RUN_ACTOR) as db:
                step(db, payment)
        except Exception:
            log.exception(
                "The status of Wise transfer %s could not be recorded, the next sweep tries again",
                payment.wise_transfer_id,
            )
            result.failed += 1
    return result


def _read(db: Connection, payment: Any, *, at: datetime) -> None:
    """A read without news of a sent or a waiting transfer (#242), at the time the pass
    compares with."""
    db.execute(
        text(
            "insert into wise_transfer_read (wise_payment_id, read_at) values (:p, :at)"
            " on conflict (wise_payment_id) do update set read_at = excluded.read_at"
        ),
        {"p": payment.id, "at": at},
    )


def _read_after_sent(db: Connection, payment: Any, *, at: datetime, result: PaidPass) -> None:
    """A daily read after sent without a bounce. A case held after the hand over that could not
    be marked paid anyway yet (another exception was open) gets another try (#248)."""
    _read(db, payment, at=at)
    db.execute(text(LOCK))
    held = [r for r in _cases(db, payment) if r.in_run and r.status == CaseStatus.EXCEPTION.value]
    _paid_after_hold(db, payment, held, result)


_CASES = """
    select c.id, c.kind, c.status::text as status, c.document_number,
           exists (select 1 from payment_run_item i where i.case_id = c.id
                   and i.run_id = w.run_id and i.removed_at is null) as in_run
    from wise_payment w
    join payment_transfer_case l on l.transfer_id = w.transfer_id
    join invoice_case c on c.id = l.case_id
    where w.id = :p order by c.id for update of c
"""


def _cases(db: Connection, payment: Any) -> list[Any]:
    """The cases of the transfer, locked, and whether each is still in the transfer's run."""
    return list(db.execute(text(_CASES), {"p": payment.id}).all())


# The open exceptions of a case: paid anyway only when the transfer to remove is the last one.
_OPEN_EXCEPTIONS = """
    select id, reason::text as reason from exception_item
    where case_id = :c and resolved_at is null order by id for update
"""


def _paid_after_hold(db: Connection, payment: Any, held: list[Any], result: PaidPass) -> None:
    """Wise sent the money of cases that were held after the hand over (#248): each one whose
    only open exception is the transfer to remove ends as paid anyway and moves to Paid. The
    database allows that only for the payment job, only once Wise said sent (0042)."""
    for case in held:
        open_ = db.execute(text(_OPEN_EXCEPTIONS), {"c": case.id}).all()
        stop = [e for e in open_ if e.reason == ExceptionReason.TRANSFER_TO_REMOVE.value]
        if not stop:
            continue
        if len(open_) > 1:
            result.held_waiting += 1
            log.warning(
                "Wise sent transfer %s for held case %s, which has another open exception;"
                " it is marked paid once that one ends",
                payment.wise_transfer_id,
                case.id,
            )
            continue
        try:
            # A savepoint: if the database refuses one case, the sent status and the other
            # cases of the transfer still go through (code review of PR 253).
            with db.begin_nested():
                resolve_exception(db, stop[0].id, Outcome.PAID_ANYWAY, case_to=CaseStatus.PAID)
        except Exception:
            result.held_refused += 1
            log.exception(
                "Held case %s of Wise transfer %s could not be marked paid anyway; it stays in"
                " the exception queue and the next daily read tries again",
                case.id,
                payment.wise_transfer_id,
            )
            continue
        result.paid_after_hold += 1
        log.warning(
            "Wise sent transfer %s although case %s was held after the hand over; it is Paid",
            payment.wise_transfer_id,
            case.id,
        )


def _record(db: Connection, payment: Any, *, status: str, result: PaidPass) -> None:
    db.execute(text(LOCK))
    # The status row first: the database refuses a second one for the same status, and Paid
    # needs it.
    db.execute(
        text("insert into wise_transfer_status (wise_payment_id, status) values (:p, :s)"),
        {"p": payment.id, "s": status},
    )
    result.changed += 1
    kind = status_kind(status)
    if kind == "unknown":
        result.unknown += 1
        log.warning(
            "Wise transfer %s has a status ARGUS does not know; its cases stay as they are",
            payment.wise_transfer_id,
        )
        return
    if kind == "waiting":
        return
    # Only the cases still in this transfer's run. A case that left it (removed in Wise after a
    # hold, #47, or back in the pool) may sit in a later run with a transfer of its own, which
    # this status says nothing about (review of PR 238).
    rows = _cases(db, payment)
    if payment.last_status == SENT:
        _bounced(db, payment, status, [r for r in rows if r.in_run], result)
        return
    left = [r for r in rows if not r.in_run]
    if kind == "sent" and left:
        _sent_after_leaving(db, payment, left)
        result.left_run += len(left)
    cases = [r for r in rows if r.in_run and r.status == CaseStatus.IN_PAYMENT_RUN.value]
    for case in cases:
        if kind == "sent":
            move_case(db, case.id, expected=CaseStatus.IN_PAYMENT_RUN, to=CaseStatus.PAID)
            result.paid += 1
        elif case.kind == CaseKind.INCOMING_CREDIT_NOTE.value:
            # Offset again in the next run, with its vendor's invoices.
            move_case(db, case.id, expected=CaseStatus.IN_PAYMENT_RUN, to=CaseStatus.BOOKED)
            result.failed_cases += 1
        else:
            open_exception(
                db,
                ExceptionReason.PAYMENT_FAILED,
                failed_text(status, payment.wise_transfer_id, payment.planned_on),
                case_id=case.id,
                facts={
                    "run_id": payment.run_id,
                    "wise_transfer_id": payment.wise_transfer_id,
                    "wise_status": status,
                },
            )
            result.failed_cases += 1
    if kind == "sent":
        held = [r for r in rows if r.in_run and r.status == CaseStatus.EXCEPTION.value]
        _paid_after_hold(db, payment, held, result)


def _bounced(db: Connection, payment: Any, status: str, rows: list[Any], result: PaidPass) -> None:
    """The money came back after Wise said sent (#242). Only cases still Paid in this
    transfer's run go back; the database allows that only now and only for this job (0039)."""
    paid = [r for r in rows if r.status == CaseStatus.PAID.value]
    for case in paid:
        if case.kind == CaseKind.INCOMING_CREDIT_NOTE.value:
            move_case(db, case.id, expected=CaseStatus.PAID, to=CaseStatus.BOOKED)
        else:
            open_exception(
                db,
                ExceptionReason.PAYMENT_FAILED,
                bounced_text(status, payment.wise_transfer_id, payment.planned_on),
                case_id=case.id,
                facts={
                    "run_id": payment.run_id,
                    "wise_transfer_id": payment.wise_transfer_id,
                    "wise_status": status,
                    "after_sent": True,
                },
            )
    result.bounced += len(paid)
    log.warning(
        "Wise transfer %s came back after it was sent; %s cases are no longer paid",
        payment.wise_transfer_id,
        len(paid),
    )


def sent_after_leaving_text(wise_transfer_id: int, planned_on: date, numbers: list[str]) -> str:
    which = ", ".join(numbers) if numbers else "of this transfer"
    return (
        f"Wise reports that transfer {wise_transfer_id} of the payment run planned"
        f" {planned_on:%d.%m.%Y} was sent to the vendor, but invoice {which} had already left"
        " that run (removed in Wise or put back in the pool). The vendor may be paid twice."
        " Check in ARGUS where the invoice is now: if a later run holds it, remove its transfer"
        " in Wise before you fund that batch, or hold the invoice if that run is not handed over"
        " yet. Then end this exception."
    )


def _sent_after_leaving(db: Connection, payment: Any, left: list[Any]) -> None:
    """Wise sent money for cases that are no longer in the run: Benjamin checks for a second
    payment before anything else is funded. A run level exception, once per transfer."""
    fingerprint = f"payment_handover:{payment.run_id}:sent_after_leaving:{payment.wise_transfer_id}"
    if db.execute(
        text(
            "select 1 from exception_item where reason::text = 'payment_handover_failed'"
            " and facts ->> 'fingerprint' = :fp"
        ),
        {"fp": fingerprint},
    ).first():
        return
    open_exception(
        db,
        ExceptionReason.PAYMENT_HANDOVER_FAILED,
        sent_after_leaving_text(
            payment.wise_transfer_id,
            payment.planned_on,
            [r.document_number for r in left if r.document_number],
        ),
        facts={
            "run_id": payment.run_id,
            "fingerprint": fingerprint,
            "problem": "sent_after_leaving_run",
            "wise_transfer_id": payment.wise_transfer_id,
            "case_ids": [r.id for r in left],
        },
    )
    log.warning(
        "Wise sent transfer %s for %s cases that had left payment run %s",
        payment.wise_transfer_id,
        len(left),
        payment.run_id,
    )
