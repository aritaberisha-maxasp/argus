"""Build the payment run on its hand over day (#47, PY-04, PY-05, PY-06, PY-10, PY-13).

The sweep calls :func:`build_due_run` on every pass. On a day that is not a hand over day of the
run calendar (#46) it reads the calendar and returns: no transaction, nothing written. On a hand
over day it builds that day's run once. The database allows one run per planned date and per
hand over date (migration 0027), and the build takes a lock first, so a second start on the same
day, or two at once, finds the run and builds nothing.

Which booked invoices go into the run, checked in this order for each case of the pool:

1. **Direct debit** (PY-13): left out, with the same check as the pool (``DIRECT_DEBIT_SQL``).
   The pool already leaves these out; the run reads every booked incoming case, so it can log
   them too (compliance review of PR 219).
2. **Held back** (PY-10): left out.
3. **Added by hand** (PY-10): taken.
4. **Payment reminder** (PY-06): taken, whatever the due date.
5. **Credit note**: taken when the run takes an invoice of the same vendor, so it is offset
   there (#48); otherwise left out until one comes.
6. **No due date** read from the invoice: taken. An invoice without a due date is due at once.
7. **Overdue** (PY-06): due before the hand over date of this run. Taken.
8. **Due** (PY-04): due on or before the hand over date of the following run (Arita, 30 Nov).
   Taken.
9. **Discount** (PY-05): the early payment discount runs out before the hand over date of the
   following run, and not before this run's. Taken, because this is the last run before it.
10. Otherwise **due later**: left out, it stays in the pool for a later run.

Every case taken gets a ``payment_run_item`` row, which moves it to In payment run in the same
statement; the database logs ``payment_run_case_added`` with the run's planned and hand over
date and why. Every case left out gets a ``payment_run_case_left_out`` event with why. Both are
on the case trail.

This module never calls Wise and cannot release a payment (NF-04). Handing the run to Wise is
#50, the summary to Benjamin #49 and the grouping per vendor #48.
"""

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import Connection, Engine, text

from argus.cases.model import Actor, CaseKind
from argus.cases.store import unit_of_work
from argus.payments.pool import BOOKED_PAYABLE_SQL, DIRECT_DEBIT_SQL
from argus.payments.run_calendar import PaymentRunDate, next_run, run_handed_over_on
from argus.working_days import berlin_date

log = logging.getLogger("argus.payments.run")

RUN_ACTOR = Actor.system("payment-run")


class TakenBecause(StrEnum):
    """Why a case went into the run. The same words as ``payment_run_item.reason``."""

    ADDED_BY_HAND = "added_by_hand"
    REMINDER = "reminder"
    CREDIT_NOTE = "credit_note"
    NO_DUE_DATE = "no_due_date"
    OVERDUE = "overdue"
    DUE = "due"
    DISCOUNT = "discount"


class LeftOutBecause(StrEnum):
    """Why a booked incoming case stayed out of the run."""

    DIRECT_DEBIT = "direct_debit"
    PAYMENT_HOLD = "payment_hold"
    WAITS_FOR_INVOICE = "waits_for_invoice"  # a credit note with nothing to offset it against
    DUE_LATER = "due_later"


TAKEN_TEXT: dict[str, str] = {
    TakenBecause.ADDED_BY_HAND: "added to the run by hand",
    TakenBecause.REMINDER: "the vendor sent a payment reminder",
    TakenBecause.CREDIT_NOTE: "a credit note, offset against the vendor's invoice in this run",
    TakenBecause.NO_DUE_DATE: "no due date on the invoice, so it is due at once",
    TakenBecause.OVERDUE: "overdue",
    TakenBecause.DUE: "due before the following run",
    TakenBecause.DISCOUNT: "the early payment discount runs out before the following run",
}

LEFT_OUT_TEXT: dict[str, str] = {
    LeftOutBecause.DIRECT_DEBIT: "paid by direct debit",
    LeftOutBecause.PAYMENT_HOLD: "held back",
    LeftOutBecause.WAITS_FOR_INVOICE: "a credit note waiting for an invoice of the vendor",
    LeftOutBecause.DUE_LATER: "due after the following run",
}


