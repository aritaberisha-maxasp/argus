"""When a first approval still without a Wise rate goes to the exception queue (#211): one
working day later, at the same time of day in Berlin, with weekends and Baden-Württemberg
holidays skipped the same way as for approval reminders (#40)."""

from datetime import UTC, datetime

import pytest

from argus.intake.approvals import rate_missing_from
from argus.working_days import BERLIN

pytestmark = pytest.mark.req("EX-01", "AP-09")


def berlin(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=BERLIN)


@pytest.mark.parametrize(
    ("decided", "due"),
    [
        (berlin(2026, 11, 30, 10, 0), berlin(2026, 12, 1, 10, 0)),  # Monday to Tuesday
        (berlin(2026, 11, 27, 10, 0), berlin(2026, 11, 30, 10, 0)),  # Friday across a weekend
        (berlin(2026, 11, 28, 10, 0), berlin(2026, 11, 30, 10, 0)),  # Saturday to Monday
        (berlin(2026, 12, 24, 16, 30), berlin(2026, 12, 28, 16, 30)),  # across Christmas
        (berlin(2026, 10, 23, 9, 0), berlin(2026, 10, 26, 9, 0)),  # across the clock change
    ],
)
def test_one_working_day_later_at_the_same_time(decided: datetime, due: datetime) -> None:
    assert rate_missing_from(decided) == due


def test_a_late_friday_in_utc_already_counts_as_the_berlin_saturday() -> None:
    # 23:30 UTC on Friday is 00:30 on Saturday in Berlin, so it is due on Monday at 00:30.
    assert rate_missing_from(datetime(2026, 11, 27, 23, 30, tzinfo=UTC)) == berlin(
        2026, 11, 30, 0, 30
    )
