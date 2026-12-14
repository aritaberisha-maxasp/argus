"""The payment run against a real PostgreSQL (#47, PY-04, PY-05, PY-06, PY-10, PY-13, NF-04).

Runs, items and choices are written with the rights of argus_app. Cases from other tests stay in
the database and a run takes every booked case it finds, so each test looks only at its own
cases. Each run is built once per database, so every test that builds one uses a hand over day
of its own: the real 2026 dates where a criterion names them, otherwise days from 2031 on. Every
account, number and amount is made up.
"""

import json
import uuid
from collections.abc import Iterator
from datetime import date
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from argus.app import create_app
from argus.approvers.table import ChangedBy, set_vendor_approver
from argus.auth import Role
from argus.cases.model import Actor, CaseKind, ExceptionReason, Outcome
from argus.cases.model import CaseStatus as S
from argus.cases.store import CaseRuleBroken, unit_of_work
from argus.datev.models import Account, BankAccount
from argus.documents.store import MemoryDocumentStore
from argus.invoices_page.resolve import open_case_exception, resolve_from_page
from argus.invoices_page.trail import case_trail
from argus.payments.choices import PaymentChoice, make_choice
from argus.payments.daily import Payments, run_payments
from argus.payments.handover import hand_over_runs
from argus.payments.notices import send_stop_notices
from argus.payments.pool import DIRECT_DEBIT_SQL
from argus.payments.run import RUN_ACTOR, BuiltRun, build_due_run, run_after
from argus.payments.run_calendar import PaymentRunDate, runs_in_month
from argus.payments.summary import send_summaries
from argus.payments.transfers import prepare_transfers
from standins.entra.app import FakeEntra
from standins.wise.app import create_app as create_wise_standin
from tests.integration.approval_helpers import HELPER_APPROVER
from tests.integration.test_case_store import new_case, status_of, walk
from tests.unit.wise_helpers import client_for, standin_transport

pytestmark = [
    pytest.mark.req("PY-04", "PY-05", "PY-06", "PY-10", "PY-13", "NF-04"),
    pytest.mark.usefixtures("live"),
]

INTAKE = Actor.system("intake")
FINANCE_ID = "55555555-5555-4555-8555-555555555555"  # made up
APPROVER_ID = "66666666-6666-4666-8666-666666666666"
ADMIN_ID = "77777777-7777-4777-8777-777777777777"
BENJAMIN = Actor.user(FINANCE_ID, "Benjamin Test", "benjamin@max-asp-test.example")
ADMIN = ChangedBy(Actor.user(ADMIN_ID, "Test Admin"), "Test Admin")


def _future_runs() -> Iterator[PaymentRunDate]:
    year, month = 2031, 1
    while True:
        yield from runs_in_month(year, month)
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


FUTURE = _future_runs()


def fresh_run() -> PaymentRunDate:
    """A run no other test builds."""
    return next(FUTURE)


@pytest.fixture
def vendor() -> str:
    return f"7{uuid.uuid4().int % 10**7:07d}"


def booked(
    app: Engine,
    vendor: str,
    *,
    due: date | None = None,
    discount: date | None = None,
    kind: CaseKind = CaseKind.INCOMING_INVOICE,
    **fields: Any,
) -> int:
    """A booked case with the due date and discount read from its invoice (#30)."""
    case_id = new_case(app, kind, partner_account=vendor, **fields)
    reading: dict[str, Any] = {"kind": "invoice", "fields": {}}
    if due is not None:
        reading["fields"]["due_date"] = {"value": due.isoformat(), "source": "page_text"}
    if discount is not None:
        reading["fields"]["early_payment_discount"] = {
            "value": {"percent": "2", "until": discount.isoformat()},
            "source": "page_text",
        }
    with unit_of_work(app, INTAKE) as db:
        db.execute(
            text(
                "insert into invoice_reading (case_id, document, role, reading)"
                " values (:c, 'body', 'invoice', cast(:r as jsonb))"
            ),
            {"c": case_id, "r": json.dumps(reading)},
        )
    walk(app, case_id, S.AWAITING_APPROVAL, S.APPROVED, S.BOOKED)
    return case_id


