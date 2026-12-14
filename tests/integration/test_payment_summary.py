"""The summary to Benjamin before a payment run goes to Wise, against a real database (#49).

Covers PY-09, NF-01, NF-03 and NF-04. Every test here runs as ``argus_app``. The wording of the
email is tested in tests/unit/test_payment_summary.py. Each test builds a run of its own and
passes its hand over day as today, and limits the pass to that run, because other tests leave
their runs in the database.
"""

import hashlib
import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, text

from argus.cases.model import Actor
from argus.cases.store import CaseRuleBroken, unit_of_work
from argus.datev.models import Account, BankAccount
from argus.intake.mode import IntakeMode
from argus.payments.choices import PaymentChoice
from argus.payments.run import RUN_ACTOR, BuiltRun
from argus.payments.summary import SHADOW_LINE, SummaryPass, send_summaries
from tests.integration.conftest import set_mode
from tests.integration.test_payment_run import (
    BENJAMIN,
    INTAKE,
    Notes,
    booked,
    build,
    choose,
    fresh_run,
    hand_over,
)
from tests.integration.test_payment_transfers import (
    CREDIT,
    DATEV_IBAN,
    DUE,
    StubDatev,
    account,
    prepare,
)

pytestmark = [
    pytest.mark.req("PY-09", "NF-01", "NF-03", "NF-04"),
    pytest.mark.usefixtures("live"),
]

WISE = Actor.system("wise-handover")


@pytest.fixture(autouse=True)
def no_run_left_open(owner: Engine) -> Iterator[None]:
    """Some tests here leave a run whose summary can never be sent, so it can never go to Wise.
    The earliest open run takes every add by hand (#47), so such a run would catch the adds of
    later tests. Afterwards the owner marks the runs of this test handed over, with the
    triggers off for this one statement: clean up only, nothing of the rules is tested here."""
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


class FailingInbox:
    def __init__(self) -> None:
        self.tries = 0

    def send_notice(self, subject: str, text: str) -> None:
        self.tries += 1
        raise RuntimeError("Graph said no")


def handover_day(app: Engine, run_id: int) -> date:
    with app.connect() as db:
        day: date = db.execute(
            text("select handover_on from payment_run where id = :id"), {"id": run_id}
        ).scalar_one()
        return day


def send(app: Engine, built: BuiltRun, inbox: Any, *, days_later: int = 0) -> SummaryPass:
    day = handover_day(app, built.run_id) + timedelta(days=days_later)
    return send_summaries(app, inbox, day, runs=[built.run_id])


def summary_row(app: Engine, run_id: int) -> dict[str, Any] | None:
    with app.connect() as db:
        row = (
            db.execute(text("select * from payment_run_summary where run_id = :r"), {"r": run_id})
            .mappings()
            .first()
        )
        return dict(row) if row else None


def run_events(app: Engine, run_id: int, event_type: str) -> list[dict[str, Any]]:
    with app.connect() as db:
        rows = db.execute(
            text(
                "select actor_type, actor, details from audit_event"
                " where payment_run_id = :r and event_type = :t order by chain_seq"
            ),
            {"r": run_id, "t": event_type},
        ).mappings()
        return [dict(r) for r in rows]


def run_exceptions(app: Engine, run_id: int) -> list[dict[str, Any]]:
    with app.connect() as db:
        rows = db.execute(
            text(
                "select id, case_id, detail, facts, resolved_at from exception_item"
                " where reason::text = 'payment_summary_not_sent' and facts ->> 'run_id' = :r"
            ),
            {"r": str(run_id)},
        ).mappings()
        return [dict(r) for r in rows]


def hand_over_now(app: Engine, run_id: int) -> None:
    with unit_of_work(app, WISE) as db:
        db.execute(
            text("update payment_run set handed_over_at = clock_timestamp() where id = :id"),
            {"id": run_id},
        )


def a_run_with_transfers(app: Engine, vendor: str) -> BuiltRun:
    booked(app, vendor, due=DUE, gross_cents=100000, document_number="RE-4901-1")
    booked(app, vendor, due=DUE, gross_cents=20000, document_number="RE-4901-2")
    booked(app, vendor, kind=CREDIT, gross_cents=5000, document_number="GS-4901-1")
    built = build(app, fresh_run())
    prepare(app, built)
    return built


# --- AC: per vendor and currency, totals, count, credit larger than invoices, masked IBAN ---


