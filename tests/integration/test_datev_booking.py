"""Booking approved invoices in DATEV (#41), against a real PostgreSQL with the rights of
argus_app and the fake DATEV.

Covers BK-01, BK-02, BK-03, BK-06, BK-07, AP-09, AP-10 and NF-01. Each test makes its own vendor
account in the fake DATEV and in the approver table, and limits the pass to its own cases,
because the database is shared with the other tests. Names, numbers and amounts are made up.
"""

import functools
import itertools
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, text

from argus.approvers.table import ChangedBy, save_approver, set_absent, set_vendor_approver
from argus.booking import book_approved, voucher_link
from argus.booking.datev import BOOKING_ACTOR, REJECT_ONLY_CREDIT_NOTE, VOUCHER_PREFIX
from argus.cases.model import (
    Actor,
    CaseKind,
    CaseStatus,
    ClosedReason,
    ExceptionReason,
    Outcome,
)
from argus.cases.store import (
    CaseRuleBroken,
    DuplicateRefused,
    NotAllowed,
    change_case,
    create_case,
    get_case,
    list_open_exceptions,
    move_case,
    open_exception,
    record_event,
    resolve_exception,
    unit_of_work,
)
from argus.datev import DatevConnectGateway
from argus.datev.fake import DEFAULT_CLIENT_ID, create_fake_datev
from argus.datev.gateway import (
    BookingOutcomeUnknown,
    BookingRejected,
    DatevUnavailable,
    RejectionReason,
)
from argus.datev.models import Account, Booking, BookingRecord, Posting
from argus.documents.records import link_document_to_case
from argus.documents.store import MemoryDocumentStore
from argus.intake.accounts import Chart, EnteredAccount, EnteredBy, store_entered
from argus.intake.mode import IntakeMode
from argus.invoices_page.resolve import (
    FOUND_IN_DATEV,
    NO_TAX_KEY_IS_RIGHT,
    NOT_IN_DATEV_SEND_IT,
    REJECT,
    choices_for,
)
from argus.invoices_page.trail import case_trail
from argus.payments.run import BuiltRun, build_due_run
from argus.payments.run_calendar import PaymentRunDate, runs_in_month
from argus.working_days import BERLIN, add_working_days, working_days_later
from tests.integration.approval_helpers import decide, send_for_approval
from tests.integration.conftest import set_mode
from tests.integration.test_queue_page import received_email

# Live mode, so the test emails are sorted as the sweep does; one test switches back.
pytestmark = [pytest.mark.req("BK-01", "BK-02", "BK-06", "BK-07"), pytest.mark.usefixtures("live")]

INTAKE = Actor.system("intake")
ARITA = "44444444-4444-4444-8444-444444444444"  # admin, made up
ADMIN = ChangedBy(Actor.user(ARITA, "Arita Test"), "Arita Test")
APPROVER = "a0410000-0000-4000-8000-000000000041"  # made up
BENJAMIN_ID = "33333333-3333-4333-8333-333333333333"  # finance, made up
BENJAMIN = Actor.user(BENJAMIN_ID, "Benjamin Test", "benjamin@max-asp-test.example")

# Vendor accounts nobody else uses, above the fixture accounts 700xx.
_accounts = itertools.count(7_100_000 + uuid.uuid4().int % 800_000 * 10)
_numbers = itertools.count(1)
_sequences = itertools.count(100_000 + uuid.uuid4().int % 800_000, 100)


def always_live(engine: Engine) -> bool:
    return True


@pytest.fixture
def fake() -> Iterator[TestClient]:
    # References must not repeat between tests, which share one database.
    with TestClient(create_fake_datev(first_sequence=next(_sequences))) as client:
        yield client


@pytest.fixture
def datev(fake: TestClient) -> DatevConnectGateway:
    return DatevConnectGateway(fake, DEFAULT_CLIENT_ID, today=lambda: date(2026, 11, 20))


@pytest.fixture
def store() -> MemoryDocumentStore:
    return MemoryDocumentStore()


@pytest.fixture
def vendor(app: Engine, fake: TestClient) -> str:
    """A vendor account in DATEV with an approver in ARGUS."""
    account = str(next(_accounts))
    fake.post(
        "/_fake/creditors",
        json={"account_number": int(account), "caption": "Booking Test Lieferant GmbH"},
    ).raise_for_status()
    save_approver(app, ADMIN, APPROVER, "Bea Booking", "bea.booking@maxasp-test.example")
    set_absent(app, ADMIN, APPROVER, False)
    set_vendor_approver(app, ADMIN, account, APPROVER, None, False)
    return account


def read_invoice(db: Connection, case_id: int, document_id: int | None, **fields: str) -> None:
    reading = {
        "fields": {
            name: {"value": value, "source": "page_text", "confidence": 0.95, "flag": None}
            for name, value in fields.items()
        }
    }
    db.execute(
        text(
            """
            insert into invoice_reading (case_id, document_id, document, role, reading)
            values (:case_id, :document_id, :document, 'invoice', cast(:reading as jsonb))
            """
        ),
        {
            "case_id": case_id,
            "document_id": document_id,
            "document": "body" if document_id is None else "attachment 1",
            "reading": json.dumps(reading),
        },
    )


def history_proposal(db: Connection, case_id: int, vendor: str, tax_key: str = "9") -> None:
    db.execute(
        text(
            "insert into account_proposal (case_id, vendor_account, gl_account, tax_key, chart,"
            " source, from_document_number, from_posting_date)"
            " values (:id, :vendor, '4930', :tax_key, 'SKR03', 'booking_history', 'RE-OLD-1',"
            " date '2026-01-15')"
        ),
        {"id": case_id, "vendor": vendor, "tax_key": tax_key},
    )


def new_case(
    app: Engine,
    vendor: str,
    store: MemoryDocumentStore | None,
    *,
    gross: int = 11900,
    net: str = "100.00",
    vat: str = "19.00",
    currency: str = "EUR",
    kind: CaseKind = CaseKind.INCOMING_INVOICE,
    tax_key: str | None = "9",
    in_text: bool = False,
) -> int:
    """An incoming invoice of the vendor, read, with a stored PDF (unless ``store`` is None) and
    an account proposal from the booking history (unless ``tax_key`` is None), in Received."""
    number = f"RE-41-{next(_numbers)}-{uuid.uuid4().hex[:6]}"
    email = received_email(app, store) if store is not None else None
    with unit_of_work(app, INTAKE) as db:
        case_id = create_case(
            db,
            kind,
            source_email_id=email.email_id if email else None,
            document_number=number,
            gross_cents=gross,
            currency=currency,
            duplicate_key=f"dup-{number}",
        )
        change_case(db, case_id, partner_account=vendor)
        document = email.attachment_document_id if email and not in_text else None
        if document is not None:
            link_document_to_case(db, case_id, document)
        read_invoice(
            db,
            case_id,
            document,
            issuer_name="Booking Test Lieferant GmbH",
            invoice_date="2026-11-02",
            due_date="2026-12-02",
            net_amount=net,
            vat_amount=vat,
        )
    if tax_key is not None:
        with unit_of_work(app, Actor.system("account-proposal")) as db:
            history_proposal(db, case_id, vendor, tax_key)
    return case_id


def approve(app: Engine, case_id: int) -> None:
    with unit_of_work(app, INTAKE) as db:
        assert send_for_approval(db, case_id)
        assert decide(db, case_id)


def approved_case(app: Engine, vendor: str, store: MemoryDocumentStore | None, **kw: Any) -> int:
    case_id = new_case(app, vendor, store, **kw)
    approve(app, case_id)
    return case_id


def case_of(app: Engine, case_id: int) -> Any:
    """The case, read on a connection that is closed again at once. A connection left open
    holds its locks until garbage collection, and a later test that migrates the schema then
    waits on it forever (the CI hang on PR 226)."""
    with app.connect() as connection:
        return get_case(connection, case_id)


def bookings(fake: TestClient) -> list[dict[str, Any]]:
    return [s["accounting_records"][0] for s in fake.get("/_fake/bookings").json()]


def attempts(app: Engine, case_id: int) -> list[Any]:
    with app.connect() as connection:
        return list(
            connection.execute(
                text("select * from datev_booking where case_id = :id order by id"),
                {"id": case_id},
            )
        )


def events(app: Engine, case_id: int) -> list[tuple[str, dict[str, Any]]]:
    with app.connect() as connection:
        rows = connection.execute(
            text(
                "select event_type, details from audit_event"
                " where case_id = :id and event_type like '%datev%' order by chain_seq"
            ),
            {"id": case_id},
        )
        return [(r.event_type, r.details) for r in rows]


def open_exception_of(app: Engine, case_id: int) -> Any:
    found = [x for x in list_exceptions(app) if x.case_id == case_id]
    assert len(found) == 1, found
    return found[0]


def list_exceptions(app: Engine) -> list[Any]:
    with app.connect() as connection:
        return list_open_exceptions(connection)


def facts_of(app: Engine, exception_id: int) -> dict[str, Any]:
    with app.connect() as connection:
        facts: dict[str, Any] = connection.execute(
            text("select facts from exception_item where id = :id"), {"id": exception_id}
        ).scalar_one()
        return facts


# ------------------------------------------------------------------- booking it once