def build(app: Engine, run: PaymentRunDate) -> BuiltRun:
    built = build_due_run(app, run.handover)
    assert built is not None
    return built


def why_of(built: BuiltRun, case_id: int) -> str:
    for d in built.taken:
        if d.case_id == case_id:
            assert d.taken is not None
            return f"taken:{d.taken.value}"
    for d in built.left_out:
        if d.case_id == case_id:
            assert d.left_out is not None
            return f"left:{d.left_out.value}"
    raise AssertionError(f"case {case_id} is not in the run's decisions")


def choose(app: Engine, case_id: int, choice: PaymentChoice, reason: str = "Test reason") -> int:
    with unit_of_work(app, BENJAMIN) as db:
        return make_choice(db, case_id, choice, reason)


class _AnyVendor:
    """DATEV for the hand over helpers: every vendor holds the well known test IBAN."""

    def get_vendor(self, number: int) -> Account:
        return Account(
            number=number,
            name="Test Vendor GmbH",
            bank_accounts=(BankAccount(iban="DE89370400440532013000", currency="EUR"),),
        )


class _Inbox:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send_notice(self, subject: str, text: str) -> None:
        self.sent.append((subject, text))


def summary_sent(app: Engine, run_ids: list[int]) -> None:
    """What the sweep does before a hand over: the transfers (#48), then the summary to Benjamin
    (#49). Since 0033 the database hands a run to Wise only once its summary is sent."""
    with app.connect() as db:
        rows = db.execute(
            text("select id, handover_on from payment_run where id = any(:ids)"),
            {"ids": run_ids},
        )
        days = {r.id: r.handover_on for r in rows}
    for run_id in run_ids:
        prepare_transfers(app, _AnyVendor(), runs=[run_id])  # type: ignore[arg-type]
        sent = send_summaries(app, _Inbox(), days[run_id], runs=[run_id])
        assert sent.failed == 0


def hand_over(app: Engine, run_id: int) -> None:
    """What the sweep does on the hand over day: transfers, summary, then the hand over to the
    Wise stand in (#50). Since 0034 only that sets ``handed_over_at``."""
    hand_over_all(app, [run_id])


def settle_wise_transfers(owner: Engine) -> None:
    """Mark every transfer that other tests handed over as sent, so a sweep that reads Wise
    transfer statuses (#51) does not ask its own stand in for transfers it never saw. The
    owner writes the rows with the triggers off for this one statement: clean up only (the same
    as the run clean up in tests/integration/test_wise_handover.py)."""
    with owner.begin() as db:
        db.execute(text("set local session_replication_role = replica"))
        db.execute(
            text(
                "insert into wise_transfer_status (wise_payment_id, status, seen_at, seen_by)"
                " select w.id, 'outgoing_payment_sent', clock_timestamp(), 'system:test-clean-up'"
                " from wise_payment w where w.wise_transfer_id is not null"
                "   and not wise_transfer_final(w.id)"
            )
        )


def hand_over_all(app: Engine, run_ids: list[int] | None = None) -> None:
    if run_ids is None:
        with app.connect() as db:
            run_ids = list(
                db.execute(
                    text(
                        "select id from payment_run"
                        " where handed_over_at is null and released_at is null"
                    )
                ).scalars()
            )
    summary_sent(app, run_ids)
    with app.connect() as db:
        rows = db.execute(
            text("select id, handover_on from payment_run where id = any(:ids)"),
            {"ids": run_ids},
        )
        days = {r.id: r.handover_on for r in rows}
    with client_for(standin_transport(create_wise_standin())) as wise:
        for run_id in run_ids:
            done = hand_over_runs(app, wise, days[run_id], runs=[run_id])
            assert done.run_ids == [run_id], f"payment run {run_id} was not handed over"


def events(app: Engine, case_id: int, *types: str) -> list[dict[str, Any]]:
    with unit_of_work(app, INTAKE) as db:
        rows = db.execute(
            text(
                "select event_type, actor, payment_run_id, details from audit_event"
                " where case_id = :c and event_type = any(:t) order by chain_seq"
            ),
            {"c": case_id, "t": list(types)},
        ).mappings()
        return [dict(r) for r in rows]


