"""The exception for a Wise rate that does not come (#211), against a real PostgreSQL with the
rights of argus_app, the fake Graph and a made up Wise.

Covers EX-01 and EX-02 (the case shows in the queue and on the invoices page), EX-03 (it is an
open exception like any other, so the digest lists it), AP-09 (the case carries on as in #39 once
the rate is read) and NF-01 (the opening and the ending are in the audit log and the case trail).
NF-04: nothing here books or pays. Each test makes its own vendor account and limits the pass to
its own cases. Names, numbers, addresses, amounts and rates are made up.

The approval of each test is given now, by the real clock; the pass gets a clock (``now``) set
just before or just after one working day from that moment.
"""

from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import Engine, text

from argus.approvals_page.decide import Choice, decide
from argus.approvers.table import set_second_approver
from argus.cases.model import Actor, CaseStatus, ExceptionReason, Outcome
from argus.cases.store import CaseRuleBroken, correct_case, get_case, unit_of_work
from argus.intake.approval_reminders import stored_nudges
from argus.intake.approvals import (
    ApprovalPass,
    Approvals,
    rate_missing_from,
    request_approvals,
    stored_requests,
)
from argus.intake.graph import GraphCall, GraphClient
from argus.invoices_page.resolve import (
    BadResolution,
    open_case_exception,
    resolve_from_page,
)
from argus.invoices_page.trail import case_trail
from argus.queue_page.views import open_exception_detail, queue_rows
from standins.graph.app import MAILBOX, create_app
from tests.integration.test_second_approval import (
    ADMIN,
    ARITA,
    DOMAIN,
    Rates,
    actor_of,
    amount_of,
    newest,
    person,
    status_of,
    vendor,
    waiting_case,
)
from tests.unit.intake.graph_helpers import BASE_URL, TOKEN, StaticTokens, standin_transport

pytestmark = pytest.mark.req("EX-01", "EX-02", "AP-09", "NF-01")

APP_URL = "https://argus.example"
FINANCE = Actor.user(ARITA, "Arita Test")
WISE_DOWN = Rates({"USD": "1.1"}, fail=True)
WISE_UP = Rates({"USD": "1.1"})


@pytest.fixture
def mailbox() -> FastAPI:
    return create_app(token=TOKEN)


@pytest.fixture
def second(app: Engine) -> str:
    """A made up Benjamin, set as the second approver for this test."""
    object_id, _ = person(app, "Benjamin Second")
    set_second_approver(app, ADMIN, object_id)
    return object_id


def approvals_with(app: Engine, mailbox: FastAPI, rates: Rates | None) -> Approvals:
    client = GraphClient(
        StaticTokens(),
        MAILBOX,
        BASE_URL,
        transport=standin_transport(mailbox),
        calls=frozenset({GraphCall.SEND_APPROVAL_REQUEST}),
        approval_lookup=stored_requests(app, APP_URL),
        approval_domain=DOMAIN,
        nudge_lookup=stored_nudges(app, APP_URL),
    )
    escalate_to = f"finance@{DOMAIN}"
    return Approvals(client, APP_URL, DOMAIN, nudges=client, escalate_to=escalate_to, rates=rates)


def approved_in_usd(app: Engine, mailbox: FastAPI, cents: int = 100_000) -> tuple[int, datetime]:
    """A USD invoice its approver approved just now, still without a Wise rate."""
    account, _ = vendor(app)
    case_id = waiting_case(app, approvals_with(app, mailbox, None), account, cents, "USD")
    request = newest(app, case_id)
    with unit_of_work(app, actor_of(app, request["recipient_id"])) as db:
        proposal: int = db.execute(
            text("select id from account_proposal where case_id = :id order by id desc limit 1"),
            {"id": case_id},
        ).scalar_one()
        decide(db, case_id, request["id"], Choice.APPROVE, None, proposal)
    with app.connect() as db:
        decided_at: datetime = db.execute(
            text("select decided_at from approval_decision where case_id = :id"), {"id": case_id}
        ).scalar_one()
    assert status_of(app, case_id) is CaseStatus.AWAITING_APPROVAL
    return case_id, decided_at


def sweep(
    app: Engine, mailbox: FastAPI, case_id: int, rates: Rates | None, at: datetime
) -> ApprovalPass:
    return request_approvals(
        app, approvals_with(app, mailbox, rates), cases=[case_id], now=lambda: at
    )


def wise_exceptions(app: Engine, case_id: int) -> list[dict[str, Any]]:
    with app.connect() as db:
        rows = db.execute(
            text(
                "select id, outcome, resolved_by, resolution, detail, facts"
                " from exception_item where case_id = :id and reason::text = 'wise_rate_missing'"
                " order by id"
            ),
            {"id": case_id},
        ).mappings()
        return [dict(r) for r in rows]


