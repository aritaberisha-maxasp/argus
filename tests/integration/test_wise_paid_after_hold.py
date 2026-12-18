"""An invoice held after the hand over but still paid by Wise ends as Paid, against a real
database (#248).

Covers PY-11, PY-13, EX-01, EX-03, NF-01 and NF-05. Each test hands a run to the Wise stand in
(#50), lets Benjamin hold a case after the hand over (#47), and then lets Wise send the money
anyway. The payment run job reads it. Every test runs as ``argus_app``; the digest runs against
the fake Graph.
"""

import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import Engine, text

from argus.cases.model import Actor, ExceptionReason, Outcome
from argus.cases.model import CaseStatus as S
from argus.cases.store import (
    CaseRuleBroken,
    move_case,
    open_exception,
    resolve_exception,
    unit_of_work,
)
from argus.intake.digest import DIGEST_ACTOR, SENT_NOW, payment_lines, send_daily_digest
from argus.intake.mode import IntakeMode
from argus.invoices_page.resolve import SENT_ANYWAY, open_case_exception, resolve_from_page
from argus.invoices_page.trail import describe
from argus.payments.choices import PaymentChoice
from argus.payments.paid import SENT, PaidPass, track_transfers
from argus.payments.run import RUN_ACTOR, BuiltRun
from standins.graph.app import create_app
from tests.integration import test_wise_paid
from tests.integration.conftest import set_mode
from tests.integration.test_case_store import status_of
from tests.integration.test_exception_digest import APP_URL, client, mailbox, next_day
from tests.integration.test_payment_run import BENJAMIN, INTAKE, choose, events, open_item
from tests.integration.test_wise_handover import Refuse, Through
from tests.integration.test_wise_paid import handed_over, open_exceptions, statuses, wise_says
from tests.unit.intake.graph_helpers import TOKEN as GRAPH_TOKEN
from tests.unit.wise_helpers import client_for

# The fixtures of the hand over tests, through the paid tests.
vendor = test_wise_paid.vendor
standin = test_wise_paid.standin
no_run_left_open = test_wise_paid.no_run_left_open

pytestmark = [
    pytest.mark.req("PY-11", "PY-13", "EX-01", "EX-03", "NF-01", "NF-05"),
    pytest.mark.usefixtures("live"),
]

REPO = Path(__file__).resolve().parents[2]
TEST_IBAN = "DE89370400440532013000"  # the well known test IBAN of the hand over helpers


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


def days_later(days: float) -> datetime:
    return datetime.now(UTC) + timedelta(days=days, minutes=1)


def track(app: Engine, standin: FastAPI, built: BuiltRun, now: datetime | None = None) -> PaidPass:
    with client_for(Through(standin)) as wise:
        result = track_transfers(app, wise, runs=[built.run_id], now=now)
    assert result.failed == 0
    return result


def held(
    app: Engine, vendor: str, standin: FastAPI, *, which: str = "invoice"
) -> tuple[BuiltRun, int, int, int, int]:
    """A run handed over; then Benjamin holds the invoice (or the credit note). Returns the run,
    the invoice, the credit note, the Wise transfer ID and the held case."""
    built, invoice, credit, wise_id = handed_over(app, vendor, standin)
    case = invoice if which == "invoice" else credit
    choose(app, case, PaymentChoice.HOLD, "Vendor asked to wait for a corrected invoice")
    (stop,) = open_exceptions(app, case)
    assert stop.reason == ExceptionReason.TRANSFER_TO_REMOVE.value
    return built, invoice, credit, wise_id, case


def exception_rows(app: Engine, case_id: int) -> list[Any]:
    with app.connect() as db:
        return list(
            db.execute(
                text(
                    "select id, reason::text as reason, outcome, resolved_by, resolved_by_name"
                    " from exception_item where case_id = :c order by id"
                ),
                {"c": case_id},
            ).all()
        )


def lines_of(app: Engine, run_id: int) -> list[Any]:
    with app.connect() as db:
        return list(
            db.execute(
                text(
                    "select id, kind, case_id, wise_status, facts, noted_by, listed_on"
                    " from payment_digest_line where run_id = :r order by id"
                ),
                {"r": run_id},
            ).all()
        )


