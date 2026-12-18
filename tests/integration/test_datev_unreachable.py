# ruff: noqa: F811  the fixtures of test_datev_booking are imported and used by name
"""DATEV cannot be reached while ARGUS checks a booking after a lost answer (#245), against a
real PostgreSQL with the rights of argus_app and the fake DATEV in its outage mode.

Covers BK-06, EX-01, IN-10 and NF-01. Uses the vendors, cases and fake DATEV of
test_datev_booking.py. Names, numbers and amounts are made up.
"""

import functools
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from argus.booking import book_approved
from argus.booking.datev import BOOKING_ACTOR
from argus.cases.model import CaseKind, CaseStatus, ExceptionReason, Outcome
from argus.cases.store import (
    CaseRuleBroken,
    open_exception,
    record_event,
    resolve_exception,
    unit_of_work,
)
from argus.datev import DatevConnectGateway
from argus.datev.gateway import DatevError
from argus.datev.models import Posting
from argus.invoices_page.resolve import FOUND_IN_DATEV, NOT_IN_DATEV_SEND_IT, REJECT, choices_for
from argus.invoices_page.trail import case_trail
from tests.integration.test_datev_booking import (  # noqa: F401  fixtures, used by name
    BENJAMIN,
    LosesTheAnswer,
    _open_attempt,
    after_a_working_day,
    always_live,
    approved_case,
    attempts,
    bookings,
    case_of,
    datev,
    events,
    facts_of,
    fake,
    list_exceptions,
    number_of,
    open_exception_of,
    resolved_events,
    store,
    taken_by_datev,
    vendor,
)

pytestmark = [
    pytest.mark.req("BK-06", "EX-01", "IN-10"),
    pytest.mark.usefixtures("live"),
]


class Unreachable(LosesTheAnswer):
    """The answer to the booking gets lost, and right then DATEV goes down: while ``down`` is
    set the fake DATEV in its outage mode answers 503, or, with ``sign_in``, the gateway fails
    another way (a sign in failure is a DatevError, not DatevUnavailable). With
    ``down_after_send`` false DATEV stays up after the lost answer."""

    def __init__(
        self,
        real: DatevConnectGateway,
        fake: TestClient,
        *,
        booked: bool,
        sign_in: bool = False,
        down_after_send: bool = True,
    ) -> None:
        super().__init__(real, booked=booked)
        self.fake = fake
        self.sign_in = sign_in
        self.down_after_send = down_after_send
        self.asked: list[date] = []
        self.down = False

    def submit_booking(self, booking: Any) -> Any:
        try:
            return super().submit_booking(booking)
        finally:
            self.set_down(self.down_after_send)

    def set_down(self, down: bool) -> None:
        self.down = down
        if not self.sign_in:
            self.fake.put("/_fake/outage", json={"down": down}).raise_for_status()

    def list_postings(self, account: int, start: date, end: date) -> list[Posting]:
        self.asked.append(start)
        if self.down and self.sign_in:
            raise DatevError("sign in to DATEVconnect failed")
        return super().list_postings(account, start, end)


def sent_days_ago(owner: Engine, case_id: int, days: int) -> None:
    """Move the open attempt's send time back, so the database clock sees the working day pass
    (the database counts at least a day; ARGUS counts the working days)."""
    with owner.begin() as connection:
        connection.execute(text("set local session_replication_role = replica"))
        connection.execute(
            text(
                "update datev_booking set sent_at = sent_at - make_interval(days => :days)"
                " where case_id = :id and outcome is null"
            ),
            {"id": case_id, "days": days},
        )


def sent_at(app: Engine, case_id: int) -> datetime:
    with app.connect() as connection:
        found: datetime = connection.execute(
            text("select max(sent_at) from datev_booking where case_id = :id"), {"id": case_id}
        ).scalar_one()
        return found


def opened_facts(app: Engine, case_id: int) -> list[dict[str, Any]]:
    """The facts of every exception_opened audit event of the case."""
    with app.connect() as connection:
        rows = connection.execute(
            text(
                "select details from audit_event where case_id = :id"
                " and event_type = 'exception_opened' order by chain_seq"
            ),
            {"id": case_id},
        )
        return [r.details["facts"] for r in rows]


