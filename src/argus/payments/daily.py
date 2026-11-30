"""The payment step of the sweep (#47): build the run on its hand over day, send stop notices.

The issue left it to the architect whether the daily job is the sweep or a job of its own. It is
the sweep: it already runs every 5 minutes, holds a lock so only one runs at a time, has the
database and a Graph client that may send Benjamin a notice, and its alerts already watch it.
A job of its own would need its own schedule, alert and Graph allowlist for one query a day.

On a day that is not a hand over day the run part reads the calendar and writes nothing. On a
hand over day the first sweep builds the run; every later sweep that day finds it built.
"""

import logging
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import Engine

from argus.bank.notices import Notifier
from argus.payments.notices import NoticePass, send_stop_notices
from argus.payments.run import BuiltRun, build_due_run

log = logging.getLogger("argus.payments.daily")


@dataclass(frozen=True)
class Payments:
    """What the sweep needs for payments: who sends Benjamin a notice, or None while
    ``ARGUS_REMINDER_FORWARD_TO`` is not set (the notices then wait)."""

    notifier: Notifier | None


@dataclass
class PaymentPass:
    built: BuiltRun | None = None
    notices: NoticePass = field(default_factory=NoticePass)
    failed: int = 0


def run_payments(engine: Engine, payments: Payments, today: date | None = None) -> PaymentPass:
    """One pass. A failure is logged and counted; the next sweep tries again."""
    result = PaymentPass()
    try:
        result.built = build_due_run(engine, today)
    except Exception:
        log.exception("The payment run could not be built, the next sweep tries again")
        result.failed += 1
    try:
        result.notices = send_stop_notices(engine, payments.notifier)
        result.failed += result.notices.failed
    except Exception:
        log.exception("Payment stop notices could not be sent, the next sweep tries again")
        result.failed += 1
    return result