def test_benjamin_gets_the_summary_once_the_transfers_exist(app: Engine, vendor: str) -> None:
    built = a_run_with_transfers(app, vendor)
    inbox = Notes()

    result = send(app, built, inbox)

    assert (result.recorded, result.sent, result.failed) == (1, 1, 0)
    (subject, body) = inbox.sent[-1]
    assert subject.startswith("ARGUS: payment run of ")
    assert f"Test Vendor GmbH (vendor account {vendor}), EUR" in body
    assert "Amount: 1.150,00 EUR" in body
    assert "IBAN: …3000" in body
    assert "Reference: RE-4901-1 RE-4901-2" in body
    assert "Invoices: RE-4901-1, RE-4901-2" in body
    assert "Credit notes offset: GS-4901-1" in body
    assert "Transfers: 1" in body
    assert DATEV_IBAN not in body and DATEV_IBAN not in subject  # NF-03
    assert SHADOW_LINE not in body


def test_the_text_and_its_hash_are_stored_and_the_sending_logged(app: Engine, vendor: str) -> None:
    built = a_run_with_transfers(app, vendor)
    inbox = Notes()
    send(app, built, inbox)

    row = summary_row(app, built.run_id)
    assert row is not None
    subject, body = inbox.sent[-1]
    assert (row["subject"], row["body"], row["status"]) == (subject, body, "sent")
    expected = hashlib.sha256(f"{subject}\n\n{body}".encode()).hexdigest()
    assert row["sha256"] == expected
    assert row["recorded_by"] == "system:payment-run"
    assert row["attempts"] == 1
    (event,) = run_events(app, built.run_id, "payment_run_summary_sent")
    assert (event["actor_type"], event["actor"]) == ("system", "payment-run")
    assert event["details"]["run_id"] == built.run_id
    assert event["details"]["sha256"] == expected
    assert event["details"]["sent_at"]
    assert event["details"]["transfers"] == 1
    assert DATEV_IBAN not in str(event["details"])
    assert run_events(app, built.run_id, "payment_run_summary_recorded")


def test_a_vendor_paid_nothing_and_a_vendor_without_iban_have_their_own_headings(
    app: Engine, vendor: str
) -> None:
    other = str(int(vendor) + 1)
    booked(app, vendor, due=DUE, gross_cents=10000, document_number="RE-4902-1")
    booked(app, vendor, kind=CREDIT, gross_cents=15000, document_number="GS-4902-1")
    booked(app, other, due=DUE, gross_cents=7000, document_number="RE-4902-2")
    built = build(app, fresh_run())
    prepare(app, built, StubDatev({other: account(other)}))  # no IBAN for the other vendor
    inbox = Notes()

    send(app, built, inbox)

    _, body = inbox.sent[-1]
    head = "NOTHING PAID: CREDIT NOTES NOT SMALLER THAN INVOICES"
    assert head in body
    after = body.split(head)[1]
    assert f"Test Vendor GmbH (vendor account {vendor}), EUR" in after
    assert "Invoices: 100,00 EUR (RE-4902-1)" in after
    assert "Credit notes: 150,00 EUR (GS-4902-1)" in after
    assert "TAKEN OUT: NO USABLE IBAN IN DATEV" in body
    assert f"Invoice RE-4902-2, vendor account {other}, EUR" in body


def test_a_second_sweep_on_the_same_day_finds_it_sent(app: Engine, vendor: str) -> None:
    built = a_run_with_transfers(app, vendor)
    inbox = Notes()
    send(app, built, inbox)

    again = send(app, built, inbox)

    assert (again.recorded, again.sent) == (0, 0)
    assert len([s for s in inbox.sent if "RE-4901-1" in s[1]]) == 1
    assert len(run_events(app, built.run_id, "payment_run_summary_sent")) == 1


def test_the_database_refuses_a_second_summary_for_a_run(app: Engine, vendor: str) -> None:
    built = a_run_with_transfers(app, vendor)
    send(app, built, Notes())
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(
            text(
                "insert into payment_run_summary (run_id, shadow, subject, body, transfer_ids)"
                " select :r, false, 'Again', 'Again', array_agg(id) from payment_transfer"
                " where run_id = :r and withdrawn_at is null"
            ),
            {"r": built.run_id},
        )


# --- AC: shadow mode ---


def test_in_shadow_mode_the_summary_is_still_sent_and_marked(
    app: Engine, owner: Engine, vendor: str
) -> None:
    built = a_run_with_transfers(app, vendor)
    set_mode(owner, IntakeMode.SHADOW)
    try:
        inbox = Notes()
        result = send(app, built, inbox)
    finally:
        set_mode(owner, IntakeMode.LIVE)

    assert result.sent == 1
    subject, body = inbox.sent[-1]
    assert body.splitlines()[0] == "Shadow mode: nothing will be handed to Wise."
    assert subject.endswith("(shadow mode)")
    row = summary_row(app, built.run_id)
    assert row is not None and row["shadow"] is True
    (event,) = run_events(app, built.run_id, "payment_run_summary_sent")
    assert event["details"]["shadow"] is True