@pytest.fixture(autouse=True)
def datev_back_up(fake: TestClient) -> Any:
    yield
    fake.put("/_fake/outage", json={"down": False}).raise_for_status()


@pytest.mark.req("BK-06", "EX-01", "IN-10", "NF-01")
@pytest.mark.parametrize("sign_in", [False, True], ids=["datev-down", "sign-in-fails"])
def test_datev_unreachable_all_day_goes_to_a_person_once_and_nothing_is_sent(
    app: Engine,
    owner: Engine,
    fake: TestClient,
    datev: DatevConnectGateway,
    vendor: str,
    store: Any,
    sign_in: bool,
) -> None:
    case_id = approved_case(app, vendor, store)
    unreachable = Unreachable(datev, fake, booked=False, sign_in=sign_in)

    first = book_approved(app, unreachable, cases=[case_id], live=always_live)

    assert (first.unreachable, first.waiting_for_datev, first.not_found) == (1, 1, 0)
    [attempt] = attempts(app, case_id)
    assert attempt.outcome is None  # open, so nothing else can send it

    # Sweeps every five minutes for the rest of the day: one lookup an hour, as in PR 244.
    sent_days_ago(owner, case_id, 4)
    start = sent_at(app, case_id)
    for sweep in range(1, 24 * 12):
        moment = functools.partial(lambda m: m, start + timedelta(minutes=5 * sweep))
        done = book_approved(app, unreachable, cases=[case_id], live=always_live, now=moment)
        assert (done.waiting_for_datev, done.not_found) == (1, 0), sweep
    assert len(unreachable.asked) == 1 + 24  # the look before sending, then one an hour
    assert [e for e, _ in events(app, case_id)] == ["datev_booking_sent"] + [
        "datev_unreachable"
    ] * 24
    assert [x for x in list_exceptions(app) if x.case_id == case_id] == []

    late = book_approved(
        app,
        unreachable,
        cases=[case_id],
        live=always_live,
        now=lambda: after_a_working_day(app, case_id),
    )
    later = book_approved(
        app,
        unreachable,
        cases=[case_id],
        live=always_live,
        now=lambda: after_a_working_day(app, case_id, minutes=3 * 24 * 60),
    )

    assert (late.not_found, late.booked) == (1, 0)
    assert (later.not_found, later.unreachable) == (0, 0)
    assert unreachable.sent == 1
    assert [a.outcome for a in attempts(app, case_id)] == ["unclear"]
    found = open_exception_of(app, case_id)  # exactly one
    assert found.reason is ExceptionReason.BOOKING_NOT_FOUND
    number = number_of(app, case_id)
    assert (
        f"ARGUS could not reach DATEV to check whether invoice number {number} is booked on"
        f" vendor account {vendor}" in found.detail
    )
    assert "Check in DATEV yourself." in found.detail
    assert "“Fixed in DATEV, carry on”" in found.detail
    assert "“Not in DATEV, send it”" in found.detail
    assert choices_for(found.reason, CaseKind.INCOMING_INVOICE, CaseStatus.APPROVED, 0) == (
        FOUND_IN_DATEV,
        NOT_IN_DATEV_SEND_IT,
        REJECT,
    )
    facts = facts_of(app, found.id)
    assert facts["problem"] == "datev_unreachable"
    assert facts["booking_id"] == attempt.id
    assert facts["failed_lookups"] == 25
    assert facts["first_failed_at"] < facts["last_failed_at"]
    # The audit event of the exception carries the count and the times (NF-01), no names.
    assert opened_facts(app, case_id) == [facts]

    with app.connect() as connection:
        trail = case_trail(connection, case_id)
    assert trail is not None
    assert "ARGUS could not reach DATEV to look for the booking of the invoice on 02.11.2026" in (
        " ".join(step.what for step in trail.steps)
    )

    unreachable.set_down(False)
    assert bookings(fake) == []


