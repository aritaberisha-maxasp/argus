"""The payment run calendar (#46, PY-02, PY-03).

The table below is written out, not computed, so a change in the rule or in the holidays fails
here. A moved hand over names the weekday or holiday of the planned date.
"""

from datetime import UTC, date, datetime

import pytest

from argus.payments.run_calendar import (
    PaymentRunDate,
    RunKind,
    is_handover_day,
    next_run,
    run_handed_over_on,
    runs_in_month,
)

pytestmark = pytest.mark.req("PY-02", "PY-03")

# Every run from January 2026 to December 2028: (planned, hand over), mid month run first.
RUNS = [
    ("2026-01-15", "2026-01-15"),
    ("2026-01-30", "2026-01-30"),
    ("2026-02-15", "2026-02-13"),  # Sun
    ("2026-02-28", "2026-02-27"),  # Sat
    ("2026-03-15", "2026-03-13"),  # Sun
    ("2026-03-30", "2026-03-30"),
    ("2026-04-15", "2026-04-15"),
    ("2026-04-30", "2026-04-30"),
    ("2026-05-15", "2026-05-15"),
    ("2026-05-30", "2026-05-29"),  # Sat
    ("2026-06-15", "2026-06-15"),
    ("2026-06-30", "2026-06-30"),
    ("2026-07-15", "2026-07-15"),
    ("2026-07-30", "2026-07-30"),
    ("2026-08-15", "2026-08-14"),  # Sat
    ("2026-08-30", "2026-08-28"),  # Sun
    ("2026-09-15", "2026-09-15"),
    ("2026-09-30", "2026-09-30"),
    ("2026-10-15", "2026-10-15"),
    ("2026-10-30", "2026-10-30"),
    ("2026-11-15", "2026-11-13"),  # Sun
    ("2026-11-30", "2026-11-30"),
    ("2026-12-15", "2026-12-15"),
    ("2026-12-30", "2026-12-30"),
    ("2027-01-15", "2027-01-15"),
    ("2027-01-30", "2027-01-29"),  # Sat
    ("2027-02-15", "2027-02-15"),
    ("2027-02-28", "2027-02-26"),  # Sun
    ("2027-03-15", "2027-03-15"),
    ("2027-03-30", "2027-03-30"),
    ("2027-04-15", "2027-04-15"),
    ("2027-04-30", "2027-04-30"),
    ("2027-05-15", "2027-05-14"),  # Sat
    ("2027-05-30", "2027-05-28"),  # Sun
    ("2027-06-15", "2027-06-15"),
    ("2027-06-30", "2027-06-30"),
    ("2027-07-15", "2027-07-15"),
    ("2027-07-30", "2027-07-30"),
    ("2027-08-15", "2027-08-13"),  # Sun
    ("2027-08-30", "2027-08-30"),
    ("2027-09-15", "2027-09-15"),
    ("2027-09-30", "2027-09-30"),
    ("2027-10-15", "2027-10-15"),
    ("2027-10-30", "2027-10-29"),  # Sat
    ("2027-11-15", "2027-11-15"),
    ("2027-11-30", "2027-11-30"),
    ("2027-12-15", "2027-12-15"),
    ("2027-12-30", "2027-12-30"),
    ("2028-01-15", "2028-01-14"),  # Sat
    ("2028-01-30", "2028-01-28"),  # Sun
    ("2028-02-15", "2028-02-15"),
    ("2028-02-29", "2028-02-29"),  # leap year, a Tuesday
    ("2028-03-15", "2028-03-15"),
    ("2028-03-30", "2028-03-30"),
    ("2028-04-15", "2028-04-13"),  # Sat, Good Friday 14 Apr
    ("2028-04-30", "2028-04-28"),  # Sun
    ("2028-05-15", "2028-05-15"),
    ("2028-05-30", "2028-05-30"),
    ("2028-06-15", "2028-06-14"),  # Corpus Christi
    ("2028-06-30", "2028-06-30"),
    ("2028-07-15", "2028-07-14"),  # Sat
    ("2028-07-30", "2028-07-28"),  # Sun
    ("2028-08-15", "2028-08-15"),
    ("2028-08-30", "2028-08-30"),
    ("2028-09-15", "2028-09-15"),
    ("2028-09-30", "2028-09-29"),  # Sat
    ("2028-10-15", "2028-10-13"),  # Sun
    ("2028-10-30", "2028-10-30"),
    ("2028-11-15", "2028-11-15"),
    ("2028-11-30", "2028-11-30"),
    ("2028-12-15", "2028-12-15"),
    ("2028-12-30", "2028-12-29"),  # Sat
]  # fmt: skip


def d(value: str) -> date:
    return date.fromisoformat(value)