def late(decided_at: datetime) -> datetime:
    return rate_missing_from(decided_at) + timedelta(seconds=1)


# ----------------------------------------------------------------------------- opening


@pytest.mark.usefixtures("live", "second")
@pytest.mark.parametrize("rates", [None, WISE_DOWN], ids=["wise not set", "wise fails"])
def test_one_working_day_after_the_approval_the_case_goes_to_the_queue(
    app: Engine, mailbox: FastAPI, rates: Rates | None
) -> None:
    case_id, decided_at = approved_in_usd(app, mailbox)
    due = rate_missing_from(decided_at)

    before = sweep(app, mailbox, case_id, rates, due - timedelta(seconds=1))
    assert (before.rate_waiting, before.rate_flagged) == (1, 0)
    assert status_of(app, case_id) is CaseStatus.AWAITING_APPROVAL
    assert wise_exceptions(app, case_id) == []

    after = sweep(app, mailbox, case_id, rates, due + timedelta(seconds=1))
    assert (after.rate_waiting, after.rate_flagged) == (1, 1)
    assert status_of(app, case_id) is CaseStatus.EXCEPTION
    (found,) = wise_exceptions(app, case_id)
    assert found["outcome"] is None
    day = decided_at.astimezone(rate_missing_from(decided_at).tzinfo).strftime("%d.%m.%Y")
    assert (
        f"ARGUS could not read the Wise rate for this invoice in USD since the first approval"
        f" on {day}." in found["detail"]
    )
    assert found["facts"]["currency"] == "USD"
    with app.connect() as db:
        assert get_case(db, case_id).resume_status is CaseStatus.AWAITING_APPROVAL


@pytest.mark.usefixtures("live", "second")
def test_two_sweeps_in_a_row_open_one_exception(app: Engine, mailbox: FastAPI) -> None:
    case_id, decided_at = approved_in_usd(app, mailbox)

    first = sweep(app, mailbox, case_id, WISE_DOWN, late(decided_at))
    again = sweep(app, mailbox, case_id, WISE_DOWN, late(decided_at) + timedelta(hours=3))

    assert (first.rate_flagged, again.rate_flagged) == (1, 0)
    assert len(wise_exceptions(app, case_id)) == 1


@pytest.mark.usefixtures("live", "second")
def test_eur_and_a_rate_stored_in_time_never_get_it(app: Engine, mailbox: FastAPI) -> None:
    account, _ = vendor(app)
    eur = waiting_case(app, approvals_with(app, mailbox, None), account, 600_000, "EUR")
    request = newest(app, eur)
    with unit_of_work(app, actor_of(app, request["recipient_id"])) as db:
        proposal: int = db.execute(
            text("select id from account_proposal where case_id = :id"), {"id": eur}
        ).scalar_one()
        decide(db, eur, request["id"], Choice.APPROVE, None, proposal)
    in_time, decided_at = approved_in_usd(app, mailbox)
    sweep(app, mailbox, in_time, WISE_UP, decided_at + timedelta(minutes=1))
    assert status_of(app, in_time) is CaseStatus.APPROVED

    far = decided_at + timedelta(days=30)
    assert sweep(app, mailbox, eur, WISE_DOWN, far).rate_flagged == 0
    assert sweep(app, mailbox, in_time, WISE_DOWN, far).rate_flagged == 0
    assert wise_exceptions(app, eur) == [] and wise_exceptions(app, in_time) == []


# ---------------------------------------------------------------------- ending by ARGUS


@pytest.mark.usefixtures("live", "second")
def test_below_the_line_argus_ends_it_and_the_case_is_approved(
    app: Engine, mailbox: FastAPI
) -> None:
    case_id, decided_at = approved_in_usd(app, mailbox, 100_000)
    sweep(app, mailbox, case_id, WISE_DOWN, late(decided_at))
    assert status_of(app, case_id) is CaseStatus.EXCEPTION

    # Still failing: every sweep keeps asking Wise while the exception is open.
    asking = Rates({"USD": "1.1"}, fail=True)
    sweep(app, mailbox, case_id, asking, late(decided_at) + timedelta(hours=1))
    assert len(asking.asked) == 1 and status_of(app, case_id) is CaseStatus.EXCEPTION

    back = sweep(app, mailbox, case_id, WISE_UP, late(decided_at) + timedelta(hours=2))

    assert (back.rates_read, back.rate_unflagged, back.completed) == (1, 1, 1)
    assert status_of(app, case_id) is CaseStatus.APPROVED
    (ended,) = wise_exceptions(app, case_id)
    assert (ended["outcome"], ended["resolved_by"]) == ("retried", "system:approval-request")
    amount = amount_of(app, case_id)
    assert amount is not None and amount["source"] == "wise" and not amount["above_line"]


