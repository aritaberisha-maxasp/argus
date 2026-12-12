"""Handing a payment run to Wise as unfunded batch groups, against a real database (#50).

Covers PY-08, NF-04, VM-04, NF-01, NF-05 and the three points from the review of PR 236. Every
test here runs as ``argus_app`` and talks to the Wise stand in through the real Wise client and
its allowlist. The AC-4 scenario itself is in tests/acceptance/test_ac4_payment_run.py.

The Wise sandbox run is at the end: it is skipped unless ``WISE_SANDBOX_TOKEN`` and
``WISE_SANDBOX_PROFILE_ID`` are set, so normal CI never needs them.
"""

import json
import os
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, text

from argus.app import create_app
from argus.auth import Role
from argus.cases.model import CaseKind, ExceptionReason
from argus.cases.model import CaseStatus as S
from argus.cases.store import CaseRuleBroken, open_exception, unit_of_work
from argus.documents.store import MemoryDocumentStore
from argus.intake.mode import IntakeMode
from argus.payments.choices import PaymentChoice
from argus.payments.handover import (
    HandoverPass,
    _record_plan,
    hand_over_runs,
    release_missed_runs,
)
from argus.payments.run import RUN_ACTOR, BuiltRun
from argus.payments.summary import send_summaries
from argus.wise import WiseClient
from standins.entra.app import FakeEntra
from standins.wise.app import create_app as create_wise_standin
from tests.integration.conftest import set_mode
from tests.integration.test_case_store import new_case, status_of, walk
from tests.integration.test_payment_run import (
    ADMIN_ID,
    BENJAMIN,
    FINANCE_ID,
    INTAKE,
    Notes,
    booked,
    build,
    choose,
    events,
    fresh_run,
    hand_over_all,
)
from tests.integration.test_payment_transfers import (
    CREDIT,
    DATEV_IBAN,
    DUE,
    USD_IBAN,
    StubDatev,
    account,
    in_usd,
    prepare,
)
from tests.unit.wise_helpers import PROFILE_ID, TOKEN, client_for, standin_transport

pytestmark = [
    pytest.mark.req("PY-08", "NF-04", "VM-04", "NF-01", "NF-05"),
    pytest.mark.usefixtures("live"),
]

INVOICE_IBAN = "DE02100100109307118603"  # a well known test IBAN, not a real vendor's


@pytest.fixture(autouse=True)
def no_run_left_open(app: Engine, owner: Engine, live: None) -> Iterator[None]:
    """Hand over the runs of other tests first, so a release here touches only this test's
    run, and hand over one more run that takes what other tests left in the pool, so this
    test's run holds only its own cases. Afterwards the owner closes the runs this test left
    open, with the triggers off for this one statement: clean up only (the same as
    tests/integration/test_payment_summary.py)."""
    hand_over_all(app)
    hand_over_all(app, [build(app, fresh_run()).run_id])
    with owner.connect() as db:
        before: int = db.execute(text("select coalesce(max(id), 0) from payment_run")).scalar_one()
    yield
    with owner.begin() as db:
        db.execute(text("set local session_replication_role = replica"))
        db.execute(
            text(
                "update payment_run set handed_over_at = clock_timestamp()"
                " where id > :before and handed_over_at is null and released_at is null"
            ),
            {"before": before},
        )


@pytest.fixture
def vendor() -> str:
    return f"7{uuid.uuid4().int % 10**7:07d}"


@pytest.fixture
def standin() -> FastAPI:
    return create_wise_standin(token=TOKEN)


def records(standin: FastAPI) -> Any:
    return standin.state.records


class Through(httpx.BaseTransport):
    """The stand in, with a hook that sees each request and may change or drop the answer."""

    def __init__(
        self,
        standin: FastAPI,
        hook: Callable[[httpx.Request, httpx.Response], httpx.Response] | None = None,
    ) -> None:
        self.inner = standin_transport(standin)
        self.hook = hook
        self.calls: list[tuple[str, str]] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        response = self.inner.handle_request(request)
        response.read()
        return self.hook(request, response) if self.hook else response