def test_the_table_has_every_run_from_2026_to_2028() -> None:
    assert len(RUNS) == 3 * 12 * 2


@pytest.mark.parametrize(("planned", "handover"), RUNS)
def test_every_run_date_matches_the_table(planned: str, handover: str) -> None:
    day = d(planned)
    mid, end = runs_in_month(day.year, day.month)
    run = mid if day.day == 15 else end

    assert (run.planned, run.handover) == (day, d(handover))
    assert run.kind is (RunKind.MID_MONTH if day.day == 15 else RunKind.MONTH_END)
    assert run.moved is (planned != handover)


@pytest.mark.parametrize(
    ("planned", "handover"),
    [
        ("2026-11-15", "2026-11-13"),  # Sunday
        ("2026-02-28", "2026-02-27"),  # Saturday, last day of February
        ("2027-02-28", "2027-02-26"),  # Sunday, last day of February
        ("2028-02-29", "2028-02-29"),  # leap year, a Tuesday, stays
        ("2028-04-15", "2028-04-13"),  # Saturday, and Good Friday is 14 Apr
        ("2028-06-15", "2028-06-14"),  # Corpus Christi
        ("2028-12-30", "2028-12-29"),  # Saturday
    ],
)
def test_the_moves_named_in_the_issue(planned: str, handover: str) -> None:
    assert (planned, handover) in RUNS


def test_february_runs_on_its_last_day() -> None:
    assert runs_in_month(2026, 2)[1].planned == date(2026, 2, 28)
    assert runs_in_month(2028, 2)[1].planned == date(2028, 2, 29)
    # Every other month runs on the 30th, also months with 31 days.
    assert runs_in_month(2026, 12)[1].planned == date(2026, 12, 30)


def test_a_month_outside_1_to_12_is_refused() -> None:
    with pytest.raises(ValueError, match="month"):
        runs_in_month(2026, 13)


def test_the_hand_over_day_function_follows_the_moves() -> None:
    assert not is_handover_day(date(2026, 11, 15))
    assert is_handover_day(date(2026, 11, 13))
    assert not is_handover_day(date(2026, 11, 14))
    assert is_handover_day(date(2026, 11, 30))
    assert run_handed_over_on(date(2026, 11, 13)) == PaymentRunDate(
        RunKind.MID_MONTH, date(2026, 11, 15), date(2026, 11, 13)
    )
    assert run_handed_over_on(date(2026, 11, 15)) is None


def test_exactly_the_table_days_are_hand_over_days() -> None:
    handovers = {d(h) for _, h in RUNS}
    day = date(2026, 1, 1)
    while day.year < 2029:
        assert is_handover_day(day) is (day in handovers), day
        day = date.fromordinal(day.toordinal() + 1)


@pytest.mark.parametrize(
    ("day", "planned", "handover"),
    [
        # On a hand over day, that run is the next one.
        ("2026-11-13", "2026-11-15", "2026-11-13"),
        # The day after a moved hand over: that run is gone, even though its planned date is
        # still ahead.
        ("2026-11-14", "2026-11-30", "2026-11-30"),
        ("2026-11-15", "2026-11-30", "2026-11-30"),
        # Over the end of the month and of the year.
        ("2026-12-31", "2027-01-15", "2027-01-15"),
        ("2028-12-30", "2029-01-15", "2029-01-15"),
        # After the 15th, before a month end run that moved.
        ("2027-02-16", "2027-02-28", "2027-02-26"),
        ("2027-02-27", "2027-03-15", "2027-03-15"),
    ],
)
def test_next_run_counts_by_the_hand_over_date(day: str, planned: str, handover: str) -> None:
    run = next_run(d(day))

    assert (run.planned, run.handover) == (d(planned), d(handover))


def test_next_run_from_every_day_is_the_first_hand_over_on_or_after_it() -> None:
    handovers = sorted(d(h) for _, h in RUNS)
    day = date(2026, 1, 1)
    while day <= handovers[-1]:
        assert next_run(day).handover == min(h for h in handovers if h >= day), day
        day = date.fromordinal(day.toordinal() + 1)


def test_a_moment_counts_as_its_day_in_berlin() -> None:
    # 12 Nov 2026 23:30 UTC is already Friday 13 Nov in Berlin, a hand over day.
    assert is_handover_day(datetime(2026, 11, 12, 23, 30, tzinfo=UTC))
    with pytest.raises(ValueError, match="timezone"):
        is_handover_day(datetime(2026, 11, 13, 12, 0))


def test_the_label_is_plain_words() -> None:
    mid, end = runs_in_month(2026, 11)

    assert mid.label == "Mid month run, November 2026"
    assert end.label == "Month end run, November 2026"