def amount_of(app: Engine, case_id: int) -> tuple[str, int, str]:
    with app.connect() as db:
        row = db.execute(
            text("select document_number, gross_minor, currency from invoice_case where id = :c"),
            {"c": case_id},
        ).one()
    return row.document_number, row.gross_minor, row.currency


# --- AC: Wise sent the money of a held case: ARGUS ends the exception and marks it Paid ---


def test_a_held_invoice_wise_paid_anyway_ends_as_paid_with_its_credit_note(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, credit, wise_id, _ = held(app, vendor, standin)
    wise_says(standin, wise_id, SENT)

    result = track(app, standin, built)

    assert (result.paid, result.paid_after_hold, result.held_waiting) == (1, 1, 0)
    assert status_of(app, invoice) is S.PAID
    assert status_of(app, credit) is S.PAID
    (stop,) = exception_rows(app, invoice)
    assert (stop.reason, stop.outcome) == ("transfer_to_remove", Outcome.PAID_ANYWAY.value)
    assert (stop.resolved_by, stop.resolved_by_name) == ("system:payment-run", None)
    assert open_exceptions(app, invoice) == []
    # Still in its run: a later bounce of this transfer finds it there.
    assert open_item(app, invoice).run_id == built.run_id


def test_a_held_credit_note_wise_paid_anyway_ends_as_paid_with_its_invoice(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, credit, wise_id, _ = held(app, vendor, standin, which="credit")
    wise_says(standin, wise_id, SENT)

    result = track(app, standin, built)

    assert (result.paid, result.paid_after_hold) == (1, 1)
    assert status_of(app, invoice) is S.PAID
    assert status_of(app, credit) is S.PAID
    (stop,) = exception_rows(app, credit)
    assert stop.outcome == Outcome.PAID_ANYWAY.value


def test_nothing_changes_while_wise_has_not_sent_it(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, _, wise_id, _ = held(app, vendor, standin)
    wise_says(standin, wise_id, "processing")

    result = track(app, standin, built)

    assert result.paid_after_hold == 0
    assert status_of(app, invoice) is S.EXCEPTION
    assert [e.reason for e in open_exceptions(app, invoice)] == ["transfer_to_remove"]


def test_a_held_case_with_another_open_exception_waits_and_is_paid_once_that_ends(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, _, wise_id, _ = held(app, vendor, standin)
    # A case exception of another reason on the same held case.
    with unit_of_work(app, INTAKE) as db:
        second = open_exception(
            db, ExceptionReason.INVOICE_CHECK_FAILED, "Check again.", case_id=invoice
        )
    wise_says(standin, wise_id, SENT)

    first = track(app, standin, built)

    assert (first.paid_after_hold, first.held_waiting) == (0, 1)
    assert status_of(app, invoice) is S.EXCEPTION
    shown = open_case_exception_for(app, invoice, "transfer_to_remove")
    assert shown.choices == ()
    assert shown.note == SENT_ANYWAY
    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, second, Outcome.ACCEPTED_WITH_COMMENT, resolution="Checked")
    assert status_of(app, invoice) is S.EXCEPTION  # the transfer to remove is still open

    # The next daily read after sent tries again.
    later = track(app, standin, built, days_later(1))

    assert (later.paid_after_hold, later.held_waiting) == (1, 0)
    assert status_of(app, invoice) is S.PAID


def test_a_refused_held_case_does_not_block_the_rest_of_the_transfer(
    app: Engine, vendor: str, standin: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the database refuses one paid anyway, the sent status and the other cases of the
    transfer still go through, and the next daily read tries again (code review of PR 253)."""
    built, invoice, credit, wise_id, _ = held(app, vendor, standin)
    wise_says(standin, wise_id, SENT)

    def refused(db: Any, exception_id: int, outcome: Outcome, **_: Any) -> None:
        # Paid anyway from a person: the database refuses it inside the savepoint.
        db.execute(text("select set_config('argus.actor', 'user:nobody', true)"))
        resolve_exception(db, exception_id, outcome, case_to=S.PAID)

    monkeypatch.setattr("argus.payments.paid.resolve_exception", refused)
    first = track(app, standin, built)
    monkeypatch.undo()

    assert (first.paid, first.paid_after_hold, first.held_refused) == (1, 0, 1)
    assert status_of(app, credit) is S.PAID
    assert status_of(app, invoice) is S.EXCEPTION
    assert statuses(app, wise_id)[-1] == SENT

    later = track(app, standin, built, days_later(1))

    assert (later.paid_after_hold, later.held_refused) == (1, 0)
    assert status_of(app, invoice) is S.PAID


def open_case_exception_for(app: Engine, case_id: int, reason: str) -> Any:
    (found,) = [e for e in open_exceptions(app, case_id) if e.reason == reason]
    with app.connect() as db:
        return open_case_exception(db, found.id)


# --- AC: the trail keeps the hold and adds "paid by Wise after the hold" ---


def test_the_trail_keeps_the_hold_and_adds_paid_after_hold(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, _, wise_id, _ = held(app, vendor, standin)
    with app.connect() as db:
        before = db.execute(
            text("select id, hash from audit_event where case_id = :c order by id"),
            {"c": invoice},
        ).all()
    wise_says(standin, wise_id, SENT)

    track(app, standin, built)

    # Nothing on the trail changed or went away.
    with app.connect() as db:
        after = db.execute(
            text("select id, hash from audit_event where case_id = :c order by id"),
            {"c": invoice},
        ).all()
    assert after[: len(before)] == before
    (hold,) = events(app, invoice, "payment_choice_made")
    assert hold["details"]["choice"] == "hold"
    assert hold["details"]["name"] == "Benjamin Test"
    (opened,) = [
        e
        for e in events(app, invoice, "exception_opened")
        if e["details"]["reason"] == "transfer_to_remove"
    ]
    assert opened["details"]["facts"]["why"] == "payment_hold"
    new = [e["event_type"] for e in events_after(app, invoice, before[-1].id)]
    assert "paid_after_hold" in new
    assert "exception_resolved" in new
    (paid,) = events(app, invoice, "paid_after_hold")
    assert paid["actor"] == "payment-run"
    assert paid["payment_run_id"] == built.run_id
    assert paid["details"]["wise_transfer_id"] == wise_id
    assert paid["details"]["planned_on"] == built.run.planned.isoformat()
    assert paid["details"]["why"] == "payment_hold"
    sentence = describe("paid_after_hold", None, None, paid["details"])
    assert f"Wise transfer {wise_id}" in sentence
    assert f"planned {built.run.planned:%d.%m.%Y}" in sentence
    assert "although it was held back after the hand over" in sentence
    assert describe("paid_after_hold", None, None, paid["details"], credit_note=True).startswith(
        "Wise paid the credit note"
    )
    moved = events(app, invoice, "status_changed")[-1]
    assert moved["actor"] == "payment-run"


def events_after(app: Engine, case_id: int, after_id: int) -> list[Any]:
    with app.connect() as db:
        return list(
            db.execute(
                text(
                    "select event_type from audit_event where case_id = :c and id > :i order by id"
                ),
                {"c": case_id, "i": after_id},
            ).mappings()
        )


# --- AC: the next digest lists each such invoice once, never with the IBAN ---


def test_the_next_digest_lists_the_invoice_once_without_the_iban(
    app: Engine, fake: FastAPI, vendor: str, standin: FastAPI
) -> None:
    built, invoice, _, wise_id, _ = held(app, vendor, standin)
    wise_says(standin, wise_id, SENT)
    track(app, standin, built)
    number, gross, currency = amount_of(app, invoice)

    (line,) = lines_of(app, built.run_id)
    assert (line.kind, line.case_id, line.wise_status) == ("paid_after_hold", invoice, None)
    assert line.noted_by == "system:payment-run"
    assert line.facts == {
        "planned_on": built.run.planned.isoformat(),
        "wise_transfer_id": wise_id,
        "kind": "incoming_invoice",
        "document_number": number,
        "gross_minor": gross,
        "currency": currency,
        "why": "payment_hold",
    }
    day = next_day()

    result = send_daily_digest(app, client(fake), APP_URL, today=day)

    assert result.outcome == SENT_NOW
    body = mailbox(fake).sent[0].body
    amount = f"{currency} {gross / 100:,.2f}"
    assert (
        f"Payment run planned {built.run.planned:%d.%m.%Y}: Invoice {number} over {amount} was"
        " held back in ARGUS after the hand over, but Wise paid it anyway (Wise transfer"
        f" {wise_id}). ARGUS marked it Paid."
    ) in body
    assert TEST_IBAN not in body and TEST_IBAN[-4:] not in body
    (line,) = lines_of(app, built.run_id)
    assert line.listed_on == day
    # Not repeated in later digests.
    send_daily_digest(app, client(fake), APP_URL, today=next_day())
    assert all(str(wise_id) not in m.body for m in mailbox(fake).sent[1:])


def test_in_shadow_mode_nothing_is_read_or_listed(
    app: Engine, owner: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, _, wise_id, _ = held(app, vendor, standin)
    wise_says(standin, wise_id, SENT)
    set_mode(owner, IntakeMode.SHADOW)

    with client_for(Refuse()) as wise:
        result = track_transfers(app, wise, runs=[built.run_id])

    assert (result.read, result.failed, result.paid_after_hold) == (0, 0, 0)
    assert status_of(app, invoice) is S.EXCEPTION
    assert lines_of(app, built.run_id) == []
    with app.connect() as db:
        assert payment_lines(db) == []


# --- AC: only the payment job, only for an open transfer to remove of a sent transfer ---


def sent_but_not_ended(app: Engine, vendor: str, standin: FastAPI) -> tuple[BuiltRun, int, int]:
    """Wise sent the money, but the held case waits for another exception; returns the run, the
    case and its transfer to remove."""
    built, invoice, _, wise_id, _ = held(app, vendor, standin)
    with unit_of_work(app, INTAKE) as db:
        open_exception(db, ExceptionReason.INVOICE_CHECK_FAILED, "Check again.", case_id=invoice)
    wise_says(standin, wise_id, SENT)
    assert track(app, standin, built).held_waiting == 1
    (stop,) = [e for e in open_exceptions(app, invoice) if e.reason == "transfer_to_remove"]
    return built, invoice, stop.id


@pytest.mark.parametrize(
    "actor", [BENJAMIN, INTAKE, Actor.system("vendor-match"), DIGEST_ACTOR], ids=str
)
def test_nobody_but_the_payment_job_ends_an_exception_as_paid_anyway(
    app: Engine, vendor: str, standin: FastAPI, actor: Actor
) -> None:
    built, invoice, _, wise_id, _ = held(app, vendor, standin)
    (stop,) = open_exceptions(app, invoice)
    wise_says(standin, wise_id, SENT)
    # Record sent without ending it, as the owner would; then try as someone else.
    with client_for(Through(standin)) as wise, pytest.MonkeyPatch.context() as patch:
        patch.setattr("argus.payments.paid._paid_after_hold", lambda *a, **k: None)
        track_transfers(app, wise, runs=[built.run_id])
    assert status_of(app, invoice) is S.EXCEPTION

    with pytest.raises(CaseRuleBroken), unit_of_work(app, actor) as db:
        resolve_exception(
            db, stop.id, Outcome.PAID_ANYWAY, resolution="Wise paid it", case_to=S.PAID
        )
    assert status_of(app, invoice) is S.EXCEPTION
    # The page never offers it either.
    with app.connect() as db:
        offered = [c.outcome for c in open_case_exception(db, stop.id).choices]
    assert Outcome.PAID_ANYWAY not in offered
    with pytest.raises(Exception), unit_of_work(app, BENJAMIN) as db:  # noqa: B017
        resolve_from_page(db, stop.id, Outcome.PAID_ANYWAY, "Wise paid it")

    # The payment job may.
    with unit_of_work(app, RUN_ACTOR) as db:
        resolve_exception(db, stop.id, Outcome.PAID_ANYWAY, case_to=S.PAID)
    assert status_of(app, invoice) is S.PAID


def test_the_payment_job_cannot_end_it_before_wise_sent_the_money(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    _, invoice, _, _, _ = held(app, vendor, standin)
    (stop,) = open_exceptions(app, invoice)

    with (
        pytest.raises(CaseRuleBroken, match="Wise has not sent the payment"),
        unit_of_work(app, RUN_ACTOR) as db,
    ):
        resolve_exception(db, stop.id, Outcome.PAID_ANYWAY, case_to=S.PAID)
    assert status_of(app, invoice) is S.EXCEPTION


def test_the_payment_job_cannot_end_it_while_another_exception_is_open(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    _, _, stop = sent_but_not_ended(app, vendor, standin)

    with (
        pytest.raises(CaseRuleBroken, match="has another open exception"),
        unit_of_work(app, RUN_ACTOR) as db,
    ):
        resolve_exception(db, stop, Outcome.PAID_ANYWAY, case_to=S.PAID)


def test_paid_anyway_is_refused_for_any_other_exception(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    _, invoice, _ = sent_but_not_ended(app, vendor, standin)
    (other,) = [e for e in open_exceptions(app, invoice) if e.reason != "transfer_to_remove"]

    with (
        pytest.raises(CaseRuleBroken, match="only a transfer to remove after a hold"),
        unit_of_work(app, RUN_ACTOR) as db,
    ):
        resolve_exception(db, other.id, Outcome.PAID_ANYWAY)
    with unit_of_work(app, INTAKE) as db:
        exception_id = open_exception(db, ExceptionReason.AUDIT_COPY_FAILED, "Copy failed.")
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        resolve_exception(db, exception_id, Outcome.PAID_ANYWAY)


def test_paid_anyway_goes_to_paid_and_paid_comes_only_from_paid_anyway(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, stop = sent_but_not_ended(app, vendor, standin)
    (other,) = [e for e in open_exceptions(app, invoice) if e.reason != "transfer_to_remove"]
    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, other.id, Outcome.ACCEPTED_WITH_COMMENT, resolution="Checked")

    # Ending it with another word does not lead to Paid.
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        resolve_exception(db, stop, Outcome.RETRIED, case_to=S.PAID)
    # Paid anyway does not lead back into the run or the pool.
    for target in (S.IN_PAYMENT_RUN, S.BOOKED):
        with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
            resolve_exception(db, stop, Outcome.PAID_ANYWAY, case_to=target)
    # Without its exception ended, the case does not move to Paid.
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        move_case(db, invoice, expected=S.EXCEPTION, to=S.PAID)
    assert status_of(app, invoice) is S.EXCEPTION

    assert track(app, standin, built, days_later(1)).paid_after_hold == 1
    assert status_of(app, invoice) is S.PAID


def test_only_the_database_writes_the_event_and_the_line(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, _, wise_id, _ = held(app, vendor, standin)
    wise_says(standin, wise_id, SENT)
    track(app, standin, built)
    (line,) = lines_of(app, built.run_id)

    with pytest.raises(Exception), unit_of_work(app, RUN_ACTOR) as db:  # noqa: B017
        db.execute(
            text(
                "insert into audit_event (case_id, event_type, details)"
                " values (:c, 'paid_after_hold', '{}')"
            ),
            {"c": invoice},
        )
    for actor in (RUN_ACTOR, BENJAMIN, INTAKE):
        with pytest.raises(Exception), unit_of_work(app, actor) as db:  # noqa: B017
            db.execute(
                text(
                    "insert into payment_digest_line (kind, run_id, case_id)"
                    " values ('paid_after_hold', :r, :c)"
                ),
                {"r": built.run_id, "c": invoice},
            )
    with pytest.raises(Exception), unit_of_work(app, DIGEST_ACTOR) as db:  # noqa: B017
        db.execute(
            text("update payment_digest_line set case_id = null where id = :i"), {"i": line.id}
        )


# --- AC: a later bounce takes the Paid status back as in #242 ---


def test_a_bounce_after_paid_anyway_sends_the_invoice_to_a_failed_payment(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, credit, wise_id, _ = held(app, vendor, standin)
    wise_says(standin, wise_id, SENT)
    track(app, standin, built)
    wise_says(standin, wise_id, "bounced_back")

    result = track(app, standin, built, days_later(1))

    assert result.bounced == 2
    assert status_of(app, invoice) is S.EXCEPTION
    assert status_of(app, credit) is S.BOOKED
    (failed,) = open_exceptions(app, invoice)
    assert failed.reason == ExceptionReason.PAYMENT_FAILED.value
    assert failed.facts["after_sent"] is True
    # The paid anyway step stays on the trail.
    assert len(events(app, invoice, "paid_after_hold")) == 1


# --- AC: NF-04 holds ---


def test_no_funding_path_appears() -> None:
    found = subprocess.run(
        [sys.executable, "tools/check_no_funding_paths.py"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert found.returncode == 0, found.stdout + found.stderr