def open_item(app: Engine, case_id: int) -> Any:
    with unit_of_work(app, INTAKE) as db:
        return db.execute(
            text("select * from payment_run_item where case_id = :c and removed_at is null"),
            {"c": case_id},
        ).one_or_none()


# --- AC: nothing on a day that is not a hand over day; once on a hand over day ---


def test_nothing_happens_on_15_nov_2026(app: Engine, owner: Engine) -> None:
    def snapshot() -> tuple[Any, ...]:
        with owner.begin() as db:
            return (
                db.execute(text("select max(chain_seq) from audit_event")).scalar_one(),
                db.execute(text("select count(*) from payment_run")).scalar_one(),
            )

    before = snapshot()
    assert build_due_run(app, date(2026, 11, 15)) is None
    assert snapshot() == before


def test_13_nov_2026_builds_the_run_once(app: Engine, vendor: str) -> None:
    on_line = booked(app, vendor, due=date(2026, 11, 30))
    after_line = booked(app, vendor, due=date(2026, 12, 1))

    built = build_due_run(app, date(2026, 11, 13))

    assert built is not None
    assert (built.run.planned, built.run.handover, built.due_line) == (
        date(2026, 11, 15),
        date(2026, 11, 13),
        date(2026, 11, 30),
    )
    assert why_of(built, on_line) == "taken:due"
    assert why_of(built, after_line) == "left:due_later"
    assert status_of(app, on_line) is S.IN_PAYMENT_RUN
    assert status_of(app, after_line) is S.BOOKED

    # A second start the same day builds nothing, and nothing changes.
    late = booked(app, vendor, due=date(2026, 11, 20))
    assert build_due_run(app, date(2026, 11, 13)) is None
    assert status_of(app, late) is S.BOOKED
    with unit_of_work(app, INTAKE) as db:
        assert (
            db.execute(
                text("select count(*) from payment_run where planned_on = '2026-11-15'")
            ).scalar_one()
            == 1
        )


def test_the_database_refuses_a_second_run_for_the_same_date(app: Engine) -> None:
    run = fresh_run()
    build(app, run)
    with (
        pytest.raises(CaseRuleBroken, match="duplicate key"),
        unit_of_work(app, RUN_ACTOR) as db,
    ):
        db.execute(
            text(
                "insert into payment_run (kind, planned_on, handover_on, due_line)"
                " values (:k, :p, :h, :l)"
            ),
            {"k": run.kind.value, "p": run.planned, "h": run.handover, "l": date(2099, 1, 1)},
        )


# --- AC: PY-04, the line is the following run's hand over date ---


def test_the_line_moves_with_a_weekend(app: Engine, vendor: str) -> None:
    """30 Oct 2026: the following run is handed over on Friday 13 Nov, not Sunday the 15th."""
    on_line = booked(app, vendor, due=date(2026, 11, 13))
    day_after = booked(app, vendor, due=date(2026, 11, 14))

    built = build_due_run(app, date(2026, 10, 30))

    assert built is not None
    assert built.due_line == date(2026, 11, 13)
    assert why_of(built, on_line) == "taken:due"
    assert why_of(built, day_after) == "left:due_later"


# --- AC: PY-05 and PY-06 ---


def test_discount_overdue_reminder_and_no_due_date(app: Engine, vendor: str) -> None:
    run = fresh_run()
    far = date(run.handover.year + 1, 1, 15)
    line = run_after(run).handover
    discount = booked(app, vendor, due=far, discount=run.handover)
    discount_later = booked(app, vendor, due=far, discount=line)
    overdue = booked(app, vendor, due=date(2030, 1, 1))
    reminded = booked(app, vendor, due=far)
    no_due = booked(app, vendor)
    with unit_of_work(app, INTAKE) as db:
        db.execute(
            text("update invoice_case set reminder_received_at = clock_timestamp() where id = :c"),
            {"c": reminded},
        )

    built = build(app, run)

    assert why_of(built, discount) == "taken:discount"
    assert why_of(built, discount_later) == "left:due_later"
    assert why_of(built, overdue) == "taken:overdue"
    assert why_of(built, reminded) == "taken:reminder"
    assert why_of(built, no_due) == "taken:no_due_date"


# --- AC: PY-13, direct debit never goes in, with the vendor flag too ---