@pytest.mark.usefixtures("live")
def test_above_the_line_argus_ends_it_and_benjamin_gets_the_second_request(
    app: Engine, mailbox: FastAPI, second: str
) -> None:
    case_id, decided_at = approved_in_usd(app, mailbox, 600_000)  # USD 6,000 is EUR 6,600
    sweep(app, mailbox, case_id, None, late(decided_at))
    assert status_of(app, case_id) is CaseStatus.EXCEPTION

    back = sweep(app, mailbox, case_id, WISE_UP, late(decided_at) + timedelta(hours=1))

    assert (back.rate_unflagged, back.completed, back.second_requested) == (1, 0, 1)
    assert status_of(app, case_id) is CaseStatus.AWAITING_APPROVAL
    assert newest(app, case_id)["step"] == "second"
    assert newest(app, case_id)["recipient_id"] == second


@pytest.mark.usefixtures("live", "second")
def test_the_database_ends_it_only_from_the_job_and_only_with_the_rate(
    app: Engine, mailbox: FastAPI
) -> None:
    case_id, decided_at = approved_in_usd(app, mailbox)
    sweep(app, mailbox, case_id, WISE_DOWN, late(decided_at))
    (found,) = wise_exceptions(app, case_id)
    end = "update exception_item set outcome = :o, resolution = 'Checked' where id = :id"

    for actor in (Actor.system("approval-request"), Actor.system("vendor-match")):
        with pytest.raises(CaseRuleBroken), unit_of_work(app, actor) as db:
            db.execute(text(end), {"o": "retried", "id": found["id"]})
    for outcome in ("accepted_with_comment", "retried", "fixed_in_datev"):
        with pytest.raises(CaseRuleBroken), unit_of_work(app, FINANCE) as db:
            db.execute(text("select set_config('argus.actor_name', 'Arita Test', true)"))
            db.execute(text(end), {"o": outcome, "id": found["id"]})
    assert wise_exceptions(app, case_id)[0]["outcome"] is None

    # With the rate stored only the job may end it; a person still cannot carry on.
    sweep(app, mailbox, case_id, WISE_UP, late(decided_at))
    assert wise_exceptions(app, case_id)[0]["outcome"] == "retried"


@pytest.mark.usefixtures("live", "second")
def test_only_the_job_opens_it_and_only_on_a_case_that_waits_for_the_rate(
    app: Engine, mailbox: FastAPI
) -> None:
    case_id, _ = approved_in_usd(app, mailbox)
    insert = (
        "insert into exception_item (case_id, reason, detail)"
        " values (:id, 'wise_rate_missing', 'No rate')"
    )
    with pytest.raises(CaseRuleBroken), unit_of_work(app, FINANCE) as db:
        db.execute(text(insert), {"id": case_id})
    account, _ = vendor(app)
    not_decided = waiting_case(app, approvals_with(app, mailbox, None), account, 100, "USD")
    with pytest.raises(CaseRuleBroken), unit_of_work(app, Actor.system("approval-request")) as db:
        db.execute(text(insert), {"id": not_decided})


# ---------------------------------------------------------------------- what a person does


@pytest.mark.usefixtures("live", "second")
def test_a_person_can_only_reject_it_with_a_comment(app: Engine, mailbox: FastAPI) -> None:
    case_id, decided_at = approved_in_usd(app, mailbox)
    sweep(app, mailbox, case_id, WISE_DOWN, late(decided_at))
    (found,) = wise_exceptions(app, case_id)

    with app.connect() as db:
        offered = open_case_exception(db, found["id"])
    assert [c.outcome for c in offered.choices] == [Outcome.REJECTED]
    assert offered.reason_text == "ARGUS could not read the Wise rate for this invoice"
    with pytest.raises(BadResolution), unit_of_work(app, FINANCE) as db:
        resolve_from_page(db, found["id"], Outcome.ACCEPTED_WITH_COMMENT, "Carry on please")

    with unit_of_work(app, FINANCE) as db:
        resolve_from_page(db, found["id"], Outcome.REJECTED, "Wise is down for good")
    with app.connect() as db:
        case = get_case(db, case_id)
    assert (case.status, case.closed_reason) == (CaseStatus.CLOSED, "rejected")


@pytest.mark.usefixtures("live", "second")
def test_the_amount_stays_locked_while_it_is_open(app: Engine, mailbox: FastAPI) -> None:
    case_id, decided_at = approved_in_usd(app, mailbox)
    sweep(app, mailbox, case_id, WISE_DOWN, late(decided_at))
    (found,) = wise_exceptions(app, case_id)
    with (
        pytest.raises(CaseRuleBroken, match="number, amount and currency cannot change"),
        unit_of_work(app, FINANCE) as db,
    ):
        correct_case(
            db,
            case_id,
            document_number=str(get_case(db, case_id).document_number),
            gross_cents=100,
            currency="EUR",
            reason="Should be EUR",
            name="Arita Test",
            exception_id=found["id"],
        )


