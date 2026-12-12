"""AC-3: an invoice above EUR 5,000 is only booked after the second approval by Benjamin.

E05 (EUR 8,925.00 gross) is approved by the vendor's approver, then by the second approver.
Passes when nothing is booked after the first approval and the booking appears only after the
second (test strategy). The boundary scenario (#230) checks the line itself: exactly
EUR 5,000.00 gross needs one approval, EUR 5,000.01 needs two.
"""

import itertools
import uuid
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from argus.approvals_page.decide import Choice, decide
from argus.approvers.table import (
    ChangedBy,
    save_approver,
    set_absent,
    set_second_approver,
    set_vendor_approver,
)
from argus.booking import book_approved
from argus.cases.model import Actor, CaseStatus
from argus.cases.store import get_case, move_case, set_actor, unit_of_work
from argus.datev import DatevConnectGateway
from argus.datev.fake import DEFAULT_CLIENT_ID, create_fake_datev
from argus.documents.store import MemoryDocumentStore
from argus.intake.approvals import Approvals, request_approvals, stored_requests
from argus.intake.graph import GraphCall, GraphClient
from standins.graph.app import MAILBOX
from standins.graph.app import create_app as create_graph
from tests.acceptance.intake import IntakeRun
from tests.acceptance.test_ac5_exceptions import cases_of
from tests.integration.approval_helpers import _decide_newest, send_for_approval
from tests.integration.conftest import live  # noqa: F401  ARGUS in live mode for one test
from tests.integration.test_datev_booking import new_case
from tests.unit.intake.graph_helpers import BASE_URL, TOKEN, StaticTokens, standin_transport

# Erika Mustermann, the second approver in roles.csv, by her object ID in approvers.csv.
SECOND_APPROVER = "a0000000-0000-4000-8000-000000000001"
ADMIN = Actor.user("44444444-4444-4444-8444-444444444444", "Acceptance Admin")
SYSTEM = Actor.system("approval-request")
ERIKA_ADDRESS = "erika.mustermann@maxasp.example"
CHANGED_BY = ChangedBy(ADMIN, "Acceptance Admin")
# A made up approver for the made up vendor of the EUR 5,000 scenario.
VENDOR_APPROVER = "a0300000-0000-4000-8000-000000005000"
OWN_DOMAIN = "maxasp.example"
APP_URL = "https://argus.example"
# Vendor accounts and DATEV references must not repeat, the tests share one database.
_accounts = itertools.count(7_500_000 + uuid.uuid4().int % 400_000 * 10)
_sequences = itertools.count(900_000 + uuid.uuid4().int % 80_000, 100)


def _always_live(engine: Engine) -> bool:
    return True


@pytest.mark.req("AC-3", "AP-09", "BK-01")
def test_e05_is_booked_only_after_the_second_approval(app: Engine, intake_run: IntakeRun) -> None:
    """Approve E05 as its approver: the case waits for the second approver and the DATEV stand
    in holds no booking. Approve it as the second approver from roles.csv: one booking."""
    [case] = cases_of(app, intake_run, "E05")
    case_id = case["id"]
    with unit_of_work(app, SYSTEM) as db:
        assert send_for_approval(db, case_id)
        _decide_newest(db, case_id, "approved", None)  # as the vendor's approver
    with TestClient(create_fake_datev()) as fake:
        datev = DatevConnectGateway(fake, DEFAULT_CLIENT_ID)

        first = book_approved(app, datev, cases=[case_id], live=_always_live)

        assert _case(app, case_id).status is CaseStatus.AWAITING_APPROVAL
        assert (first.booked, first.stopped) == (0, 0)
        assert fake.get("/_fake/bookings").json() == []

        with unit_of_work(app, ADMIN) as db:
            db.execute(text("select set_config('argus.changed_by_name', 'Acceptance', true)"))
            db.execute(
                text(
                    "insert into second_approver (approver_id) values (:id)"
                    " on conflict (only_one) do update set approver_id = excluded.approver_id"
                ),
                {"id": SECOND_APPROVER},
            )
            set_actor(db, SYSTEM)
            db.execute(
                text("insert into approval_request (case_id, step) values (:id, 'second')"),
                {"id": case_id},
            )
            _decide_newest(db, case_id, "approved", None)  # as Erika
            assert move_case(
                db, case_id, expected=CaseStatus.AWAITING_APPROVAL, to=CaseStatus.APPROVED
            )

        second = book_approved(app, datev, cases=[case_id], live=_always_live)

        assert (second.booked, second.failed) == (1, 0)
        [booked] = fake.get("/_fake/bookings").json()
        record = booked["accounting_records"][0]
        assert str(record["account_number"]) == case["partner_account"]
        assert record["amount"] == "8925.00"
    assert _case(app, case_id).status is CaseStatus.BOOKED


