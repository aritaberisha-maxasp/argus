"""A bounce after Wise said sent takes the Paid status back, against a real database (#242).

Covers PY-11, EX-01, EX-03, NF-01 and NF-05. Each test hands a run to the Wise stand in (#50),
lets Wise say sent, and then moves the transfer on in the stand in, as the vendor's bank does
when it sends the money back. The payment run job reads it. Every test runs as ``argus_app``.

Reads after sent happen once a day, so the tests pass ``now`` a day or more ahead. The database
notes each read with its own clock, which is the real time of the test.
"""

from datetime import UTC, datetime, timedelta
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
from argus.intake.mode import IntakeMode
from argus.invoices_page.resolve import (
    BACK_TO_POOL_AFTER_FAILED,
    REJECT_FAILED_PAYMENT,
    REMOVED_IN_WISE,
    SENT_ANYWAY,
    BadResolution,
    open_case_exception,
    resolve_from_page,
)
from argus.invoices_page.trail import describe
from argus.payments.choices import PaymentChoice
from argus.payments.paid import (
    BOUNCED,
    READ_SENT_EVERY,
    READ_SENT_FOR,
    SENT,
    PaidPass,
    track_transfers,
)
from argus.payments.run import RUN_ACTOR, BuiltRun
from tests.integration import test_wise_paid
from tests.integration.conftest import set_mode
from tests.integration.test_case_store import status_of
from tests.integration.test_payment_run import BENJAMIN, INTAKE, choose, events, open_item
from tests.integration.test_wise_handover import Refuse, Through
from tests.integration.test_wise_paid import (
    handed_over,
    moved_to_a_later_run,
    open_exceptions,
    statuses,
    wise_says,
)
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


def days_later(days: float) -> datetime:
    return datetime.now(UTC) + timedelta(days=days, minutes=1)


def track(app: Engine, standin: FastAPI, built: BuiltRun, now: datetime | None = None) -> PaidPass:
    with client_for(Through(standin)) as wise:
        return track_transfers(app, wise, runs=[built.run_id], now=now)


def reads_nothing(app: Engine, built: BuiltRun, now: datetime | None = None) -> PaidPass:
    """A pass where Wise must not be called at all. A call would fail (Refuse) and be counted
    as failed, so both counts must stay at 0 (review of PR 250)."""
    with client_for(Refuse()) as wise:
        result = track_transfers(app, wise, runs=[built.run_id], now=now)
    assert (result.read, result.failed) == (0, 0)
    return result


def paid_run(app: Engine, vendor: str, standin: FastAPI) -> tuple[BuiltRun, int, int, int]:
    """A run whose transfer Wise sent: invoice and credit note are Paid."""
    built, invoice, credit, wise_id = handed_over(app, vendor, standin)
    wise_says(standin, wise_id, SENT)
    assert track(app, standin, built).paid == 2
    return built, invoice, credit, wise_id


def payment_id_of(app: Engine, wise_id: int) -> int:
    with app.connect() as db:
        found: int = db.execute(
            text("select id from wise_payment where wise_transfer_id = :t"), {"t": wise_id}
        ).scalar_one()
    return found


def record_status(app: Engine, actor: Actor, payment_id: int, status: str) -> None:
    with unit_of_work(app, actor) as db:
        db.execute(
            text("insert into wise_transfer_status (wise_payment_id, status) values (:p, :s)"),
            {"p": payment_id, "s": status},
        )


def moves(app: Engine, case_id: int) -> list[tuple[str, str, str]]:
    with unit_of_work(app, INTAKE) as db:
        return [
            (r.from_status, r.to_status, r.actor)
            for r in db.execute(
                text(
                    "select from_status::text, to_status::text, actor from audit_event"
                    " where case_id = :c and event_type = 'status_changed' order by chain_seq"
                ),
                {"c": case_id},
            )
        ]


# --- AC: after sent, ARGUS reads the transfer once a day for 30 days, then stops ---


