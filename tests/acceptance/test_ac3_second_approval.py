"""AC-3: an invoice above EUR 5,000 is only booked after the second approval by Benjamin.

E05 (EUR 8,925.00 gross) is approved by the vendor's approver, then by the second approver.
Passes when nothing is booked after the first approval and the booking appears only after the
second (test strategy).
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from argus.booking import book_approved
from argus.cases.model import Actor, CaseStatus
from argus.cases.store import get_case, move_case, set_actor, unit_of_work
from argus.datev import DatevConnectGateway
from argus.datev.fake import DEFAULT_CLIENT_ID, create_fake_datev
from tests.acceptance.intake import IntakeRun
from tests.acceptance.test_ac5_exceptions import cases_of
from tests.integration.approval_helpers import _decide_newest, send_for_approval

# Erika Mustermann, the second approver in roles.csv, by her object ID in approvers.csv.
SECOND_APPROVER = "a0000000-0000-4000-8000-000000000001"
ADMIN = Actor.user("44444444-4444-4444-8444-444444444444", "Acceptance Admin")
SYSTEM = Actor.system("approval-request")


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


@pytest.mark.req("AC-3", "AP-09")
@pytest.mark.waits_on(39)
def test_exactly_eur_5000_gross_needs_one_approval_and_one_cent_more_needs_two() -> None:
    """The limit is above EUR 5,000.00 gross: exactly 5,000.00 needs one approval, 5,000.01
    needs the second one."""
    pytest.fail("write this scenario when #39 is built")


def _case(app: Engine, case_id: int) -> Any:
    """The case, read on a connection that is closed again at once. A connection left open
    keeps its locks until garbage collection, and a test that migrates the schema later in the
    same run then waits on it forever (the CI hang on PR 226)."""
    with app.connect() as connection:
        return get_case(connection, case_id)
