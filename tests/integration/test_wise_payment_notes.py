"""Benjamin hears of an unfunded batch and an unknown Wise status, reads a waiting transfer at
most once an hour, and may reject a failed invoice, against a real database (#242, part 2).

Covers PY-11, EX-01, EX-03, NF-01 and NF-05. Each test hands a run to the Wise stand in (#50) and
lets the payment run job read it, as in tests/integration/test_wise_paid.py. Every test runs as
``argus_app``; the digest runs against the fake Graph.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from argus.cases.model import Actor, ClosedReason, ExceptionReason, Outcome
from argus.cases.model import CaseStatus as S
from argus.cases.store import (
    CaseRuleBroken,
    open_exception,
    resolve_exception,
    unit_of_work,
)
from argus.intake.digest import (
    DIGEST_ACTOR,
    DRAFT_GONE,
    SENT_NOW,
    payment_lines,
    send_daily_digest,
)
from argus.intake.mode import IntakeMode
from argus.invoices_page.resolve import (
    BACK_TO_POOL_AFTER_FAILED,
    REJECT_FAILED_PAYMENT,
    BadResolution,
    open_case_exception,
    resolve_from_page,
)
from argus.invoices_page.trail import describe
from argus.payments.choices import PaymentChoice
from argus.payments.paid import READ_WAITING_EVERY, SENT, PaidPass, track_transfers
from argus.payments.run import RUN_ACTOR, BuiltRun
from argus.payments.unfunded import REMIND_AFTER_WORKING_DAYS, note_unfunded_runs
from argus.working_days import BERLIN, working_days_later
from standins.graph.app import create_app
from tests.integration import test_wise_paid
from tests.integration.conftest import set_mode
from tests.integration.test_case_store import status_of
from tests.integration.test_exception_digest import (
    APP_URL,
    CrashAfterSend,
    _NoSend,
    client,
    mailbox,
    next_day,
)
from tests.integration.test_payment_run import (
    BENJAMIN,
    INTAKE,
    build,
    choose,
    events,
    fresh_run,
    open_item,
)
from tests.integration.test_wise_handover import Refuse, Through
from tests.integration.test_wise_paid import handed_over, open_exceptions, statuses, wise_says
from tests.unit.intake.graph_helpers import TOKEN as GRAPH_TOKEN
from tests.unit.wise_helpers import client_for

# The fixtures of the hand over tests, through the paid tests.
vendor = test_wise_paid.vendor
standin = test_wise_paid.standin
no_run_left_open = test_wise_paid.no_run_left_open

pytestmark = [
    pytest.mark.req("PY-11", "EX-01", "EX-03", "NF-01", "NF-05"),
    pytest.mark.usefixtures("live"),
]

BANK_IMPORT = Actor.system("bank-import")


@pytest.fixture
def fake() -> FastAPI:
    return create_app(token=GRAPH_TOKEN)


@pytest.fixture(autouse=True)
def lines_listed_after(owner: Engine) -> Iterator[None]:
    """The digest lines of a test are not left for the digests of other tests. Test clean up
    only: the owner skips the triggers for it."""
    yield
    with owner.begin() as db:
        db.execute(text("set local session_replication_role = replica"))
        db.execute(
            text(
                "update payment_digest_line set listed_on = date '2000-01-01',"
                " listed_at = clock_timestamp() where listed_on is null"
            )
        )


def later(**delta: float) -> datetime:
    return datetime.now(UTC) + timedelta(**delta)


def track(app: Engine, standin: FastAPI, built: BuiltRun, now: datetime | None = None) -> PaidPass:
    with client_for(Through(standin)) as wise:
        return track_transfers(app, wise, runs=[built.run_id], now=now)


def reads_nothing(app: Engine, built: BuiltRun, now: datetime | None = None) -> None:
    """A pass where Wise must not be called at all. A call would fail (Refuse) and be counted
    as failed, so both counts must stay at 0 (review of PR 251)."""
    with client_for(Refuse()) as wise:
        result = track_transfers(app, wise, runs=[built.run_id], now=now)
    assert (result.read, result.failed) == (0, 0)


def lines_of(app: Engine, run_id: int) -> list[Any]:
    with app.connect() as db:
        return list(
            db.execute(
                text(
                    "select id, kind, wise_status, facts, noted_by, listed_on"
                    " from payment_digest_line where run_id = :r order by id"
                ),
                {"r": run_id},
            ).all()
        )


def handed_over_on(owner: Engine, run_id: int, moment: datetime) -> None:
    """Move the hand over back in time, to test the working days. Test set up only: the owner
    skips the triggers for it."""
    with owner.begin() as db:
        db.execute(text("set local session_replication_role = replica"))
        db.execute(
            text("update payment_run set handed_over_at = :t where id = :r"),
            {"t": moment, "r": run_id},
        )


# --- AC: while a transfer waits for funding, ARGUS reads it at most once an hour ---


def test_a_waiting_transfer_is_read_at_most_once_an_hour(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    assert timedelta(hours=1) == READ_WAITING_EVERY
    built, invoice, _, wise_id = handed_over(app, vendor, standin)

    first = track(app, standin, built)  # the stand in starts at incoming_payment_waiting
    assert (first.read, first.changed) == (1, 1)
    reads_nothing(app, built)
    reads_nothing(app, built, later(minutes=59))
    again = track(app, standin, built, later(minutes=61))
    assert (again.read, again.changed) == (1, 0)
    # The read is noted: the next one waits an hour from now.
    reads_nothing(app, built, later(minutes=61))
    wise_says(standin, wise_id, SENT)
    paid = track(app, standin, built, later(minutes=122))
    assert (paid.read, paid.changed, paid.paid) == (1, 1, 2)
    assert statuses(app, wise_id) == ["incoming_payment_waiting", SENT]
    assert status_of(app, invoice) is S.PAID


# --- AC: a batch still waiting 5 working days after the hand over goes in the digest once ---


def test_an_unfunded_batch_is_noted_once_after_5_working_days_across_easter(
    app: Engine, owner: Engine, vendor: str, standin: FastAPI
) -> None:
    assert REMIND_AFTER_WORKING_DAYS == 5
    built, _, _, _ = handed_over(app, vendor, standin)
    track(app, standin, built)  # waiting for funding
    # Handed over on Thursday 2 April 2026, before Good Friday and Easter Monday.
    handed_over_on(owner, built.run_id, datetime(2026, 4, 2, 10, 0, tzinfo=BERLIN))
    due = working_days_later(datetime(2026, 4, 2, 10, 0, tzinfo=BERLIN), 5)
    assert due == datetime(2026, 4, 13, 10, 0, tzinfo=BERLIN)

    # Five weekdays later counts the two holidays, so it is not due yet.
    for not_yet in (datetime(2026, 4, 9, 10, 0, tzinfo=BERLIN), due - timedelta(minutes=1)):
        assert note_unfunded_runs(app, wise_set=True, now=not_yet, runs=[built.run_id]).noted == 0
    assert lines_of(app, built.run_id) == []

    assert note_unfunded_runs(app, wise_set=True, now=due, runs=[built.run_id]).noted == 1
    assert note_unfunded_runs(app, wise_set=True, now=due, runs=[built.run_id]).noted == 0

    (line,) = lines_of(app, built.run_id)
    assert line.kind == "unfunded_batch"
    assert line.noted_by == "system:payment-run"
    assert line.facts["planned_on"] == built.run.planned.isoformat()
    assert line.facts["transfers"] == 1
    with app.connect() as db:
        amount, currency = db.execute(
            text(
                "select t.amount_minor, t.currency from wise_payment w"
                " join payment_transfer t on t.id = w.transfer_id where w.run_id = :r"
            ),
            {"r": built.run_id},
        ).one()
    assert line.facts["totals"] == {currency: amount}


def test_a_funded_batch_is_not_noted(
    app: Engine, owner: Engine, vendor: str, standin: FastAPI
) -> None:
    built, _, _, wise_id = handed_over(app, vendor, standin)
    wise_says(standin, wise_id, SENT)
    track(app, standin, built)
    handed_over_on(owner, built.run_id, datetime(2026, 4, 2, 10, 0, tzinfo=BERLIN))

    assert note_unfunded_runs(app, wise_set=True, runs=[built.run_id]).noted == 0
    assert lines_of(app, built.run_id) == []
    # The database refuses a line for a run with nothing waiting.
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(
            text("insert into payment_digest_line (kind, run_id) values ('unfunded_batch', :r)"),
            {"r": built.run_id},
        )


def test_the_digest_lists_an_unfunded_batch_once(
    app: Engine, owner: Engine, fake: FastAPI, vendor: str, standin: FastAPI
) -> None:
    built, _, _, _ = handed_over(app, vendor, standin)
    track(app, standin, built)
    handed_over_on(owner, built.run_id, datetime(2026, 4, 2, 10, 0, tzinfo=BERLIN))
    note_unfunded_runs(app, wise_set=True, runs=[built.run_id])
    day = next_day()

    result = send_daily_digest(app, client(fake), APP_URL, today=day)

    assert result.outcome == SENT_NOW
    assert result.payment_line_count >= 1
    body = mailbox(fake).sent[0].body
    planned = f"{built.run.planned:%d.%m.%Y}"
    assert f"Payment run planned {planned}: 1 transfer still waits for funding in Wise" in body
    assert "5 working days after the hand over" in body
    (line,) = lines_of(app, built.run_id)
    assert line.listed_on == day
    # Not repeated in later digests.
    send_daily_digest(app, client(fake), APP_URL, today=next_day())
    assert all(planned not in m.body for m in mailbox(fake).sent[1:])


# --- AC: a status ARGUS does not know goes in the next digest, once per transfer and status ---


def test_an_unknown_status_is_listed_once_in_the_next_digest(
    app: Engine, fake: FastAPI, vendor: str, standin: FastAPI
) -> None:
    built, invoice, _, wise_id = handed_over(app, vendor, standin)
    wise_says(standin, wise_id, "charged_back")
    track(app, standin, built)
    # Back and forth: the same unknown status again is not a second line.
    wise_says(standin, wise_id, "processing")
    track(app, standin, built)
    wise_says(standin, wise_id, "charged_back")
    track(app, standin, built, later(minutes=61))

    (line,) = lines_of(app, built.run_id)
    assert (line.kind, line.wise_status) == ("unknown_wise_status", "charged_back")
    assert line.facts == {
        "planned_on": built.run.planned.isoformat(),
        "wise_transfer_id": wise_id,
        "invoice_numbers": ["RE-5001-1"],
    }
    assert status_of(app, invoice) is S.IN_PAYMENT_RUN

    day = next_day()
    send_daily_digest(app, client(fake), APP_URL, today=day)
    body = mailbox(fake).sent[0].body
    assert (
        f"Wise reports transfer {wise_id} for invoice RE-5001-1 as &quot;charged_back&quot;,"
        " a status ARGUS does not know"
    ) in body
    send_daily_digest(app, client(fake), APP_URL, today=next_day())
    assert all(str(wise_id) not in m.body for m in mailbox(fake).sent[1:])


def test_a_line_whose_digest_never_went_out_is_listed_again(
    app: Engine, fake: FastAPI, vendor: str, standin: FastAPI
) -> None:
    """The draft of the day is recorded, then gone before it is sent: nothing went out, so the
    line goes in the next digest (review of PR 251)."""
    built, _, _, wise_id = handed_over(app, vendor, standin)
    wise_says(standin, wise_id, "charged_back")
    track(app, standin, built)
    graph = client(fake)
    first = next_day()
    with pytest.raises(ConnectionError):
        send_daily_digest(app, CrashAfterSend(_NoSend(graph)), APP_URL, today=first)
    (draft_id,) = mailbox(fake).drafts
    TestClient(fake).delete(f"/_standin/drafts/{draft_id}")
    assert send_daily_digest(app, graph, APP_URL, today=first).outcome == DRAFT_GONE
    assert mailbox(fake).sent == []
    (line,) = lines_of(app, built.run_id)
    assert line.listed_on == first

    second = next_day()
    assert send_daily_digest(app, graph, APP_URL, today=second).outcome == SENT_NOW
    assert f"Wise reports transfer {wise_id}" in mailbox(fake).sent[0].body
    (line,) = lines_of(app, built.run_id)
    assert line.listed_on == second
    # That one went out: not again.
    send_daily_digest(app, graph, APP_URL, today=next_day())
    assert all(str(wise_id) not in m.body for m in mailbox(fake).sent[1:])
    # And the database refuses to move a line that went out to another day.
    with pytest.raises(CaseRuleBroken), unit_of_work(app, DIGEST_ACTOR) as db:
        db.execute(
            text("update payment_digest_line set listed_on = listed_on + 30 where id = :i"),
            {"i": line.id},
        )


def test_only_the_jobs_write_a_payment_line(app: Engine, vendor: str, standin: FastAPI) -> None:
    built, _, _, wise_id = handed_over(app, vendor, standin)
    wise_says(standin, wise_id, "charged_back")
    track(app, standin, built)
    (line,) = lines_of(app, built.run_id)

    for actor in (INTAKE, BENJAMIN, BANK_IMPORT, DIGEST_ACTOR):
        with pytest.raises(CaseRuleBroken), unit_of_work(app, actor) as db:
            db.execute(
                text(
                    "insert into payment_digest_line (kind, run_id) values ('unfunded_batch', :r)"
                ),
                {"r": built.run_id},
            )
    for actor in (INTAKE, BENJAMIN, RUN_ACTOR):
        with pytest.raises(CaseRuleBroken), unit_of_work(app, actor) as db:
            db.execute(
                text("update payment_digest_line set listed_on = current_date where id = :i"),
                {"i": line.id},
            )
    with unit_of_work(app, DIGEST_ACTOR) as db:
        db.execute(
            text("update payment_digest_line set listed_on = current_date where id = :i"),
            {"i": line.id},
        )
    with pytest.raises(CaseRuleBroken), unit_of_work(app, DIGEST_ACTOR) as db:
        db.execute(
            text("update payment_digest_line set listed_on = current_date + 1 where id = :i"),
            {"i": line.id},
        )
    with pytest.raises(Exception), unit_of_work(app, RUN_ACTOR) as db:  # noqa: B017
        db.execute(text("delete from payment_digest_line where id = :i"), {"i": line.id})


# --- AC: shadow mode reads nothing and lists nothing ---


def test_in_shadow_mode_no_line_is_written_or_listed(
    app: Engine, owner: Engine, vendor: str, standin: FastAPI
) -> None:
    built, _, _, wise_id = handed_over(app, vendor, standin)
    wise_says(standin, wise_id, "charged_back")
    track(app, standin, built)
    handed_over_on(owner, built.run_id, datetime(2026, 4, 2, 10, 0, tzinfo=BERLIN))
    set_mode(owner, IntakeMode.SHADOW)

    assert note_unfunded_runs(app, wise_set=True, runs=[built.run_id]).noted == 0
    with app.connect() as db:
        assert payment_lines(db) == []
    assert [line.kind for line in lines_of(app, built.run_id)] == ["unknown_wise_status"]


# --- AC: Reject on a failed payment ---


def failed(
    app: Engine, vendor: str, standin: FastAPI, status: str = "cancelled"
) -> tuple[BuiltRun, int, Any]:
    built, invoice, _, wise_id = handed_over(app, vendor, standin)
    if status == "bounced_back":
        wise_says(standin, wise_id, SENT)
        track(app, standin, built)
        wise_says(standin, wise_id, status)
        track(app, standin, built, later(days=1, minutes=1))
    else:
        wise_says(standin, wise_id, status)
        track(app, standin, built)
    (exception,) = open_exceptions(app, invoice)
    assert exception.reason == ExceptionReason.PAYMENT_FAILED.value
    return built, invoice, exception


@pytest.mark.parametrize("status", ["cancelled", "funds_refunded", "bounced_back"])
def test_benjamin_rejects_a_failed_invoice_with_a_reason(
    app: Engine, vendor: str, standin: FastAPI, status: str
) -> None:
    built, invoice, exception = failed(app, vendor, standin, status)
    with app.connect() as db:
        shown = open_case_exception(db, exception.id)
    assert shown.choices == (BACK_TO_POOL_AFTER_FAILED, REJECT_FAILED_PAYMENT)
    assert "reverse its booking in DATEV yourself" in REJECT_FAILED_PAYMENT.explain

    with pytest.raises(BadResolution), unit_of_work(app, BENJAMIN) as db:
        resolve_from_page(db, exception.id, Outcome.REJECTED, "  ")
    with unit_of_work(app, BENJAMIN) as db:
        resolve_from_page(db, exception.id, Outcome.REJECTED, "Vendor cancelled the order")

    assert status_of(app, invoice) is S.CLOSED
    assert open_item(app, invoice) is None
    with app.connect() as db:
        closed, why = db.execute(
            text(
                "select c.closed_reason::text, i.removed_why from invoice_case c"
                " join payment_run_item i on i.case_id = c.id and i.run_id = :r"
                " where c.id = :c"
            ),
            {"c": invoice, "r": built.run_id},
        ).one()
    assert (closed, why) == (ClosedReason.REJECTED.value, "rejected")
    (resolved,) = [
        e
        for e in events(app, invoice, "exception_resolved")
        if e["details"]["outcome"] == "rejected"
    ]
    assert resolved["details"]["name"] == "Benjamin Test"
    (removed,) = [
        e
        for e in events(app, invoice, "payment_run_case_removed")
        if e["details"]["why"] == "rejected"
    ]
    assert str(describe("payment_run_case_removed", None, None, removed["details"])).endswith(
        "rejected after its payment failed, out of the run"
    )


def test_only_a_person_with_a_reason_rejects_a_failed_invoice(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    _, invoice, exception = failed(app, vendor, standin)

    for actor in (RUN_ACTOR, INTAKE):
        with pytest.raises(CaseRuleBroken), unit_of_work(app, actor) as db:
            resolve_exception(
                db,
                exception.id,
                Outcome.REJECTED,
                resolution="Not ours",
                case_to=S.CLOSED,
                closed_reason=ClosedReason.REJECTED,
            )
    with pytest.raises(CaseRuleBroken), unit_of_work(app, BENJAMIN) as db:
        resolve_exception(
            db,
            exception.id,
            Outcome.REJECTED,
            resolution=" ",
            case_to=S.CLOSED,
            closed_reason=ClosedReason.REJECTED,
        )
    assert status_of(app, invoice) is S.EXCEPTION


def test_a_failed_payment_whose_transfer_still_waits_is_not_rejected(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, _, _ = handed_over(app, vendor, standin)
    track(app, standin, built)  # waiting, not final
    with unit_of_work(app, RUN_ACTOR) as db:
        exception_id = open_exception(
            db, ExceptionReason.PAYMENT_FAILED, "Not final", case_id=invoice, facts={}
        )
    with app.connect() as db:
        assert open_case_exception(db, exception_id).choices == (BACK_TO_POOL_AFTER_FAILED,)
    with pytest.raises(CaseRuleBroken), unit_of_work(app, BENJAMIN) as db:
        resolve_exception(
            db,
            exception_id,
            Outcome.REJECTED,
            resolution="Not ours",
            case_to=S.CLOSED,
            closed_reason=ClosedReason.REJECTED,
        )
    assert status_of(app, invoice) is S.EXCEPTION


def test_a_failed_invoice_in_another_run_is_not_rejected(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    """Its first transfer was cancelled for good, but the invoice already sits in a later run,
    so rejecting it is refused (review of PR 251)."""
    _, invoice, exception = failed(app, vendor, standin)
    with unit_of_work(app, BENJAMIN) as db:
        resolve_from_page(db, exception.id, Outcome.PUT_BACK_IN_POOL, "Pay it next run")
    later_run = build(app, fresh_run())
    assert open_item(app, invoice).run_id == later_run.run_id
    with unit_of_work(app, RUN_ACTOR) as db:
        again = open_exception(
            db, ExceptionReason.PAYMENT_FAILED, "In a later run", case_id=invoice, facts={}
        )

    with app.connect() as db:
        assert open_case_exception(db, again).choices == (BACK_TO_POOL_AFTER_FAILED,)
    with pytest.raises(BadResolution), unit_of_work(app, BENJAMIN) as db:
        resolve_from_page(db, again, Outcome.REJECTED, "Not ours")
    with pytest.raises(CaseRuleBroken), unit_of_work(app, BENJAMIN) as db:
        resolve_exception(
            db,
            again,
            Outcome.REJECTED,
            resolution="Not ours",
            case_to=S.CLOSED,
            closed_reason=ClosedReason.REJECTED,
        )
    assert status_of(app, invoice) is S.EXCEPTION


def test_closing_any_other_case_that_was_in_a_run_stays_refused(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    """A held invoice whose transfer Wise cancelled is still not closed from its other
    exception."""
    built, invoice, _, wise_id = handed_over(app, vendor, standin)
    choose(app, invoice, PaymentChoice.HOLD, "Hold after hand over")
    wise_says(standin, wise_id, "cancelled")
    track(app, standin, built)
    (exception,) = open_exceptions(app, invoice)
    assert exception.reason == ExceptionReason.TRANSFER_TO_REMOVE.value

    with pytest.raises(CaseRuleBroken), unit_of_work(app, BENJAMIN) as db:
        resolve_exception(
            db,
            exception.id,
            Outcome.REJECTED,
            resolution="Not ours",
            case_to=S.CLOSED,
            closed_reason=ClosedReason.REJECTED,
        )
    assert status_of(app, invoice) is S.EXCEPTION