def test_the_database_refuses_a_summary_that_hides_shadow_mode(
    app: Engine, owner: Engine, vendor: str
) -> None:
    built = a_run_with_transfers(app, vendor)
    set_mode(owner, IntakeMode.SHADOW)
    try:
        with pytest.raises(CaseRuleBroken, match="shadow"), unit_of_work(app, RUN_ACTOR) as db:
            db.execute(
                text(
                    "insert into payment_run_summary (run_id, shadow, subject, body,"
                    " transfer_ids) select :r, false, 'S', 'B', array_agg(id)"
                    " from payment_transfer where run_id = :r and withdrawn_at is null"
                ),
                {"r": built.run_id},
            )
    finally:
        set_mode(owner, IntakeMode.LIVE)


# --- AC: sent before anything goes to Wise, enforced in the database ---


def test_the_summary_waits_until_the_transfers_exist(app: Engine, vendor: str) -> None:
    booked(app, vendor, due=DUE, gross_cents=10000)
    built = build(app, fresh_run())  # no transfers prepared yet
    inbox = Notes()

    result = send(app, built, inbox)

    assert (result.recorded, result.sent, result.waiting) == (0, 0, 1)
    assert summary_row(app, built.run_id) is None


def test_the_database_refuses_a_summary_that_does_not_list_the_live_transfers(
    app: Engine, vendor: str
) -> None:
    booked(app, vendor, due=DUE, gross_cents=10000)
    built = build(app, fresh_run())
    with pytest.raises(CaseRuleBroken, match="live transfers"), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(
            text(
                "insert into payment_run_summary (run_id, shadow, subject, body, transfer_ids)"
                " values (:r, false, 'S', 'B', '{}')"
            ),
            {"r": built.run_id},
        )


def test_the_database_hands_a_run_to_wise_only_after_its_summary(app: Engine, vendor: str) -> None:
    built = a_run_with_transfers(app, vendor)
    with pytest.raises(CaseRuleBroken, match="summary"):
        hand_over_now(app, built.run_id)

    send(app, built, FailingInbox())  # recorded, but not sent
    with pytest.raises(CaseRuleBroken, match="summary"):
        hand_over_now(app, built.run_id)

    send(app, built, Notes())
    # Since 0034 only the payment run job hands a run over, once its transfers are in Wise.
    with pytest.raises(CaseRuleBroken, match="payment run job"):
        hand_over_now(app, built.run_id)
    hand_over(app, built.run_id)


def test_without_the_reminder_address_the_summary_waits(app: Engine, vendor: str) -> None:
    built = a_run_with_transfers(app, vendor)

    result = send(app, built, None)

    assert (result.recorded, result.sent, result.waiting) == (1, 0, 1)
    row = summary_row(app, built.run_id)
    assert row is not None and row["status"] == "pending"


# --- AC: sending fails: the next sweep tries again; after the day, the exception queue ---


def test_a_failed_send_is_tried_again_on_the_next_sweep(app: Engine, vendor: str) -> None:
    built = a_run_with_transfers(app, vendor)
    failing = FailingInbox()

    first = send(app, built, failing)

    assert (first.sent, first.failed) == (0, 1)
    row = summary_row(app, built.run_id)
    assert row is not None and row["status"] == "pending"
    inbox = Notes()
    second = send(app, built, inbox)
    assert second.sent == 1
    row = summary_row(app, built.run_id)
    assert row is not None and (row["status"], row["attempts"]) == ("sent", 2)
    assert inbox.sent[-1][1] == row["body"]


def test_a_summary_left_while_sending_is_never_sent_twice(app: Engine, vendor: str) -> None:
    built = a_run_with_transfers(app, vendor)
    send(app, built, None)  # recorded
    with unit_of_work(app, RUN_ACTOR) as db:  # the job stopped right after this
        db.execute(
            text("update payment_run_summary set status = 'sending' where run_id = :r"),
            {"r": built.run_id},
        )
    inbox = Notes()

    result = send(app, built, inbox)

    assert (result.sent, result.waiting) == (0, 1)
    assert not [s for s in inbox.sent if "RE-4901-1" in s[1]]
    later = send(app, built, inbox, days_later=1)
    assert later.not_sent_by_day_end == 1
    (exception,) = run_exceptions(app, built.run_id)
    assert exception["facts"]["summary"] == "sending"
    assert "does not send it a second time" in exception["detail"]


