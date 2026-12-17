"""Tell Benjamin about a batch nobody funded in Wise (#242, PY-11, EX-03).

ARGUS hands a run to Wise as a batch, and Benjamin funds and releases it there (#50; ARGUS never
can, NF-04). When a handed over run still has transfers waiting for funding 5 working days
after the hand over (Baden-Württemberg holidays, ``argus.working_days``), the payment job writes
one line for the next daily digest. The database checks the run and fills in the run date, the
number of transfers waiting and the total per currency (migration 0040). Once per run: the
digest lists it once and never again.

A transfer counts as waiting while Wise has not reported it sent, failed or unknown. The
statuses come from the reads of ``argus.payments.paid``, so in shadow mode, or without Wise,
nothing is written here either. Logs hold IDs and counts only (NF-03).
"""

import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Engine, text

from argus.cases.store import unit_of_work
from argus.intake.mode import is_live
from argus.payments.run import RUN_ACTOR
from argus.working_days import working_days_later

log = logging.getLogger("argus.payments.unfunded")

# PO default on #242.
REMIND_AFTER_WORKING_DAYS = 5

# Handed over runs with a transfer still waiting for funding and no line yet.
_WAITING = """
    select r.id, r.handed_over_at from payment_run r
    where r.handed_over_at is not null
      and not exists (select 1 from payment_digest_line d
                      where d.run_id = r.id and d.kind = 'unfunded_batch')
      and exists (select 1 from wise_payment w
                  where w.run_id = r.id and w.wise_transfer_id is not null
                    and coalesce(wise_status_kind(wise_transfer_last_status(w.id)), 'waiting')
                        = 'waiting')
    order by r.id
"""


@dataclass
class UnfundedPass:
    noted: int = 0  # runs written for the next digest
    failed: int = 0


def note_unfunded_runs(
    engine: Engine,
    *,
    wise_set: bool,
    now: datetime | None = None,
    runs: Collection[int] | None = None,
) -> UnfundedPass:
    """One pass. ``runs`` limits it to these run IDs and ``now`` is the time (tests)."""
    result = UnfundedPass()
    if not wise_set or not is_live(engine):
        return result
    moment = now or datetime.now(UTC)
    with engine.connect() as connection:
        due = [
            r.id
            for r in connection.execute(text(_WAITING))
            if (runs is None or r.id in runs)
            and working_days_later(r.handed_over_at, REMIND_AFTER_WORKING_DAYS) <= moment
        ]
    for run_id in due:
        try:
            with unit_of_work(engine, RUN_ACTOR) as db:
                written = db.execute(
                    text(
                        "insert into payment_digest_line (kind, run_id)"
                        " values ('unfunded_batch', :r) on conflict do nothing returning id"
                    ),
                    {"r": run_id},
                ).first()
            if written is not None:
                result.noted += 1
                log.warning(
                    "Payment run %s still waits for funding in Wise %s working days after the"
                    " hand over; it goes in the next digest",
                    run_id,
                    REMIND_AFTER_WORKING_DAYS,
                )
        except Exception:
            log.exception(
                "The unfunded payment run %s could not be noted, the next sweep tries again",
                run_id,
            )
            result.failed += 1
    return result
