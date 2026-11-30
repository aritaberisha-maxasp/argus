"""The payment pool (#46, PY-01, PY-13).

Every incoming invoice and credit note that DATEV has booked waits in the pool until a payment
run takes it (#47). The pool is not stored: it is read from the cases each time, so it is always
what the cases say now.

A case is in the pool when all of this holds:

- it is an incoming invoice or an incoming credit note (credit notes are offset in a run, #45
  and #48);
- its status is Booked. A case in a run is In payment run, and a case stopped by an exception
  (a failed booking, an IBAN hold) is Exception, so neither is in the pool, even if it was
  booked before;
- it is not paid by direct debit (PY-13).

**Direct debit** is read when the pool is read, never copied onto the case, so changing the
vendor's flag in the approver table (#34) takes its booked invoices out of the pool or puts them
back at once. A case is paid by direct debit when its e-invoice says so (``direct_debit`` on the
case, from the payment means code; Arita, 30 Nov) or its vendor is flagged in the approver
table. A vendor with no row in the approver table counts as not paid by direct debit: its
invoice already passed approval, and leaving it out of every run would mean it is never paid.

A payment hold (PY-10) does not take a case out of the pool. The run (#47) leaves held cases
out and shows why, so ``payment_hold`` is part of each entry.

This module only reads. It never changes a case and never calls Wise (NF-04). The SQL pieces
below are the one place the rule is written, so the invoices page and the run use the same one.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Connection, text

from argus.cases.model import CaseKind

# Both expect the case as ``c`` (``invoice_case c``).
PAYABLE_KINDS_SQL = "c.kind in ('incoming_invoice', 'incoming_credit_note')"
DIRECT_DEBIT_SQL = (
    "(c.direct_debit or coalesce((select v.direct_debit from vendor_approver v"
    " where v.vendor_account = c.partner_account), false))"
)
BOOKED_PAYABLE_SQL = f"({PAYABLE_KINDS_SQL} and c.status = 'booked')"
IN_POOL_SQL = f"({BOOKED_PAYABLE_SQL} and not {DIRECT_DEBIT_SQL})"

# Where a booked incoming case stands for payment, or null for any other case. The invoices
# page and the case trail show it as PAYMENT_TEXT.
PAYMENT_STATE_SQL = (
    f"case when {BOOKED_PAYABLE_SQL} then"
    f" case when {DIRECT_DEBIT_SQL} then 'direct_debit'"
    " when c.payment_hold then 'held' else 'in_pool' end end"
)


class PaymentState(StrEnum):
    IN_POOL = "in_pool"
    DIRECT_DEBIT = "direct_debit"
    # In the pool, but held back by a person, so no run takes it (PY-10, #47).
    HELD = "held"


PAYMENT_TEXT: dict[PaymentState, str] = {
    PaymentState.IN_POOL: "In the payment pool",
    PaymentState.DIRECT_DEBIT: "Paid by direct debit, not in a payment run",
    PaymentState.HELD: "In the payment pool, held back from payment runs",
}


@dataclass(frozen=True)
class PoolEntry:
    case_id: int
    kind: CaseKind
    partner_account: str | None
    document_number: str | None
    gross_cents: int | None
    currency: str | None
    datev_booking_ref: str
    payment_hold: bool  # PY-10: the run leaves it out (#47)
    reminder_received_at: datetime | None  # PY-06: always in the next run (#47)


_COLUMNS = (
    "c.id, c.kind, c.partner_account, c.document_number, c.gross_minor, c.currency,"
    " c.datev_booking_ref, c.payment_hold, c.reminder_received_at"
)
# The SQL text is fixed: it is put together from the constants above, never from a value.
_POOL = f"select {_COLUMNS} from invoice_case c where {IN_POOL_SQL} order by c.id"  # noqa: S608
_STATE = f"select {PAYMENT_STATE_SQL} from invoice_case c where c.id = :id"  # noqa: S608


def payment_pool(connection: Connection) -> list[PoolEntry]:
    """Every case in the pool now, oldest case first. Reads only."""
    return [
        PoolEntry(
            case_id=r.id,
            kind=CaseKind(r.kind),
            partner_account=r.partner_account,
            document_number=r.document_number,
            gross_cents=r.gross_minor,
            currency=r.currency.strip() if r.currency else None,
            datev_booking_ref=r.datev_booking_ref,
            payment_hold=r.payment_hold,
            reminder_received_at=r.reminder_received_at,
        )
        for r in connection.execute(text(_POOL))
    ]


def payment_state(connection: Connection, case_id: int) -> PaymentState | None:
    """Where one case stands for payment: in the pool, in it but held back (#47), left out
    because of direct debit, or
    None when it is not a booked incoming invoice or credit note (or there is no such case)."""
    found = connection.execute(text(_STATE), {"id": case_id}).scalar_one_or_none()
    return PaymentState(found) if found else None