@pytest.mark.req("AC-3", "AP-09", "BK-01")
@pytest.mark.usefixtures("live")
def test_exactly_eur_5000_gross_needs_one_approval_and_one_cent_more_needs_two(app: Engine) -> None:
    """The limit is above EUR 5,000.00 gross: exactly 5,000.00 needs one approval, 5,000.01
    needs the second one.

    Two invoices of one made up vendor go through the real steps: the approval pass sends them
    to the vendor's approver, who approves both on the approval page. The one at 5,000.00 is
    Approved at once, the next pass sends no second request, and the booking job books it. The
    one at 5,000.01 still waits and the booking job leaves it alone; the next pass sends the
    second request to Erika, and only after she approves on the page does the booking job book
    it."""
    fake_graph = create_graph(token=TOKEN)
    approvals = Approvals(
        GraphClient(
            StaticTokens(),
            MAILBOX,
            BASE_URL,
            transport=standin_transport(fake_graph),
            calls=frozenset({GraphCall.SEND_APPROVAL_REQUEST}),
            approval_lookup=stored_requests(app, APP_URL),
            approval_domain=OWN_DOMAIN,
        ),
        APP_URL,
        OWN_DOMAIN,
    )
    with TestClient(create_fake_datev(first_sequence=next(_sequences))) as fake:
        account = _vendor(app, fake)
        at_line = new_case(
            app, account, MemoryDocumentStore(), gross=500_000, net="4201.68", vat="798.32"
        )
        above = new_case(
            app, account, MemoryDocumentStore(), gross=500_001, net="4201.69", vat="798.32"
        )
        cases = [at_line, above]
        datev = DatevConnectGateway(fake, DEFAULT_CLIENT_ID, today=lambda: date(2026, 11, 20))

        request_approvals(app, approvals, cases=cases)
        assert [_case(app, c).status for c in cases] == [CaseStatus.AWAITING_APPROVAL] * 2

        # The vendor's approver approves both on the approval page.
        assert _page_approves(app, at_line) is CaseStatus.APPROVED
        assert _page_approves(app, above) is CaseStatus.AWAITING_APPROVAL
        assert _above_line(app, at_line) is False
        assert _above_line(app, above) is True

        first = request_approvals(app, approvals, cases=cases)
        assert first.second_requested == 1
        assert _steps(app, at_line) == ["first"]
        assert _steps(app, above) == ["first", "second"]

        booked = book_approved(app, datev, cases=cases, live=_always_live)
        assert (booked.booked, booked.failed, booked.stopped) == (1, 0, 0)
        assert _case(app, at_line).status is CaseStatus.BOOKED
        assert _case(app, above).status is CaseStatus.AWAITING_APPROVAL
        assert [_amount(b) for b in fake.get("/_fake/bookings").json()] == ["5000.00"]

        # The second request went to Erika; she approves on the page.
        assert _newest_request(app, above)["recipient_id"] == SECOND_APPROVER
        assert _page_approves(app, above) is CaseStatus.APPROVED

        second = book_approved(app, datev, cases=cases, live=_always_live)
        assert (second.booked, second.failed, second.stopped) == (1, 0, 0)
        assert _case(app, above).status is CaseStatus.BOOKED
        assert [_amount(b) for b in fake.get("/_fake/bookings").json()] == ["5000.00", "5000.01"]


def _vendor(app: Engine, fake: TestClient) -> str:
    """A made up vendor account in DATEV, with a made up approver in ARGUS, and Erika from
    roles.csv set as the second approver."""
    account = str(next(_accounts))
    fake.post(
        "/_fake/creditors",
        json={"account_number": int(account), "caption": "Grenzwert Test Lieferant GmbH"},
    ).raise_for_status()
    save_approver(
        app, CHANGED_BY, VENDOR_APPROVER, "Vera Vendorapprover", f"vera.approver@{OWN_DOMAIN}"
    )
    set_absent(app, CHANGED_BY, VENDOR_APPROVER, False)
    set_vendor_approver(app, CHANGED_BY, account, VENDOR_APPROVER, None, False)
    save_approver(app, CHANGED_BY, SECOND_APPROVER, "Erika Mustermann", ERIKA_ADDRESS)
    set_absent(app, CHANGED_BY, SECOND_APPROVER, False)
    set_second_approver(app, CHANGED_BY, SECOND_APPROVER)
    return account


def _newest_request(app: Engine, case_id: int) -> Any:
    with app.connect() as db:
        return (
            db.execute(
                text("select * from approval_request where case_id = :id order by id desc limit 1"),
                {"id": case_id},
            )
            .mappings()
            .one()
        )


def _page_approves(app: Engine, case_id: int) -> CaseStatus:
    """The person on the newest request approves on the approval page (#38)."""
    request = _newest_request(app, case_id)
    person = Actor.user(
        request["recipient_id"], request["recipient_name"], request["recipient_address"]
    )
    with unit_of_work(app, person) as db:
        proposal: int = db.execute(
            text(
                "select p.id from account_proposal p join invoice_case c on c.id = p.case_id"
                " where p.case_id = :id and p.vendor_account = c.partner_account"
                " order by p.id desc limit 1"
            ),
            {"id": case_id},
        ).scalar_one()
        done = decide(db, case_id, request["id"], Choice.APPROVE, None, proposal)
    return done.status


def _above_line(app: Engine, case_id: int) -> bool:
    with app.connect() as db:
        above: bool = db.execute(
            text(
                "select m.above_line from approval_amount m"
                " join approval_decision d on d.id = m.decision_id"
                " where d.case_id = :id and d.step = 'first'"
            ),
            {"id": case_id},
        ).scalar_one()
    return above


def _steps(app: Engine, case_id: int) -> list[str]:
    with app.connect() as db:
        steps: list[str] = list(
            db.execute(
                text("select step::text from approval_request where case_id = :id order by id"),
                {"id": case_id},
            ).scalars()
        )
    return steps


def _amount(booking: dict[str, Any]) -> str:
    return str(booking["accounting_records"][0]["amount"])


def _case(app: Engine, case_id: int) -> Any:
    """The case, read on a connection that is closed again at once. A connection left open
    keeps its locks until garbage collection, and a test that migrates the schema later in the
    same run then waits on it forever (the CI hang on PR 226)."""
    with app.connect() as connection:
        return get_case(connection, case_id)