@pytest.mark.req("BK-03", "AC-2")
def test_an_approved_invoice_is_booked_with_every_field_and_its_reference(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = approved_case(app, vendor, store)

    done = book_approved(app, datev, cases=[case_id], live=always_live)

    assert (done.booked, done.failed) == (1, 0)
    [record] = bookings(fake)
    assert record["account_number"] == int(vendor)
    assert record["contra_account_number"] == 4930
    assert record["tax_key"] == "9"
    assert record["date"] == "2026-11-02"
    assert record["document_field1"] == case_of(app, case_id).document_number
    assert (record["net_amount"], record["tax_amount"], record["amount"]) == (
        "100.00",
        "19.00",
        "119.00",
    )
    assert record["due_date"] == "2026-12-02"
    assert record["debit_credit_identifier"] == "H"
    with app.connect() as connection:
        sha: str = connection.execute(
            text(
                "select d.sha256 from invoice_reading r join stored_document d"
                " on d.id = r.document_id where r.case_id = :id"
            ),
            {"id": case_id},
        ).scalar_one()
        case = get_case(connection, case_id)
    assert record["document_link"] == f"{VOUCHER_PREFIX}{sha}"
    # BK-07: DATEV's reference is on the case, which now waits in the payment pool.
    assert case.status is CaseStatus.BOOKED
    [attempt] = attempts(app, case_id)
    assert (attempt.outcome, attempt.reference) == ("booked", case.datev_booking_ref)
    assert case.datev_booking_ref == f"20260101:{fake.get('/_fake/bookings').json()[0]['id']}"
    assert attempt.sent_by == str(BOOKING_ACTOR)
    # #117 reads these two: the booking was sent, then confirmed.
    kinds = [kind for kind, _ in events(app, case_id)]
    assert kinds == ["datev_booking_sent", "booked_in_datev"]
    sent = events(app, case_id)[0][1]
    assert (sent["gl_account"], sent["tax_key"], sent["gross_minor"]) == ("4930", "9", 11900)
    assert "Booking Test" not in json.dumps(events(app, case_id))  # no names (NF-03)


@pytest.mark.req("BK-01")
def test_the_same_case_is_never_booked_twice(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = approved_case(app, vendor, store)
    book_approved(app, datev, cases=[case_id], live=always_live)

    again = book_approved(app, datev, cases=[case_id], live=always_live)

    assert (again.booked, again.failed) == (0, 0)
    assert len(bookings(fake)) == 1
    # The database refuses a second attempt: the case is booked, no longer approved.
    [first] = attempts(app, case_id)
    with (
        pytest.raises(CaseRuleBroken, match="only an approved case"),
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        _copy_attempt(db, first)


def _copy_attempt(db: Connection, row: Any) -> None:
    db.execute(
        text(
            """
            insert into datev_booking (case_id, proposal_id, decision_id, vendor_account,
                                       gl_account, tax_key, document_number, document_date,
                                       net_minor, vat_minor, gross_minor, voucher_link)
            values (:case_id, :proposal_id, :decision_id, :vendor_account, :gl_account,
                    :tax_key, :document_number, :document_date, :net_minor, :vat_minor,
                    :gross_minor, :voucher_link)
            """
        ),
        {
            k: getattr(row, k)
            for k in (
                "case_id",
                "proposal_id",
                "decision_id",
                "vendor_account",
                "gl_account",
                "tax_key",
                "document_number",
                "document_date",
                "net_minor",
                "vat_minor",
                "gross_minor",
                "voucher_link",
            )
        },
    )


def test_two_workers_cannot_both_send_one_case(
    app: Engine, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """While an attempt is open (sent, no answer yet), a second one is refused."""
    case_id = approved_case(app, vendor, store)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, case_id)
    [first] = attempts(app, case_id)

    with pytest.raises(DuplicateRefused), unit_of_work(app, BOOKING_ACTOR) as db:
        _copy_attempt(db, first)


def _open_attempt(db: Connection, case_id: int, *, found_before_sending: bool = False) -> None:
    """Start an attempt the way the job does, as if it stopped right after. A credit note's
    amounts are below zero, like the case's (#45)."""
    db.execute(
        text(
            """
            insert into datev_booking (case_id, proposal_id, decision_id, vendor_account,
                                       gl_account, tax_key, document_number, document_date,
                                       net_minor, vat_minor, gross_minor, due_date, voucher_link,
                                       found_before_sending)
            select c.id, p.id, d.id, c.partner_account, p.gl_account, p.tax_key,
                   c.document_number, date '2026-11-02',
                   (10000 * sign(c.gross_minor))::bigint, (1900 * sign(c.gross_minor))::bigint,
                   c.gross_minor,
                   date '2026-12-02', 'argus-document:sha256:test', :found
            from invoice_case c
            join lateral (select * from account_proposal where case_id = c.id
                          order by id desc limit 1) p on true
            join lateral (select * from approval_decision where case_id = c.id
                          and decision = 'approved' order by id desc limit 1) d on true
            where c.id = :id
            """
        ),
        {"id": case_id, "found": found_before_sending},
    )


def test_nothing_but_a_confirmed_booking_marks_a_case_booked(
    app: Engine, vendor: str, store: Any
) -> None:
    case_id = approved_case(app, vendor, store)

    with (
        pytest.raises(CaseRuleBroken, match="once DATEV confirmed"),
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        move_case(
            db,
            case_id,
            expected=CaseStatus.APPROVED,
            to=CaseStatus.BOOKED,
            datev_booking_ref="MADE-UP-1",
        )


def test_only_the_booking_job_starts_or_ends_an_attempt(
    app: Engine, vendor: str, store: Any
) -> None:
    case_id = approved_case(app, vendor, store)
    for actor in (INTAKE, BENJAMIN):
        with (
            pytest.raises(CaseRuleBroken, match="only the booking job"),
            unit_of_work(app, actor) as db,
        ):
            _open_attempt(db, case_id)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, case_id)
    with (
        pytest.raises(CaseRuleBroken, match="only the booking job"),
        unit_of_work(app, INTAKE) as db,
    ):
        db.execute(
            text("update datev_booking set outcome = 'not_sent' where case_id = :id"),
            {"id": case_id},
        )
    with (
        pytest.raises(NotAllowed),  # what was sent is not even writable for argus_app
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        db.execute(
            text(
                "update datev_booking set outcome = 'not_sent', gross_minor = 1 where case_id = :id"
            ),
            {"id": case_id},
        )


def test_the_application_cannot_write_the_booking_events(app: Engine) -> None:
    for event in ("datev_booking_sent", "booked_in_datev", "datev_booking_refused"):
        with (
            pytest.raises(CaseRuleBroken, match="written by the database"),
            unit_of_work(app, BOOKING_ACTOR) as db,
        ):
            record_event(db, event)


# ------------------------------------------------------------- only what was approved


@pytest.mark.req("AP-09", "AP-10", "AC-3")
def test_only_an_approved_case_is_booked(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """Above EUR 5,000 the first approval leaves the case waiting for Benjamin (#39), so
    nothing is booked before the second one."""
    waiting = new_case(app, vendor, store, gross=892500, net="7500.00", vat="1425.00")
    with unit_of_work(app, INTAKE) as db:
        assert send_for_approval(db, waiting)
    first_only = new_case(app, vendor, store, gross=892500, net="7500.00", vat="1425.00")
    with unit_of_work(app, INTAKE) as db:
        assert send_for_approval(db, first_only)
        _first_approval_only(db, first_only)
    assert case_of(app, first_only).status is CaseStatus.AWAITING_APPROVAL

    done = book_approved(app, datev, cases=[waiting, first_only], live=always_live)

    assert (done.booked, done.stopped) == (0, 0)
    assert bookings(fake) == []
    with (
        pytest.raises(CaseRuleBroken, match="only an approved case"),
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        _open_attempt(db, first_only)

    with unit_of_work(app, INTAKE) as db:  # the second approval, as the helper gives it
        _second_approval(db, first_only)
    assert book_approved(app, datev, cases=[first_only], live=always_live).booked == 1
    assert len(bookings(fake)) == 1


def _first_approval_only(db: Connection, case_id: int) -> None:
    request = db.execute(
        text(
            "select id, recipient_id, recipient_name from approval_request"
            " where case_id = :id order by id desc limit 1"
        ),
        {"id": case_id},
    ).one()
    from argus.cases.store import set_actor

    set_actor(db, Actor.user(request.recipient_id, request.recipient_name))
    db.execute(
        text(
            "insert into approval_decision (case_id, request_id, proposal_id, decision)"
            " values (:case_id, :request_id, (select max(id) from account_proposal"
            " where case_id = :case_id), 'approved')"
        ),
        {"case_id": case_id, "request_id": request.id},
    )
    set_actor(db, INTAKE)


def _second_approval(db: Connection, case_id: int) -> None:
    from argus.cases.store import set_actor
    from tests.integration.approval_helpers import (
        SYSTEM,
        _decide_newest,
        set_helper_second_approver,
    )

    set_helper_second_approver(db)
    set_actor(db, SYSTEM)
    db.execute(
        text("insert into approval_request (case_id, step) values (:id, 'second')"),
        {"id": case_id},
    )
    _decide_newest(db, case_id, "approved", None)
    assert move_case(db, case_id, expected=CaseStatus.AWAITING_APPROVAL, to=CaseStatus.APPROVED)
    set_actor(db, INTAKE)


def test_the_account_cannot_change_after_approval(app: Engine, vendor: str, store: Any) -> None:
    """Not even while the approved case waits in the exception queue."""
    case_id = approved_case(app, vendor, store)
    with unit_of_work(app, INTAKE) as db:
        open_exception(db, ExceptionReason.BOOKING_ERROR, "test", case_id=case_id)

    with pytest.raises(CaseRuleBroken, match="past approval"), unit_of_work(app, BENJAMIN) as db:
        store_entered(
            db,
            case_id,
            vendor,
            EnteredAccount("4210", "", "changed later", no_tax_key_confirmed=True),
            EnteredBy(BENJAMIN, "Benjamin Test"),
            Chart.SKR03,
        )


def test_nothing_is_sent_in_shadow_mode(
    app: Engine,
    owner: Engine,
    fake: TestClient,
    datev: DatevConnectGateway,
    vendor: str,
    store: Any,
) -> None:
    case_id = approved_case(app, vendor, store)
    set_mode(owner, IntakeMode.SHADOW)

    book_approved(app, datev, cases=[case_id])  # the database says shadow, the default

    assert bookings(fake) == []
    assert attempts(app, case_id) == []
    assert case_of(app, case_id).status is CaseStatus.APPROVED


# -------------------------------------------------------------------- DATEV refuses


@pytest.mark.req("EX-01")
def test_a_closed_period_sends_the_case_to_the_exception_queue(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = approved_case(app, vendor, store)
    fake.put("/_fake/closed-until", json={"date": "2026-11-30"})

    done = book_approved(app, datev, cases=[case_id], live=always_live)

    assert (done.refused, done.booked) == (1, 0)
    assert bookings(fake) == []
    assert case_of(app, case_id).status is CaseStatus.EXCEPTION
    found = open_exception_of(app, case_id)
    assert found.reason is ExceptionReason.BOOKING_ERROR
    assert "02.11.2026 is closed" in found.detail
    assert facts_of(app, found.id)["refusal"] == "period_closed"
    [attempt] = attempts(app, case_id)
    assert (attempt.outcome, attempt.refusal) == ("refused", "period_closed")
    assert [k for k, _ in events(app, case_id)] == ["datev_booking_sent", "datev_booking_refused"]

    # Benjamin opens the period and says so: ARGUS books it again, once.
    fake.put("/_fake/closed-until", json={"date": None})
    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, found.id, Outcome.FIXED_IN_DATEV, resolution="Period reopened")
    assert book_approved(app, datev, cases=[case_id], live=always_live).booked == 1
    assert len(bookings(fake)) == 1
    assert case_of(app, case_id).status is CaseStatus.BOOKED


@pytest.mark.req("EX-01", "VM-03")
def test_an_unknown_account_sends_the_case_to_the_exception_queue(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, store: Any
) -> None:
    """The vendor account is gone from DATEV: the gateway refuses it without sending."""
    gone = str(next(_accounts))
    save_approver(app, ADMIN, APPROVER, "Bea Booking", "bea.booking@maxasp-test.example")
    set_vendor_approver(app, ADMIN, gone, APPROVER, None, False)
    case_id = approved_case(app, gone, store)

    done = book_approved(app, datev, cases=[case_id], live=always_live)

    assert done.refused == 1
    assert bookings(fake) == []
    found = open_exception_of(app, case_id)
    assert found.reason is ExceptionReason.BOOKING_ERROR
    assert f"vendor account {gone}" in found.detail


# ---------------------------------------------------------------- a lost answer


class LosesTheAnswer:
    """The gateway, but the answer to a booking gets lost after DATEV booked it (or before)."""

    def __init__(self, real: DatevConnectGateway, *, booked: bool) -> None:
        self.real = real
        self.booked = booked
        self.sent = 0

    def submit_booking(self, booking: Booking) -> BookingRecord:
        self.sent += 1
        if self.booked:
            self.real.submit_booking(booking)
        raise BookingOutcomeUnknown("the answer got lost")

    def list_postings(self, account: int, start: date, end: date) -> list[Posting]:
        return self.real.list_postings(account, start, end)

    def list_vendors(self) -> list[Account]:
        raise AssertionError("not used")

    def get_vendor(self, number: int) -> Account | None:
        raise AssertionError("not used")

    def list_customers(self) -> list[Account]:
        raise AssertionError("not used")

    def get_customer(self, number: int) -> Account | None:
        raise AssertionError("not used")

    def get_booking(self, reference: str) -> BookingRecord | None:
        raise AssertionError("not used")


@pytest.mark.req("IN-10")
def test_a_lost_answer_is_looked_up_and_the_booking_is_not_sent_again(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = approved_case(app, vendor, store)
    losing = LosesTheAnswer(datev, booked=True)

    done = book_approved(app, losing, cases=[case_id], live=always_live)
    book_approved(app, losing, cases=[case_id], live=always_live)

    assert (done.booked, done.found_by_lookup) == (1, 1)
    assert losing.sent == 1
    assert len(bookings(fake)) == 1
    case = case_of(app, case_id)
    assert case.status is CaseStatus.BOOKED
    assert case.datev_booking_ref == f"found:20260101:{vendor}:{case.document_number}"
    [attempt] = attempts(app, case_id)
    assert (attempt.outcome, attempt.found_by_lookup) == ("booked", True)


@pytest.mark.req("IN-10", "BK-06", "NF-01")
def test_a_lost_answer_for_a_booking_datev_does_not_hold_is_sent_again_only_after_a_person_checked(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """#228: not found after a lost answer is no proof it was not booked. ARGUS waits a working
    day, then a person checks DATEV and picks "Not in DATEV, send it"."""
    case_id = approved_case(app, vendor, store)
    losing = LosesTheAnswer(datev, booked=False)

    first = book_approved(app, losing, cases=[case_id], live=always_live)
    second = book_approved(app, datev, cases=[case_id], live=always_live)

    assert (first.waiting_for_datev, first.not_sent, first.booked) == (1, 0, 0)
    assert (second.waiting_for_datev, second.booked) == (1, 0)
    assert losing.sent == 1
    assert bookings(fake) == []
    [attempt] = attempts(app, case_id)
    assert attempt.outcome is None  # still open, so nothing else can send it
    assert case_of(app, case_id).status is CaseStatus.APPROVED

    late = book_approved(
        app, datev, cases=[case_id], live=always_live, now=lambda: after_a_working_day(app, case_id)
    )

    assert (late.not_found, late.booked) == (1, 0)
    assert bookings(fake) == []
    assert [a.outcome for a in attempts(app, case_id)] == ["unclear"]
    found = open_exception_of(app, case_id)
    assert found.reason is ExceptionReason.BOOKING_NOT_FOUND
    assert f"Check in DATEV whether invoice number {number_of(app, case_id)} is booked" in (
        found.detail
    )
    assert f"on vendor account {vendor}" in found.detail
    assert facts_of(app, found.id) == {
        "problem": "not_found_after_lost_answer",
        "booking_id": attempt.id,
    }
    assert choices_for(found.reason, CaseKind.INCOMING_INVOICE, CaseStatus.APPROVED, 0) == (
        FOUND_IN_DATEV,
        NOT_IN_DATEV_SEND_IT,
        REJECT,
    )
    # Waiting in the exception queue, nothing is sent.
    assert book_approved(app, datev, cases=[case_id], live=always_live).booked == 0
    assert bookings(fake) == []

    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, found.id, Outcome.RETRIED, resolution="Not in DATEV, checked")
    again = book_approved(app, datev, cases=[case_id], live=always_live)
    book_approved(app, datev, cases=[case_id], live=always_live)

    assert again.booked == 1
    assert len(bookings(fake)) == 1
    assert [a.outcome for a in attempts(app, case_id)] == ["unclear", "booked"]
    assert case_of(app, case_id).status is CaseStatus.BOOKED
    # Every lookup that found nothing, and who picked "send it".
    not_found = [d for e, d in events(app, case_id) if e == "datev_booking_not_found"]
    assert len(not_found) == 2  # the second sweep came within the hour and did not look
    assert {d["booking_id"] for d in not_found} == {attempt.id}
    assert not_found[0]["looked_from"] == not_found[0]["looked_to"] == "2026-11-02"
    assert resolved_events(app, case_id) == [
        ("booking_not_found", "retried", "Benjamin Test", "benjamin@max-asp-test.example")
    ]


@pytest.mark.req("IN-10")
def test_an_attempt_left_open_by_a_crash_is_looked_up_before_anything_is_sent(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """The job stopped after starting the attempt and after DATEV booked it."""
    case_id = approved_case(app, vendor, store)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, case_id)
    with app.connect() as connection:
        number = get_case(connection, case_id).document_number
    datev.submit_booking(
        Booking(
            case_id=str(case_id),
            account=int(vendor),
            contra_account=4930,
            tax_key="9",
            document_date=date(2026, 11, 2),
            document_number=number or "",
            net=Decimal("100.00"),
            vat=Decimal("19.00"),
            gross=Decimal("119.00"),
            voucher_link="argus-document:sha256:test",
        )
    )

    done = book_approved(app, datev, cases=[case_id], live=always_live)

    assert (done.booked, done.found_by_lookup) == (1, 1)
    assert len(bookings(fake)) == 1


@pytest.mark.req("IN-10")
def test_another_amount_under_the_same_number_goes_to_a_person(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = approved_case(app, vendor, store)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, case_id)
    with app.connect() as connection:
        number = get_case(connection, case_id).document_number
    datev.submit_booking(
        Booking(
            case_id="other",
            account=int(vendor),
            contra_account=4930,
            tax_key="9",
            document_date=date(2026, 11, 2),
            document_number=number or "",
            net=Decimal("10.00"),
            vat=Decimal("0.00"),
            gross=Decimal("10.00"),
            voucher_link="argus-document:sha256:other",
        )
    )

    done = book_approved(app, datev, cases=[case_id], live=always_live)

    assert done.unclear == 1
    assert len(bookings(fake)) == 1
    found = open_exception_of(app, case_id)
    assert found.reason is ExceptionReason.BOOKING_ERROR
    assert "another amount" in found.detail
    assert attempts(app, case_id)[0].outcome == "unclear"


# -------------------------------------------------- DATEV slow to show a booking (#228)


def after_a_working_day(app: Engine, case_id: int, minutes: int = 1) -> datetime:
    """A moment after the working day ARGUS waits since the case's newest attempt was sent;
    ``minutes`` below zero is a moment before it ends."""
    with app.connect() as connection:
        sent_at: datetime = connection.execute(
            text("select max(sent_at) from datev_booking where case_id = :id"), {"id": case_id}
        ).scalar_one()
    return working_days_later(sent_at, 1) + timedelta(minutes=minutes)


def resolved_events(app: Engine, case_id: int) -> list[tuple[Any, ...]]:
    with app.connect() as connection:
        rows = connection.execute(
            text(
                "select details from audit_event where case_id = :id"
                " and event_type = 'exception_resolved' order by chain_seq"
            ),
            {"id": case_id},
        )
        found: list[dict[str, Any]] = [r.details for r in rows]
    return [(d["reason"], d["outcome"], d.get("name"), d.get("sign_in_address")) for d in found]


def taken_by_datev(fake: TestClient) -> int:
    """How many bookings DATEV took, shown in the postings or not yet."""
    return len(fake.get("/_fake/bookings").json())


@pytest.mark.req("IN-10")
def test_slow_datev_shows_the_booking_within_the_day_and_it_is_booked_once(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    fake.put("/_fake/slow", json={"slow": True}).raise_for_status()
    case_id = approved_case(app, vendor, store)
    losing = LosesTheAnswer(datev, booked=True)

    first = book_approved(app, losing, cases=[case_id], live=always_live)
    late_in_the_day = book_approved(
        app,
        losing,
        cases=[case_id],
        live=always_live,
        now=lambda: after_a_working_day(app, case_id, minutes=-1),
    )

    assert (first.waiting_for_datev, late_in_the_day.waiting_for_datev) == (1, 1)
    assert losing.sent == 1
    assert taken_by_datev(fake) == 1
    assert attempts(app, case_id)[0].outcome is None

    fake.put("/_fake/slow", json={"slow": False}).raise_for_status()  # the batch is done
    # The next look, an hour later, still within the working day.
    shown = book_approved(
        app,
        losing,
        cases=[case_id],
        live=always_live,
        now=lambda: after_a_working_day(app, case_id, minutes=-1),
    )

    assert (shown.booked, shown.found_by_lookup) == (1, 1)
    assert losing.sent == 1
    assert taken_by_datev(fake) == 1
    case = case_of(app, case_id)
    assert case.status is CaseStatus.BOOKED
    assert case.datev_booking_ref == f"found:20260101:{vendor}:{case.document_number}"
    assert [e for e, _ in events(app, case_id)] == [
        "datev_booking_sent",
        "datev_booking_not_found",
        "datev_booking_not_found",
        "booked_in_datev",
    ]
    with app.connect() as connection:
        found_trail = case_trail(connection, case_id)
    assert found_trail is not None
    trail = " ".join(step.what for step in found_trail.steps)
    assert "ARGUS looked in DATEV for the booking of the invoice on 02.11.2026" in trail


@pytest.mark.req("IN-10", "BK-06")
def test_slow_datev_that_never_shows_it_goes_to_a_person_and_is_never_sent_twice(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    fake.put("/_fake/slow", json={"slow": True}).raise_for_status()
    case_id = approved_case(app, vendor, store)
    losing = LosesTheAnswer(datev, booked=True)
    book_approved(app, losing, cases=[case_id], live=always_live)

    late = book_approved(
        app, datev, cases=[case_id], live=always_live, now=lambda: after_a_working_day(app, case_id)
    )
    later = book_approved(
        app,
        datev,
        cases=[case_id],
        live=always_live,
        now=lambda: after_a_working_day(app, case_id, minutes=3 * 24 * 60),
    )

    assert (late.not_found, late.booked) == (1, 0)
    assert later.booked == 0
    assert taken_by_datev(fake) == 1
    first = open_exception_of(app, case_id)
    assert first.reason is ExceptionReason.BOOKING_NOT_FOUND

    # Benjamin finds it in DATEV, but DATEV still does not list it to ARGUS: nothing is sent,
    # the case goes back to him.
    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, first.id, Outcome.FIXED_IN_DATEV, resolution="It is in DATEV")
    still = book_approved(app, datev, cases=[case_id], live=always_live)

    assert (still.not_found, still.booked) == (1, 0)
    assert taken_by_datev(fake) == 1
    second = open_exception_of(app, case_id)
    assert second.reason is ExceptionReason.BOOKING_NOT_FOUND
    assert "“Fixed in DATEV, carry on” was picked" in second.detail
    assert facts_of(app, second.id)["problem"] == "not_found_after_fixed_in_datev"

    # The batch is done; "fixed in DATEV" again, and ARGUS takes it as booked.
    fake.put("/_fake/slow", json={"slow": False}).raise_for_status()
    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, second.id, Outcome.FIXED_IN_DATEV, resolution="Shows now")
    done = book_approved(app, datev, cases=[case_id], live=always_live)

    assert (done.booked, done.found_before_sending) == (1, 1)
    assert taken_by_datev(fake) == 1
    assert case_of(app, case_id).status is CaseStatus.BOOKED
    assert [(a.outcome, a.found_before_sending) for a in attempts(app, case_id)] == [
        ("unclear", False),
        ("booked", True),
    ]
    assert [r[:3] for r in resolved_events(app, case_id)] == [
        ("booking_not_found", "fixed_in_datev", "Benjamin Test"),
        ("booking_not_found", "fixed_in_datev", "Benjamin Test"),
    ]


@pytest.mark.req("IN-10")
def test_while_an_attempt_waits_or_a_person_checks_no_other_path_sends_the_case(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """The one open attempt per case rule of 0025 holds while ARGUS looks, and after a person's
    "fixed in DATEV" the database refuses a new attempt (#228)."""
    case_id = approved_case(app, vendor, store)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, case_id)  # left open by a run that stopped
    [first] = attempts(app, case_id)

    waiting = book_approved(app, datev, cases=[case_id], live=always_live)

    assert waiting.waiting_for_datev == 1
    with pytest.raises(DuplicateRefused), unit_of_work(app, BOOKING_ACTOR) as db:
        _copy_attempt(db, first)

    book_approved(
        app, datev, cases=[case_id], live=always_live, now=lambda: after_a_working_day(app, case_id)
    )
    found = open_exception_of(app, case_id)
    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, found.id, Outcome.FIXED_IN_DATEV, resolution="It is in DATEV")
    assert case_of(app, case_id).status is CaseStatus.APPROVED

    with (
        pytest.raises(CaseRuleBroken, match="Not in DATEV, send it"),
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        _open_attempt(db, case_id)
    assert bookings(fake) == []


@pytest.mark.req("NF-01")
def test_sweeps_every_five_minutes_look_in_datev_once_an_hour(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """Code review of PR 244: one line per sweep would put 288 lines a day in the case trail.
    ARGUS looks at most once per hour of waiting, and the last look after the working day is
    never held back."""
    case_id = approved_case(app, vendor, store)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, case_id)  # left open by a run that stopped
    with app.connect() as connection:
        sent_at: datetime = connection.execute(
            text("select sent_at from datev_booking where case_id = :id"), {"id": case_id}
        ).scalar_one()
    asked = []

    class Counting(LosesTheAnswer):
        def list_postings(self, account: int, start: date, end: date) -> list[Posting]:
            asked.append(start)
            return super().list_postings(account, start, end)

    counting = Counting(datev, booked=False)
    for sweep in range(24 * 12):  # every 5 minutes for 24 hours
        moment = functools.partial(lambda m: m, sent_at + timedelta(minutes=5 * sweep))
        done = book_approved(app, counting, cases=[case_id], live=always_live, now=moment)
        assert done.waiting_for_datev == 1, sweep

    assert len(asked) == 24
    not_found = [e for e, _ in events(app, case_id) if e == "datev_booking_not_found"]
    assert len(not_found) == 24
    assert attempts(app, case_id)[0].outcome is None

    # Right after the working day ends, the last look is not held back by the hour.
    book_approved(
        app,
        counting,
        cases=[case_id],
        live=always_live,
        now=lambda: after_a_working_day(app, case_id, minutes=0),
    )
    assert open_exception_of(app, case_id).reason is ExceptionReason.BOOKING_NOT_FOUND
    assert counting.sent == 0


def test_not_found_needs_a_lookup_that_found_nothing(app: Engine, vendor: str, store: Any) -> None:
    """Code review of PR 244: an attempt that ended as unclear without any lookup (DATEV held
    another amount) is no "not found"."""
    case_id = approved_case(app, vendor, store)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, case_id)
    [attempt] = attempts(app, case_id)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        db.execute(
            text("update datev_booking set outcome = 'unclear' where id = :id"),
            {"id": attempt.id},
        )
    with (
        pytest.raises(CaseRuleBroken, match="after a lookup that found nothing"),
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        open_exception(
            db,
            ExceptionReason.BOOKING_NOT_FOUND,
            "made up",
            case_id=case_id,
            facts={"booking_id": attempt.id},
        )


def test_only_the_booking_job_records_a_lookup_and_says_not_found(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = approved_case(app, vendor, store)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, case_id)
    [attempt] = attempts(app, case_id)
    lookup = text(
        "insert into datev_booking_lookup (booking_id, looked_from, looked_to)"
        " values (:id, date '2026-11-02', date '2026-11-02')"
    )
    for actor in (INTAKE, BENJAMIN):
        with (
            pytest.raises(CaseRuleBroken, match="only the booking job"),
            unit_of_work(app, actor) as db,
        ):
            db.execute(lookup, {"id": attempt.id})
    with (
        pytest.raises(CaseRuleBroken, match="written by the database"),
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        record_event(db, "datev_booking_not_found")
    # Not found while the attempt is still open: no exception yet.
    with (
        pytest.raises(CaseRuleBroken, match="newest attempt, ended as unclear"),
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        open_exception(
            db,
            ExceptionReason.BOOKING_NOT_FOUND,
            "made up",
            case_id=case_id,
            facts={"booking_id": attempt.id},
        )
    with unit_of_work(app, BOOKING_ACTOR) as db:
        db.execute(lookup, {"id": attempt.id})
    with pytest.raises((NotAllowed, CaseRuleBroken)), unit_of_work(app, BOOKING_ACTOR) as db:
        db.execute(
            text("delete from datev_booking_lookup where booking_id = :id"), attempt._mapping
        )

    book_approved(
        app, datev, cases=[case_id], live=always_live, now=lambda: after_a_working_day(app, case_id)
    )
    found = open_exception_of(app, case_id)
    # A lookup for an attempt that has ended is refused.
    with (
        pytest.raises(CaseRuleBroken, match="has ended"),
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        db.execute(lookup, {"id": attempt.id})
    # Only a person, with a reason, lets it carry on; and only as found or send it.
    with (
        pytest.raises(CaseRuleBroken, match="only a person"),
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        resolve_exception(db, found.id, Outcome.RETRIED, resolution="ARGUS itself")
    with (
        pytest.raises(CaseRuleBroken, match="ends only as fixed_in_datev, retried or rejected"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        resolve_exception(db, found.id, Outcome.ACCEPTED_WITH_COMMENT, resolution="Carry on")
    with (
        pytest.raises(CaseRuleBroken, match="only the booking job"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        open_exception(
            db,
            ExceptionReason.BOOKING_NOT_FOUND,
            "made up",
            case_id=case_id,
            facts={"booking_id": attempt.id},
        )


# ------------------------------------------------------- look in DATEV before sending


class BookedByHand:
    """The gateway, plus postings a person made by hand in DATEV, and a count of what ARGUS
    sends. It does not rely on DATEV refusing a repeated invoice number (IN-10)."""

    def __init__(self, real: DatevConnectGateway) -> None:
        self.real = real
        self.by_hand: list[Posting] = []
        self.sent = 0
        self.unreachable = False

    def book_by_hand(
        self, vendor: str, number: str, gross: str, day: date, contra_account: int = 4930
    ) -> None:
        self.by_hand.append(
            Posting(
                account=int(vendor),
                date=day,
                document_number=number,
                contra_account=contra_account,
                tax_key="9",
                gross=Decimal(gross),
            )
        )

    def submit_booking(self, booking: Booking) -> BookingRecord:
        self.sent += 1
        return self.real.submit_booking(booking)

    def list_postings(self, account: int, start: date, end: date) -> list[Posting]:
        if self.unreachable:
            raise DatevUnavailable("DATEV did not answer")
        held = [p for p in self.by_hand if p.account == account and start <= p.date <= end]
        return self.real.list_postings(account, start, end) + held

    def list_vendors(self) -> list[Account]:
        raise AssertionError("not used")

    def get_vendor(self, number: int) -> Account | None:
        raise AssertionError("not used")

    def list_customers(self) -> list[Account]:
        raise AssertionError("not used")

    def get_customer(self, number: int) -> Account | None:
        raise AssertionError("not used")

    def get_booking(self, reference: str) -> BookingRecord | None:
        raise AssertionError("not used")


def december() -> date:
    return date(2026, 12, 10)


def number_of(app: Engine, case_id: int) -> str:
    with app.connect() as connection:
        number = get_case(connection, case_id).document_number
    assert number
    return number


@pytest.mark.req("IN-10", "EX-01")
def test_booked_by_hand_after_a_refusal_then_carry_on_sends_nothing(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """Compliance review of PR 226: DATEV refuses the closed period, Benjamin books the invoice
    by hand in December and picks "Fixed in DATEV, carry on". ARGUS must not book it again."""
    case_id = approved_case(app, vendor, store)
    gateway = BookedByHand(datev)
    fake.put("/_fake/closed-until", json={"date": "2026-11-30"})
    assert book_approved(app, gateway, cases=[case_id], live=always_live, today=december).refused
    fake.put("/_fake/closed-until", json={"date": None})
    gateway.book_by_hand(vendor, number_of(app, case_id), "119.00", date(2026, 12, 3))
    found = open_exception_of(app, case_id)
    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, found.id, Outcome.FIXED_IN_DATEV, resolution="Booked by hand")

    done = book_approved(app, gateway, cases=[case_id], live=always_live, today=december)

    assert (done.booked, done.found_before_sending) == (1, 1)
    assert gateway.sent == 1  # only the refused first try
    assert bookings(fake) == []
    case = case_of(app, case_id)
    assert case.status is CaseStatus.BOOKED
    assert case.datev_booking_ref == f"found:20260101:{vendor}:{case.document_number}"
    refused, held = attempts(app, case_id)
    assert (refused.outcome, held.outcome) == ("refused", "booked")
    assert (held.found_by_lookup, held.found_before_sending) == (True, True)
    kinds = [k for k, _ in events(app, case_id)]
    assert kinds == ["datev_booking_sent", "datev_booking_refused", "booked_in_datev"]
    last = events(app, case_id)[-1][1]
    assert last["found_before_sending"] is True
    assert last["reference"] == case.datev_booking_ref
    assert last["voucher_link"].startswith(VOUCHER_PREFIX)


@pytest.mark.req("IN-10")
def test_booked_by_hand_before_argus_ever_sent_it_is_not_sent(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = approved_case(app, vendor, store)
    gateway = BookedByHand(datev)
    gateway.book_by_hand(vendor, number_of(app, case_id), "119.00", date(2026, 11, 2))

    done = book_approved(app, gateway, cases=[case_id], live=always_live, today=december)

    assert (done.booked, done.found_before_sending, gateway.sent) == (1, 1, 0)
    assert case_of(app, case_id).status is CaseStatus.BOOKED
    assert [k for k, _ in events(app, case_id)] == ["booked_in_datev"]


@pytest.mark.req("IN-10", "EX-01")
def test_held_by_datev_with_another_amount_goes_to_a_person_and_nothing_is_sent(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = approved_case(app, vendor, store)
    gateway = BookedByHand(datev)
    number = number_of(app, case_id)
    gateway.book_by_hand(vendor, number, "11.90", date(2026, 12, 3))

    done = book_approved(app, gateway, cases=[case_id], live=always_live, today=december)

    assert (done.unclear, done.booked, gateway.sent) == (1, 0, 0)
    assert attempts(app, case_id) == []
    found = open_exception_of(app, case_id)
    assert found.reason is ExceptionReason.BOOKING_ERROR
    assert facts_of(app, found.id)["problem"] == "found_other_amount_before_sending"
    assert "ARGUS sent nothing" in found.detail

    # Benjamin corrects the amount in DATEV and carries on: taken as booked, still not sent.
    gateway.by_hand = []
    gateway.book_by_hand(vendor, number, "119.00", date(2026, 12, 3))
    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, found.id, Outcome.FIXED_IN_DATEV, resolution="Amount corrected")
    again = book_approved(app, gateway, cases=[case_id], live=always_live, today=december)
    assert (again.booked, again.found_before_sending, gateway.sent) == (1, 1, 0)
    assert case_of(app, case_id).status is CaseStatus.BOOKED


@pytest.mark.req("IN-10")
def test_an_invoice_in_datev_before_argus_sends_is_linked_not_booked_again(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """Code review of PR 226, path 1, against the fake DATEV itself: the invoice was booked in
    DATEV before ARGUS sent it (for example during shadow mode). It ends in Booked with exactly
    one booking in DATEV, and no refusal on the way."""
    case_id = approved_case(app, vendor, store)
    datev.submit_booking(
        Booking(
            case_id="by-hand",
            account=int(vendor),
            contra_account=4930,
            tax_key="9",
            document_date=date(2026, 11, 2),
            document_number=number_of(app, case_id),
            net=Decimal("100.00"),
            vat=Decimal("19.00"),
            gross=Decimal("119.00"),
            voucher_link="argus-document:sha256:by-hand",
        )
    )

    done = book_approved(app, datev, cases=[case_id], live=always_live, today=december)

    assert (done.booked, done.found_before_sending, done.refused) == (1, 1, 0)
    assert len(bookings(fake)) == 1
    assert case_of(app, case_id).status is CaseStatus.BOOKED
    assert [a.outcome for a in attempts(app, case_id)] == ["booked"]


@pytest.mark.req("IN-10", "EX-01")
def test_a_corrected_amount_after_a_lost_answer_is_linked_not_booked_again(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """Code review of PR 226, path 2: the answer got lost and DATEV holds the number with
    another amount. Benjamin corrects the amount in DATEV and carries on: ARGUS looks first and
    links the booking, it sends nothing."""
    case_id = approved_case(app, vendor, store)
    gateway = BookedByHand(datev)
    number = number_of(app, case_id)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, case_id)
    gateway.book_by_hand(vendor, number, "11.90", date(2026, 11, 2))
    assert book_approved(app, gateway, cases=[case_id], live=always_live, today=december).unclear
    found = open_exception_of(app, case_id)
    assert "never booked twice" in found.detail

    gateway.by_hand = []
    gateway.book_by_hand(vendor, number, "119.00", date(2026, 11, 2))
    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, found.id, Outcome.FIXED_IN_DATEV, resolution="Amount corrected")
    done = book_approved(app, gateway, cases=[case_id], live=always_live, today=december)

    assert (done.booked, done.found_before_sending, gateway.sent) == (1, 1, 0)
    assert bookings(fake) == []
    assert case_of(app, case_id).status is CaseStatus.BOOKED
    assert [a.outcome for a in attempts(app, case_id)] == ["unclear", "booked"]


@pytest.mark.req("IN-10", "EX-01")
def test_a_payment_under_the_same_number_and_amount_is_not_taken_for_the_booking(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """Compliance re-check of PR 226: a manual payment on the bank account (1200) carries the
    invoice number and amount. It is not this invoice's booking on G/L account 4930, so ARGUS
    does not mark the case booked; a person checks, and nothing is sent."""
    case_id = approved_case(app, vendor, store)
    gateway = BookedByHand(datev)
    gateway.book_by_hand(vendor, number_of(app, case_id), "119.00", date(2026, 12, 3), 1200)

    done = book_approved(app, gateway, cases=[case_id], live=always_live, today=december)

    assert (done.booked, done.unclear, gateway.sent) == (0, 1, 0)
    assert attempts(app, case_id) == []
    found = open_exception_of(app, case_id)
    assert "may also be a payment" in found.detail


@pytest.mark.req("IN-10", "EX-01")
def test_after_a_lost_answer_a_payment_under_the_same_number_is_not_taken_for_the_booking(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """Code review and compliance re-check of PR 226: the lookup after a lost answer also
    needs the G/L account. A payment on the bank account (1200) with the invoice's number and
    amount is not this booking: a person checks, and nothing is sent."""
    case_id = approved_case(app, vendor, store)
    gateway = BookedByHand(datev)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, case_id)
    gateway.book_by_hand(vendor, number_of(app, case_id), "119.00", date(2026, 11, 2), 1200)

    done = book_approved(app, gateway, cases=[case_id], live=always_live, today=december)

    assert (done.booked, done.unclear, gateway.sent) == (0, 1, 0)
    assert case_of(app, case_id).status is CaseStatus.EXCEPTION
    assert [a.outcome for a in attempts(app, case_id)] == ["unclear"]
    assert "may also be a payment" in open_exception_of(app, case_id).detail


@pytest.mark.req("IN-10", "EX-01")
def test_after_a_lost_answer_another_gl_account_is_not_taken_for_the_booking(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """Same number and amount, but on another G/L account than ARGUS sent (4980, not 4930)."""
    case_id = approved_case(app, vendor, store)
    gateway = BookedByHand(datev)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, case_id)
    gateway.book_by_hand(vendor, number_of(app, case_id), "119.00", date(2026, 11, 2), 4980)

    done = book_approved(app, gateway, cases=[case_id], live=always_live, today=december)

    assert (done.booked, done.unclear, gateway.sent) == (0, 1, 0)
    assert case_of(app, case_id).status is CaseStatus.EXCEPTION
    assert "G/L account" in open_exception_of(app, case_id).detail


@pytest.mark.req("IN-10")
def test_when_datev_cannot_be_asked_first_nothing_is_sent(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = approved_case(app, vendor, store)
    gateway = BookedByHand(datev)
    gateway.unreachable = True

    done = book_approved(app, gateway, cases=[case_id], live=always_live, today=december)

    assert (done.failed, done.booked, gateway.sent) == (1, 0, 0)
    assert attempts(app, case_id) == []
    assert case_of(app, case_id).status is CaseStatus.APPROVED


def test_a_found_record_must_be_booked_and_found_by_lookup(
    app: Engine, vendor: str, store: Any
) -> None:
    """The database refuses a "found before sending" row that is not a finished booking."""
    case_id = approved_case(app, vendor, store)
    with (
        pytest.raises(CaseRuleBroken, match="already holds"),
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        _open_attempt(db, case_id, found_before_sending=True)


# ------------------------------------------------------------------------ the voucher


@pytest.mark.req("BK-03")
def test_without_a_stored_invoice_nothing_is_booked(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str
) -> None:
    case_id = approved_case(app, vendor, None)  # read, but no file was stored

    done = book_approved(app, datev, cases=[case_id], live=always_live)

    assert (done.stopped, done.booked) == (1, 0)
    assert bookings(fake) == []
    assert attempts(app, case_id) == []
    found = open_exception_of(app, case_id)
    assert found.reason is ExceptionReason.BOOKING_ERROR
    assert "voucher" in found.detail
    assert facts_of(app, found.id)["problem"] == "no_voucher_link"


@pytest.mark.req("BK-03")
def test_the_gateway_refuses_a_vendor_booking_without_a_voucher(
    fake: TestClient, datev: DatevConnectGateway
) -> None:
    booking = Booking(
        case_id="1",
        account=70001,
        contra_account=4930,
        tax_key="9",
        document_date=date(2026, 11, 2),
        document_number="RE-NO-VOUCHER",
        net=Decimal("100.00"),
        vat=Decimal("19.00"),
        gross=Decimal("119.00"),
    )
    with pytest.raises(BookingRejected) as refused:
        datev.submit_booking(booking)
    assert refused.value.reason is RejectionReason.NO_VOUCHER_LINK
    assert bookings(fake) == []


@pytest.mark.req("BK-03")
def test_an_invoice_in_the_email_text_links_the_stored_email(
    app: Engine, vendor: str, store: MemoryDocumentStore
) -> None:
    case_id = new_case(app, vendor, store, in_text=True)
    with app.connect() as connection:
        link = voucher_link(connection, case_id)
        sha: str = connection.execute(
            text(
                "select d.sha256 from invoice_case c join stored_document d"
                " on d.email_id = c.source_email_id and d.kind = 'email' where c.id = :id"
            ),
            {"id": case_id},
        ).scalar_one()
    assert link == f"{VOUCHER_PREFIX}{sha}"


# ------------------------------------------------------------------ the blank tax key


def person_case(
    app: Engine, vendor: str, store: MemoryDocumentStore, *, confirmed: bool
) -> tuple[int, int]:
    """A case whose blank tax key a person entered, approved. Returns case and proposal."""
    case_id = new_case(app, vendor, store, tax_key=None, net="119.00", vat="0.00")
    with unit_of_work(app, BENJAMIN) as db:
        proposal_id = store_entered(
            db,
            case_id,
            vendor,
            EnteredAccount("4210", "", "Rent, no VAT", no_tax_key_confirmed=confirmed),
            EnteredBy(BENJAMIN, "Benjamin Test"),
            Chart.SKR03,
        )
    approve(app, case_id)
    return case_id, proposal_id


@pytest.mark.req("PR-04")
def test_a_blank_tax_key_a_person_confirmed_is_booked(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id, _ = person_case(app, vendor, store, confirmed=True)

    assert book_approved(app, datev, cases=[case_id], live=always_live).booked == 1

    [record] = bookings(fake)
    assert (record["contra_account_number"], record["tax_key"]) == (4210, "")


@pytest.mark.req("PR-04", "EX-01")
def test_a_blank_tax_key_nobody_confirmed_goes_to_a_person_first(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id, proposal_id = person_case(app, vendor, store, confirmed=False)

    done = book_approved(app, datev, cases=[case_id], live=always_live)

    assert (done.stopped, done.booked) == (1, 0)
    assert bookings(fake) == []
    found = open_exception_of(app, case_id)
    assert found.reason is ExceptionReason.TAX_KEY_UNCONFIRMED
    assert "did not confirm" in found.detail
    assert facts_of(app, found.id)["proposal_id"] == proposal_id
    # The database refuses it too, never a silent default.
    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(
            db,
            found.id,
            Outcome.REJECTED,
            resolution="Needs a tax key",
            case_to=CaseStatus.CLOSED,
            closed_reason=ClosedReason.REJECTED,
        )
    # (rejected above only to check the endings; a new case shows the confirmation path)
    case_id, proposal_id = person_case(app, vendor, store, confirmed=False)
    with (
        pytest.raises(CaseRuleBroken, match="blank tax key nobody confirmed"),
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        _open_attempt(db, case_id)
    book_approved(app, datev, cases=[case_id], live=always_live)
    found = open_exception_of(app, case_id)
    assert choices_for(found.reason, CaseKind.INCOMING_INVOICE, CaseStatus.APPROVED, 0)[0] == (
        NO_TAX_KEY_IS_RIGHT
    )
    with (
        pytest.raises(CaseRuleBroken, match="accepted_with_comment or rejected"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        resolve_exception(db, found.id, Outcome.FIXED_IN_DATEV, resolution="fixed")

    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, found.id, Outcome.ACCEPTED_WITH_COMMENT, resolution="Rent has no VAT")
    assert book_approved(app, datev, cases=[case_id], live=always_live).booked == 1
    [record] = bookings(fake)
    assert record["tax_key"] == ""


@pytest.mark.req("PR-04")
def test_a_blank_tax_key_from_the_booking_history_is_booked_as_it_is(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = approved_case(app, vendor, store, tax_key="", net="119.00", vat="0.00")

    assert book_approved(app, datev, cases=[case_id], live=always_live).booked == 1

    [record] = bookings(fake)
    assert record["tax_key"] == ""


def test_a_tick_without_a_blank_tax_key_is_refused(app: Engine, vendor: str) -> None:
    case_id = new_case(app, vendor, None, tax_key=None)
    with pytest.raises(CaseRuleBroken), unit_of_work(app, BENJAMIN) as db:
        store_entered(
            db,
            case_id,
            vendor,
            EnteredAccount("4930", "9", "Office supplies", no_tax_key_confirmed=True),
            EnteredBy(BENJAMIN, "Benjamin Test"),
            Chart.SKR03,
        )


# ------------------------------------------------------------ data it cannot book


def test_amounts_that_do_not_add_up_are_not_booked(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = approved_case(app, vendor, store, net="100.00", vat="20.00")

    done = book_approved(app, datev, cases=[case_id], live=always_live)

    assert done.stopped == 1
    assert bookings(fake) == []
    found = open_exception_of(app, case_id)
    assert "is not the gross amount" in found.detail


# ------------------------------------------------------------------- credit notes (#45)


def credit_note(
    app: Engine, vendor: str, store: MemoryDocumentStore | None, *, sign: int = -1, **kw: Any
) -> int:
    """An approved EUR credit note of the vendor over EUR 119.00, its amounts below zero as the
    case carries them (or above zero, as some documents show them)."""
    return approved_case(
        app,
        vendor,
        store,
        kind=CaseKind.INCOMING_CREDIT_NOTE,
        gross=sign * 11900,
        net="-100.00" if sign < 0 else "100.00",
        vat="-19.00" if sign < 0 else "19.00",
        **kw,
    )


@pytest.mark.req("BK-05", "BK-03")
def test_an_approved_credit_note_is_booked_as_a_credit_note_on_its_vendor_account(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = credit_note(app, vendor, store)

    done = book_approved(app, datev, cases=[case_id], live=always_live)

    assert (done.booked, done.waiting, done.failed) == (1, 0, 0)
    [record] = bookings(fake)
    assert record["account_number"] == int(vendor)
    assert (record["contra_account_number"], record["tax_key"]) == (4930, "9")
    assert record["document_field1"] == number_of(app, case_id)
    assert record["date"] == "2026-11-02"
    # DATEV takes the amounts above zero; the debit side of the vendor account marks the
    # credit note, the way an invoice is marked by the credit side ("H").
    assert record["debit_credit_identifier"] == "S"
    assert (record["net_amount"], record["tax_amount"], record["amount"]) == (
        "100.00",
        "19.00",
        "119.00",
    )
    assert record["document_link"].startswith(VOUCHER_PREFIX)
    # DATEV lists it below zero on the vendor account.
    [posting] = [
        p
        for p in datev.list_postings(int(vendor), date(2026, 11, 2), date(2026, 11, 2))
        if p.document_number == record["document_field1"]
    ]
    assert posting.gross == Decimal("-119.00")
    # BK-07: the reference is on the case, which now waits in the payment pool.
    case = case_of(app, case_id)
    assert case.status is CaseStatus.BOOKED
    [attempt] = attempts(app, case_id)
    assert (attempt.outcome, attempt.reference) == ("booked", case.datev_booking_ref)
    # The attempt keeps the case's own sign.
    assert (attempt.net_minor, attempt.vat_minor, attempt.gross_minor) == (-10000, -1900, -11900)
    assert [kind for kind, _ in events(app, case_id)] == ["datev_booking_sent", "booked_in_datev"]


@pytest.mark.req("BK-05")
def test_a_credit_note_shown_above_zero_is_still_booked_as_a_credit_note(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = credit_note(app, vendor, store, sign=1)

    done = book_approved(app, datev, cases=[case_id], live=always_live)

    assert done.booked == 1
    [record] = bookings(fake)
    assert (record["debit_credit_identifier"], record["amount"]) == ("S", "119.00")
    [attempt] = attempts(app, case_id)
    assert attempt.gross_minor == 11900  # as the case carries it
    assert case_of(app, case_id).status is CaseStatus.BOOKED


@pytest.mark.req("BK-05")
def test_a_credit_note_whose_net_and_vat_disagree_in_sign_is_not_booked(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = approved_case(
        app,
        vendor,
        store,
        kind=CaseKind.INCOMING_CREDIT_NOTE,
        gross=-8100,
        net="-100.00",
        vat="19.00",
    )

    done = book_approved(app, datev, cases=[case_id], live=always_live)

    assert (done.stopped, done.booked) == (1, 0)
    assert bookings(fake) == []
    found = open_exception_of(app, case_id)
    assert found.detail.startswith("ARGUS cannot book this credit note:")
    assert "is not the gross amount" in found.detail


@pytest.mark.req("BK-05", "IN-10")
def test_a_credit_note_already_in_datev_is_recorded_as_found_and_not_sent(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = credit_note(app, vendor, store)
    gateway = BookedByHand(datev)
    gateway.book_by_hand(vendor, number_of(app, case_id), "-119.00", date(2026, 11, 2))

    done = book_approved(app, gateway, cases=[case_id], live=always_live, today=december)

    assert (done.booked, done.found_before_sending, gateway.sent) == (1, 1, 0)
    assert bookings(fake) == []
    case = case_of(app, case_id)
    assert case.status is CaseStatus.BOOKED
    assert case.datev_booking_ref == f"found:20260101:{vendor}:{case.document_number}"
    [held] = attempts(app, case_id)
    assert (held.outcome, held.found_before_sending, held.gross_minor) == ("booked", True, -11900)
    assert [k for k, _ in events(app, case_id)] == ["booked_in_datev"]


@pytest.mark.req("BK-05", "IN-10", "EX-01")
@pytest.mark.parametrize("held", ["-11.90", "119.00"])
def test_a_credit_note_number_in_datev_with_another_amount_goes_to_a_person(
    app: Engine,
    fake: TestClient,
    datev: DatevConnectGateway,
    vendor: str,
    store: Any,
    held: str,
) -> None:
    """Another amount, or the same amount above zero (an invoice, not a credit note): nothing
    is sent, a person checks in DATEV."""
    case_id = credit_note(app, vendor, store)
    gateway = BookedByHand(datev)
    gateway.book_by_hand(vendor, number_of(app, case_id), held, date(2026, 11, 2))

    done = book_approved(app, gateway, cases=[case_id], live=always_live, today=december)

    assert (done.unclear, done.booked, gateway.sent) == (1, 0, 0)
    assert attempts(app, case_id) == []
    found = open_exception_of(app, case_id)
    assert facts_of(app, found.id)["problem"] == "found_other_amount_before_sending"
    assert "DATEV already holds credit note number" in found.detail
    assert "If this credit note was booked by hand" in found.detail
    assert "Reject the credit note only if it must never count" in found.detail
    assert "invoice" not in found.detail


@pytest.mark.req("BK-05", "IN-10")
def test_a_lost_answer_for_a_credit_note_is_looked_up_and_not_sent_again(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = credit_note(app, vendor, store)
    losing = LosesTheAnswer(datev, booked=True)

    done = book_approved(app, losing, cases=[case_id], live=always_live)
    book_approved(app, losing, cases=[case_id], live=always_live)

    assert (done.booked, done.found_by_lookup, done.unclear) == (1, 1, 0)
    assert losing.sent == 1
    assert len(bookings(fake)) == 1
    case = case_of(app, case_id)
    assert case.status is CaseStatus.BOOKED
    assert case.datev_booking_ref == f"found:20260101:{vendor}:{case.document_number}"


@pytest.mark.req("BK-05", "IN-10")
def test_a_lost_answer_for_a_credit_note_datev_does_not_hold_is_sent_once_after_a_check(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = credit_note(app, vendor, store)

    first = book_approved(
        app, LosesTheAnswer(datev, booked=False), cases=[case_id], live=always_live
    )
    late = book_approved(
        app, datev, cases=[case_id], live=always_live, now=lambda: after_a_working_day(app, case_id)
    )

    assert (first.waiting_for_datev, late.not_found) == (1, 1)
    found = open_exception_of(app, case_id)
    assert found.reason is ExceptionReason.BOOKING_NOT_FOUND
    assert "Check in DATEV whether credit note number" in found.detail
    assert REJECT_ONLY_CREDIT_NOTE in found.detail
    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, found.id, Outcome.RETRIED, resolution="Not in DATEV, checked")
    assert book_approved(app, datev, cases=[case_id], live=always_live).booked == 1
    [record] = bookings(fake)
    assert record["debit_credit_identifier"] == "S"
    assert [a.outcome for a in attempts(app, case_id)] == ["unclear", "booked"]


@pytest.mark.req("BK-05", "IN-10", "EX-01")
def test_a_lost_answer_for_a_credit_note_with_another_amount_in_datev_goes_to_a_person(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = credit_note(app, vendor, store)
    gateway = BookedByHand(datev)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, case_id)
    gateway.book_by_hand(vendor, number_of(app, case_id), "119.00", date(2026, 11, 2))

    done = book_approved(app, gateway, cases=[case_id], live=always_live, today=december)

    assert (done.unclear, done.booked, gateway.sent) == (1, 0, 0)
    found = open_exception_of(app, case_id)
    assert found.detail.startswith("ARGUS sent this credit note to DATEV")
    assert "EUR 119.00" in found.detail
    assert "invoice" not in found.detail


@pytest.mark.req("BK-05", "EX-01")
def test_a_refused_credit_note_says_credit_note(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = credit_note(app, vendor, store)
    fake.put("/_fake/closed-until", json={"date": "2026-11-30"})

    done = book_approved(app, datev, cases=[case_id], live=always_live)

    assert done.refused == 1
    found = open_exception_of(app, case_id)
    assert "the period of the credit note date 02.11.2026 is closed" in found.detail
    assert "a credit note booked by hand" in found.detail


def test_nothing_is_sent_for_a_credit_note_in_shadow_mode(
    app: Engine,
    owner: Engine,
    fake: TestClient,
    datev: DatevConnectGateway,
    vendor: str,
    store: Any,
) -> None:
    case_id = credit_note(app, vendor, store)
    set_mode(owner, IntakeMode.SHADOW)

    book_approved(app, datev, cases=[case_id])  # the database says shadow, the default

    assert bookings(fake) == []
    assert attempts(app, case_id) == []
    assert case_of(app, case_id).status is CaseStatus.APPROVED


# ---------------------------------------------- a booked credit note in the payment run


def _runs_of_this_file() -> Iterator[PaymentRunDate]:
    # Far ahead of the runs other test files build, so no two tests build the same run.
    year, month = 2045, 1
    while True:
        yield from runs_in_month(year, month)
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


_RUNS = _runs_of_this_file()


def next_run(app: Engine) -> BuiltRun:
    run = next(_RUNS)
    built = build_due_run(app, run.handover)
    assert built is not None
    return built


def why_in(built: BuiltRun, case_id: int) -> str:
    for d in built.taken:
        if d.case_id == case_id and d.taken is not None:
            return f"taken:{d.taken.value}"
    for d in built.left_out:
        if d.case_id == case_id and d.left_out is not None:
            return f"left:{d.left_out.value}"
    raise AssertionError(f"case {case_id} is not in the run")


@pytest.mark.req("BK-05", "PY-07")
def test_a_booked_credit_note_goes_into_the_next_run_with_an_invoice_of_its_vendor(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """End to end: approve, book in DATEV, build the run (the netting itself is #48)."""
    invoice = approved_case(app, vendor, store)
    note = credit_note(app, vendor, store)

    done = book_approved(app, datev, cases=[invoice, note], live=always_live)
    assert done.booked == 2
    built = next_run(app)

    assert why_in(built, invoice) == "taken:overdue"
    assert why_in(built, note) == "taken:credit_note"
    assert case_of(app, note).status is CaseStatus.IN_PAYMENT_RUN
    with app.connect() as connection:
        trail = case_trail(connection, note)
    assert trail is not None
    said = [step.what for step in trail.steps]
    assert any(s.startswith("ARGUS sent the booking of credit note ") for s in said), said
    assert any(s.startswith("ARGUS took the credit note into the ") for s in said), said


@pytest.mark.req("BK-05", "PY-07")
def test_a_booked_credit_note_with_no_invoice_of_its_vendor_in_the_run_stays_in_the_pool(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    note = credit_note(app, vendor, store)
    assert book_approved(app, datev, cases=[note], live=always_live).booked == 1

    built = next_run(app)

    assert why_in(built, note) == "left:waits_for_invoice"
    assert case_of(app, note).status is CaseStatus.BOOKED
    with app.connect() as connection:
        paid: int = connection.execute(
            text("select count(*) from payment_run_item where case_id = :id"), {"id": note}
        ).scalar_one()
    assert paid == 0


# -------------------------------------------------------------- another currency (#44)


class Rates:
    """A made up Wise: EUR for one unit of each currency, with the time asked (Wise answers with
    the rate of that minute), or a failure, as when Wise is down or does not know a currency."""

    def __init__(self, per_unit: dict[str, str] | None = None, *, fail: bool = False) -> None:
        self.per_unit = per_unit or {}
        self.fail = fail
        self.asked: list[tuple[str, str, str | None]] = []

    def get_rate(self, source: str, target: str, at: str | None = None) -> dict[str, Any]:
        self.asked.append((source, target, at))
        if self.fail or source not in self.per_unit:
            raise RuntimeError("Wise gave no rate")
        return {
            "rate": float(self.per_unit[source]),
            "source": source,
            "target": target,
            "time": f"{at}+0000",
        }


def usd_case(app: Engine, vendor: str, store: Any, **kw: Any) -> int:
    return approved_case(app, vendor, store, currency="USD", **kw)


def approval_amounts(app: Engine, case_id: int) -> list[tuple[Any, ...]]:
    with app.connect() as connection:
        return [
            tuple(r)
            for r in connection.execute(
                text(
                    "select m.decision_id, m.rate, m.rate_time from approval_amount m"
                    " join approval_decision d on d.id = m.decision_id where d.case_id = :id"
                    " order by m.decision_id"
                ),
                {"id": case_id},
            )
        ]


def a_day_later(app: Engine, case_id: int) -> datetime:
    """Two working days after the case became Approved: past the day the rate may be late."""
    with app.connect() as connection:
        approved_at: datetime = connection.execute(
            text(
                "select max(occurred_at) from audit_event where case_id = :id"
                " and event_type = 'status_changed' and to_status = 'approved'"
            ),
            {"id": case_id},
        ).scalar_one()
    return datetime.combine(
        add_working_days(approved_at, 2), approved_at.astimezone(BERLIN).time(), tzinfo=BERLIN
    )


@pytest.mark.req("BK-04", "AR-05")
def test_an_invoice_in_usd_is_booked_in_eur_at_the_wise_rate_of_now(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = usd_case(app, vendor, store)
    approved_at = approval_amounts(app, case_id)
    rates = Rates({"USD": "0.92"})
    before = datetime.now(UTC)

    done = book_approved(app, datev, cases=[case_id], live=always_live, rates=rates)

    assert (done.booked, done.waiting, done.failed) == (1, 0, 0)
    [(source, target, at)] = rates.asked
    assert (source, target) == ("USD", "EUR")
    assert at is not None and datetime.fromisoformat(f"{at}+00:00") >= before.replace(microsecond=0)
    [record] = bookings(fake)
    assert (record["net_amount"], record["tax_amount"], record["amount"]) == (
        "92.00",
        "17.48",
        "109.48",
    )
    assert record["debit_credit_identifier"] == "H"
    [attempt] = attempts(app, case_id)
    assert (attempt.net_minor, attempt.vat_minor, attempt.gross_minor) == (9200, 1748, 10948)
    assert (
        attempt.original_currency,
        attempt.original_net_minor,
        attempt.original_vat_minor,
        attempt.original_gross_minor,
        attempt.wise_rate,
    ) == ("USD", 10000, 1900, 11900, Decimal("0.92"))
    assert attempt.wise_rate_time >= before.replace(microsecond=0)
    assert case_of(app, case_id).status is CaseStatus.BOOKED
    # The trail shows the conversion; the approval amount of #39 is untouched.
    sent = events(app, case_id)[0][1]
    assert (sent["original_currency"], sent["original_gross_minor"], sent["wise_rate"]) == (
        "USD",
        11900,
        0.92,
    )
    with app.connect() as connection:
        trail = case_trail(connection, case_id)
    assert trail is not None
    steps = [step.what for step in trail.steps]
    assert any("EUR 109.48 converted from USD 119.00 at the Wise rate 0.92" in t for t in steps)
    assert approval_amounts(app, case_id) == approved_at
    assert approved_at and approved_at[0][1] == Decimal("1.10")


@pytest.mark.req("BK-04")
def test_amounts_rounding_down_and_up_are_booked_as_the_database_converts_them(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    down = usd_case(app, vendor, store, gross=12345, net="103.74", vat="19.71")
    up = approved_case(app, vendor, store, currency="GBP", gross=10050, net="84.45", vat="16.05")

    done = book_approved(
        app,
        datev,
        cases=[down, up],
        live=always_live,
        rates=Rates({"USD": "0.8333", "GBP": "1.1115"}),
    )

    assert (done.booked, done.failed) == (2, 0)
    [first] = attempts(app, down)
    [second] = attempts(app, up)
    # 12345 * 0.8333 = 10287.0885 and 1971 * 0.8333 = 1642.4343: both down.
    assert (first.gross_minor, first.vat_minor, first.net_minor) == (10287, 1642, 8645)
    # 10050 * 1.1115 = 11170.575 and 1605 * 1.1115 = 1783.9575: both up.
    assert (second.gross_minor, second.vat_minor, second.net_minor) == (11171, 1784, 9387)
    assert [r["amount"] for r in bookings(fake)] == ["102.87", "111.71"]


def _converted_attempt(
    db: Connection, case_id: int, *, gross: int, vat: int, rate: str, hours_ago: int = 0
) -> None:
    """Start an attempt for a USD case of 119.00 as the job would, with the given EUR amounts."""
    db.execute(
        text(
            """
            insert into datev_booking (case_id, proposal_id, decision_id, vendor_account,
                                       gl_account, tax_key, document_number, document_date,
                                       net_minor, vat_minor, gross_minor, due_date, voucher_link,
                                       original_currency, original_net_minor,
                                       original_vat_minor, original_gross_minor, wise_rate,
                                       wise_rate_time)
            select c.id, p.id, d.id, c.partner_account, p.gl_account, p.tax_key,
                   c.document_number, date '2026-11-02', :gross - :vat, :vat, :gross,
                   date '2026-12-02', 'argus-document:sha256:test',
                   'USD', 10000, 1900, c.gross_minor, cast(:rate as numeric),
                   now() - make_interval(hours => :hours_ago)
            from invoice_case c
            join lateral (select * from account_proposal where case_id = c.id
                          order by id desc limit 1) p on true
            join lateral (select * from approval_decision where case_id = c.id
                          and decision = 'approved' order by id desc limit 1) d on true
            where c.id = :id
            """
        ),
        {"id": case_id, "gross": gross, "vat": vat, "rate": rate, "hours_ago": hours_ago},
    )


@pytest.mark.req("BK-04", "NF-01")
def test_the_database_refuses_a_conversion_that_breaks_the_rules(
    app: Engine, vendor: str, store: Any
) -> None:
    usd = usd_case(app, vendor, store)
    eur = approved_case(app, vendor, store)
    wrong: list[tuple[int, dict[str, Any], str]] = [
        # One cent off the rounded gross or VAT.
        (usd, {"gross": 10947, "vat": 1748, "rate": "0.92"}, "datev_booking_converted"),
        (usd, {"gross": 10948, "vat": 1747, "rate": "0.92"}, "datev_booking_converted"),
        # A rate from yesterday, as at the first approval, is no rate of the booking.
        (
            usd,
            {"gross": 10948, "vat": 1748, "rate": "0.92", "hours_ago": 2},
            "time of booking",
        ),
        # A case in EUR is booked as it is.
        (eur, {"gross": 10948, "vat": 1748, "rate": "0.92"}, "without a conversion"),
    ]
    for case_id, values, words in wrong:
        with pytest.raises(CaseRuleBroken, match=words), unit_of_work(app, BOOKING_ACTOR) as db:
            _converted_attempt(db, case_id, **values)
    # And a case in another currency never without one.
    with (
        pytest.raises(CaseRuleBroken, match="converted from USD"),
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        _open_attempt(db, usd)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _converted_attempt(db, usd, gross=10948, vat=1748, rate="0.92")


class LosesTheAnswerAndCannotLook(LosesTheAnswer):
    """DATEV books it, the answer gets lost, and DATEV cannot be asked right after either."""

    def list_postings(self, account: int, start: date, end: date) -> list[Posting]:
        if self.sent:
            raise DatevUnavailable("DATEV is busy")
        return self.real.list_postings(account, start, end)


@pytest.mark.req("BK-04", "IN-10")
def test_after_a_lost_answer_the_stored_eur_amount_is_looked_up_not_a_new_rate(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = usd_case(app, vendor, store)
    losing = LosesTheAnswerAndCannotLook(datev, booked=True)
    first = book_approved(
        app, losing, cases=[case_id], live=always_live, rates=Rates({"USD": "0.92"})
    )
    # The failed lookup is recorded and counts for the hourly limit (#245).
    assert (first.booked, first.unreachable, first.waiting_for_datev) == (0, 1, 1)
    [open_attempt] = attempts(app, case_id)
    assert open_attempt.outcome is None

    newer = Rates({"USD": "0.95"})
    second = book_approved(
        app,
        datev,
        cases=[case_id],
        live=always_live,
        rates=newer,
        now=lambda: after_a_working_day(app, case_id, minutes=-1),  # the next look, in the day
    )

    assert (second.booked, second.found_by_lookup) == (1, 1)
    assert newer.asked == []  # an open attempt is looked up, never converted again
    assert len(bookings(fake)) == 1
    [attempt] = attempts(app, case_id)
    assert (attempt.outcome, attempt.found_by_lookup, attempt.gross_minor) == (
        "booked",
        True,
        10948,
    )
    assert case_of(app, case_id).status is CaseStatus.BOOKED


@pytest.mark.req("BK-04", "IN-10")
def test_a_usd_invoice_booked_by_hand_at_the_same_eur_amount_is_found_before_sending(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = usd_case(app, vendor, store)
    datev.submit_booking(
        Booking(
            case_id=str(case_id),
            account=int(vendor),
            contra_account=4930,
            tax_key="9",
            document_date=date(2026, 11, 2),
            document_number=number_of(app, case_id),
            net=Decimal("92.00"),
            vat=Decimal("17.48"),
            gross=Decimal("109.48"),
            voucher_link="argus-document:sha256:test",
        )
    )

    done = book_approved(
        app, datev, cases=[case_id], live=always_live, rates=Rates({"USD": "0.92"})
    )

    assert (done.booked, done.found_before_sending) == (1, 1)
    assert len(bookings(fake)) == 1
    [attempt] = attempts(app, case_id)
    assert (attempt.found_before_sending, attempt.original_gross_minor) == (True, 11900)
    [(kind, details)] = events(app, case_id)
    assert (kind, details["original_currency"]) == ("booked_in_datev", "USD")


@pytest.mark.req("BK-04", "EX-01", "EX-03")
def test_without_a_wise_rate_nothing_is_sent_and_after_a_working_day_a_person_sees_it(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = usd_case(app, vendor, store)
    down = Rates(fail=True)

    soon = book_approved(app, datev, cases=[case_id], live=always_live, rates=down)
    no_wise = book_approved(app, datev, cases=[case_id], live=always_live)

    assert (soon.waiting, soon.booked, soon.rate_flagged, soon.failed) == (1, 0, 0, 0)
    assert (no_wise.waiting, no_wise.rate_flagged) == (1, 0)
    assert case_of(app, case_id).status is CaseStatus.APPROVED
    assert attempts(app, case_id) == []

    later = a_day_later(app, case_id)
    flagged = book_approved(
        app, datev, cases=[case_id], live=always_live, rates=down, now=lambda: later
    )
    again = book_approved(
        app, datev, cases=[case_id], live=always_live, rates=down, now=lambda: later
    )

    assert (flagged.waiting, flagged.rate_flagged) == (1, 1)
    assert (again.waiting, again.rate_flagged, again.failed) == (1, 0, 0)
    found = open_exception_of(app, case_id)
    assert found.reason is ExceptionReason.WISE_RATE_MISSING
    assert "could not read the Wise rate for this invoice in USD" in found.detail
    assert "books it by itself once it has the rate" in found.detail
    assert set(facts_of(app, found.id)) == {"currency", "approved_on"}
    assert case_of(app, case_id).status is CaseStatus.EXCEPTION
    assert bookings(fake) == []
    # A person can only reject it: carrying on would not bring the rate (#211).
    assert [
        c.outcome
        for c in choices_for(found.reason, CaseKind.INCOMING_INVOICE, CaseStatus.APPROVED, 0)
    ] == [Outcome.REJECTED]

    back = book_approved(
        app, datev, cases=[case_id], live=always_live, rates=Rates({"USD": "0.92"})
    )

    assert (back.rate_unflagged, back.booked, back.failed) == (1, 1, 0)
    assert not [x for x in list_exceptions(app) if x.case_id == case_id]
    assert case_of(app, case_id).status is CaseStatus.BOOKED
    [record] = bookings(fake)
    assert record["amount"] == "109.48"


@pytest.mark.req("BK-04", "EX-01")
def test_a_missing_rate_exception_waits_for_a_rate_and_another_exception(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """Only ARGUS's own exception ends when the rate comes; a second one still holds the case."""
    case_id = usd_case(app, vendor, store)
    later = a_day_later(app, case_id)
    book_approved(
        app, datev, cases=[case_id], live=always_live, rates=Rates(fail=True), now=lambda: later
    )
    with unit_of_work(app, BENJAMIN) as db:
        other = open_exception(
            db, ExceptionReason.BOOKING_ERROR, "Held for a test", case_id=case_id
        )

    back = book_approved(
        app, datev, cases=[case_id], live=always_live, rates=Rates({"USD": "0.92"})
    )

    assert (back.rate_unflagged, back.booked) == (1, 0)
    assert bookings(fake) == []
    assert open_exception_of(app, case_id).id == other
    assert case_of(app, case_id).status is CaseStatus.EXCEPTION


@pytest.mark.req("EX-01", "NF-01")
def test_only_argus_opens_and_ends_a_missing_rate_exception_for_booking(
    app: Engine, vendor: str, store: Any
) -> None:
    eur = approved_case(app, vendor, store)
    with pytest.raises(CaseRuleBroken), unit_of_work(app, BOOKING_ACTOR) as db:
        open_exception(db, ExceptionReason.WISE_RATE_MISSING, "No rate", case_id=eur)
    usd = usd_case(app, vendor, store)
    for actor in (BENJAMIN, INTAKE):
        with pytest.raises(CaseRuleBroken), unit_of_work(app, actor) as db:
            open_exception(db, ExceptionReason.WISE_RATE_MISSING, "No rate", case_id=usd)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        exception_id = open_exception(db, ExceptionReason.WISE_RATE_MISSING, "No rate", case_id=usd)
    # The approval job ends only its own kind, a case waiting for approval.
    with (
        pytest.raises(CaseRuleBroken, match="only once the Wise rate is stored"),
        unit_of_work(app, Actor.system("approval-request")) as db,
    ):
        resolve_exception(db, exception_id, Outcome.RETRIED, resolution="Rate read")
    with pytest.raises(CaseRuleBroken), unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, exception_id, Outcome.RETRIED, resolution="Wise works again")
    with unit_of_work(app, BOOKING_ACTOR) as db:
        resolve_exception(db, exception_id, Outcome.RETRIED, resolution="Rate read")
    assert case_of(app, usd).status is CaseStatus.APPROVED


@pytest.mark.req("BK-04", "BK-05")
def test_a_credit_note_in_usd_is_booked_in_eur_as_a_credit_note(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = credit_note(app, vendor, store, currency="USD")

    done = book_approved(
        app, datev, cases=[case_id], live=always_live, rates=Rates({"USD": "0.92"})
    )

    assert (done.booked, done.failed) == (1, 0)
    [record] = bookings(fake)
    assert (record["net_amount"], record["tax_amount"], record["amount"]) == (
        "92.00",
        "17.48",
        "109.48",
    )
    assert record["debit_credit_identifier"] == "S"
    [attempt] = attempts(app, case_id)
    assert (attempt.gross_minor, attempt.vat_minor, attempt.net_minor) == (-10948, -1748, -9200)
    assert (attempt.original_gross_minor, attempt.original_vat_minor) == (-11900, -1900)
    assert case_of(app, case_id).status is CaseStatus.BOOKED


@pytest.mark.req("BK-04")
def test_shadow_mode_reads_no_rate_and_sends_nothing(
    app: Engine,
    owner: Engine,
    fake: TestClient,
    datev: DatevConnectGateway,
    vendor: str,
    store: Any,
) -> None:
    case_id = usd_case(app, vendor, store)
    set_mode(owner, IntakeMode.SHADOW)
    rates = Rates({"USD": "0.92"})

    book_approved(app, datev, cases=[case_id], rates=rates)  # the database says shadow

    assert rates.asked == []
    assert bookings(fake) == []
    assert attempts(app, case_id) == []
    assert case_of(app, case_id).status is CaseStatus.APPROVED