def test_direct_debit_is_left_out_and_logged(app: Engine, vendor: str) -> None:
    by_case = booked(app, vendor, due=date(2030, 1, 1), direct_debit=True)
    other_vendor = f"7{uuid.uuid4().int % 10**7:07d}"
    by_vendor = booked(app, other_vendor, due=date(2030, 1, 1))
    assert set_vendor_approver(app, ADMIN, other_vendor, HELPER_APPROVER, None, True)

    built = build(app, fresh_run())

    assert why_of(built, by_case) == "left:direct_debit"
    assert why_of(built, by_vendor) == "left:direct_debit"
    assert status_of(app, by_vendor) is S.BOOKED
    [left] = events(app, by_vendor, "payment_run_case_left_out")
    assert left["details"]["why"] == "direct_debit"
    assert left["payment_run_id"] == built.run_id


def test_the_database_refuses_a_run_for_a_vendor_flagged_for_direct_debit(
    app: Engine, vendor: str
) -> None:
    """Review note 1 of PR 219: the guard checks the vendor flag, not only the case's own."""
    case_id = booked(app, vendor)
    assert set_vendor_approver(app, ADMIN, vendor, HELPER_APPROVER, None, True)

    with pytest.raises(CaseRuleBroken, match="cannot go into a payment run"):
        walk(app, case_id, S.IN_PAYMENT_RUN)
    built = build(app, fresh_run())
    with (
        pytest.raises(CaseRuleBroken, match="cannot go into a payment run"),
        unit_of_work(app, RUN_ACTOR) as db,
    ):
        db.execute(
            text("insert into payment_run_item (run_id, case_id, reason) values (:r, :c, 'due')"),
            {"r": built.run_id, "c": case_id},
        )


def test_the_database_and_the_pool_use_the_same_direct_debit_check(
    app: Engine, vendor: str
) -> None:
    plain = booked(app, vendor)
    by_case = booked(app, vendor, direct_debit=True)
    flagged_vendor = f"7{uuid.uuid4().int % 10**7:07d}"
    by_vendor = booked(app, flagged_vendor)
    assert set_vendor_approver(app, ADMIN, flagged_vendor, HELPER_APPROVER, None, True)

    with unit_of_work(app, INTAKE) as db:
        rows = db.execute(
            text(
                f"select c.id, {DIRECT_DEBIT_SQL} as pool, case_paid_by_direct_debit(c) as db"  # noqa: S608
                " from invoice_case c where c.id = any(:ids)"
            ),
            {"ids": [plain, by_case, by_vendor]},
        ).all()
    assert {r.id: (r.pool, r.db) for r in rows} == {
        plain: (False, False),
        by_case: (True, True),
        by_vendor: (True, True),
    }


# --- AC: PY-10, held back and added by hand, with who and why ---


def test_a_held_invoice_is_left_out_and_an_added_one_taken(app: Engine, vendor: str) -> None:
    hand_over_all(app)  # so the add waits for the next run instead of joining an open one
    held = booked(app, vendor, due=date(2030, 1, 1))
    added = booked(app, vendor, due=date(2099, 1, 1))
    choose(app, held, PaymentChoice.HOLD, "Vendor disputes the amount")
    choice_id = choose(app, added, PaymentChoice.ADD, "Vendor asked to be paid early")
    assert status_of(app, added) is S.BOOKED

    built = build(app, fresh_run())

    assert why_of(built, held) == "left:payment_hold"
    assert why_of(built, added) == "taken:added_by_hand"
    assert open_item(app, added).choice_id == choice_id
    [hold] = events(app, held, "payment_choice_made")
    assert hold["actor"] == FINANCE_ID
    assert hold["details"]["choice"] == "hold"
    assert hold["details"]["name"] == "Benjamin Test"
    assert hold["details"]["reason"] == "Vendor disputes the amount"


def test_an_add_joins_a_run_that_is_not_handed_over_yet(app: Engine, vendor: str) -> None:
    hand_over_all(app)  # so this run is the next one not handed over
    built = build(app, fresh_run())
    added = booked(app, vendor, due=date(2099, 1, 1))

    choose(app, added, PaymentChoice.ADD, "Pay with this run")

    assert status_of(app, added) is S.IN_PAYMENT_RUN
    assert open_item(app, added).run_id == built.run_id


