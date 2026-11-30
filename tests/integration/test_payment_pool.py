"""The payment pool against a real PostgreSQL (#46, PY-01, PY-13, NF-04).

The pool is read with the rights of argus_app. Cases from other tests stay in the database, so
each test looks only at its own cases, and each test that flags a vendor for direct debit uses a
vendor account made for that test. Every account, number and amount is made up.
"""

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from argus.app import create_app
from argus.approvers.table import ChangedBy, remove_vendor_approver, set_vendor_approver
from argus.auth import Role
from argus.cases.model import Actor, CaseKind, ExceptionReason
from argus.cases.model import CaseStatus as S
from argus.cases.store import open_exception, unit_of_work
from argus.documents.store import MemoryDocumentStore
from argus.invoices_page.views import CaseFilter, case_row, case_rows
from argus.payments.pool import PaymentState, payment_pool, payment_state
from standins.entra.app import FakeEntra
from tests.integration.approval_helpers import HELPER_APPROVER, decide
from tests.integration.test_case_store import new_case, walk

# Exceptions open only once ARGUS runs live (#72).
pytestmark = [pytest.mark.req("PY-01", "PY-13", "NF-04"), pytest.mark.usefixtures("live")]

INTAKE = Actor.system("intake")
BENJAMIN = "33333333-3333-4333-8333-333333333333"  # finance, made up
ADMIN = ChangedBy(Actor.user("44444444-4444-4444-8444-444444444444"), "Test Admin")


@pytest.fixture
def vendor() -> str:
    """A vendor account only this test uses, so flagging it touches no other test's cases."""
    return f"7{uuid.uuid4().int % 10**7:07d}"


def booked(
    app: Engine, vendor: str, kind: CaseKind = CaseKind.INCOMING_INVOICE, **fields: Any
) -> int:
    case_id = new_case(app, kind, partner_account=vendor, **fields)
    walk(app, case_id, S.AWAITING_APPROVAL, S.APPROVED, S.BOOKED)
    return case_id


def pool_ids(app: Engine) -> set[int]:
    with unit_of_work(app, INTAKE) as db:
        return {entry.case_id for entry in payment_pool(db)}


def state(app: Engine, case_id: int) -> PaymentState | None:
    with unit_of_work(app, INTAKE) as db:
        return payment_state(db, case_id)


def flag(app: Engine, vendor: str, direct_debit: bool) -> None:
    """Set the vendor's direct debit flag in the approver table, as an admin would (#34)."""
    assert set_vendor_approver(app, ADMIN, vendor, HELPER_APPROVER, None, direct_debit)


# --- AC: only Booked incoming invoices and credit notes are in the pool ---


def test_only_the_booked_case_is_in_the_pool(app: Engine, vendor: str) -> None:
    received = new_case(app, partner_account=vendor)
    awaiting = new_case(app, partner_account=vendor)
    walk(app, awaiting, S.AWAITING_APPROVAL)
    approved = new_case(app, partner_account=vendor)
    walk(app, approved, S.AWAITING_APPROVAL, S.APPROVED)
    in_pool = booked(app, vendor)
    in_run = booked(app, vendor)
    walk(app, in_run, S.IN_PAYMENT_RUN)
    paid = booked(app, vendor)
    walk(app, paid, S.PAID)
    stopped = new_case(app, partner_account=vendor)
    with unit_of_work(app, INTAKE) as db:
        open_exception(db, ExceptionReason.VALUES_TO_CHECK, "Check it.", case_id=stopped)
    closed = new_case(app, partner_account=vendor)
    walk(app, closed, S.AWAITING_APPROVAL)
    with unit_of_work(app, INTAKE) as db:
        assert decide(db, closed, approve=False, comment="Not ours, made up for the test")

    mine = {received, awaiting, approved, in_pool, in_run, paid, stopped, closed}
    assert pool_ids(app) & mine == {in_pool}
    assert state(app, in_pool) is PaymentState.IN_POOL
    assert {state(app, c) for c in mine - {in_pool}} == {None}