def test_after_sent_argus_reads_the_transfer_once_a_day_for_30_days(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    assert (timedelta(days=30), timedelta(days=1)) == (READ_SENT_FOR, READ_SENT_EVERY)
    built, invoice, _, wise_id = paid_run(app, vendor, standin)

    reads_nothing(app, built)  # the same day: no read
    reads_nothing(app, built, days_later(0.5))

    day_one = track(app, standin, built, days_later(1))
    assert (day_one.read, day_one.changed, day_one.failed) == (1, 0, 0)
    with app.connect() as db:
        read_at: datetime | None = db.execute(
            text("select read_at from wise_transfer_read where wise_payment_id = :p"),
            {"p": payment_id_of(app, wise_id)},
        ).scalar_one()
    assert read_at is not None
    # The read is noted, so the same day does not read again; the next day does.
    reads_nothing(app, built, days_later(1))
    assert track(app, standin, built, days_later(2)).read == 1
    assert track(app, standin, built, days_later(29.9)).read == 1
    # After 30 days ARGUS stops.
    reads_nothing(app, built, days_later(30))
    reads_nothing(app, built, days_later(45))
    assert statuses(app, wise_id) == [SENT]
    assert status_of(app, invoice) is S.PAID


def test_a_status_after_sent_that_is_not_a_bounce_is_logged_not_recorded(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, credit, wise_id = paid_run(app, vendor, standin)
    wise_says(standin, wise_id, "processing")

    result = track(app, standin, built, days_later(1))

    assert (result.read, result.changed, result.ignored, result.failed) == (1, 0, 1, 0)
    assert statuses(app, wise_id) == [SENT]
    assert status_of(app, invoice) is S.PAID
    assert status_of(app, credit) is S.PAID
    reads_nothing(app, built, days_later(1))  # noted as a read: the next one waits a day


def test_in_shadow_mode_nothing_is_read_after_sent(
    app: Engine, owner: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, _, wise_id = paid_run(app, vendor, standin)
    wise_says(standin, wise_id, "bounced_back")
    set_mode(owner, IntakeMode.SHADOW)

    assert reads_nothing(app, built, days_later(1)) == PaidPass()
    assert status_of(app, invoice) is S.PAID
    assert statuses(app, wise_id) == [SENT]


# --- AC: a bounce after sent: invoices to the queue, credit notes back to Booked ---


@pytest.mark.parametrize("status", sorted(BOUNCED))
def test_a_bounce_after_sent_takes_the_paid_status_back(
    app: Engine, vendor: str, standin: FastAPI, status: str
) -> None:
    built, invoice, credit, wise_id = paid_run(app, vendor, standin)
    wise_says(standin, wise_id, status)

    result = track(app, standin, built, days_later(3))

    assert (result.changed, result.bounced, result.paid, result.failed) == (1, 2, 0, 0)
    assert statuses(app, wise_id) == [SENT, status]
    # The invoice is a failed payment, with a sentence that the money came back.
    assert status_of(app, invoice) is S.EXCEPTION
    (exception,) = open_exceptions(app, invoice)
    assert exception.reason == ExceptionReason.PAYMENT_FAILED.value
    assert f"Wise transfer {wise_id}" in exception.detail
    assert "as sent, but then" in exception.detail
    assert "the vendor was not paid after all" in exception.detail
    assert "put the invoice back in the pool" in exception.detail
    assert exception.facts == {
        "run_id": built.run_id,
        "wise_transfer_id": wise_id,
        "wise_status": status,
        "after_sent": True,
    }
    # The same choices as any failed payment.
    with app.connect() as db:
        assert open_case_exception(db, exception.id).choices == (
            BACK_TO_POOL_AFTER_FAILED,
            REJECT_FAILED_PAYMENT,
        )
    # The credit note is back in the pool, out of the run, to be offset next time.
    assert status_of(app, credit) is S.BOOKED
    assert open_item(app, credit) is None
    # Wise has given its last word: nothing more is read.
    reads_nothing(app, built, days_later(5))


def test_the_trail_keeps_the_paid_event_and_adds_the_bounce(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, credit, wise_id = paid_run(app, vendor, standin)
    wise_says(standin, wise_id, "bounced_back")
    track(app, standin, built, days_later(1))

    assert moves(app, invoice)[-2:] == [
        ("in_payment_run", "paid", "payment-run"),
        ("paid", "exception", "payment-run"),
    ]
    assert moves(app, credit)[-2:] == [
        ("in_payment_run", "paid", "payment-run"),
        ("paid", "booked", "payment-run"),
    ]
    for case_id in (invoice, credit):
        sent, bounce = events(app, case_id, "wise_transfer_status_changed")
        assert (sent["details"]["old_status"], sent["details"]["new_status"]) == (None, SENT)
        assert bounce["actor"] == "payment-run"
        assert bounce["details"]["wise_transfer_id"] == wise_id
        assert (bounce["details"]["old_status"], bounce["details"]["new_status"]) == (
            SENT,
            "bounced_back",
        )
        assert bounce["details"]["kind"] == "failed"
        assert describe("wise_transfer_status_changed", None, None, bounce["details"]).endswith(
            "as bounced back from the vendor's bank, after it was sent, so the vendor was not"
            " paid after all"
        )
        assert describe("wise_transfer_status_changed", None, None, sent["details"]).endswith(
            "as sent to the vendor"
        )


def test_benjamin_puts_a_bounced_invoice_back_in_the_pool(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, _, wise_id = paid_run(app, vendor, standin)
    wise_says(standin, wise_id, "bounced_back")
    track(app, standin, built, days_later(1))
    (exception,) = open_exceptions(app, invoice)

    with unit_of_work(app, BENJAMIN) as db:
        resolve_from_page(
            db, exception.id, Outcome.PUT_BACK_IN_POOL, "Vendor gave a new IBAN, fixed in DATEV"
        )

    assert status_of(app, invoice) is S.BOOKED
    assert open_item(app, invoice) is None  # out of the run, a later run takes it


def test_a_bounced_invoice_never_goes_back_to_paid(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, _, wise_id = paid_run(app, vendor, standin)
    wise_says(standin, wise_id, "bounced_back")
    track(app, standin, built, days_later(1))
    (exception,) = open_exceptions(app, invoice)

    with pytest.raises(CaseRuleBroken), unit_of_work(app, BENJAMIN) as db:
        resolve_exception(
            db, exception.id, Outcome.ACCEPTED_WITH_COMMENT, resolution="It was paid anyway"
        )
    assert status_of(app, invoice) is S.EXCEPTION


# --- AC: a case in a later run is left there ---


def test_a_bounce_of_an_old_transfer_leaves_the_case_in_its_later_run(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, later, invoice, credit, wise_a = moved_to_a_later_run(app, vendor, standin)
    wise_says(standin, wise_a, SENT)
    track(app, standin, built)  # warns of a second payment (PR 238) and pays the credit note
    assert status_of(app, credit) is S.PAID
    wise_says(standin, wise_a, "bounced_back")

    result = track(app, standin, built, days_later(1))

    assert (result.changed, result.bounced, result.failed) == (1, 1, 0)
    assert status_of(app, invoice) is S.IN_PAYMENT_RUN  # untouched in its later run
    assert open_item(app, invoice).run_id == later.run_id
    assert open_exceptions(app, invoice) == []
    # The credit note was still in run 1, paid by transfer A, so it goes back to the pool.
    assert status_of(app, credit) is S.BOOKED


# --- AC: the database lets a case leave Paid only through the payment job after a bounce ---


def test_no_case_leaves_paid_without_a_bounce(app: Engine, vendor: str, standin: FastAPI) -> None:
    _, invoice, credit, _ = paid_run(app, vendor, standin)

    for actor in (RUN_ACTOR, INTAKE, BENJAMIN, BANK_IMPORT):
        with pytest.raises(CaseRuleBroken), unit_of_work(app, actor) as db:
            open_exception(
                db, ExceptionReason.PAYMENT_FAILED, "Not bounced", case_id=invoice, facts={}
            )
        with pytest.raises(CaseRuleBroken), unit_of_work(app, actor) as db:
            move_case(db, credit, expected=S.PAID, to=S.BOOKED)
    assert status_of(app, invoice) is S.PAID
    assert status_of(app, credit) is S.PAID


def test_after_a_bounce_only_the_payment_job_takes_a_case_out_of_paid(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    _, invoice, credit, wise_id = paid_run(app, vendor, standin)
    # The bounce is recorded, but the cases are not moved yet.
    record_status(app, RUN_ACTOR, payment_id_of(app, wise_id), "bounced_back")

    for actor in (INTAKE, BENJAMIN, BANK_IMPORT):
        with pytest.raises(CaseRuleBroken), unit_of_work(app, actor) as db:
            open_exception(db, ExceptionReason.PAYMENT_FAILED, "Bounced", case_id=invoice, facts={})
        with pytest.raises(CaseRuleBroken), unit_of_work(app, actor) as db:
            move_case(db, credit, expected=S.PAID, to=S.BOOKED)
    # Not even the payment job, for any other reason than a failed payment.
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        open_exception(db, ExceptionReason.CUSTOMER_QUERY, "Other", case_id=invoice, facts={})
    assert status_of(app, invoice) is S.PAID

    with unit_of_work(app, RUN_ACTOR) as db:
        open_exception(db, ExceptionReason.PAYMENT_FAILED, "Bounced", case_id=invoice, facts={})
        move_case(db, credit, expected=S.PAID, to=S.BOOKED)
    assert status_of(app, invoice) is S.EXCEPTION
    assert status_of(app, credit) is S.BOOKED


def test_after_sent_wise_may_only_add_a_bounce_or_refund(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    _, _, _, wise_id = paid_run(app, vendor, standin)
    payment = payment_id_of(app, wise_id)

    for status in ("cancelled", "processing", "something_new"):
        with pytest.raises(CaseRuleBroken):
            record_status(app, RUN_ACTOR, payment, status)
    for actor in (INTAKE, BENJAMIN, BANK_IMPORT):
        with pytest.raises(CaseRuleBroken):
            record_status(app, actor, payment, "bounced_back")
    record_status(app, RUN_ACTOR, payment, "funds_refunded")
    # Nothing after the money came back.
    for status in ("bounced_back", SENT):
        with pytest.raises(CaseRuleBroken):
            record_status(app, RUN_ACTOR, payment, status)
    assert statuses(app, wise_id) == [SENT, "funds_refunded"]


def test_only_the_payment_job_notes_a_read(app: Engine, vendor: str, standin: FastAPI) -> None:
    built, _, _, wise_id = paid_run(app, vendor, standin)
    payment = payment_id_of(app, wise_id)

    for actor in (INTAKE, BENJAMIN, BANK_IMPORT):
        with pytest.raises(CaseRuleBroken), unit_of_work(app, actor) as db:
            db.execute(
                text("insert into wise_transfer_read (wise_payment_id) values (:p)"),
                {"p": payment},
            )
    track(app, standin, built, days_later(1))
    with pytest.raises(Exception), unit_of_work(app, RUN_ACTOR) as db:  # noqa: B017
        db.execute(
            text("delete from wise_transfer_read where wise_payment_id = :p"), {"p": payment}
        )
    with pytest.raises(CaseRuleBroken), unit_of_work(app, BENJAMIN) as db:
        db.execute(
            text("update wise_transfer_read set read_at = now() where wise_payment_id = :p"),
            {"p": payment},
        )


# --- AC: held after the hand over, then sent anyway ---


def held_then_sent(app: Engine, vendor: str, standin: FastAPI) -> tuple[BuiltRun, int, int, int]:
    """Benjamin holds the invoice after the hand over, but releases the batch in Wise before
    removing its transfer, and Wise sends the money. Since #248 ARGUS then marks it Paid by
    itself (tests/integration/test_wise_paid_after_hold.py), unless another exception of the
    invoice is still open: here one is, so the transfer to remove stays in the queue."""
    built, invoice, credit, wise_id = handed_over(app, vendor, standin)
    choose(app, invoice, PaymentChoice.HOLD, "Hold after hand over")
    with unit_of_work(app, INTAKE) as db:
        open_exception(db, ExceptionReason.INVOICE_CHECK_FAILED, "Check again.", case_id=invoice)
    wise_says(standin, wise_id, SENT)
    assert track(app, standin, built).held_waiting == 1
    assert status_of(app, invoice) is S.EXCEPTION
    assert status_of(app, credit) is S.PAID
    return built, invoice, credit, wise_id


def end_the_other_exception(app: Engine, invoice: int) -> None:
    (other,) = [
        e
        for e in open_exceptions(app, invoice)
        if e.reason != ExceptionReason.TRANSFER_TO_REMOVE.value
    ]
    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, other.id, Outcome.ACCEPTED_WITH_COMMENT, resolution="Checked")


def transfer_to_remove(app: Engine, invoice: int) -> Any:
    (exception,) = [
        e
        for e in open_exceptions(app, invoice)
        if e.reason == ExceptionReason.TRANSFER_TO_REMOVE.value
    ]
    return exception


def test_removed_in_wise_is_refused_once_wise_sent_the_money(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    _, invoice, _, _ = held_then_sent(app, vendor, standin)
    exception = transfer_to_remove(app, invoice)

    with app.connect() as db:
        shown = open_case_exception(db, exception.id)
    assert shown.choices == ()
    assert shown.note == SENT_ANYWAY
    assert "already sent the payment" in SENT_ANYWAY
    with pytest.raises(BadResolution) as refused, unit_of_work(app, BENJAMIN) as db:
        resolve_from_page(db, exception.id, Outcome.PUT_BACK_IN_POOL, "Removed in Wise")
    assert str(refused.value) == SENT_ANYWAY
    # The database refuses it too, once the other exception no longer keeps the case stopped.
    end_the_other_exception(app, invoice)
    with pytest.raises(CaseRuleBroken), unit_of_work(app, BENJAMIN) as db:
        resolve_exception(
            db,
            exception.id,
            Outcome.PUT_BACK_IN_POOL,
            resolution="Removed in Wise",
            case_to=S.BOOKED,
        )
    assert status_of(app, invoice) is S.EXCEPTION
    assert open_item(app, invoice) is not None


def test_removed_in_wise_is_offered_again_once_the_money_came_back(
    app: Engine, vendor: str, standin: FastAPI
) -> None:
    built, invoice, credit, wise_id = held_then_sent(app, vendor, standin)
    end_the_other_exception(app, invoice)
    wise_says(standin, wise_id, "bounced_back")

    result = track(app, standin, built, days_later(1))

    assert result.bounced == 1  # the credit note; the held invoice was never Paid
    assert status_of(app, credit) is S.BOOKED
    exception = transfer_to_remove(app, invoice)
    with app.connect() as db:
        assert open_case_exception(db, exception.id).choices == (REMOVED_IN_WISE,)
    with unit_of_work(app, BENJAMIN) as db:
        resolve_from_page(db, exception.id, Outcome.PUT_BACK_IN_POOL, "Money came back")
    assert status_of(app, invoice) is S.BOOKED
