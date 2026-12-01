"""The payment run calendar (#46, PY-02, PY-03).

There are two runs a month. The mid month run is planned for the 15th, the month end run for
the 30th, and in February for the last day of the month. A run is handed to Wise on its planned
date, or on the working day before it when that date is a weekend or a public holiday in
Baden-Württemberg. The working days come from :mod:`argus.working_days`, so the holidays are the
same as everywhere else in ARGUS.

Every run has two dates, and this module gives both:

- **planned**: the 15th, or the 30th (last day of February).
- **hand over**: the planned date, or the working day before it.

Which of the two counts as "the date of the following run" in PY-04 is for the run itself
(#47; Arita, 30 Nov: the hand over date). This module only reads the calendar: it writes
nothing and talks to nobody.
"""

import calendar
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from argus.working_days import berlin_date, working_day_on_or_before

MID_MONTH_DAY = 15
MONTH_END_DAY = 30

MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


class RunKind(StrEnum):
    MID_MONTH = "mid_month"
    MONTH_END = "month_end"


@dataclass(frozen=True)
class PaymentRunDate:
    """One run of the calendar. ``handover`` is never after ``planned``."""

    kind: RunKind
    planned: date
    handover: date

    @property
    def moved(self) -> bool:
        """True when the hand over moved to an earlier working day (PY-03)."""
        return self.handover != self.planned

    @property
    def label(self) -> str:
        """Plain words for the page and the trail, for example "Mid month run, November 2026"."""
        name = "Mid month run" if self.kind is RunKind.MID_MONTH else "Month end run"
        return f"{name}, {MONTH_NAMES[self.planned.month - 1]} {self.planned.year}"


def _month_end_day(year: int, month: int) -> int:
    """The 30th, or the last day of February (PY-02)."""
    return min(MONTH_END_DAY, calendar.monthrange(year, month)[1])


def runs_in_month(year: int, month: int) -> tuple[PaymentRunDate, PaymentRunDate]:
    """The mid month and the month end run of a month, in that order."""
    if not 1 <= month <= 12:
        raise ValueError("month must be 1 to 12")
    out = []
    for kind, day in (
        (RunKind.MID_MONTH, MID_MONTH_DAY),
        (RunKind.MONTH_END, _month_end_day(year, month)),
    ):
        planned = date(year, month, day)
        out.append(PaymentRunDate(kind, planned, working_day_on_or_before(planned)))
    return out[0], out[1]


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def next_run(day: date | datetime) -> PaymentRunDate:
    """The next run handed over on or after ``day``.

    "On or after" counts by the hand over date, because that is the day ARGUS acts. So on
    14 Nov 2026 the next run is the month end run: the mid month run was planned for Sunday
    15 Nov but handed over on Friday 13 Nov. A ``datetime`` counts as its day in Berlin.
    """
    d = berlin_date(day)
    year, month = d.year, d.month
    # A hand over never moves into another month (it only moves back, and never more than a
    # few days from the 15th or the 30th), so this month and the next always hold the answer.
    for _ in range(2):
        for run in runs_in_month(year, month):
            if run.handover >= d:
                return run
        year, month = _next_month(year, month)
    raise RuntimeError(f"no payment run found after {d}")  # pragma: no cover


def run_handed_over_on(day: date | datetime) -> PaymentRunDate | None:
    """The run handed to Wise on this day, or None when it is not a hand over day."""
    run = next_run(day)
    return run if run.handover == berlin_date(day) else None


def is_handover_day(day: date | datetime) -> bool:
    """Whether a run is handed to Wise on this day. On 15 Nov 2026 (a Sunday) it is not, on
    Friday 13 Nov 2026 it is."""
    return run_handed_over_on(day) is not None