def test_a_booked_credit_note_is_in_the_pool(app: Engine, vendor: str) -> None:
    credit_note = booked(app, vendor, CaseKind.INCOMING_CREDIT_NOTE)

    assert credit_note in pool_ids(app)


def test_a_booked_outgoing_invoice_is_not_in_the_pool(app: Engine) -> None:
    outgoing = new_case(app, CaseKind.OUTGOING_INVOICE, partner_account="10001")
    walk(app, outgoing, S.BOOKED)

    assert outgoing not in pool_ids(app)
    assert state(app, outgoing) is None


def test_the_entry_carries_what_the_run_needs(app: Engine, vendor: str) -> None:
    case_id = booked(app, vendor)

    with unit_of_work(app, INTAKE) as db:
        entry = next(e for e in payment_pool(db) if e.case_id == case_id)
    assert entry.kind is CaseKind.INCOMING_INVOICE
    assert entry.partner_account == vendor
    assert (entry.gross_cents, entry.currency) == (892500, "EUR")
    assert entry.datev_booking_ref == f"DATEV-TEST-{case_id}"
    assert entry.payment_hold is False
    assert entry.reminder_received_at is None


# --- AC: a case in the exception queue is never in the pool, even if it was booked ---


@pytest.mark.parametrize("reason", [ExceptionReason.BOOKING_ERROR, ExceptionReason.IBAN_MISMATCH])
def test_a_booked_case_stopped_by_an_exception_leaves_the_pool(
    app: Engine, vendor: str, reason: ExceptionReason
) -> None:
    case_id = booked(app, vendor)
    assert case_id in pool_ids(app)

    with unit_of_work(app, INTAKE) as db:
        open_exception(db, reason, "Stopped for the test.", case_id=case_id)

    assert case_id not in pool_ids(app)
    assert state(app, case_id) is None


# --- AC: direct debit is read when the pool is read ---


def test_flagging_the_vendor_takes_its_booked_invoice_out_and_back(
    app: Engine, vendor: str
) -> None:
    case_id = booked(app, vendor)
    assert case_id in pool_ids(app)

    flag(app, vendor, True)
    assert case_id not in pool_ids(app)
    assert state(app, case_id) is PaymentState.DIRECT_DEBIT

    flag(app, vendor, False)
    assert case_id in pool_ids(app)
    assert state(app, case_id) is PaymentState.IN_POOL


def test_flagging_the_vendor_does_not_change_the_case(app: Engine, vendor: str) -> None:
    case_id = booked(app, vendor)
    with unit_of_work(app, INTAKE) as db:
        before = db.execute(
            text("select direct_debit, updated_at from invoice_case where id = :id"),
            {"id": case_id},
        ).one()

    flag(app, vendor, True)

    with unit_of_work(app, INTAKE) as db:
        after = db.execute(
            text("select direct_debit, updated_at from invoice_case where id = :id"),
            {"id": case_id},
        ).one()
    assert after == before


def test_an_e_invoice_that_says_direct_debit_stays_out_without_the_vendor_flag(
    app: Engine, vendor: str
) -> None:
    case_id = booked(app, vendor, direct_debit=True)

    assert case_id not in pool_ids(app)
    assert state(app, case_id) is PaymentState.DIRECT_DEBIT
    # The vendor is not flagged: the e-invoice alone keeps it out (Arita, 30 Nov).
    with unit_of_work(app, INTAKE) as db:
        flagged: bool = db.execute(
            text("select direct_debit from vendor_approver where vendor_account = :v"),
            {"v": vendor},
        ).scalar_one()
    assert flagged is False