@pytest.mark.req("IN-10")
def test_datev_back_within_the_day_and_found_is_booked_with_no_exception(
    app: Engine, fake: TestClient, datev: DatevConnectGateway, vendor: str, store: Any
) -> None:
    case_id = approved_case(app, vendor, store)
    unreachable = Unreachable(datev, fake, booked=True)

    first = book_approved(app, unreachable, cases=[case_id], live=always_live)
    assert (first.unreachable, first.waiting_for_datev) == (1, 1)

    unreachable.set_down(False)  # DATEV is back
    back = book_approved(
        app,
        unreachable,
        cases=[case_id],
        live=always_live,
        now=lambda: after_a_working_day(app, case_id, minutes=-1),
    )

    assert (back.booked, back.found_by_lookup, back.not_found) == (1, 1, 0)
    assert unreachable.sent == 1
    assert taken_by_datev(fake) == 1
    assert case_of(app, case_id).status is CaseStatus.BOOKED
    assert [x for x in list_exceptions(app) if x.case_id == case_id] == []
    assert [e for e, _ in events(app, case_id)] == [
        "datev_booking_sent",
        "datev_unreachable",
        "booked_in_datev",
    ]


@pytest.mark.req("IN-10")
def test_reached_once_then_down_at_the_end_of_the_day_is_not_found(
    app: Engine,
    owner: Engine,
    fake: TestClient,
    datev: DatevConnectGateway,
    vendor: str,
    store: Any,
) -> None:
    """A lookup that reached DATEV and found nothing makes it the "not found" of #228, even
    when DATEV is down for the last look."""
    case_id = approved_case(app, vendor, store)
    unreachable = Unreachable(datev, fake, booked=False, down_after_send=False)

    book_approved(app, unreachable, cases=[case_id], live=always_live)
    unreachable.set_down(True)
    sent_days_ago(owner, case_id, 4)
    late = book_approved(
        app,
        unreachable,
        cases=[case_id],
        live=always_live,
        now=lambda: after_a_working_day(app, case_id),
    )

    assert (late.not_found, late.unreachable) == (1, 1)
    found = open_exception_of(app, case_id)
    assert facts_of(app, found.id)["problem"] == "not_found_after_lost_answer"
    assert [e for e, _ in events(app, case_id)][:3] == [
        "datev_booking_sent",
        "datev_booking_not_found",
        "datev_unreachable",
    ]


def _outage_exception(
    app: Engine,
    owner: Engine,
    fake: TestClient,
    datev: DatevConnectGateway,
    vendor: str,
    store: Any,
    *,
    booked: bool,
) -> tuple[int, Any, Unreachable]:
    case_id = approved_case(app, vendor, store)
    unreachable = Unreachable(datev, fake, booked=booked)
    book_approved(app, unreachable, cases=[case_id], live=always_live)
    sent_days_ago(owner, case_id, 4)
    book_approved(
        app,
        unreachable,
        cases=[case_id],
        live=always_live,
        now=lambda: after_a_working_day(app, case_id),
    )
    unreachable.set_down(False)
    return case_id, open_exception_of(app, case_id), unreachable


@pytest.mark.req("BK-06", "IN-10", "NF-01")
def test_after_an_outage_argus_sends_again_only_on_not_in_datev_send_it(
    app: Engine,
    owner: Engine,
    fake: TestClient,
    datev: DatevConnectGateway,
    vendor: str,
    store: Any,
) -> None:
    case_id, found, unreachable = _outage_exception(
        app, owner, fake, datev, vendor, store, booked=False
    )

    # Waiting in the exception queue, ARGUS never sends again by itself.
    assert book_approved(app, datev, cases=[case_id], live=always_live).booked == 0
    assert bookings(fake) == []

    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, found.id, Outcome.RETRIED, resolution="Not in DATEV, checked")
    again = book_approved(app, datev, cases=[case_id], live=always_live)
    book_approved(app, datev, cases=[case_id], live=always_live)

    assert again.booked == 1
    assert len(bookings(fake)) == 1
    assert unreachable.sent == 1
    assert [a.outcome for a in attempts(app, case_id)] == ["unclear", "booked"]
    assert resolved_events(app, case_id) == [
        ("booking_not_found", "retried", "Benjamin Test", "benjamin@max-asp-test.example")
    ]


