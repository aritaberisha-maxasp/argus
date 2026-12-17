"""The payment step of the sweep (#47): build the run on its hand over day, prepare its
transfers (#48), send Benjamin its summary (#49), hand it to Wise (#50), release a run that
missed its day back to the pool (#50), mark invoices paid once Wise sent the money (#51), note a
batch nobody funded for the digest (#242), send stop notices.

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
from argus.datev.gateway import DatevGateway
from argus.payments.handover import (
    DEFAULT_BALANCES,
    HandoverPass,
    hand_over_runs,
    release_missed_runs,
)
from argus.payments.notices import NoticePass, send_stop_notices
from argus.payments.paid import PaidPass, track_transfers
from argus.payments.run import BuiltRun, build_due_run
from argus.payments.summary import SummaryPass, send_summaries
from argus.payments.transfers import TransferPass, prepare_transfers
from argus.payments.unfunded import UnfundedPass, note_unfunded_runs
from argus.wise.client import WiseClient

log = logging.getLogger("argus.payments.daily")


@dataclass(frozen=True)
class Payments:
    """What the sweep needs for payments: who sends Benjamin a notice, or None while
    ``ARGUS_REMINDER_FORWARD_TO`` is not set (the notices then wait), and DATEV for the
    vendors' IBANs, or None while DATEV is not set (the transfers then wait, #48), and Wise,
    or None while Wise is not set (a run then goes back to the pool after its day, #50), with
    the currencies Max ASP holds a Wise balance in (``ARGUS_WISE_BALANCES``)."""

    notifier: Notifier | None
    datev: DatevGateway | None = None
    wise: WiseClient | None = None
    balances: frozenset[str] = DEFAULT_BALANCES


@dataclass
class PaymentPass:
    built: BuiltRun | None = None
    transfers: TransferPass = field(default_factory=TransferPass)
    summaries: SummaryPass = field(default_factory=SummaryPass)
    handover: HandoverPass = field(default_factory=HandoverPass)
    released: HandoverPass = field(default_factory=HandoverPass)
    paid: PaidPass = field(default_factory=PaidPass)
    unfunded: UnfundedPass = field(default_factory=UnfundedPass)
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
    if payments.datev is not None:
        try:
            result.transfers = prepare_transfers(engine, payments.datev)
            result.failed += result.transfers.failed
        except Exception:
            log.exception("Payment transfers could not be prepared, the next sweep tries again")
            result.failed += 1
    # The summary to Benjamin, once the transfers exist (#49). Before anything goes to Wise.
    try:
        result.summaries = send_summaries(engine, payments.notifier, today)
        result.failed += result.summaries.failed
    except Exception:
        log.exception("Payment run summaries could not be sent, the next sweep tries again")
        result.failed += 1
    # The hand over to Wise, once Benjamin has the summary (#50). Never funded, never released.
    try:
        result.handover = hand_over_runs(engine, payments.wise, today, balances=payments.balances)
        result.failed += result.handover.failed
    except Exception:
        log.exception("Payment runs could not be handed to Wise, the next sweep tries again")
        result.failed += 1
    # A run whose hand over day passed without a hand over goes back to the pool (#50).
    try:
        result.released = release_missed_runs(engine, today, wise_set=payments.wise is not None)
        result.failed += result.released.failed
    except Exception:
        log.exception("Missed payment runs could not be released, the next sweep tries again")
        result.failed += 1
    # What Wise did with the transfers handed over: sent marks the cases paid (#51).
    try:
        result.paid = track_transfers(engine, payments.wise)
        result.failed += result.paid.failed
    except Exception:
        log.exception("Wise transfer statuses could not be read, the next sweep tries again")
        result.failed += 1
    # A batch still waiting for funding 5 working days after the hand over goes in the digest.
    try:
        result.unfunded = note_unfunded_runs(engine, wise_set=payments.wise is not None)
        result.failed += result.unfunded.failed
    except Exception:
        log.exception("Unfunded payment runs could not be noted, the next sweep tries again")
        result.failed += 1
    try:
        result.notices = send_stop_notices(engine, payments.notifier)
        result.failed += result.notices.failed
    except Exception:
        log.exception("Payment stop notices could not be sent, the next sweep tries again")
        result.failed += 1
    return result
