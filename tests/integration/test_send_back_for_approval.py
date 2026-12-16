# ruff: noqa: F811  the fixtures of test_datev_booking are imported and used by name
"""Sending an approved invoice back for approval when its G/L account is missing or changed
(#229), against a real PostgreSQL with the rights of argus_app, the fake DATEV and the Graph
stand in.

Covers AP-01, AP-04, AP-09, AP-05, BK-06 and EX-03. Names, numbers and amounts are made up.
"""

from datetime import date
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from argus.app import create_app
from argus.auth import Role
from argus.booking import book_approved
from argus.booking.datev import BOOKING_ACTOR
from argus.cases.model import Actor, CaseKind, CaseStatus, ExceptionReason, Outcome
from argus.cases.store import (
    CaseRuleBroken,
    move_case,
    open_exception,
    resolve_exception,
    unit_of_work,
)
from argus.datev import DatevConnectGateway
from argus.documents.store import MemoryDocumentStore
from argus.intake.approvals import Approvals, request_approvals
from argus.invoices_page.resolve import (
    FIXED_IN_DATEV,
    REJECT,
    SEND_BACK_FOR_APPROVAL,
    choices_for,
    resolve_from_page,
)
from argus.invoices_page.trail import case_trail
from standins.entra.app import FakeEntra
from standins.graph.app import create_app as create_graph
from tests.integration import test_approval_reminders as reminders
from tests.integration.approval_helpers import decide
from tests.integration.test_datev_booking import (  # noqa: F401  fixtures, used by name
    BENJAMIN,
    always_live,
    approved_case,
    attempts,
    bookings,
    case_of,
    datev,
    facts_of,
    fake,
    new_case,
    open_exception_of,
    store,
    vendor,
)
from tests.unit.intake.graph_helpers import TOKEN

pytestmark = [
    pytest.mark.req("AP-01", "AP-04", "BK-06", "EX-03"),
    pytest.mark.usefixtures("live"),
]

INTAKE = Actor.system("intake")
ARITA_ID = "44444444-4444-4444-8444-444444444444"  # admin, made up
ALICE_ID = "11111111-1111-4111-8111-111111111111"  # an approver, made up
COMMENT = "The G/L account changed after approval, approver must confirm"


@pytest.fixture
def graph() -> FastAPI:
    return create_graph(token=TOKEN)


@pytest.fixture
def approvals(app: Engine, graph: FastAPI) -> Approvals:
    client = reminders._client(app, graph)
    return Approvals(
        client, reminders.APP_URL, reminders.DOMAIN, nudges=client, escalate_to=reminders.FINANCE
    )


def changed_account(owner: Engine, case_id: int, vendor: str) -> None:
    """A newer proposal than the one the approver saw, as if the account changed after the
    approval. The booking job then finds ``account_not_approved``. The database lets no code
    path do this today (0019, 0021, 0025), so the test goes around its triggers as the owner:
    sending back is the way out if it ever happens, for example after a repair by hand."""
    with owner.begin() as db:
        db.execute(text("set local session_replication_role = replica"))
        db.execute(
            text(
                "insert into account_proposal (case_id, vendor_account, gl_account, tax_key,"
                " chart, source, from_document_number, from_posting_date, proposed_by,"
                " proposed_at, txid)"
                " values (:id, :vendor, '4930', '8', 'SKR03', 'booking_history', 'RE-OLD-2',"
                " date '2026-01-15', 'system:account-proposal', clock_timestamp(), txid_current())"
            ),
            {"id": case_id, "vendor": vendor},
        )


def stopped_on_account(
    app: Engine, owner: Engine, datev: DatevConnectGateway, vendor: str, store: Any, **kw: Any
) -> tuple[int, Any]:
    """An approved invoice the booking job stopped because its account changed."""
    case_id = approved_case(app, vendor, store, **kw)
    changed_account(owner, case_id, vendor)
    done = book_approved(app, datev, cases=[case_id], live=always_live)
    assert (done.stopped, done.booked) == (1, 0)
    return case_id, open_exception_of(app, case_id)


def send_back(app: Engine, exception_id: int, who: Actor = BENJAMIN) -> Any:
    with unit_of_work(app, who) as db:
        return resolve_from_page(db, exception_id, Outcome.SENT_BACK_FOR_APPROVAL, COMMENT)


def requests_of(app: Engine, case_id: int) -> list[Any]:
    with app.connect() as db:
        return list(
            db.execute(
                text("select * from approval_request where case_id = :id order by id"),
                {"id": case_id},
            )
        )


# ------------------------------------------------------------------- end to end