def test_a_hold_only_changes_with_a_persons_choice(app: Engine, vendor: str) -> None:
    case_id = booked(app, vendor)
    with (
        pytest.raises(CaseRuleBroken, match="only changes with a person"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        db.execute(
            text("update invoice_case set payment_hold = true where id = :c"), {"c": case_id}
        )
    with (
        pytest.raises(CaseRuleBroken, match="only a person"),
        unit_of_work(app, INTAKE) as db,
    ):
        make_choice(db, case_id, PaymentChoice.HOLD, "A job may not")
    with (
        pytest.raises(CaseRuleBroken, match="reason"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        db.execute(
            text("insert into payment_choice (case_id, choice, reason) values (:c, 'hold', ' ')"),
            {"c": case_id},
        )


@pytest.fixture
def client(app: Engine) -> tuple[TestClient, FakeEntra]:
    entra = FakeEntra()
    store = MemoryDocumentStore()
    return (
        TestClient(
            create_app(lambda: app, sign_in=entra.verifier, documents_factory=lambda: store)
        ),
        entra,
    )


def test_only_finance_can_hold_or_add(
    app: Engine, vendor: str, client: tuple[TestClient, FakeEntra]
) -> None:
    test_client, entra = client
    case_id = booked(app, vendor)
    path = f"/cases/{case_id}/payment-choice"
    body = {"choice": "hold", "reason": "Wait for the credit note"}

    for who, role in ((APPROVER_ID, Role.APPROVER), (ADMIN_ID, Role.ADMIN)):
        headers = {"Authorization": f"Bearer {entra.token(who, roles=[role])}"}
        assert test_client.post(path, json=body, headers=headers).status_code == 403
        assert (
            test_client.post(path, json={**body, "choice": "add"}, headers=headers).status_code
            == 403
        )
    assert status_of(app, case_id) is S.BOOKED

    finance = {"Authorization": f"Bearer {entra.token(FINANCE_ID, roles=[Role.FINANCE])}"}
    short = test_client.post(path, json={**body, "reason": "x"}, headers=finance)
    assert short.status_code == 422
    answer = test_client.post(path, json=body, headers=finance)
    assert answer.status_code == 200, answer.text
    assert answer.json()["case"]["payment_hold"] is True
    assert answer.json()["case"]["payment_state"] == "held"
    again = test_client.post(path, json=body, headers=finance)
    assert again.status_code == 409
    assert "already held back" in again.json()["problem"]


# --- AC: a hold or direct debit on a case in a run, before the hand over ---


def test_a_hold_before_the_hand_over_takes_the_case_back_to_the_pool(
    app: Engine, vendor: str
) -> None:
    case_id = booked(app, vendor, due=date(2030, 1, 1))
    built = build(app, fresh_run())
    assert status_of(app, case_id) is S.IN_PAYMENT_RUN

    choose(app, case_id, PaymentChoice.HOLD, "Goods not delivered")

    assert status_of(app, case_id) is S.BOOKED
    assert open_item(app, case_id) is None
    [removed] = events(app, case_id, "payment_run_case_removed")
    assert removed["actor"] == FINANCE_ID
    assert removed["payment_run_id"] == built.run_id
    assert removed["details"]["why"] == "payment_hold"


def test_the_vendor_flag_before_the_hand_over_takes_the_case_back_to_the_pool(
    app: Engine, vendor: str
) -> None:
    case_id = booked(app, vendor, due=date(2030, 1, 1))
    build(app, fresh_run())

    assert set_vendor_approver(app, ADMIN, vendor, HELPER_APPROVER, None, True)

    assert status_of(app, case_id) is S.BOOKED
    [removed] = events(app, case_id, "payment_run_case_removed")
    assert removed["actor"] == ADMIN_ID
    assert removed["details"]["why"] == "direct_debit"


# --- AC: a hold after the hand over: Benjamin removes the transfer in Wise ---


class Notes:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send_notice(self, subject: str, text: str) -> None:
        self.sent.append((subject, text))


def test_a_hold_after_the_hand_over_stops_the_case_and_tells_benjamin(
    app: Engine, vendor: str
) -> None:
    case_id = booked(app, vendor, due=date(2030, 1, 1), document_number=f"RE-{vendor}")
    built = build(app, fresh_run())
    hand_over(app, built.run_id)

    choose(app, case_id, PaymentChoice.HOLD, "Vendor went bankrupt")

    assert status_of(app, case_id) is S.EXCEPTION
    with unit_of_work(app, INTAKE) as db:
        exception_id: int = db.execute(
            text(
                "select id from exception_item where case_id = :c and resolved_at is null"
                " and reason = 'transfer_to_remove'"
            ),
            {"c": case_id},
        ).scalar_one()
    notes = Notes()
    sent = send_stop_notices(app, notes)
    assert sent.sent == 1
    [(subject, body)] = [n for n in notes.sent if str(case_id) in n[0]]
    assert "Wise" in subject
    assert f"RE-{vendor}" in body
    assert "Vendor went bankrupt" not in body
    assert send_stop_notices(app, notes).sent == 0  # sent once
    assert events(app, case_id, "payment_stop_notice_sent")

    # Benjamin removed it in Wise and ends the exception: back to the pool, still held.
    with unit_of_work(app, BENJAMIN) as db:
        found = open_case_exception(db, exception_id)
        assert [c.outcome for c in found.choices] == [Outcome.PUT_BACK_IN_POOL]
        assert found.reason is ExceptionReason.TRANSFER_TO_REMOVE
        resolve_from_page(db, exception_id, Outcome.PUT_BACK_IN_POOL, "Removed in Wise")
    assert status_of(app, case_id) is S.BOOKED
    assert open_item(app, case_id) is None


def test_a_stop_notice_is_not_sent_in_shadow_mode(app: Engine, owner: Engine, vendor: str) -> None:
    from argus.intake.mode import IntakeMode
    from tests.integration.conftest import set_mode

    case_id = booked(app, vendor, due=date(2030, 1, 1))
    built = build(app, fresh_run())
    hand_over(app, built.run_id)
    choose(app, case_id, PaymentChoice.HOLD, "Hold it")
    set_mode(owner, IntakeMode.SHADOW)
    try:
        notes = Notes()
        assert send_stop_notices(app, notes).not_sent_shadow >= 1
        assert not [n for n in notes.sent if str(case_id) in n[0]]
        assert events(app, case_id, "payment_stop_notice_not_sent")
    finally:
        set_mode(owner, IntakeMode.LIVE)


# --- AC: In payment run, at most one open run, the trail names the run ---


def test_the_case_is_in_at_most_one_open_run(app: Engine, vendor: str) -> None:
    case_id = booked(app, vendor, due=date(2030, 1, 1))
    first = build(app, fresh_run())
    second = build(app, fresh_run())
    assert open_item(app, case_id).run_id == first.run_id
    with (
        pytest.raises(CaseRuleBroken),
        unit_of_work(app, RUN_ACTOR) as db,
    ):
        db.execute(
            text("insert into payment_run_item (run_id, case_id, reason) values (:r, :c, 'due')"),
            {"r": second.run_id, "c": case_id},
        )
    with pytest.raises(CaseRuleBroken), unit_of_work(app, BENJAMIN) as db:
        db.execute(text("delete from payment_run_item where case_id = :c"), {"c": case_id})


def test_the_trail_shows_the_run(app: Engine, vendor: str) -> None:
    case_id = booked(app, vendor, due=date(2030, 1, 1))
    run = fresh_run()
    build(app, run)

    with unit_of_work(app, INTAKE) as db:
        trail = case_trail(db, case_id)
    assert trail is not None
    said = [s.what for s in trail.steps]
    assert any(
        f"planned {run.planned:%d.%m.%Y}" in w
        and f"hand over to Wise on {run.handover:%d.%m.%Y}" in w
        and w.startswith("ARGUS took the invoice into the ")
        for w in said
    ), said
    assert "The status changed from Booked to In payment run" in said


def test_only_a_job_builds_a_run_and_nothing_is_written_by_hand(app: Engine) -> None:
    run = fresh_run()
    with pytest.raises(CaseRuleBroken, match="only a job"), unit_of_work(app, BENJAMIN) as db:
        db.execute(
            text(
                "insert into payment_run (kind, planned_on, handover_on, due_line)"
                " values (:k, :p, :h, :l)"
            ),
            {"k": run.kind.value, "p": run.planned, "h": run.handover, "l": date(2099, 1, 1)},
        )
    with (
        pytest.raises(CaseRuleBroken, match="written by the database"),
        unit_of_work(app, RUN_ACTOR) as db,
    ):
        db.execute(
            text("insert into audit_event (event_type, details) values ('payment_run_built', '{}')")
        )


# --- AC: nothing here calls Wise ---


def test_building_a_run_calls_nothing_outside(
    app: Engine, vendor: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the payment run must not call out")

    hand_over_all(app)  # no run of another test stays open for this sweep to release (#50)
    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)
    case_id = booked(app, vendor, due=date(2030, 1, 1))
    run = fresh_run()

    result = run_payments(app, Payments(notifier=None), run.handover)

    assert result.failed == 0
    assert result.built is not None
    assert why_of(result.built, case_id) == "taken:overdue"


def test_a_person_cannot_put_a_case_straight_into_a_run(app: Engine, vendor: str) -> None:
    """Compliance review of PR 222: a person's add needs their choice and reason (PY-10)."""
    case_id = booked(app, vendor, due=date(2099, 1, 1))
    built = build(app, fresh_run())
    with (
        pytest.raises(CaseRuleBroken, match="only with a choice and a reason"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        db.execute(
            text("insert into payment_run_item (run_id, case_id, reason) values (:r, :c, 'due')"),
            {"r": built.run_id, "c": case_id},
        )
    assert status_of(app, case_id) is S.BOOKED


def test_an_add_never_joins_a_run_whose_hand_over_day_has_passed(app: Engine, vendor: str) -> None:
    """Code review of PR 222: until #50 no run is handed over, so the date decides."""
    hand_over_all(app)
    past = build_due_run(app, date(2026, 9, 15))
    assert past is not None
    added = booked(app, vendor, due=date(2099, 1, 1))

    choose(app, added, PaymentChoice.ADD, "Pay with the next run")

    assert status_of(app, added) is S.BOOKED
    assert open_item(app, added) is None
    built = build(app, fresh_run())
    assert why_of(built, added) == "taken:added_by_hand"


def test_a_credit_note_leaves_the_run_with_its_vendors_last_invoice(
    app: Engine, vendor: str
) -> None:
    """Code review of PR 222: a credit note never stays alone in a run."""
    invoice = booked(app, vendor, due=date(2030, 1, 1))
    other = booked(app, vendor, due=date(2030, 1, 1))
    note = booked(app, vendor, kind=CaseKind.INCOMING_CREDIT_NOTE, gross_cents=-10000)
    built = build(app, fresh_run())
    assert why_of(built, note) == "taken:credit_note"

    choose(app, invoice, PaymentChoice.HOLD, "Disputed")
    assert status_of(app, note) is S.IN_PAYMENT_RUN  # the other invoice is still in the run

    choose(app, other, PaymentChoice.HOLD, "Disputed too")
    assert status_of(app, note) is S.BOOKED
    assert open_item(app, note) is None
    [removed] = events(app, note, "payment_run_case_removed")
    assert removed["details"]["why"] == "back_to_pool"


def test_an_old_add_cannot_be_used_again_by_a_person(app: Engine, vendor: str) -> None:
    """Code review of PR 222: the add must be made in the same transaction."""
    hand_over_all(app)
    case_id = booked(app, vendor, due=date(2099, 1, 1))
    old = choose(app, case_id, PaymentChoice.ADD, "Pay early")
    built = build(app, fresh_run())
    assert why_of(built, case_id) == "taken:added_by_hand"
    choose(app, case_id, PaymentChoice.HOLD, "Wait")
    choose(app, case_id, PaymentChoice.RELEASE, "Go on")
    later = build(app, fresh_run())
    with (
        pytest.raises(CaseRuleBroken, match="only with a choice and a reason"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        db.execute(
            text(
                "insert into payment_run_item (run_id, case_id, reason, choice_id)"
                " values (:r, :c, 'added_by_hand', :x)"
            ),
            {"r": later.run_id, "c": case_id, "x": old},
        )