@pytest.mark.usefixtures("live", "second")
def test_it_shows_in_the_queue_and_the_trail(app: Engine, mailbox: FastAPI) -> None:
    case_id, decided_at = approved_in_usd(app, mailbox)
    sweep(app, mailbox, case_id, WISE_DOWN, late(decided_at))
    (found,) = wise_exceptions(app, case_id)

    with app.connect() as db:
        rows = [r for r in queue_rows(db) if r.case_id == case_id]
        detail = open_exception_detail(db, found["id"])
    assert [r.reason for r in rows] == [ExceptionReason.WISE_RATE_MISSING]
    assert rows[0].reason_text == "ARGUS could not read the Wise rate for this invoice"
    assert detail is not None
    assert any(label == "First approval on" for label, _ in detail.fact_lines)

    sweep(app, mailbox, case_id, WISE_UP, late(decided_at))
    with app.connect() as db:
        trail = case_trail(db, case_id)
        events = db.execute(
            text(
                "select event_type, actor, details ->> 'reason' as reason from audit_event"
                " where case_id = :id and event_type in ('exception_opened', 'exception_resolved')"
                " order by chain_seq"
            ),
            {"id": case_id},
        ).all()
    assert [(e.event_type, e.actor, e.reason) for e in events] == [
        ("exception_opened", "approval-request", "wise_rate_missing"),
        ("exception_resolved", "approval-request", "wise_rate_missing"),
    ]
    assert trail is not None
    shown = [s.event_type for s in trail.steps]
    assert "exception_opened" in shown and "exception_resolved" in shown


@pytest.mark.usefixtures("live", "second")
def test_no_reminder_or_escalation_while_it_only_waits_for_the_rate(
    app: Engine, mailbox: FastAPI
) -> None:
    case_id, decided_at = approved_in_usd(app, mailbox)
    for days in (1, 4, 8, 12):
        result = sweep(app, mailbox, case_id, WISE_DOWN, decided_at + timedelta(days=days))
        assert (result.reminded, result.escalated, result.renewed) == (0, 0, 0)
    with app.connect() as db:
        assert (
            db.execute(
                text("select count(*) from approval_nudge where case_id = :id"), {"id": case_id}
            ).scalar_one()
            == 0
        )


@pytest.mark.usefixtures("live", "second")
def test_below_the_line_it_still_carries_on_when_another_exception_held_the_case(
    app: Engine, mailbox: FastAPI
) -> None:
    """Code review of PR 227: the rate comes while another exception also holds the case. Once
    that one ends too, the next sweep completes the approval instead of leaving it waiting."""
    case_id, decided_at = approved_in_usd(app, mailbox, 100_000)
    sweep(app, mailbox, case_id, WISE_DOWN, late(decided_at))
    with unit_of_work(app, Actor.system("approval-request")) as db:
        other: int = db.execute(
            text(
                "insert into exception_item (case_id, reason, detail)"
                " values (:id, 'uncertain_classification', 'Something else') returning id"
            ),
            {"id": case_id},
        ).scalar_one()

    back = sweep(app, mailbox, case_id, WISE_UP, late(decided_at))
    assert (back.rates_read, back.rate_unflagged, back.completed) == (1, 1, 0)
    assert status_of(app, case_id) is CaseStatus.EXCEPTION

    with unit_of_work(app, FINANCE) as db:
        db.execute(text("select set_config('argus.actor_name', 'Arita Test', true)"))
        db.execute(
            text(
                "update exception_item set outcome = 'accepted_with_comment',"
                " resolution = 'Checked' where id = :id"
            ),
            {"id": other},
        )
        db.execute(
            text(
                "update invoice_case set status = 'awaiting_approval'"
                " where id = :id and status = 'exception'"
            ),
            {"id": case_id},
        )
    assert status_of(app, case_id) is CaseStatus.AWAITING_APPROVAL

    later = sweep(app, mailbox, case_id, WISE_UP, late(decided_at) + timedelta(hours=1))
    assert later.completed == 1
    assert status_of(app, case_id) is CaseStatus.APPROVED


@pytest.mark.usefixtures("live", "second")
def test_a_rate_that_cannot_be_stored_is_flagged_too(
    app: Engine, mailbox: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id, decided_at = approved_in_usd(app, mailbox)

    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("database refused the rate")

    monkeypatch.setattr("argus.intake.approvals._store_rate", broken)
    result = sweep(app, mailbox, case_id, WISE_UP, late(decided_at))

    assert (result.rate_waiting, result.rate_flagged) == (1, 1)
    assert status_of(app, case_id) is CaseStatus.EXCEPTION
    assert len(wise_exceptions(app, case_id)) == 1
