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
  they are.

Once Wise reports sent or failed, ARGUS stops reading that transfer. In shadow mode, or without
Wise, nothing is read. A case that is not In payment run any more (for example held after the
hand over and waiting in the exception queue, #47) is left alone; its trail still shows the
status. Logs hold IDs and counts only (NF-03).
"""

import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import Connection, Engine, text

from argus.cases.model import CaseKind, CaseStatus, ExceptionReason
from argus.cases.store import move_case, open_exception, unit_of_work
from argus.intake.mode import is_live
from argus.payments.handover import LOCK
from argus.payments.run import RUN_ACTOR
from argus.wise.client import WiseClient

log = logging.getLogger("argus.payments.paid")

SENT = "outgoing_payment_sent"
FAILED = frozenset({"cancelled", "funds_refunded", "bounced_back"})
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
    failed: int = 0  # transfers ARGUS could not read or record


# Transfers handed over whose last word from Wise is still to come.
_OPEN = """
    select w.id, w.wise_transfer_id, w.run_id, r.planned_on,
           wise_transfer_last_status(w.id) as last_status
    from wise_payment w
    join payment_run r on r.id = w.run_id
    where r.handed_over_at is not null and w.wise_transfer_id is not null
      and not wise_transfer_final(w.id)
    order by w.id
"""


def track_transfers(
    engine: Engine, wise: WiseClient | None, *, runs: Collection[int] | None = None
) -> PaidPass:
    """One pass over every open transfer. ``runs`` limits it to these run IDs (tests share one
    database)."""
    result = PaidPass()
    if wise is None or not is_live(engine):
        return result
    with engine.connect() as connection:
        open_ = [r for r in connection.execute(text(_OPEN)) if runs is None or r.run_id in runs]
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
        if not status or status == payment.last_status:
            continue
        try:
            with unit_of_work(engine, RUN_ACTOR) as db:
                _record(db, payment, status, result)
        except Exception:
            log.exception(
                "The status of Wise transfer %s could not be recorded, the next sweep tries again",
                payment.wise_transfer_id,
            )
            result.failed += 1
    return result


def _record(db: Connection, payment: Any, status: str, result: PaidPass) -> None:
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
    cases = db.execute(
        text(
            "select c.id, c.kind from wise_payment w"
            " join payment_transfer_case l on l.transfer_id = w.transfer_id"
            " join invoice_case c on c.id = l.case_id"
            " where w.id = :p and c.status = 'in_payment_run'"
            " order by c.id for update of c"
        ),
        {"p": payment.id},
    ).all()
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