def test_a_changed_account_goes_back_to_the_approver_and_is_booked_after_the_new_approval(
    app: Engine,
    owner: Engine,
    fake: TestClient,
    datev: DatevConnectGateway,
    vendor: str,
    store: Any,
    approvals: Approvals,
    graph: FastAPI,
) -> None:
    case_id = new_case(app, vendor, store)
    first = request_approvals(app, approvals, cases=[case_id])
    assert (first.requested, first.sent) == (1, 1)
    with unit_of_work(app, INTAKE) as db:
        assert decide(db, case_id)
    changed_account(owner, case_id, vendor)

    stopped = book_approved(app, datev, cases=[case_id], live=always_live)

    assert (stopped.stopped, stopped.booked) == (1, 0)
    assert bookings(fake) == []
    found = open_exception_of(app, case_id)
    assert found.reason is ExceptionReason.BOOKING_ERROR
    assert facts_of(app, found.id)["problem"] == "account_not_approved"
    assert "Send back for approval" in found.detail
    assert "ask Arita" not in found.detail
    assert choices_for(
        found.reason, CaseKind.INCOMING_INVOICE, CaseStatus.APPROVED, 0, "account_not_approved"
    ) == (SEND_BACK_FOR_APPROVAL, FIXED_IN_DATEV, REJECT)

    done = send_back(app, found.id)

    assert done.case_status is CaseStatus.RECEIVED
    # As for a new invoice: a new first request to the vendor's approver, emailed (#191).
    again = request_approvals(app, approvals, cases=[case_id])
    assert (again.requested, again.sent) == (1, 1)
    old, new = requests_of(app, case_id)
    assert (new.step, new.recipient_address) == ("first", old.recipient_address)
    assert case_of(app, case_id).status is CaseStatus.AWAITING_APPROVAL
    assert len(reminders.mails(graph)) == 2

    # Reminders run again from the new request (#40).
    reminders.move_clock(owner, new.id, reminders.MONDAY)
    reminders.mails(graph).clear()
    nudged = reminders.run(app, approvals, case_id, date(2026, 11, 19))
    assert nudged.reminded == 1
    assert [n["request_id"] for n in reminders.nudges_of(app, case_id)] == [new.id]

    # The approver confirms the current account, and the next sweep books it with it.
    with unit_of_work(app, INTAKE) as db:
        assert decide(db, case_id)
    booked = book_approved(app, datev, cases=[case_id], live=always_live)

    assert booked.booked == 1
    [record] = bookings(fake)
    assert record["tax_key"] == "8"  # the changed proposal the approver confirmed
    assert case_of(app, case_id).status is CaseStatus.BOOKED
    with app.connect() as connection:
        trail = case_trail(connection, case_id)
    assert trail is not None
    resolved = [s for s in trail.steps if "sent back for approval" in s.what]
    assert len(resolved) == 1
    assert "Benjamin Test" in str(resolved[0])
    assert any(COMMENT in str(s) for s in trail.steps)