def test_a_vendor_without_an_approver_row_counts_as_not_direct_debit(
    app: Engine, vendor: str
) -> None:
    case_id = booked(app, vendor)

    assert remove_vendor_approver(app, ADMIN, vendor)

    assert case_id in pool_ids(app)
    assert state(app, case_id) is PaymentState.IN_POOL


# --- AC: the invoices page and the case trail say it ---


@pytest.fixture
def client(app: Engine) -> tuple[TestClient, dict[str, str]]:
    entra = FakeEntra()
    store = MemoryDocumentStore()
    test_client = TestClient(
        create_app(lambda: app, sign_in=entra.verifier, documents_factory=lambda: store)
    )
    return test_client, {"Authorization": f"Bearer {entra.token(BENJAMIN, roles=[Role.FINANCE])}"}


def test_the_invoices_page_shows_the_pool_and_direct_debit(
    app: Engine, vendor: str, client: tuple[TestClient, dict[str, str]]
) -> None:
    tag = f"PL{uuid.uuid4().hex[:8].upper()}"
    in_pool = booked(app, vendor, document_number=f"{tag}-1")
    by_debit = booked(app, vendor, document_number=f"{tag}-2", direct_debit=True)
    approved = new_case(app, partner_account=vendor, document_number=f"{tag}-3")
    walk(app, approved, S.AWAITING_APPROVAL, S.APPROVED)

    test_client, finance = client
    response = test_client.post("/cases/search", json={"q": tag}, headers=finance)
    assert response.status_code == 200, response.text
    rows = {c["case_id"]: c for c in response.json()["cases"]}

    assert rows[in_pool]["payment_text"] == "In the payment pool"
    assert rows[in_pool]["payment_state"] == "in_pool"
    assert rows[by_debit]["payment_text"] == "Paid by direct debit, not in a payment run"
    assert rows[by_debit]["payment_state"] == "direct_debit"
    assert rows[approved]["payment_text"] is None

    script = test_client.get("/invoices/app.js").text
    assert "c.payment_text" in script


def test_the_case_trail_shows_the_pool_and_direct_debit(
    app: Engine, vendor: str, client: tuple[TestClient, dict[str, str]]
) -> None:
    case_id = booked(app, vendor)
    test_client, finance = client

    answer = test_client.get(f"/cases/{case_id}/trail", headers=finance).json()
    assert answer["case"]["payment_text"] == "In the payment pool"
    assert answer["status_now"] == "Booked, in the payment pool"
    exported = test_client.get(f"/cases/{case_id}/trail.csv", headers=finance).text
    assert "Status now: Booked, in the payment pool" in exported

    flag(app, vendor, True)

    answer = test_client.get(f"/cases/{case_id}/trail", headers=finance).json()
    assert answer["case"]["payment_text"] == "Paid by direct debit, not in a payment run"
    assert answer["status_now"] == "Booked, paid by direct debit, not in a payment run"


# --- AC: reading the pool writes nothing and changes no case (NF-04) ---


def test_reading_the_pool_writes_nothing(app: Engine, owner: Engine, vendor: str) -> None:
    case_id = booked(app, vendor)
    other = booked(app, vendor, direct_debit=True)

    def snapshot() -> tuple[Any, ...]:
        with owner.begin() as db:
            return (
                db.execute(text("select max(chain_seq) from audit_event")).scalar_one(),
                db.execute(
                    text(
                        "select array_agg((id, status, updated_at) order by id)"
                        " from invoice_case where id in (:a, :b)"
                    ),
                    {"a": case_id, "b": other},
                ).scalar_one(),
            )

    before = snapshot()
    with unit_of_work(app, INTAKE) as db:
        # A read only transaction: the database refuses any write, so a write fails the test.
        db.execute(text("set transaction read only"))
        assert case_id in {e.case_id for e in payment_pool(db)}
        assert payment_state(db, other) is PaymentState.DIRECT_DEBIT
        assert case_row(db, case_id) is not None
        case_rows(db, CaseFilter(status=S.BOOKED))
    assert snapshot() == before
