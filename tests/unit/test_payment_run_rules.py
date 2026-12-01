"""Which booked invoices go into a payment run, without a database (#47).

PY-04: due on or before the hand over date of the following run (Arita, 30 Nov). PY-05: an early
payment discount that runs out before the following run. PY-06: overdue and reminded invoices
always. PY-10: held back or added by hand. PY-13: never direct debit. Every date is from the
2026 calendar of #46; every account is made up.
"""

from datetime import date

import pytest

from argus.cases.model import CaseKind
from argus.payments.run import (
    Candidate,
    LeftOutBecause,
    TakenBecause,
    decide,
    run_after,
)
from argus.payments.run_calendar import next_run, run_handed_over_on

# Friday 13 Nov 2026: the mid month run, moved back from Sunday the 15th. The following run is
# the month end run on Monday 30 Nov.
NOV_13 = date(2026, 11, 13)
# Friday 30 Oct 2026: the month end run. The following run is the mid month run, handed over on
# Friday 13 Nov because the 15th is a Sunday.
OCT_30 = date(2026, 10, 30)


def candidate(
    case_id: int = 1,
    *,
    kind: CaseKind = CaseKind.INCOMING_INVOICE,
    vendor: str = "70001",
    due: date | None = None,
    discount: date | None = None,
    direct_debit: bool = False,
    hold: bool = False,
    reminder: bool = False,
    add: int | None = None,
) -> Candidate:
    return Candidate(
        case_id=case_id,
        kind=kind,
        partner_account=vendor,
        direct_debit=direct_debit,
        payment_hold=hold,
        reminder=reminder,
        due_on=due,
        discount_until=discount,
        add_choice_id=add,
    )


def one(c: Candidate, day: date = NOV_13) -> tuple[TakenBecause | None, LeftOutBecause | None]:
    run = run_handed_over_on(day)
    assert run is not None
    d = decide([c], run, run_after(run).handover)[0]
    return d.taken, d.left_out


def test_the_line_on_13_nov_is_30_nov() -> None:
    """Review note 2 of PR 219: next_run on a hand over day is that day's run, so the line is
    the hand over date of the run after it."""
    run = run_handed_over_on(NOV_13)
    assert run is not None
    assert next_run(NOV_13) == run
    assert run_after(run).handover == date(2026, 11, 30)


@pytest.mark.req("PY-04")
def test_due_on_the_line_is_taken_and_the_day_after_stays() -> None:
    assert one(candidate(due=date(2026, 11, 30))) == (TakenBecause.DUE, None)
    assert one(candidate(due=date(2026, 12, 1))) == (None, LeftOutBecause.DUE_LATER)


@pytest.mark.req("PY-04", "PY-03")
def test_the_line_follows_a_run_moved_for_the_weekend() -> None:
    """On 30 Oct the following run is handed over on Friday 13 Nov, not Sunday the 15th, so an
    invoice due on the 14th waits for no run and goes now."""
    run = run_handed_over_on(OCT_30)
    assert run is not None
    assert run_after(run).handover == date(2026, 11, 13)
    assert one(candidate(due=date(2026, 11, 13)), OCT_30) == (TakenBecause.DUE, None)
    assert one(candidate(due=date(2026, 11, 14)), OCT_30) == (None, LeftOutBecause.DUE_LATER)


@pytest.mark.req("PY-05")
def test_a_discount_running_out_before_the_following_run_is_taken_now() -> None:
    late_due = date(2026, 12, 28)
    assert one(candidate(due=late_due, discount=date(2026, 11, 20))) == (
        TakenBecause.DISCOUNT,
        None,
    )
    # On the hand over day itself the discount still counts.
    assert one(candidate(due=late_due, discount=NOV_13)) == (TakenBecause.DISCOUNT, None)
    # The following run can still pay on its own hand over day, so it waits for that run.
    assert one(candidate(due=late_due, discount=date(2026, 11, 30))) == (
        None,
        LeftOutBecause.DUE_LATER,
    )
    # A discount that already ran out changes nothing.
    assert one(candidate(due=late_due, discount=date(2026, 11, 10))) == (
        None,
        LeftOutBecause.DUE_LATER,
    )


@pytest.mark.req("PY-06")
def test_overdue_and_reminded_invoices_are_always_taken() -> None:
    assert one(candidate(due=date(2026, 10, 1))) == (TakenBecause.OVERDUE, None)
    assert one(candidate(due=date(2027, 3, 1), reminder=True)) == (TakenBecause.REMINDER, None)


def test_an_invoice_without_a_due_date_is_due_at_once() -> None:
    assert one(candidate(due=None)) == (TakenBecause.NO_DUE_DATE, None)


@pytest.mark.req("PY-10", "PY-13")
def test_hold_and_direct_debit_win_over_everything() -> None:
    for c in (
        candidate(due=date(2026, 10, 1), direct_debit=True, reminder=True, add=7),
        candidate(due=date(2026, 10, 1), hold=True, reminder=True, add=7),
    ):
        taken, left = one(c)
        assert taken is None
        assert left in (LeftOutBecause.DIRECT_DEBIT, LeftOutBecause.PAYMENT_HOLD)
    assert one(candidate(direct_debit=True, hold=True))[1] is LeftOutBecause.DIRECT_DEBIT


@pytest.mark.req("PY-10")
def test_added_by_hand_is_taken_whatever_the_due_date() -> None:
    assert one(candidate(due=date(2027, 6, 1), add=3)) == (TakenBecause.ADDED_BY_HAND, None)


def test_a_credit_note_goes_with_an_invoice_of_its_vendor_only() -> None:
    run = run_handed_over_on(NOV_13)
    assert run is not None
    line = run_after(run).handover
    note_a = candidate(1, kind=CaseKind.INCOMING_CREDIT_NOTE, vendor="70001")
    note_b = candidate(2, kind=CaseKind.INCOMING_CREDIT_NOTE, vendor="70002")
    invoice_a = candidate(3, vendor="70001", due=date(2026, 11, 20))
    later_b = candidate(4, vendor="70002", due=date(2027, 1, 20))

    out = {
        d.case_id: (d.taken, d.left_out)
        for d in decide([note_a, note_b, invoice_a, later_b], run, line)
    }

    assert out[1] == (TakenBecause.CREDIT_NOTE, None)
    assert out[2] == (None, LeftOutBecause.WAITS_FOR_INVOICE)
    assert out[3] == (TakenBecause.DUE, None)
    assert out[4] == (None, LeftOutBecause.DUE_LATER)
