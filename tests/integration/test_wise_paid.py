"""Marking invoices as paid once Wise has sent the money, against a real database (#51).

Covers PY-11, NF-01 and NF-05. Each test hands a run to the Wise stand in (#50) through the real
Wise client, then moves the transfer to a status in the stand in, as the Wise sandbox's
simulation calls do, and lets the payment run job read it. Every test runs as ``argus_app``.

The Wise sandbox run is at the end: it is skipped unless ``WISE_SANDBOX_TOKEN`` and
``WISE_SANDBOX_PROFILE_ID`` are set. Its simulation calls are made by the test itself, never by
ARGUS, and are not on ARGUS's allowlist.
"""

import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import Engine, text

from argus.cases.model import Actor, CaseKind, ClosedReason, ExceptionReason, Outcome
from argus.cases.model import CaseStatus as S
from argus.cases.store import CaseRuleBroken, move_case, resolve_exception, unit_of_work
from argus.intake.mode import IntakeMode
from argus.invoices_page.resolve import BACK_TO_POOL_AFTER_FAILED, choices_for, resolve_from_page
from argus.invoices_page.trail import describe
from argus.payments.choices import PaymentChoice
from argus.payments.handover import _record_plan
from argus.payments.paid import FAILED, SENT, WAITING, PaidPass, status_kind, track_transfers
from argus.payments.run import RUN_ACTOR, BuiltRun
from argus.wise import WiseClient
from tests.integration import test_wise_handover
from tests.integration.conftest import set_mode
from tests.integration.test_case_store import status_of
from tests.integration.test_payment_run import (
    BENJAMIN,
    INTAKE,
    build,
    choose,
    events,
    fresh_run,
    hand_over_all,
    open_item,
)
from tests.integration.test_payment_transfers import DATEV_IBAN
from tests.integration.test_wise_handover import (
    Refuse,
    Through,
    a_run_ready,
    hand_over,
    records,
)
from tests.unit.wise_helpers import TOKEN, client_for

# The fixtures of the hand over tests: a fresh vendor, the Wise stand in, and no run of another
# test left open.
vendor = test_wise_handover.vendor
standin = test_wise_handover.standin
no_run_left_open = test_wise_handover.no_run_left_open

pytestmark = [
    pytest.mark.req("PY-11", "NF-01", "NF-05"),
    pytest.mark.usefixtures("live"),
]


def handed_over(app: Engine, vendor: str, standin: FastAPI) -> tuple[BuiltRun, int, int, int]:
    """A run handed to the stand in: the run, the vendor's invoice and credit note, and the
    Wise transfer ID of their transfer."""
    built = a_run_ready(app, vendor)
    with client_for(Through(standin)) as wise:
        assert hand_over(app, wise, built).handed_over == 1
    mine = [d.case_id for d in built.taken if d.candidate.partner_account == vendor]
    with app.connect() as db:
        kinds: dict[int, str] = dict(
            db.execute(
                text("select id, kind::text from invoice_case where id = any(:c)"), {"c": mine}
            ).all()
        )
    invoice = next(c for c, k in kinds.items() if k == CaseKind.INCOMING_INVOICE.value)
    credit = next(c for c, k in kinds.items() if k == CaseKind.INCOMING_CREDIT_NOTE.value)
    (transfer,) = [t for t in records(standin).transfers.values() if t["reference"] == "RE-5001-1"]
    return built, invoice, credit, transfer["id"]


def wise_says(standin: FastAPI, wise_transfer_id: int, status: str) -> None:
    """Move the transfer in the stand in, as Wise does once Benjamin funds the batch."""
    records(standin).transfers[wise_transfer_id]["status"] = status


def track(app: Engine, standin: FastAPI, built: BuiltRun) -> PaidPass:
    with client_for(Through(standin)) as wise:
        return track_transfers(app, wise, runs=[built.run_id])