def test_after_the_hand_over_day_an_unsent_run_goes_to_the_queue_once(
    app: Engine, vendor: str
) -> None:
    built = a_run_with_transfers(app, vendor)
    send(app, built, FailingInbox())
    inbox = Notes()

    first = send(app, built, inbox, days_later=1)
    second = send(app, built, inbox, days_later=2)

    assert (first.not_sent_by_day_end, first.sent) == (1, 0)
    assert second.not_sent_by_day_end == 0
    assert not [s for s in inbox.sent if "RE-4901-1" in s[1]]  # not sent late
    (exception,) = run_exceptions(app, built.run_id)
    assert exception["case_id"] is None
    assert exception["facts"]["fingerprint"] == f"payment_run:{built.run_id}"
    assert exception["facts"]["summary"] == "pending"
    with pytest.raises(CaseRuleBroken, match="summary"):
        hand_over_now(app, built.run_id)


def test_only_the_payment_run_job_opens_the_summary_exception(app: Engine, vendor: str) -> None:
    built = a_run_with_transfers(app, vendor)
    with pytest.raises(CaseRuleBroken), unit_of_work(app, INTAKE) as db:
        db.execute(
            text(
                "insert into exception_item (reason, detail, facts) values"
                " ('payment_summary_not_sent', 'x', cast(:f as jsonb))"
            ),
            {"f": f'{{"run_id": {built.run_id}, "fingerprint": "payment_run:{built.run_id}"}}'},
        )


# --- The database: only the job writes, the text never changes, nothing is removed ---


def test_a_person_cannot_write_or_change_a_summary(app: Engine, vendor: str) -> None:
    built = a_run_with_transfers(app, vendor)
    send(app, built, None)
    with pytest.raises(CaseRuleBroken), unit_of_work(app, BENJAMIN) as db:
        db.execute(
            text("update payment_run_summary set status = 'sending' where run_id = :r"),
            {"r": built.run_id},
        )
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(  # pending straight to sent skips the sending mark
            text("update payment_run_summary set status = 'sent' where run_id = :r"),
            {"r": built.run_id},
        )
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(text("delete from payment_run_summary where run_id = :r"), {"r": built.run_id})
    with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
        db.execute(  # argus_app has no right to the text
            text("update payment_run_summary set body = 'Other' where run_id = :r"),
            {"r": built.run_id},
        )


def test_the_application_cannot_write_the_summary_events(app: Engine, vendor: str) -> None:
    built = a_run_with_transfers(app, vendor)
    for event_type in ("payment_run_summary_recorded", "payment_run_summary_sent"):
        with pytest.raises(CaseRuleBroken), unit_of_work(app, RUN_ACTOR) as db:
            db.execute(
                text(
                    "insert into audit_event (payment_run_id, event_type, details)"
                    " values (:r, :t, '{}')"
                ),
                {"r": built.run_id, "t": event_type},
            )


# --- Follow up from the review of PR 233: only the job withdraws a transfer ---


def test_a_person_cannot_withdraw_a_transfer_with_a_session_setting(
    app: Engine, vendor: str
) -> None:
    built = a_run_with_transfers(app, vendor)
    with pytest.raises(CaseRuleBroken, match="payment run job"), unit_of_work(app, BENJAMIN) as db:
        db.execute(text("select set_config('argus.payment_transfer_withdraw', 'on', true)"))
        db.execute(
            text(
                "update payment_transfer set withdrawn_why = 'cases_changed'"
                " where run_id = :r and withdrawn_at is null"
            ),
            {"r": built.run_id},
        )


def test_a_hold_still_withdraws_the_transfer_of_its_case(app: Engine, vendor: str) -> None:
    case_id = booked(app, vendor, due=DUE, gross_cents=10000, document_number="RE-4903-1")
    built = build(app, fresh_run())
    prepare(app, built, StubDatev({vendor: account(vendor, (DATEV_IBAN, "EUR"))}))

    choose(app, case_id, PaymentChoice.HOLD, "Hold it back")

    with app.connect() as db:
        why: str = db.execute(
            text(
                "select t.withdrawn_why from payment_transfer t"
                " join payment_transfer_case l on l.transfer_id = t.id where l.case_id = :c"
            ),
            {"c": case_id},
        ).scalar_one()
    assert why == "case_left_run"


def test_the_vendor_name_comes_from_datev(app: Engine, vendor: str) -> None:
    booked(app, vendor, due=DUE, gross_cents=10000)
    built = build(app, fresh_run())
    named = Account(
        number=int(vendor),
        name="Beispiel Lieferant AG",
        bank_accounts=(BankAccount(iban=DATEV_IBAN, currency="EUR"),),
    )
    prepare(app, built, StubDatev({vendor: named}))
    inbox = Notes()
    send(app, built, inbox)
    assert f"Beispiel Lieferant AG (vendor account {vendor}), EUR" in inbox.sent[-1][1]