class Refuse(httpx.BaseTransport):
    """Wise must not be called at all."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Wise was called: {request.method} {request.url.path}")


def a_run_ready(
    app: Engine, vendor: str, datev: StubDatev | None = None, *, cents: int = 100000
) -> BuiltRun:
    """A run with one invoice and one credit note of ``vendor``, transfers prepared and the
    summary sent, as the sweep has it on the hand over day before the hand over."""
    booked(app, vendor, due=DUE, gross_cents=cents, document_number="RE-5001-1")
    booked(app, vendor, kind=CREDIT, gross_cents=5000, document_number="GS-5001-1")
    built = build(app, fresh_run())
    prepare(app, built, datev)
    assert send_summaries(app, Notes(), built.run.handover, runs=[built.run_id]).sent == 1
    return built


def hand_over(app: Engine, wise: WiseClient, built: BuiltRun, **kwargs: Any) -> HandoverPass:
    return hand_over_runs(app, wise, built.run.handover, runs=[built.run_id], **kwargs)


def release(app: Engine, built: BuiltRun, **kwargs: Any) -> HandoverPass:
    return release_missed_runs(
        app, built.run.handover + timedelta(days=1), runs=[built.run_id], **kwargs
    )


def run_row(app: Engine, run_id: int) -> Any:
    with app.connect() as db:
        return db.execute(text("select * from payment_run where id = :r"), {"r": run_id}).one()


def wise_rows(app: Engine, run_id: int, vendor: str | None = None) -> tuple[list[Any], list[Any]]:
    """The batch groups of a run and its Wise payments, those of ``vendor`` only when given
    (other tests leave cases in the pool that a run here takes too)."""
    with app.connect() as db:
        groups = db.execute(
            text("select * from wise_batch_group where run_id = :r order by id"), {"r": run_id}
        ).all()
        payments = db.execute(
            text(
                "select w.* from wise_payment w join payment_transfer t on t.id = w.transfer_id"
                " where w.run_id = :r and (cast(:v as text) is null or t.vendor_account = :v)"
                " order by w.id"
            ),
            {"r": run_id, "v": vendor},
        ).all()
    return list(groups), list(payments)


def run_events(app: Engine, run_id: int, event_type: str) -> list[dict[str, Any]]:
    with app.connect() as db:
        rows = db.execute(
            text(
                "select case_id, actor, details from audit_event"
                " where payment_run_id = :r and event_type = :t order by chain_seq"
            ),
            {"r": run_id, "t": event_type},
        ).mappings()
        return [dict(r) for r in rows]


def handover_exceptions(app: Engine, run_id: int) -> list[Any]:
    with app.connect() as db:
        return list(
            db.execute(
                text(
                    "select id, case_id, detail, facts, resolved_at from exception_item"
                    " where reason::text = 'payment_handover_failed'"
                    "   and facts ->> 'run_id' = :r order by id"
                ),
                {"r": str(run_id)},
            ).all()
        )


def live_transfers(app: Engine, run_id: int, vendor: str) -> list[Any]:
    with app.connect() as db:
        return list(
            db.execute(
                text(
                    "select * from payment_transfer where run_id = :r and withdrawn_at is null"
                    " and vendor_account = :v order by id"
                ),
                {"r": run_id, "v": vendor},
            ).all()
        )


# --- AC: one batch group per currency, the transfers of #48, completed, never funded ---


def test_a_run_goes_to_wise_as_completed_unfunded_batch_groups(
    app: Engine, owner: Engine, vendor: str, standin: FastAPI
) -> None:
    eur = booked(app, vendor, due=DUE, gross_cents=100000, document_number="RE-5002-1")
    credit = booked(app, vendor, kind=CREDIT, gross_cents=5000, document_number="GS-5002-1")
    usd = booked(app, vendor, due=DUE, gross_cents=7000, document_number="RE-5002-2")
    in_usd(owner, usd)
    built = build(app, fresh_run())
    datev = StubDatev({vendor: account(vendor, (DATEV_IBAN, "EUR"), (USD_IBAN, "USD"))})
    prepare(app, built, datev)
    send_summaries(app, Notes(), built.run.handover, runs=[built.run_id])
    transport = Through(standin)

    with client_for(transport) as wise:
        result = hand_over(app, wise, built, balances=frozenset({"EUR", "USD"}))

    assert (result.handed_over, result.completed, result.read_back, result.failed) == (1, 2, 2, 0)
    assert result.differences == 0
    r = records(standin)
    groups = {g["sourceCurrency"]: g for g in r.batch_groups.values()}
    assert set(groups) == {"EUR", "USD"}
    assert all(g["status"] == "COMPLETED" for g in groups.values())
    by_target = {t["targetCurrency"]: t for t in r.transfers.values()}
    assert by_target["EUR"]["targetValue"] == 950.00  # invoice minus credit note
    assert by_target["USD"]["targetValue"] == 70.00
    assert groups["EUR"]["transferIds"] == [by_target["EUR"]["id"]]
    assert groups["USD"]["transferIds"] == [by_target["USD"]["id"]]
    assert all(t["status"] == "incoming_payment_waiting" for t in r.transfers.values())
    # Nothing but the allowlist: no funding, no release.
    assert not [path for _, path in transport.calls if "payment" in path.split("/")[-1]]
    assert all(
        method in ("GET", "POST", "PATCH") and "batch-payments" not in path
        for method, path in transport.calls
    )
    run = run_row(app, built.run_id)
    assert run.handed_over_at is not None and run.released_at is None
    wgroups, payments = wise_rows(app, built.run_id)
    assert all(g.completed_at and g.read_back_matches for g in wgroups)
    assert {p.wise_transfer_id for p in payments} == {t["id"] for t in r.transfers.values()}
    for case_id in (eur, credit, usd):
        assert status_of(app, case_id) is S.IN_PAYMENT_RUN
    assert len(run_events(app, built.run_id, "payment_run_handed_over")) == 1


def test_each_wise_call_that_changes_something_is_in_the_audit_log(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built = a_run_ready(app, vendor)
    with client_for(Through(standin)) as wise:
        hand_over(app, wise, built)

    r = records(standin)
    (transfer,) = [t for t in r.transfers.values() if t["reference"] == "RE-5001-1"]
    (group,) = [g for g in r.batch_groups.values() if transfer["id"] in g["transferIds"]]
    (created,) = run_events(app, built.run_id, "wise_batch_group_created")
    (recipient,) = run_events(app, built.run_id, "wise_recipient_created")
    added = run_events(app, built.run_id, "wise_transfer_added")
    (completed,) = run_events(app, built.run_id, "wise_batch_group_completed")
    (read_back,) = run_events(app, built.run_id, "wise_batch_group_read_back")
    assert created["details"]["wise_batch_group_id"] == group["id"]
    assert recipient["details"]["wise_recipient_id"] == transfer["targetAccount"]
    assert len(added) == 2  # the invoice and the credit note, on each case's trail
    for event in added:
        assert event["case_id"] is not None
        assert event["details"]["wise_transfer_id"] == transfer["id"]
        assert event["details"]["wise_quote_id"] == transfer["quoteUuid"]
        assert event["details"]["customer_transaction_id"] == transfer["customerTransactionId"]
        assert event["details"]["wise_batch_group_id"] == group["id"]
        assert event["details"]["run_id"] == built.run_id
        assert event["details"]["iban_last4"] == "3000"
        assert event["details"]["outcome"] == "done"
    assert completed["details"]["transfers"] == 1
    assert read_back["details"]["outcome"] == "matches"
    for event in (created, recipient, *added, completed, read_back):
        said = json.dumps(event["details"])
        assert DATEV_IBAN not in said and TOKEN not in said
        assert event["actor"] == "payment-run"


def test_the_application_cannot_write_the_wise_events(app: Engine, vendor: str) -> None:
    built = a_run_ready(app, vendor)
    for event_type in (
        "wise_batch_group_created",
        "wise_recipient_created",
        "wise_transfer_added",
        "wise_batch_group_completed",
        "wise_batch_group_read_back",
        "payment_run_released",
    ):
        with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
            db.execute(
                text(
                    "insert into audit_event (payment_run_id, event_type, details)"
                    " values (:r, :t, '{}')"
                ),
                {"r": built.run_id, "t": event_type},
            )


# --- AC: every transfer goes to the IBAN DATEV holds, never to the invoice's (VM-04) ---


def test_the_invoice_iban_is_never_paid(app: Engine, vendor: str, standin: FastAPI) -> None:
    case_id = new_case(
        app, CaseKind.INCOMING_INVOICE, partner_account=vendor, document_number="RE-5003-1"
    )
    reading = {
        "kind": "invoice",
        "fields": {
            "due_date": {"value": DUE.isoformat(), "source": "page_text"},
            "iban": {"value": INVOICE_IBAN, "source": "page_text"},
        },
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
    built = build(app, fresh_run())
    prepare(app, built, StubDatev({vendor: account(vendor, (DATEV_IBAN, "EUR"))}))
    send_summaries(app, Notes(), built.run.handover, runs=[built.run_id])

    with client_for(Through(standin)) as wise:
        assert hand_over(app, wise, built).handed_over == 1

    ibans = [r["details"]["IBAN"] for r in records(standin).recipients.values()]
    assert DATEV_IBAN in ibans
    assert INVOICE_IBAN not in ibans


def test_a_recipient_that_reads_back_with_another_iban_stops_the_run(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built = a_run_ready(app, vendor)

    def other_iban(request: httpx.Request, response: httpx.Response) -> httpx.Response:
        if request.method == "GET" and request.url.path.startswith("/v1/accounts/"):
            body = response.json()
            body["details"]["IBAN"] = INVOICE_IBAN
            return httpx.Response(200, json=body)
        return response

    with client_for(Through(standin, other_iban)) as wise:
        result = hand_over(app, wise, built)

    assert (result.handed_over, result.failed) == (0, 1)
    assert records(standin).transfers == {}
    assert run_row(app, built.run_id).handed_over_at is None
    (failed,) = run_events(app, built.run_id, "wise_call_failed")
    assert failed["details"]["step"] == "recipient_read_back"
    assert INVOICE_IBAN not in json.dumps(failed["details"])


# --- AC: only cases listed in the run, enforced by the database (compliance, PR 222) ---


def test_the_database_refuses_a_wise_payment_for_a_case_not_listed_in_the_run(
    app: Engine, vendor: str
) -> None:
    mine = a_run_ready(app, vendor)
    other = a_run_ready(app, f"7{uuid.uuid4().int % 10**7:07d}")
    assert _record_plan(app, other.run_id, other.run.planned, frozenset({"EUR"}))
    (group,), _ = wise_rows(app, other.run_id)
    (transfer,) = live_transfers(app, mine.run_id, vendor)

    with pytest.raises(CaseRuleBroken, match="not listed"), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(
            text(
                "insert into wise_payment"
                " (transfer_id, run_id, batch_group_id, customer_transaction_id)"
                " values (:t, :r, :g, :c)"
            ),
            {"t": transfer.id, "r": other.run_id, "g": group.id, "c": str(uuid.uuid4())},
        )


def test_a_wise_transfer_is_not_recorded_once_its_case_left_the_run(
    app: Engine, vendor: str
) -> None:
    built = a_run_ready(app, vendor)
    assert _record_plan(app, built.run_id, built.run.planned, frozenset({"EUR"}))
    _, (payment,) = wise_rows(app, built.run_id, vendor)
    with app.connect() as db:
        invoice: int = db.execute(
            text(
                "select case_id from payment_transfer_case where transfer_id = :t and"
                " signed_minor > 0"
            ),
            {"t": payment.transfer_id},
        ).scalar_one()
    choose(app, invoice, PaymentChoice.HOLD, "Wait for the vendor")  # leaves the run

    with pytest.raises(CaseRuleBroken, match="not listed"), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(
            text(
                "update wise_payment set recipient_id = 1, quote_id = 'q', wise_transfer_id = 99"
                " where id = :id"
            ),
            {"id": payment.id},
        )


def test_only_the_payment_run_job_writes_wise_payments(app: Engine, vendor: str) -> None:
    built = a_run_ready(app, vendor)
    (transfer,) = live_transfers(app, built.run_id, vendor)
    with pytest.raises(CaseRuleBroken, match="payment run job"), unit_of_work(app, BENJAMIN) as db:
        db.execute(
            text(
                "insert into wise_batch_group (run_id, source_currency, name)"
                " values (:r, 'EUR', :n)"
            ),
            {"r": built.run_id, "n": f"by hand {built.run_id}"},
        )
    assert _record_plan(app, built.run_id, built.run.planned, frozenset({"EUR"}))
    _, (payment,) = wise_rows(app, built.run_id, vendor)
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(text("delete from wise_payment where id = :id"), {"id": payment.id})
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(  # argus_app has no right to change the ID
            text("update wise_payment set customer_transaction_id = :c where id = :id"),
            {"c": str(uuid.uuid4()), "id": payment.id},
        )
    assert transfer.id == payment.transfer_id


# --- AC: summary first, and only what Benjamin saw (review of PR 236, point 1) ---


def test_without_a_sent_summary_nothing_goes_to_wise(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    booked(app, vendor, due=DUE, gross_cents=10000)
    built = build(app, fresh_run())
    prepare(app, built)

    with client_for(Refuse()) as wise:
        result = hand_over(app, wise, built)

    assert result == HandoverPass()
    with pytest.raises(CaseRuleBroken, match="summary"), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(
            text(
                "insert into wise_batch_group (run_id, source_currency, name)"
                " values (:r, 'EUR', :n)"
            ),
            {"r": built.run_id, "n": f"too early {built.run_id}"},
        )


def test_an_add_after_the_summary_waits_for_the_next_run(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    """Review of PR 237: Benjamin saw the run without it, so it goes to the next run."""
    built = a_run_ready(app, vendor)
    late = booked(app, vendor, due=DUE, gross_cents=3000, document_number="RE-5001-2")

    choose(app, late, PaymentChoice.ADD, "Pay it soon")

    assert status_of(app, late) is S.BOOKED
    with client_for(Through(standin)) as wise:
        assert hand_over(app, wise, built).handed_over == 1
    again = build(app, fresh_run())
    assert late in {d.case_id for d in again.taken}


def test_a_hold_after_the_summary_takes_its_vendor_out_and_the_rest_goes_to_wise(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    """Review of PR 237: the held invoice's vendor leaves the run with its credit note, the
    other vendors still go to Wise as Benjamin saw them."""
    other = f"7{uuid.uuid4().int % 10**7:07d}"
    held = booked(app, vendor, due=DUE, gross_cents=100000, document_number="RE-5004-1")
    credit = booked(app, vendor, kind=CREDIT, gross_cents=5000, document_number="GS-5004-1")
    paid = booked(app, other, due=DUE, gross_cents=20000, document_number="RE-5004-2")
    built = build(app, fresh_run())
    prepare(app, built)
    send_summaries(app, Notes(), built.run.handover, runs=[built.run_id])

    choose(app, held, PaymentChoice.HOLD, "Wait for the vendor")

    assert status_of(app, held) is S.BOOKED
    assert status_of(app, credit) is S.BOOKED  # left with its vendor's transfer
    assert live_transfers(app, built.run_id, vendor) == []
    with client_for(Through(standin)) as wise:
        assert hand_over(app, wise, built).handed_over == 1
    assert [t["reference"] for t in records(standin).transfers.values()] == ["RE-5004-2"]
    assert status_of(app, paid) is S.IN_PAYMENT_RUN


def test_a_run_that_no_longer_matches_its_summary_is_refused_and_released(
    app: Engine, owner: Engine, vendor: str
) -> None:
    built = a_run_ready(app, vendor)
    (transfer,) = live_transfers(app, built.run_id, vendor)
    with owner.begin() as db:  # a state no code path makes: an item without a live transfer
        db.execute(text("set local session_replication_role = replica"))
        db.execute(
            text(
                "update payment_transfer set withdrawn_at = clock_timestamp(),"
                " withdrawn_why = 'cases_changed' where id = :t"
            ),
            {"t": transfer.id},
        )

    with client_for(Refuse()) as wise:
        result = hand_over(app, wise, built)

    assert (result.handed_over, result.waiting, result.failed) == (0, 1, 0)
    with pytest.raises(CaseRuleBroken, match="summary"), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(
            text("update payment_run set handed_over_at = clock_timestamp() where id = :r"),
            {"r": built.run_id},
        )
    assert release(app, built).released == 1
    (exception,) = handover_exceptions(app, built.run_id)
    assert exception.facts["why"] == "changed_since_summary"
    assert "went back to the payment pool" in exception.detail
    assert "Delete" not in exception.detail  # nothing was opened in Wise


def test_a_hold_while_handing_over_is_never_completed_and_says_delete_it(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    """A hold between adding the transfer in Wise and recording it: the run is not handed
    over, its batch group is never completed, and the exception says to delete it in Wise
    (review of PR 237)."""
    built = a_run_ready(app, vendor)
    with app.connect() as db:
        invoice: int = db.execute(
            text(
                "select l.case_id from payment_transfer_case l"
                " join payment_transfer t on t.id = l.transfer_id"
                " where t.run_id = :r and t.vendor_account = :v and l.signed_minor > 0"
            ),
            {"r": built.run_id, "v": vendor},
        ).scalar_one()

    def hold_after_add(request: httpx.Request, response: httpx.Response) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/transfers"):
            choose(app, invoice, PaymentChoice.HOLD, "Stop it now")
        return response

    with client_for(Through(standin, hold_after_add)) as wise:
        first = hand_over(app, wise, built)
        second = hand_over(app, wise, built)

    assert (first.handed_over, first.completed, second.handed_over) == (0, 0, 0)
    assert run_row(app, built.run_id).handed_over_at is None
    assert all(g["status"] == "NEW" for g in records(standin).batch_groups.values())
    assert release(app, built).released == 1
    (exception,) = handover_exceptions(app, built.run_id)
    (group,) = records(standin).batch_groups.values()
    assert f'"{group["name"]}"' in exception.detail
    assert "Delete this batch group in Wise. Do not complete or fund it" in exception.detail


# --- AC: retrying never creates a payment twice ---


def test_a_lost_answer_from_wise_does_not_pay_twice(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built = a_run_ready(app, vendor)
    lost = {"transfers": 0, "groups": 0}

    def lose_first_answers(request: httpx.Request, response: httpx.Response) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/transfers") and not lost["transfers"]:
            lost["transfers"] += 1
            raise httpx.ReadTimeout("the answer was lost", request=request)
        if request.method == "POST" and path.endswith("/batch-groups") and not lost["groups"]:
            lost["groups"] += 1
            raise httpx.ReadTimeout("the answer was lost", request=request)
        return response

    with client_for(Through(standin, lose_first_answers)) as wise:
        first = hand_over(app, wise, built)
        second = hand_over(app, wise, built)
        third = hand_over(app, wise, built)

    assert (first.failed, second.failed, third.handed_over) == (1, 1, 1)
    r = records(standin)
    assert len(r.batch_groups) == 1  # found again by its name
    assert len(r.transfers) == 1  # Wise knew the customerTransactionId
    _, (payment,) = wise_rows(app, built.run_id, vendor)
    (transfer,) = r.transfers.values()
    assert transfer["customerTransactionId"] == str(payment.customer_transaction_id)
    failed = run_events(app, built.run_id, "wise_call_failed")
    assert [e["details"]["step"] for e in failed] == ["batch_group_created", "transfer_added"]
    assert failed[1]["details"]["customer_transaction_id"] == str(payment.customer_transaction_id)


# --- AC: the read back after completing ---


def test_a_batch_that_differs_in_wise_goes_to_the_exception_queue(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built = a_run_ready(app, vendor)

    def slipped_in(request: httpx.Request, response: httpx.Response) -> httpx.Response:
        body = response.json() if response.content else None
        if (
            request.method == "GET"
            and "/batch-groups/" in request.url.path
            and isinstance(body, dict)
            and body.get("status") == "COMPLETED"
        ):
            body["transferIds"] = [*body["transferIds"], 123456789]
            return httpx.Response(200, json=body)
        return response

    with client_for(Through(standin, slipped_in)) as wise:
        result = hand_over(app, wise, built)

    assert (result.handed_over, result.read_back, result.differences) == (1, 1, 1)
    (exception,) = handover_exceptions(app, built.run_id)
    assert exception.case_id is None
    assert exception.facts["problem"] == "read_back_differs"
    assert "Do not fund this batch" in exception.detail
    (event,) = run_events(app, built.run_id, "wise_batch_group_read_back")
    assert event["details"]["outcome"] == "differs"


# --- AC: shadow mode calls nothing; a missed day goes back to the pool (point 2) ---


def test_in_shadow_mode_nothing_goes_to_wise_and_the_run_goes_back_to_the_pool(
    app: Engine, owner: Engine, vendor: str
) -> None:
    set_mode(owner, IntakeMode.SHADOW)
    built = a_run_ready(app, vendor)

    with client_for(Refuse()) as wise:
        result = hand_over(app, wise, built)

    assert (result.handed_over, result.waiting) == (0, 1)
    assert release(app, built).released == 1
    run = run_row(app, built.run_id)
    assert (run.released_why, run.handed_over_at) == ("shadow_mode", None)
    assert handover_exceptions(app, built.run_id) == []  # nothing went wrong


def test_a_run_that_missed_its_day_goes_back_to_the_pool(app: Engine, vendor: str) -> None:
    built = a_run_ready(app, vendor)
    cases = [d.case_id for d in built.taken if d.candidate.partner_account == vendor]

    assert release_missed_runs(app, built.run.handover, runs=[built.run_id]).released == 0
    result = release(app, built, wise_set=False)

    assert result.released == 1
    run = run_row(app, built.run_id)
    assert run.released_why == "not_handed_over" and run.released_at is not None
    assert live_transfers(app, built.run_id, vendor) == []
    for case_id in cases:
        assert status_of(app, case_id) is S.BOOKED
        (removed,) = events(app, case_id, "payment_run_case_removed")
        assert removed["details"]["why"] == "run_released"
    (event,) = run_events(app, built.run_id, "payment_run_released")
    assert event["details"]["why"] == "not_handed_over"
    (exception,) = handover_exceptions(app, built.run_id)
    assert exception.facts["why"] == "wise_not_set"
    # Released means closed: nothing joins it and it is never handed over.
    assert release(app, built).released == 0
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(
            text("update payment_run set handed_over_at = clock_timestamp() where id = :r"),
            {"r": built.run_id},
        )
    # The next run takes the cases again.
    again = build(app, fresh_run())
    assert {d.case_id for d in again.taken} >= set(cases)


def test_a_run_whose_summary_was_never_sent_goes_back_after_its_exception(
    app: Engine, vendor: str
) -> None:
    booked(app, vendor, due=DUE, gross_cents=10000)
    built = build(app, fresh_run())
    prepare(app, built)
    later = built.run.handover + timedelta(days=1)

    assert release_missed_runs(app, later, runs=[built.run_id]).waiting == 1  # no exception yet
    send_summaries(app, None, later, runs=[built.run_id])  # opens payment_summary_not_sent
    assert release_missed_runs(app, later, runs=[built.run_id]).released == 1
    assert handover_exceptions(app, built.run_id) == []  # the summary exception tells it


def test_only_the_payment_run_job_releases_a_run(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built = a_run_ready(app, vendor)
    with pytest.raises(CaseRuleBroken, match="payment run job"), unit_of_work(app, BENJAMIN) as db:
        db.execute(text("select payment_run_release(:r, 'not_handed_over')"), {"r": built.run_id})
    with client_for(Through(standin)) as wise:
        hand_over(app, wise, built)
    with pytest.raises(CaseRuleBroken, match="handed over"), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(text("select payment_run_release(:r, 'not_handed_over')"), {"r": built.run_id})


# --- Review of PR 236, point 3: finance ends a payment run exception on the queue page ---


@pytest.fixture
def queue(app: Engine) -> tuple[TestClient, FakeEntra]:
    entra = FakeEntra()
    store = MemoryDocumentStore()
    return (
        TestClient(
            create_app(lambda: app, sign_in=entra.verifier, documents_factory=lambda: store)
        ),
        entra,
    )


def test_finance_closes_a_payment_run_exception_on_the_queue_page(
    app: Engine, vendor: str, queue: tuple[TestClient, FakeEntra]
) -> None:
    client, entra = queue
    built = a_run_ready(app, vendor)
    release(app, built, wise_set=False)
    (exception,) = handover_exceptions(app, built.run_id)
    finance = {"Authorization": f"Bearer {entra.token(FINANCE_ID, roles=[Role.FINANCE])}"}
    admin = {"Authorization": f"Bearer {entra.token(ADMIN_ID, roles=[Role.ADMIN])}"}
    path = f"/exceptions/{exception.id}/run-checked"

    detail = client.get(f"/exceptions/{exception.id}", headers=finance).json()
    assert detail["run_endable"] is True
    assert ("Payment run", str(built.run_id)) in [tuple(x) for x in detail["fact_lines"]]
    refused = client.post(path, json={"comment": "Checked"}, headers=admin)
    assert refused.status_code == 409
    assert "Only finance" in refused.json()["problem"]
    assert client.post(path, json={"comment": "  x "}, headers=finance).status_code == 422

    answer = client.post(path, json={"comment": "Wise was not set up yet"}, headers=finance)

    assert answer.status_code == 200, answer.text
    assert answer.json()["run_id"] == built.run_id
    (closed,) = handover_exceptions(app, built.run_id)
    assert closed.resolved_at is not None
    assert client.post(path, json={"comment": "Again"}, headers=finance).status_code == 404


def test_a_case_exception_cannot_be_closed_as_a_payment_run_one(
    app: Engine, vendor: str, queue: tuple[TestClient, FakeEntra]
) -> None:
    client, entra = queue
    case_id = booked(app, vendor, due=DUE)
    with unit_of_work(app, INTAKE) as db:
        exception_id = open_exception(
            db, ExceptionReason.CUSTOMER_QUERY, "A question", case_id=case_id
        )
    finance = {"Authorization": f"Bearer {entra.token(FINANCE_ID, roles=[Role.FINANCE])}"}

    answer = client.post(
        f"/exceptions/{exception_id}/run-checked", json={"comment": "Checked"}, headers=finance
    )

    assert answer.status_code == 404


# --- The Wise sandbox (skipped without its token) ---

SANDBOX_URL = "https://api.wise-sandbox.com"


@pytest.mark.req("AC-4")
@pytest.mark.skipif(
    not (os.environ.get("WISE_SANDBOX_TOKEN") and os.environ.get("WISE_SANDBOX_PROFILE_ID")),
    reason="WISE_SANDBOX_TOKEN and WISE_SANDBOX_PROFILE_ID are not set",
)
def test_the_ac4_hand_over_against_the_wise_sandbox(app: Engine, vendor: str) -> None:
    """The AC-4 scenario against Wise's sandbox: one batch group per currency, completed,
    unfunded, read back the same. Run by hand in the cloud session; the result goes on the PR
    with the Wise IDs masked and no token."""
    built = a_run_ready(app, vendor)
    wise = WiseClient(
        SecretStr(os.environ["WISE_SANDBOX_TOKEN"]),
        int(os.environ["WISE_SANDBOX_PROFILE_ID"]),
        SANDBOX_URL,
    )
    with wise:
        result = hand_over(app, wise, built)

    assert (result.handed_over, result.failed, result.differences) == (1, 0, 0)
    groups, payments = wise_rows(app, built.run_id)
    assert groups and all(g.completed_at and g.read_back_matches for g in groups)
    with wise:
        for p in payments:
            assert wise.get_transfer(p.wise_transfer_id)["status"] != "outgoing_payment_sent"
    assert PROFILE_ID  # the stand in profile is not used here