def test_a_missing_account_from_the_booking_job_can_be_sent_back_and_booked(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    """``no_account_proposal``: the booking job opens it when the case has no current
    proposal for its vendor account. The database lets no approval happen without one (0020),
    so the test opens it as the booking job does, with the booking job's own text."""
    case_id = approved_case(app, vendor, store)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        exception_id = open_exception(
            db,
            ExceptionReason.BOOKING_ERROR,
            "ARGUS cannot book this invoice: it has no G/L account and tax key proposal.",
            case_id=case_id,
            facts={"problem": "no_account_proposal"},
        )

    assert send_back(app, exception_id).case_status is CaseStatus.RECEIVED
    with unit_of_work(app, INTAKE) as db:
        # The sweep sends it for approval again, the approver approves.
        from tests.integration.approval_helpers import send_for_approval

        assert send_for_approval(db, case_id)
        assert decide(db, case_id)
    assert book_approved(app, datev, cases=[case_id], live=always_live).booked == 1
    assert len(bookings(fake)) == 1


@pytest.mark.req("AP-09")
def test_above_eur_5000_both_approvals_are_needed_again(
    app: Engine,
    owner: Engine,
    fake: TestClient,
    datev: DatevConnectGateway,
    vendor: str,
    store: Any,
) -> None:
    case_id, found = stopped_on_account(
        app, owner, datev, vendor, store, gross=600000, net="5042.02", vat="957.98"
    )
    assert [r.step for r in requests_of(app, case_id)] == ["first", "second"]

    send_back(app, found.id)
    from tests.integration.approval_helpers import _decide_newest, send_for_approval
    from tests.integration.test_datev_booking import _second_approval

    with unit_of_work(app, INTAKE) as db:
        assert send_for_approval(db, case_id)
        _decide_newest(db, case_id, "approved", None)
    # The first approval alone settles nothing above the line.
    assert case_of(app, case_id).status is CaseStatus.AWAITING_APPROVAL
    with pytest.raises(CaseRuleBroken), unit_of_work(app, INTAKE) as db:
        move_case(db, case_id, expected=CaseStatus.AWAITING_APPROVAL, to=CaseStatus.APPROVED)

    with unit_of_work(app, INTAKE) as db:
        _second_approval(db, case_id)
    assert [r.step for r in requests_of(app, case_id)] == ["first", "second", "first", "second"]
    assert book_approved(app, datev, cases=[case_id], live=always_live).booked == 1
    assert len(bookings(fake)) == 1


# ---------------------------------------------------------------- what the database refuses


def test_only_a_missing_or_changed_account_from_the_booking_job_is_sent_back(
    app: Engine, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    # Another problem of the booking job.
    case_id = approved_case(app, vendor, store)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        refused = open_exception(
            db,
            ExceptionReason.BOOKING_ERROR,
            "DATEV refused it.",
            case_id=case_id,
            facts={"problem": "datev_refused"},
        )
    with (
        pytest.raises(CaseRuleBroken, match="only a missing or changed G/L account"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        resolve_exception(
            db,
            refused,
            Outcome.SENT_BACK_FOR_APPROVAL,
            resolution=COMMENT,
            case_to=CaseStatus.RECEIVED,
        )
    # The right problem, but not opened by the booking job.
    case_id = approved_case(app, vendor, store)
    with unit_of_work(app, INTAKE) as db:
        not_booking = open_exception(
            db,
            ExceptionReason.BOOKING_ERROR,
            "Made up.",
            case_id=case_id,
            facts={"problem": "account_not_approved"},
        )
    with (
        pytest.raises(CaseRuleBroken, match="only a missing or changed G/L account"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        resolve_exception(
            db,
            not_booking,
            Outcome.SENT_BACK_FOR_APPROVAL,
            resolution=COMMENT,
            case_to=CaseStatus.RECEIVED,
        )
    # Another reason altogether.
    case_id = approved_case(app, vendor, store)
    with unit_of_work(app, INTAKE) as db:
        other = open_exception(
            db,
            ExceptionReason.VALUES_TO_CHECK,
            "Made up.",
            case_id=case_id,
            facts={"problem": "account_not_approved"},
        )
    with (
        pytest.raises(CaseRuleBroken, match="only a missing or changed G/L account"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        resolve_exception(
            db, other, Outcome.SENT_BACK_FOR_APPROVAL, resolution=COMMENT, case_to=None
        )


def test_sending_back_needs_a_person_no_other_open_exception_and_the_move_to_received(
    app: Engine, owner: Engine, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id, found = stopped_on_account(app, owner, datev, vendor, store)

    with pytest.raises(CaseRuleBroken, match="only a person"), unit_of_work(app, INTAKE) as db:
        resolve_exception(
            db,
            found.id,
            Outcome.SENT_BACK_FOR_APPROVAL,
            resolution=COMMENT,
            case_to=CaseStatus.RECEIVED,
        )
    # Sent back, but back to Approved: refused.
    with (
        pytest.raises(CaseRuleBroken, match="goes to Received"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        resolve_exception(db, found.id, Outcome.SENT_BACK_FOR_APPROVAL, resolution=COMMENT)
    # Another ending, but to Received: refused.
    with (
        pytest.raises(CaseRuleBroken, match="only when a person sent it back"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        resolve_exception(
            db,
            found.id,
            Outcome.FIXED_IN_DATEV,
            resolution=COMMENT,
            case_to=CaseStatus.RECEIVED,
        )
    # With another open exception: refused, and the page does not offer it.
    with unit_of_work(app, INTAKE) as db:
        open_exception(db, ExceptionReason.VALUES_TO_CHECK, "Made up.", case_id=case_id)
    assert SEND_BACK_FOR_APPROVAL not in choices_for(
        found.reason, CaseKind.INCOMING_INVOICE, CaseStatus.APPROVED, 1, "account_not_approved"
    )
    with (
        pytest.raises(CaseRuleBroken, match="another open exception"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        resolve_exception(
            db,
            found.id,
            Outcome.SENT_BACK_FOR_APPROVAL,
            resolution=COMMENT,
            case_to=CaseStatus.RECEIVED,
        )


@pytest.mark.parametrize(
    ("status", "resume"), [("approved", None), ("exception", "awaiting_approval")]
)
def test_a_case_not_waiting_on_its_way_to_booking_is_not_sent_back(
    app: Engine,
    owner: Engine,
    datev: DatevConnectGateway,
    vendor: str,
    store: Any,
    status: str,
    resume: str | None,
) -> None:
    """Code review of PR 246: the database refuses it for a case that is not in the exception
    queue on its way to booking. No code path leaves a case like that, so the test makes it as
    the owner, around the triggers."""
    case_id, found = stopped_on_account(app, owner, datev, vendor, store)
    with owner.begin() as db:
        db.execute(text("set local session_replication_role = replica"))
        db.execute(
            text(
                "update invoice_case set status = :status, resume_status = :resume where id = :id"
            ),
            {"status": status, "resume": resume, "id": case_id},
        )

    with (
        # A case out of the exception queue is refused by 0002 already (exception_guard).
        pytest.raises(CaseRuleBroken, match=r"not waiting in the exception queue|must be in"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        resolve_exception(
            db,
            found.id,
            Outcome.SENT_BACK_FOR_APPROVAL,
            resolution=COMMENT,
            case_to=CaseStatus.RECEIVED,
        )


def test_the_page_offers_it_only_for_the_two_problems() -> None:
    problem: str | None
    for problem in ("no_account_proposal", "account_not_approved"):
        offered = choices_for(
            ExceptionReason.BOOKING_ERROR,
            CaseKind.INCOMING_INVOICE,
            CaseStatus.APPROVED,
            0,
            problem,
        )
        assert offered[0] is SEND_BACK_FOR_APPROVAL
    for problem in (None, "datev_refused", "no_voucher_link"):
        offered = choices_for(
            ExceptionReason.BOOKING_ERROR,
            CaseKind.INCOMING_INVOICE,
            CaseStatus.APPROVED,
            0,
            problem,
        )
        assert SEND_BACK_FOR_APPROVAL not in offered
    # Not on another reason, nor for a booked case.
    assert SEND_BACK_FOR_APPROVAL not in choices_for(
        ExceptionReason.NO_ACCOUNT_PROPOSAL,
        CaseKind.INCOMING_INVOICE,
        CaseStatus.APPROVED,
        0,
        "no_account_proposal",
    )
    assert SEND_BACK_FOR_APPROVAL not in choices_for(
        ExceptionReason.BOOKING_ERROR,
        CaseKind.INCOMING_INVOICE,
        CaseStatus.BOOKED,
        0,
        "account_not_approved",
    )


# ------------------------------------------------------------------------ who may pick it


@pytest.fixture(scope="module")
def entra() -> FakeEntra:
    return FakeEntra()


@pytest.fixture
def client(app: Engine, entra: FakeEntra) -> TestClient:
    documents = MemoryDocumentStore()
    return TestClient(
        create_app(lambda: app, sign_in=entra.verifier, documents_factory=lambda: documents)
    )


def headers(entra: FakeEntra, role: Role, who: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {entra.token(who, roles=[role])}"}


@pytest.mark.parametrize(
    ("role", "who", "allowed"),
    [
        (Role.FINANCE, "33333333-3333-4333-8333-333333333333", True),
        (Role.ADMIN, ARITA_ID, True),
        (Role.APPROVER, ALICE_ID, False),
    ],
)
def test_finance_and_admin_send_it_back_from_the_page_an_approver_cannot(
    app: Engine,
    owner: Engine,
    datev: DatevConnectGateway,
    vendor: str,
    store: Any,
    client: TestClient,
    entra: FakeEntra,
    role: Role,
    who: str,
    allowed: bool,
) -> None:
    case_id, found = stopped_on_account(app, owner, datev, vendor, store)
    path = f"/exceptions/{found.id}"

    offered = client.get(f"{path}/choices", headers=headers(entra, role, who))
    sent = client.post(
        f"{path}/resolution",
        json={"outcome": "sent_back_for_approval", "comment": COMMENT},
        headers=headers(entra, role, who),
    )

    if allowed:
        assert offered.status_code == 200
        assert offered.json()["choices"][0]["outcome"] == "sent_back_for_approval"
        assert sent.status_code == 200, sent.text
        assert sent.json()["case_status"] == "received"
        assert case_of(app, case_id).status is CaseStatus.RECEIVED
    else:
        assert (offered.status_code, sent.status_code) == (403, 403)
        assert case_of(app, case_id).status is CaseStatus.EXCEPTION


def test_a_blank_reason_is_refused(
    app: Engine,
    owner: Engine,
    datev: DatevConnectGateway,
    vendor: str,
    store: Any,
    client: TestClient,
) -> None:
    case_id, found = stopped_on_account(app, owner, datev, vendor, store)
    with pytest.raises(CaseRuleBroken, match="needs a reason"), unit_of_work(app, BENJAMIN) as db:
        resolve_exception(
            db,
            found.id,
            Outcome.SENT_BACK_FOR_APPROVAL,
            resolution=" ",
            case_to=CaseStatus.RECEIVED,
        )
    assert case_of(app, case_id).status is CaseStatus.EXCEPTION
    assert attempts(app, case_id) == []