@dataclass(frozen=True)
class Candidate:
    """A booked incoming invoice or credit note, as the run sees it."""

    case_id: int
    kind: CaseKind
    partner_account: str | None
    direct_debit: bool
    payment_hold: bool
    reminder: bool
    due_on: date | None
    discount_until: date | None
    add_choice_id: int | None  # an "add" choice no run has taken yet


@dataclass(frozen=True)
class Decision:
    case_id: int
    taken: TakenBecause | None
    left_out: LeftOutBecause | None
    candidate: Candidate


@dataclass(frozen=True)
class BuiltRun:
    run_id: int
    run: PaymentRunDate
    due_line: date
    taken: list[Decision]
    left_out: list[Decision]


def run_after(run: PaymentRunDate) -> PaymentRunDate:
    """The run after this one (review of PR 219: ``next_run`` on a hand over day is that day's
    run). On 13 Nov 2026 it is the month end run handed over on 30 Nov."""
    return next_run(run.handover + timedelta(days=1))


def _decide_alone(c: Candidate, run: PaymentRunDate, line: date) -> Decision:
    def took(why: TakenBecause) -> Decision:
        return Decision(c.case_id, why, None, c)

    def left(why: LeftOutBecause) -> Decision:
        return Decision(c.case_id, None, why, c)

    if c.direct_debit:
        return left(LeftOutBecause.DIRECT_DEBIT)
    if c.payment_hold:
        return left(LeftOutBecause.PAYMENT_HOLD)
    if c.add_choice_id is not None:
        return took(TakenBecause.ADDED_BY_HAND)
    if c.reminder:
        return took(TakenBecause.REMINDER)
    if c.kind is CaseKind.INCOMING_CREDIT_NOTE:
        return left(LeftOutBecause.WAITS_FOR_INVOICE)  # settled in decide()
    if c.due_on is None:
        return took(TakenBecause.NO_DUE_DATE)
    if c.due_on < run.handover:
        return took(TakenBecause.OVERDUE)
    if c.due_on <= line:
        return took(TakenBecause.DUE)
    if c.discount_until is not None and run.handover <= c.discount_until < line:
        return took(TakenBecause.DISCOUNT)
    return left(LeftOutBecause.DUE_LATER)


def decide(candidates: Iterable[Candidate], run: PaymentRunDate, line: date) -> list[Decision]:
    """Which cases go into ``run``, whose PY-04 line is ``line`` (the hand over date of the
    following run). Pure, so the rules are tested without a database."""
    decisions = [_decide_alone(c, run, line) for c in candidates]
    vendors_paid = {
        d.candidate.partner_account
        for d in decisions
        if d.taken is not None and d.candidate.kind is CaseKind.INCOMING_INVOICE
    }
    out = []
    for d in decisions:
        if (
            d.left_out is LeftOutBecause.WAITS_FOR_INVOICE
            and d.candidate.partner_account in vendors_paid
        ):
            d = Decision(d.case_id, TakenBecause.CREDIT_NOTE, None, d.candidate)
        out.append(d)
    return out


# Every booked incoming invoice and credit note, with what the rules need. The due date and
# the discount come from the reading of the invoice (#30); a value that is not a date counts as
# missing. A pending "add" is the newest choice of the case when that is an add no run took.
# The SQL text is fixed: it is put together from constants, never from a value.
_CANDIDATES = f"""
    select c.id, c.kind, c.partner_account, c.payment_hold,
           c.reminder_received_at is not null as reminder,
           {DIRECT_DEBIT_SQL} as direct_debit,
           r.reading -> 'fields' -> 'due_date' ->> 'value' as due_on,
           r.reading -> 'fields' -> 'early_payment_discount' -> 'value' ->> 'until'
             as discount_until,
           (select p.id from payment_choice p
            where p.case_id = c.id and p.choice = 'add'
              and p.id = (select max(q.id) from payment_choice q
                          where q.case_id = c.id and q.choice in ('add', 'hold'))
              and not exists (select 1 from payment_run_item i where i.choice_id = p.id))
             as add_choice_id
    from invoice_case c
    left join invoice_reading r on r.case_id = c.id and r.role = 'invoice'
    where {BOOKED_PAYABLE_SQL}
    order by c.id
    for update of c
"""  # noqa: S608