@pytest.mark.req("BK-06", "IN-10")
def test_after_an_outage_fixed_in_datev_only_looks_and_takes_it_as_booked(
    app: Engine,
    owner: Engine,
    fake: TestClient,
    datev: DatevConnectGateway,
    vendor: str,
    store: Any,
) -> None:
    case_id, found, unreachable = _outage_exception(
        app, owner, fake, datev, vendor, store, booked=True
    )

    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, found.id, Outcome.FIXED_IN_DATEV, resolution="It is in DATEV")
    # Back in Approved, the database refuses a new attempt without "Not in DATEV, send it"
    # (datev_booking_resend_guard of #228).
    with (
        pytest.raises(CaseRuleBroken, match="Not in DATEV, send it"),
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        _open_attempt(db, case_id)
    done = book_approved(app, datev, cases=[case_id], live=always_live)

    assert (done.booked, done.found_before_sending) == (1, 1)
    assert taken_by_datev(fake) == 1
    assert unreachable.sent == 1
    assert case_of(app, case_id).status is CaseStatus.BOOKED


@pytest.mark.req("EX-01", "NF-01")
def test_the_database_says_datev_unreachable_only_after_a_day_of_failed_lookups(
    app: Engine, owner: Engine, vendor: str, store: Any
) -> None:
    """As argus_app: the exception names the newest attempt, ended as unclear, whose lookups
    all failed, the last one at least a day after it was sent. The database writes the count and
    the times itself."""
    lookup = text(
        "insert into datev_booking_lookup (booking_id, looked_from, looked_to, reached)"
        " values (:id, date '2026-11-02', date '2026-11-02', :reached)"
    )
    end = text("update datev_booking set outcome = 'unclear' where id = :id")

    def outage(case_id: int, attempt: int, problem: str = "datev_unreachable") -> None:
        with unit_of_work(app, BOOKING_ACTOR) as db:
            open_exception(
                db,
                ExceptionReason.BOOKING_NOT_FOUND,
                "made up",
                case_id=case_id,
                facts={"problem": problem, "booking_id": attempt, "failed_lookups": 99},
            )

    # The application cannot write the event itself.
    case_id = approved_case(app, vendor, store)
    with (
        pytest.raises(CaseRuleBroken, match="written by the database"),
        unit_of_work(app, BOOKING_ACTOR) as db,
    ):
        record_event(db, "datev_unreachable")

    # Failed lookups, but not a day after sending yet.
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, case_id)
    [attempt] = attempts(app, case_id)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        db.execute(lookup, {"id": attempt.id, "reached": False})
        db.execute(end, {"id": attempt.id})
    with pytest.raises(CaseRuleBroken, match="for a working day before"):
        outage(case_id, attempt.id)
    # "Not found" needs a lookup that reached DATEV.
    with pytest.raises(CaseRuleBroken, match="no lookup reached DATEV"):
        outage(case_id, attempt.id, "not_found_after_lost_answer")

    # A day later it is allowed, and the database writes its own count and times.
    sent_days_ago_any(owner, attempt.id, 2)
    outage(case_id, attempt.id)
    found = open_exception_of(app, case_id)
    facts = facts_of(app, found.id)
    assert facts["failed_lookups"] == 1
    assert facts["first_failed_at"] == facts["last_failed_at"]

    # A lookup that reached DATEV means it was not unreachable.
    other = approved_case(app, vendor, store)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, other)
    [second] = attempts(app, other)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        db.execute(lookup, {"id": second.id, "reached": True})
        db.execute(lookup, {"id": second.id, "reached": False})
        db.execute(end, {"id": second.id})
    sent_days_ago_any(owner, second.id, 2)
    with pytest.raises(CaseRuleBroken, match="was not unreachable"):
        outage(other, second.id)

    # An open attempt is no outage yet.
    third = approved_case(app, vendor, store)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _open_attempt(db, third)
    [open_one] = attempts(app, third)
    with unit_of_work(app, BOOKING_ACTOR) as db:
        db.execute(lookup, {"id": open_one.id, "reached": False})
    sent_days_ago_any(owner, open_one.id, 2)
    with pytest.raises(CaseRuleBroken, match="ended as unclear"):
        outage(third, open_one.id)


def sent_days_ago_any(owner: Engine, attempt: int, days: int) -> None:
    with owner.begin() as connection:
        connection.execute(text("set local session_replication_role = replica"))
        connection.execute(
            text(
                "update datev_booking set sent_at = sent_at - make_interval(days => :days)"
                " where id = :id"
            ),
            {"id": attempt, "days": days},
        )