def statuses(app: Engine, wise_transfer_id: int) -> list[str]:
    with app.connect() as db:
        return list(
            db.execute(
                text(
                    "select s.status from wise_transfer_status s"
                    " join wise_payment w on w.id = s.wise_payment_id"
                    " where w.wise_transfer_id = :t order by s.id"
                ),
                {"t": wise_transfer_id},
            ).scalars()
        )


def open_exceptions(app: Engine, case_id: int) -> list[Any]:
    with app.connect() as db:
        return list(
            db.execute(
                text(
                    "select id, reason::text as reason, detail, facts from exception_item"
                    " where case_id = :c and resolved_at is null"
                ),
                {"c": case_id},
            ).all()
        )


# --- AC: sent marks every invoice and credit note of the transfer as Paid ---


def test_a_sent_transfer_marks_its_invoice_and_credit_note_paid(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, credit, wise_id = handed_over(app, vendor, standin)
    wise_says(standin, wise_id, SENT)

    result = track(app, standin, built)

    assert (result.changed, result.paid, result.failed) == (1, 2, 0)
    assert status_of(app, invoice) is S.PAID
    assert status_of(app, credit) is S.PAID
    assert statuses(app, wise_id) == [SENT]
    for case_id in (invoice, credit):
        (event,) = events(app, case_id, "wise_transfer_status_changed")
        assert event["actor"] == "payment-run"
        assert event["payment_run_id"] == built.run_id
        details = event["details"]
        assert details["wise_transfer_id"] == wise_id
        assert (details["old_status"], details["new_status"], details["kind"]) == (
            None,
            SENT,
            "sent",
        )
        assert DATEV_IBAN not in json.dumps(details) and TOKEN not in json.dumps(details)
        assert describe("wise_transfer_status_changed", None, None, details).startswith(
            f"Wise reported transfer {wise_id} in the "
        )
        assert describe("wise_transfer_status_changed", None, None, details).endswith(
            "as sent to the vendor"
        )
        with app.connect() as db:
            moved: str = db.execute(
                text(
                    "select actor from audit_event where case_id = :c"
                    " and event_type = 'status_changed' and to_status = 'paid'"
                ),
                {"c": case_id},
            ).scalar_one()
        assert moved == "payment-run"


def test_after_sent_argus_does_not_read_the_transfer_again_the_same_day(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    """After sent ARGUS reads once a day for 30 days, for a bounce (#242,
    tests/integration/test_wise_bounce_after_sent.py), not on every sweep."""
    built, invoice, _, wise_id = handed_over(app, vendor, standin)
    wise_says(standin, wise_id, SENT)
    track(app, standin, built)

    with client_for(Refuse()) as wise:
        again = track_transfers(app, wise, runs=[built.run_id])

    assert (again.read, again.changed, again.failed) == (0, 0, 0)
    assert status_of(app, invoice) is S.PAID


# --- AC: cancelled, refunded or bounced: invoices to the queue, credit notes back to Booked ---


@pytest.mark.parametrize("status", sorted(FAILED))
def test_a_failed_transfer_puts_its_invoice_in_the_queue_and_its_credit_note_back(
    app: Engine, vendor: str, standin: FastAPI, status: str
) -> None:
    built, invoice, credit, wise_id = handed_over(app, vendor, standin)
    wise_says(standin, wise_id, status)

    result = track(app, standin, built)

    assert (result.changed, result.paid, result.failed_cases, result.failed) == (1, 0, 2, 0)
    assert status_of(app, invoice) is S.EXCEPTION
    (exception,) = open_exceptions(app, invoice)
    assert exception.reason == ExceptionReason.PAYMENT_FAILED.value
    assert f"Wise transfer {wise_id}" in exception.detail
    assert "the vendor was not paid" in exception.detail
    assert "put the invoice back in the pool" in exception.detail
    assert exception.facts == {
        "run_id": built.run_id,
        "wise_transfer_id": wise_id,
        "wise_status": status,
    }
    # The credit note is back in the pool, out of the run, to be offset next time.
    assert status_of(app, credit) is S.BOOKED
    assert open_item(app, credit) is None
    (event,) = events(app, invoice, "wise_transfer_status_changed")
    assert (event["details"]["new_status"], event["details"]["kind"]) == (status, "failed")
    # Nothing more is read once Wise said it failed.
    with client_for(Refuse()) as wise:
        after = track_transfers(app, wise, runs=[built.run_id])
    assert (after.read, after.failed) == (0, 0)


def test_benjamin_puts_a_failed_invoice_back_in_the_pool(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, credit, wise_id = handed_over(app, vendor, standin)
    wise_says(standin, wise_id, "bounced_back")
    track(app, standin, built)
    (exception,) = open_exceptions(app, invoice)
    choices = choices_for(
        ExceptionReason.PAYMENT_FAILED, CaseKind.INCOMING_INVOICE, S.IN_PAYMENT_RUN, 0
    )
    assert choices == (BACK_TO_POOL_AFTER_FAILED,)

    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(
            db,
            exception.id,
            Outcome.PUT_BACK_IN_POOL,
            resolution="Vendor bank closed the account, new IBAN in DATEV",
            case_to=BACK_TO_POOL_AFTER_FAILED.case_to,
        )

    assert status_of(app, invoice) is S.BOOKED
    assert open_item(app, invoice) is None  # out of the run, a later run takes it

    # The next run takes the invoice and its credit note again and hands them over, although
    # their old transfer stays in the first run as it was handed over.
    hand_over_all(app, [build(app, fresh_run()).run_id])
    assert status_of(app, invoice) is S.IN_PAYMENT_RUN
    assert status_of(app, credit) is S.IN_PAYMENT_RUN
    with app.connect() as db:
        runs: list[int] = list(
            db.execute(
                text(
                    "select distinct w.run_id from wise_payment w"
                    " join payment_transfer_case l on l.transfer_id = w.transfer_id"
                    " where l.case_id = :c and w.wise_transfer_id is not null"
                ),
                {"c": invoice},
            ).scalars()
        )
    assert len(set(runs)) == 2


def test_a_failed_invoice_is_rejected_only_by_a_person_with_a_reason(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    """Since #242 a failed invoice may be closed as rejected, but only by a person with a
    reason (tests/integration/test_wise_payment_notes.py has the rest)."""
    built, invoice, _, wise_id = handed_over(app, vendor, standin)
    wise_says(standin, wise_id, "cancelled")
    track(app, standin, built)
    (exception,) = open_exceptions(app, invoice)

    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        resolve_exception(
            db,
            exception.id,
            Outcome.REJECTED,
            resolution="Not ours",
            case_to=S.CLOSED,
            closed_reason=ClosedReason.REJECTED,
        )
    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(
            db,
            exception.id,
            Outcome.REJECTED,
            resolution="Not ours",
            case_to=S.CLOSED,
            closed_reason=ClosedReason.REJECTED,
        )
    assert status_of(app, invoice) is S.CLOSED


# --- AC: still waiting changes nothing; a status ARGUS does not know is not guessed ---


def test_a_waiting_transfer_changes_nothing(app: Engine, vendor: str, standin: FastAPI) -> None:
    built, invoice, credit, wise_id = handed_over(app, vendor, standin)

    first = track(app, standin, built)  # the stand in starts at incoming_payment_waiting
    again = track(app, standin, built)
    wise_says(standin, wise_id, "processing")
    # While it waits for funding, ARGUS reads it at most once an hour (#242).
    with client_for(Through(standin)) as wise:
        third = track_transfers(
            app, wise, runs=[built.run_id], now=datetime.now(UTC) + timedelta(minutes=61)
        )

    assert (first.changed, again.changed, third.changed) == (1, 0, 1)
    assert statuses(app, wise_id) == ["incoming_payment_waiting", "processing"]
    assert status_of(app, invoice) is S.IN_PAYMENT_RUN
    assert status_of(app, credit) is S.IN_PAYMENT_RUN
    changes = events(app, invoice, "wise_transfer_status_changed")
    assert [(e["details"]["old_status"], e["details"]["new_status"]) for e in changes] == [
        (None, "incoming_payment_waiting"),
        ("incoming_payment_waiting", "processing"),
    ]


def test_an_unknown_status_is_logged_and_the_cases_stay(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, credit, wise_id = handed_over(app, vendor, standin)
    wise_says(standin, wise_id, "charged_back")

    result = track(app, standin, built)

    assert (result.changed, result.unknown) == (1, 1)
    assert status_of(app, invoice) is S.IN_PAYMENT_RUN
    assert status_of(app, credit) is S.IN_PAYMENT_RUN
    assert open_exceptions(app, invoice) == []
    (event,) = events(app, invoice, "wise_transfer_status_changed")
    assert event["details"]["kind"] == "unknown"
    assert "a status ARGUS does not know" in describe(
        "wise_transfer_status_changed", None, None, event["details"]
    )
    # Not final: ARGUS keeps reading, and a later sent still marks it paid.
    wise_says(standin, wise_id, SENT)
    assert track(app, standin, built).paid == 2
    assert status_of(app, invoice) is S.PAID


# --- AC: shadow mode reads nothing from Wise ---


def test_in_shadow_mode_nothing_is_read_from_wise(
    app: Engine, owner: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, _, wise_id = handed_over(app, vendor, standin)
    wise_says(standin, wise_id, SENT)
    set_mode(owner, IntakeMode.SHADOW)

    with client_for(Refuse()) as wise:
        result = track_transfers(app, wise, runs=[built.run_id])

    assert result == PaidPass()
    assert status_of(app, invoice) is S.IN_PAYMENT_RUN


def test_without_wise_nothing_is_read(app: Engine, vendor: str, standin: FastAPI) -> None:
    built, invoice, _, _ = handed_over(app, vendor, standin)
    assert track_transfers(app, None, runs=[built.run_id]) == PaidPass()
    assert status_of(app, invoice) is S.IN_PAYMENT_RUN


def test_a_read_that_fails_is_tried_again_on_the_next_sweep(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, _, wise_id = handed_over(app, vendor, standin)
    wise_says(standin, wise_id, SENT)

    def refuse_reads(request: httpx.Request, response: httpx.Response) -> httpx.Response:
        if request.url.path.startswith("/v1/transfers/"):
            return httpx.Response(503, json={"errors": [{"code": "unavailable"}]})
        return response

    with client_for(Through(standin, refuse_reads)) as wise:
        result = track_transfers(app, wise, runs=[built.run_id])
    assert (result.read, result.failed) == (0, 1)
    assert status_of(app, invoice) is S.IN_PAYMENT_RUN

    assert track(app, standin, built).paid == 2


# --- The database keeps the rules ---


def test_a_case_in_a_run_is_paid_only_after_wise_said_sent(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    _, invoice, _, _ = handed_over(app, vendor, standin)

    for actor in (RUN_ACTOR, INTAKE, BENJAMIN):
        with pytest.raises(CaseRuleBroken), unit_of_work(app, actor) as db:
            move_case(db, invoice, expected=S.IN_PAYMENT_RUN, to=S.PAID)
    assert status_of(app, invoice) is S.IN_PAYMENT_RUN


def test_only_the_payment_run_job_records_a_wise_status(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, _, _, wise_id = handed_over(app, vendor, standin)
    with app.connect() as db:
        payment_id: int = db.execute(
            text("select id from wise_payment where wise_transfer_id = :t"), {"t": wise_id}
        ).scalar_one()

    for actor in (INTAKE, BENJAMIN, Actor.system("bank-import")):
        with pytest.raises(CaseRuleBroken), unit_of_work(app, actor) as db:
            db.execute(
                text(
                    "insert into wise_transfer_status (wise_payment_id, status)"
                    " values (:p, 'outgoing_payment_sent')"
                ),
                {"p": payment_id},
            )
    # The job may not record the same status twice, nor change or remove one.
    with unit_of_work(app, RUN_ACTOR) as db:
        db.execute(
            text(
                "insert into wise_transfer_status (wise_payment_id, status)"
                " values (:p, 'processing')"
            ),
            {"p": payment_id},
        )
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(
            text(
                "insert into wise_transfer_status (wise_payment_id, status)"
                " values (:p, 'processing')"
            ),
            {"p": payment_id},
        )
    for sql in (
        "update wise_transfer_status set status = 'outgoing_payment_sent'"
        " where wise_payment_id = :p",
        "delete from wise_transfer_status where wise_payment_id = :p",
    ):
        with pytest.raises(Exception), unit_of_work(app, RUN_ACTOR) as db:  # noqa: B017
            db.execute(text(sql), {"p": payment_id})
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(
            text(
                "insert into audit_event (payment_run_id, event_type, details)"
                " values (:r, 'wise_transfer_status_changed', '{}')"
            ),
            {"r": built.run_id},
        )


def test_no_status_is_recorded_for_a_run_not_handed_over(app: Engine, vendor: str) -> None:
    built = a_run_ready(app, vendor)
    assert _record_plan(app, built.run_id, built.run.planned, frozenset({"EUR"}))
    with app.connect() as db:
        payment_id: int = db.execute(
            text("select id from wise_payment where run_id = :r limit 1"), {"r": built.run_id}
        ).scalar_one()
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(
            text(
                "insert into wise_transfer_status (wise_payment_id, status)"
                " values (:p, 'outgoing_payment_sent')"
            ),
            {"p": payment_id},
        )


@pytest.mark.parametrize(
    "status",
    [SENT, *sorted(FAILED), *sorted(WAITING), "charged_back", "unknown", "something_new"],
)
def test_the_job_and_the_database_sort_a_status_the_same_way(app: Engine, status: str) -> None:
    with app.connect() as db:
        kind: str = db.execute(text("select wise_status_kind(:s)"), {"s": status}).scalar_one()
    assert kind == status_kind(status)


# --- The Wise sandbox, only with a token (never in CI) ---

SANDBOX = "https://api.wise-sandbox.com"


@pytest.mark.skipif(
    not (os.environ.get("WISE_SANDBOX_TOKEN") and os.environ.get("WISE_SANDBOX_PROFILE_ID")),
    reason="WISE_SANDBOX_TOKEN and WISE_SANDBOX_PROFILE_ID are not set",
)
@pytest.mark.parametrize("end", ["sent", "cancelled"])
def test_sent_and_cancelled_against_the_wise_sandbox(app: Engine, vendor: str, end: str) -> None:
    """Hands a run to the sandbox, then moves the transfer with the sandbox's simulation calls.
    Those calls are made here, with a plain HTTP client, never through ARGUS's Wise client."""
    token = os.environ["WISE_SANDBOX_TOKEN"]
    profile = int(os.environ["WISE_SANDBOX_PROFILE_ID"])
    built = a_run_ready(app, vendor)
    with WiseClient(SecretStr(token), profile, SANDBOX) as wise:
        assert hand_over(app, wise, built).handed_over == 1
        with app.connect() as db:
            wise_id: int = db.execute(
                text("select wise_transfer_id from wise_payment where run_id = :r limit 1"),
                {"r": built.run_id},
            ).scalar_one()
        steps = ["processing", "funds_converted", "outgoing_payment_sent"] if end == "sent" else []
        with httpx.Client(
            base_url=SANDBOX, headers={"Authorization": f"Bearer {token}"}
        ) as simulate:
            for step in steps:
                simulate.get(f"/v1/simulation/transfers/{wise_id}/{step}").raise_for_status()
            if end == "cancelled":
                simulate.put(f"/v1/transfers/{wise_id}/cancel").raise_for_status()
        result = track_transfers(app, wise, runs=[built.run_id])
    assert result.failed == 0
    print(f"sandbox {end}: transfer {wise_id}, statuses {statuses(app, wise_id)}")


# --- A late status of an old transfer, for a case that moved on to a later run (PR 238 review) ---


def moved_to_a_later_run(
    app: Engine, vendor: str, standin: FastAPI
) -> tuple[BuiltRun, BuiltRun, int, int, int]:
    """Run 1 hands invoice X over (Wise transfer A). Benjamin holds X after the hand over,
    removes it in Wise, puts it back in the pool and lifts the hold. Run 2 hands X over again."""
    built, invoice, credit, wise_a = handed_over(app, vendor, standin)
    choose(app, invoice, PaymentChoice.HOLD, "Hold after hand over")
    (exception,) = open_exceptions(app, invoice)
    with unit_of_work(app, BENJAMIN) as db:
        resolve_from_page(db, exception.id, Outcome.PUT_BACK_IN_POOL, "Removed in Wise")
    choose(app, invoice, PaymentChoice.RELEASE, "Pay it in the next run")
    later = build(app, fresh_run())
    hand_over_all(app, [later.run_id])
    assert status_of(app, invoice) is S.IN_PAYMENT_RUN
    assert open_item(app, invoice).run_id == later.run_id
    return built, later, invoice, credit, wise_a


def run_exceptions(app: Engine, run_id: int) -> list[Any]:
    with app.connect() as db:
        return list(
            db.execute(
                text(
                    "select detail, facts from exception_item"
                    " where reason::text = 'payment_handover_failed' and resolved_at is null"
                    "   and facts ->> 'run_id' = :r"
                ),
                {"r": str(run_id)},
            ).all()
        )


def test_a_late_cancel_of_an_old_transfer_leaves_the_case_in_its_later_run(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, later, invoice, credit, wise_a = moved_to_a_later_run(app, vendor, standin)
    wise_says(standin, wise_a, "cancelled")

    result = track(app, standin, built)

    assert (result.changed, result.failed) == (1, 0)
    assert status_of(app, invoice) is S.IN_PAYMENT_RUN
    assert open_item(app, invoice).run_id == later.run_id
    assert open_exceptions(app, invoice) == []
    assert run_exceptions(app, built.run_id) == []
    # The credit note stayed in run 1 with transfer A, so it goes back to the pool.
    assert status_of(app, credit) is S.BOOKED


def test_a_late_sent_of_an_old_transfer_warns_benjamin_of_a_second_payment(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, later, invoice, credit, wise_a = moved_to_a_later_run(app, vendor, standin)
    wise_says(standin, wise_a, SENT)

    result = track(app, standin, built)

    assert (result.changed, result.left_run, result.failed) == (1, 1, 0)
    assert statuses(app, wise_a) == [SENT]  # recorded, not failing on every sweep
    assert status_of(app, invoice) is S.IN_PAYMENT_RUN  # untouched in its later run
    assert open_item(app, invoice).run_id == later.run_id
    assert status_of(app, credit) is S.PAID  # still in run 1, paid by transfer A
    (exception,) = run_exceptions(app, built.run_id)
    assert "The vendor may be paid twice" in exception.detail
    assert "RE-5001-1" in exception.detail
    assert exception.facts["problem"] == "sent_after_leaving_run"
    assert exception.facts["case_ids"] == [invoice]
    assert exception.facts["wise_transfer_id"] == wise_a
    # Once only: Wise has given its last word, nothing more is read.
    assert track(app, standin, built).read == 0
    assert len(run_exceptions(app, built.run_id)) == 1