def _day(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def candidates(connection: Connection) -> list[Candidate]:
    return [
        Candidate(
            case_id=r.id,
            kind=CaseKind(r.kind),
            partner_account=r.partner_account,
            direct_debit=r.direct_debit,
            payment_hold=r.payment_hold,
            reminder=r.reminder,
            due_on=_day(r.due_on),
            discount_until=_day(r.discount_until),
            add_choice_id=r.add_choice_id,
        )
        for r in connection.execute(text(_CANDIDATES))
    ]


def build_run(connection: Connection, run: PaymentRunDate) -> BuiltRun | None:
    """Build ``run`` in this transaction, or None when it is already built. Run it as
    :data:`RUN_ACTOR`; the database refuses a person."""
    connection.execute(text("select pg_advisory_xact_lock(hashtext('argus_payment_run'))"))
    built = connection.execute(
        text("select 1 from payment_run where planned_on = :planned or handover_on = :handover"),
        {"planned": run.planned, "handover": run.handover},
    ).first()
    if built is not None:
        return None
    line = run_after(run).handover
    run_id: int = connection.execute(
        text(
            "insert into payment_run (kind, planned_on, handover_on, due_line)"
            " values (:kind, :planned, :handover, :line) returning id"
        ),
        {"kind": run.kind.value, "planned": run.planned, "handover": run.handover, "line": line},
    ).scalar_one()
    decisions = decide(candidates(connection), run, line)
    taken = [d for d in decisions if d.taken is not None]
    left_out = [d for d in decisions if d.left_out is not None]
    for d in decisions:
        if d.taken is None:
            continue
        c = d.candidate
        connection.execute(
            text(
                "insert into payment_run_item"
                " (run_id, case_id, reason, due_on, discount_until, choice_id)"
                " values (:run, :case, :reason, :due, :discount, :choice)"
            ),
            {
                "run": run_id,
                "case": d.case_id,
                "reason": d.taken.value,
                "due": c.due_on,
                "discount": c.discount_until,
                "choice": c.add_choice_id if d.taken is TakenBecause.ADDED_BY_HAND else None,
            },
        )
    for d in decisions:
        if d.left_out is None:
            continue
        c = d.candidate
        connection.execute(
            text(
                "insert into audit_event (case_id, payment_run_id, event_type, details)"
                " values (:case, :run, 'payment_run_case_left_out', cast(:details as jsonb))"
            ),
            {
                "case": d.case_id,
                "run": run_id,
                "details": _json(
                    {
                        "run_id": run_id,
                        "run_kind": run.kind.value,
                        "planned_on": run.planned.isoformat(),
                        "handover_on": run.handover.isoformat(),
                        "why": d.left_out.value,
                        "due_on": c.due_on.isoformat() if c.due_on else None,
                        "discount_until": c.discount_until.isoformat()
                        if c.discount_until
                        else None,
                    }
                ),
            },
        )
    return BuiltRun(run_id, run, line, taken, left_out)


def _json(details: dict[str, Any]) -> str:
    return json.dumps({k: v for k, v in details.items() if v is not None}, sort_keys=True)


def build_due_run(engine: Engine, today: date | None = None) -> BuiltRun | None:
    """Build today's run when today is a hand over day and it is not built yet. On any other
    day this reads the calendar only: no transaction, nothing written."""
    day = today if today is not None else berlin_date(datetime.now(UTC))
    run = run_handed_over_on(day)
    if run is None:
        return None
    with unit_of_work(engine, RUN_ACTOR) as db:
        built = build_run(db, run)
    if built is not None:
        # IDs and counts only (NF-03).
        log.info(
            "Payment run %s built for %s: %d cases taken, %d left out",
            built.run_id,
            run.planned.isoformat(),
            len(built.taken),
            len(built.left_out),
        )
    return built
