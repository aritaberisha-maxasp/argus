"""Transfers per vendor and currency, net of credit notes, against a real database (#48).

Covers PY-07, BK-05 (offset), VM-04, NF-01 and NF-04. The pure rules (grouping, IBAN choice,
reference rule) are in tests/unit/test_payment_transfers.py. Every test here runs as
``argus_app``.
"""

import uuid
from datetime import date
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, text

from argus.cases.model import Actor, CaseKind, ExceptionReason, Outcome
from argus.cases.model import CaseStatus as S
from argus.cases.store import CaseRuleBroken, resolve_exception, unit_of_work
from argus.datev.gateway import DatevUnavailable
from argus.datev.models import Account, BankAccount
from argus.invoices_page.trail import case_trail
from argus.payments.choices import PaymentChoice
from argus.payments.daily import Payments, run_payments
from argus.payments.notices import send_stop_notices
from argus.payments.run import RUN_ACTOR, BuiltRun
from argus.payments.transfers import TransferPass, prepare_transfers
from tests.integration.test_case_store import status_of
from tests.integration.test_payment_run import (
    BENJAMIN,
    INTAKE,
    Notes,
    booked,
    build,
    choose,
    events,
    fresh_run,
    hand_over,
    hand_over_all,
    open_item,
)

pytestmark = [
    pytest.mark.req("PY-07", "BK-05", "VM-04", "NF-01", "NF-04"),
    pytest.mark.usefixtures("live"),
]

CREDIT = CaseKind.INCOMING_CREDIT_NOTE
DATEV_IBAN = "DE89370400440532013000"  # the well known test IBAN, not a real vendor's
USD_IBAN = "DE02120300000000202051"
DUE = date(2030, 1, 1)  # overdue for every future run, so it is always taken


@pytest.fixture
def vendor() -> str:
    return f"7{uuid.uuid4().int % 10**7:07d}"


class StubDatev:
    """DATEV as the transfers read it: one vendor at a time. A vendor not named here holds
    ``DATEV_IBAN``, so cases other tests left in the pool still get a transfer."""

    def __init__(self, vendors: dict[str, Account | Exception | None] | None = None) -> None:
        self.vendors = vendors or {}
        self.asked: list[int] = []

    def get_vendor(self, number: int) -> Account | None:
        self.asked.append(number)
        found = self.vendors.get(str(number), account(number, (DATEV_IBAN, "EUR")))
        if isinstance(found, Exception):
            raise found
        return found

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the transfers must not call DATEV {name}")


def in_usd(owner: Engine, case_id: int) -> None:
    """Until #44 merges, the database books an invoice in another currency than EUR only once it
    is converted, so no USD invoice reaches Booked yet. This turns a booked EUR test case into a
    USD one directly, as the owner and with the triggers off for this one statement, so the
    transfers can be tested per currency now."""
    with owner.begin() as db:
        db.execute(text("set local session_replication_role = replica"))
        db.execute(text("update invoice_case set currency = 'USD' where id = :c"), {"c": case_id})


def account(number: int | str, *banks: tuple[str, str]) -> Account:
    return Account(
        number=int(number),
        name="Test Vendor GmbH",
        bank_accounts=tuple(BankAccount(iban=i, currency=c) for i, c in banks),
    )


def prepare(app: Engine, built: BuiltRun, datev: StubDatev | None = None) -> TransferPass:
    return prepare_transfers(app, datev or StubDatev(), runs=[built.run_id])


def transfers(app: Engine, run_id: int, vendor: str, *, live: bool = True) -> list[dict[str, Any]]:
    with unit_of_work(app, INTAKE) as db:
        rows = db.execute(
            text(
                "select t.*, array_agg(l.case_id order by l.case_id) as cases"
                " from payment_transfer t join payment_transfer_case l on l.transfer_id = t.id"
                " where t.run_id = :run and t.vendor_account = :vendor"
                "   and (t.withdrawn_at is null) = :live"
                " group by t.id order by t.currency, t.id"
            ),
            {"run": run_id, "vendor": vendor, "live": live},
        ).mappings()
        return [dict(r) for r in rows]


def open_exceptions(app: Engine, case_id: int) -> list[dict[str, Any]]:
    with unit_of_work(app, INTAKE) as db:
        rows = db.execute(
            text(
                "select id, reason::text as reason, detail, facts from exception_item"
                " where case_id = :c and resolved_at is null"
            ),
            {"c": case_id},
        ).mappings()
        return [dict(r) for r in rows]


def removed_why(app: Engine, run_id: int, case_id: int) -> str | None:
    with unit_of_work(app, INTAKE) as db:
        why: str | None = db.execute(
            text(
                "select removed_why from payment_run_item where run_id = :r and case_id = :c"
                " order by id desc limit 1"
            ),
            {"r": run_id, "c": case_id},
        ).scalar_one()
        return why


# --- AC: one transfer per vendor and currency, both numbers in the reference ---


def test_two_invoices_and_a_credit_note_become_one_transfer(app: Engine, vendor: str) -> None:
    first = booked(app, vendor, due=DUE, gross_cents=100000, document_number="RE-2031-1")
    second = booked(app, vendor, due=DUE, gross_cents=25050, document_number="RE-2031-2")
    credit = booked(app, vendor, kind=CREDIT, gross_cents=5050, document_number="GS-2031-1")
    built = build(app, fresh_run())

    result = prepare(app, built)

    assert result.failed == 0
    (transfer,) = transfers(app, built.run_id, vendor)
    assert transfer["currency"] == "EUR"
    assert transfer["amount_minor"] == 100000 + 25050 - 5050
    assert transfer["iban"] == DATEV_IBAN
    assert transfer["reference"] == "RE-2031-1 RE-2031-2"
    assert transfer["invoice_numbers"] == ["RE-2031-1", "RE-2031-2"]
    assert transfer["cases"] == sorted([first, second, credit])
    assert transfer["prepared_by"] == "system:payment-run"
    for case_id in (first, second, credit):
        assert status_of(app, case_id) is S.IN_PAYMENT_RUN
        (event,) = events(app, case_id, "payment_transfer_prepared")
        assert event["payment_run_id"] == built.run_id
        assert event["details"]["transfer_id"] == transfer["id"]
        assert event["details"]["amount_minor"] == transfer["amount_minor"]
        assert event["details"]["iban_last4"] == "3000"
        assert DATEV_IBAN not in str(event["details"])  # no full IBAN in the audit log


def test_each_currency_gets_its_own_transfer(app: Engine, owner: Engine, vendor: str) -> None:
    booked(app, vendor, due=DUE, gross_cents=10000)
    in_usd(owner, booked(app, vendor, due=DUE, gross_cents=7000))
    built = build(app, fresh_run())

    prepare(
        app, built, StubDatev({vendor: account(vendor, (DATEV_IBAN, "EUR"), (USD_IBAN, "USD"))})
    )

    eur, usd = transfers(app, built.run_id, vendor)
    assert (eur["currency"], eur["amount_minor"], eur["iban"]) == ("EUR", 10000, DATEV_IBAN)
    assert (usd["currency"], usd["amount_minor"], usd["iban"]) == ("USD", 7000, USD_IBAN)


def test_the_transfers_add_up_to_the_run_per_currency(
    app: Engine, owner: Engine, vendor: str
) -> None:
    booked(app, vendor, due=DUE, gross_cents=10000)
    booked(app, vendor, due=DUE, gross_cents=3000, kind=CREDIT)
    in_usd(owner, booked(app, vendor, due=DUE, gross_cents=5000))
    built = build(app, fresh_run())
    prepare(app, built)

    with unit_of_work(app, INTAKE) as db:
        rows = db.execute(
            text(
                """
                select c.currency,
                       sum(case when c.kind = 'incoming_credit_note' then -abs(c.gross_minor)
                                else abs(c.gross_minor) end) as cases,
                       (select sum(t.amount_minor) from payment_transfer t
                        where t.run_id = :run and t.currency = c.currency
                          and t.withdrawn_at is null) as transfers
                from payment_run_item i join invoice_case c on c.id = i.case_id
                where i.run_id = :run and i.removed_at is null
                group by c.currency
                """
            ),
            {"run": built.run_id},
        ).all()
    assert rows
    for currency, cases, total in rows:
        assert cases == total, currency


# --- AC: the DATEV IBAN, read outside the unit of work ---


def test_datev_is_read_before_the_unit_of_work(app: Engine, vendor: str) -> None:
    booked(app, vendor, due=DUE)
    built = build(app, fresh_run())

    class Watching(StubDatev):
        def get_vendor(self, number: int) -> Account | None:
            with app.connect() as connection:
                # No transaction of the job holds the advisory lock while DATEV is read.
                held: int = connection.execute(
                    text("select count(*) from pg_locks where locktype = 'advisory'")
                ).scalar_one()
            assert held == 0
            return super().get_vendor(number)

    datev = Watching()
    prepare(app, built, datev)
    assert int(vendor) in datev.asked
    (transfer,) = transfers(app, built.run_id, vendor)
    assert transfer["iban"] == DATEV_IBAN


# --- AC: no IBAN in DATEV, or DATEV cannot give it: out of the run, into the queue ---


@pytest.mark.parametrize(
    ("lookup", "said"),
    [
        (None, "DATEV has no vendor account"),
        ("no bank", "DATEV holds no IBAN for vendor account"),
        ("not valid", "that is not valid"),
    ],
)
def test_no_iban_takes_the_cases_out_and_into_the_queue(
    app: Engine, vendor: str, lookup: Any, said: str
) -> None:
    invoice = booked(app, vendor, due=DUE, gross_cents=10000)
    credit = booked(app, vendor, due=DUE, gross_cents=1000, kind=CREDIT)
    built = build(app, fresh_run())
    found = {
        "no bank": account(vendor),
        "not valid": account(vendor, ("DE00370400440532013000", "EUR")),  # wrong check digits
    }.get(lookup, lookup)

    result = prepare(app, built, StubDatev({vendor: found}))

    assert result.failed == 0
    assert transfers(app, built.run_id, vendor) == []
    for case_id in (invoice, credit):
        assert status_of(app, case_id) is S.EXCEPTION
        assert open_item(app, case_id) is None
        assert removed_why(app, built.run_id, case_id) == "no_iban"
        (exception,) = open_exceptions(app, case_id)
        assert exception["reason"] == ExceptionReason.VENDOR_IBAN_MISSING
        assert said in exception["detail"]
        assert f"planned {built.run.planned:%d.%m.%Y}" in exception["detail"]
        assert exception["facts"]["run_id"] == built.run_id

    # A person fixed DATEV and ends it: the invoice is back in the pool, and the next run
    # takes it.
    (exception,) = open_exceptions(app, invoice)
    with unit_of_work(app, BENJAMIN) as db:
        resolve_exception(db, exception["id"], Outcome.FIXED_IN_DATEV, resolution="IBAN added")
    assert status_of(app, invoice) is S.BOOKED
    later = build(app, fresh_run())
    prepare(app, later)
    assert status_of(app, invoice) is S.IN_PAYMENT_RUN
    (transfer,) = transfers(app, later.run_id, vendor)
    assert transfer["cases"] == [invoice]


def test_one_vendor_without_iban_leaves_the_others_alone(app: Engine, vendor: str) -> None:
    """Code review of PR 233: a bad IBAN in DATEV fails neither the run nor the other vendors."""
    other = f"{int(vendor) + 1}"
    stopped = booked(app, vendor, due=DUE)
    paid = booked(app, other, due=DUE)
    built = build(app, fresh_run())

    result = prepare(app, built, StubDatev({vendor: account(vendor, ("DE89-3704-0044", "EUR"))}))

    assert result.failed == 0
    assert status_of(app, stopped) is S.EXCEPTION
    assert status_of(app, paid) is S.IN_PAYMENT_RUN
    assert [t["cases"] for t in transfers(app, built.run_id, other)] == [[paid]]


def test_datev_not_answering_leaves_the_run_for_the_next_sweep(app: Engine, vendor: str) -> None:
    """Code review of PR 233: a short DATEV outage never fills the exception queue."""
    other = f"{int(vendor) + 1}"
    waiting = booked(app, vendor, due=DUE)
    paid = booked(app, other, due=DUE)
    built = build(app, fresh_run())

    result = prepare(app, built, StubDatev({vendor: DatevUnavailable("down")}))

    assert result.failed == 0
    assert status_of(app, waiting) is S.IN_PAYMENT_RUN
    assert open_item(app, waiting) is not None
    assert open_exceptions(app, waiting) == []
    assert transfers(app, built.run_id, vendor) == []
    assert [t["cases"] for t in transfers(app, built.run_id, other)] == [[paid]]

    # DATEV answers again on the next sweep: the waiting vendor gets its transfer, the other
    # vendor's transfer stays as it was.
    (before,) = transfers(app, built.run_id, other)
    prepare(app, built)
    assert [t["cases"] for t in transfers(app, built.run_id, vendor)] == [[waiting]]
    assert transfers(app, built.run_id, other) == [before]


# --- AC: credit notes equal to or larger than the invoices ---


@pytest.mark.parametrize("credit_cents", [10000, 15000])
def test_credit_not_smaller_than_invoices_pays_nothing_and_notes_it(
    app: Engine, vendor: str, credit_cents: int
) -> None:
    invoice = booked(app, vendor, due=DUE, gross_cents=10000)
    credit = booked(app, vendor, due=DUE, gross_cents=credit_cents, kind=CREDIT)
    built = build(app, fresh_run())

    prepare(app, built)

    assert transfers(app, built.run_id, vendor) == []
    for case_id in (invoice, credit):
        assert status_of(app, case_id) is S.BOOKED
        assert open_item(app, case_id) is None
        assert removed_why(app, built.run_id, case_id) == "credit_exceeds_invoices"
        assert open_exceptions(app, case_id) == []
    with unit_of_work(app, INTAKE) as db:
        note = db.execute(
            text("select * from payment_run_note where run_id = :r and vendor_account = :v"),
            {"r": built.run_id, "v": vendor},
        ).one()
        logged: dict[str, Any] = db.execute(
            text(
                "select details from audit_event where payment_run_id = :r"
                " and event_type = 'payment_run_noted' and details ->> 'vendor_account' = :v"
            ),
            {"r": built.run_id, "v": vendor},
        ).scalar_one()
    assert (note.kind, note.currency, note.invoices_minor, note.credits_minor) == (
        "credit_exceeds_invoices",
        "EUR",
        10000,
        credit_cents,
    )
    assert sorted(note.case_ids) == sorted([invoice, credit])
    assert logged["credits_minor"] == credit_cents


# --- Changes after the build: the transfer follows the run ---


def test_a_hold_withdraws_the_transfer_and_the_next_pass_prepares_a_new_one(
    app: Engine, vendor: str
) -> None:
    kept = booked(app, vendor, due=DUE, gross_cents=10000, document_number="RE-KEEP")
    held = booked(app, vendor, due=DUE, gross_cents=2000, document_number="RE-HOLD")
    built = build(app, fresh_run())
    prepare(app, built)
    (before,) = transfers(app, built.run_id, vendor)

    choose(app, held, PaymentChoice.HOLD, "Goods not delivered")

    assert transfers(app, built.run_id, vendor) == []  # withdrawn in the same transaction
    (withdrawn,) = transfers(app, built.run_id, vendor, live=False)
    assert withdrawn["id"] == before["id"]
    assert withdrawn["withdrawn_why"] == "case_left_run"
    assert events(app, kept, "payment_transfer_withdrawn")

    prepare(app, built)

    (after,) = transfers(app, built.run_id, vendor)
    assert (after["cases"], after["amount_minor"], after["reference"]) == ([kept], 10000, "RE-KEEP")


def test_a_second_pass_changes_nothing(app: Engine, vendor: str) -> None:
    booked(app, vendor, due=DUE)
    built = build(app, fresh_run())
    prepare(app, built)
    (first,) = transfers(app, built.run_id, vendor)

    again = prepare(app, built)

    assert (again.prepared, again.withdrawn) == (0, 0)
    assert transfers(app, built.run_id, vendor) == [first]


def test_an_add_after_the_build_replaces_the_vendors_transfer(app: Engine, vendor: str) -> None:
    hand_over_all(app)  # so the add below joins this test's run, the only one not handed over
    first = booked(app, vendor, due=DUE, gross_cents=10000)
    built = build(app, fresh_run())
    prepare(app, built)
    later = booked(app, vendor, due=date(2099, 1, 1), gross_cents=500)
    # The add joins the run straight away only while its hand over day has not passed, which
    # for a run in the future it has not (code review of PR 222).
    choose(app, later, PaymentChoice.ADD, "Pay together")
    assert open_item(app, later) is not None

    prepare(app, built)

    (transfer,) = transfers(app, built.run_id, vendor)
    assert (transfer["cases"], transfer["amount_minor"]) == (sorted([first, later]), 10500)
    (old,) = transfers(app, built.run_id, vendor, live=False)
    assert old["withdrawn_why"] == "cases_changed"


# --- AC: only the payment run job writes, nothing changes after the hand over ---


def test_only_the_payment_run_job_writes_transfers(app: Engine, vendor: str) -> None:
    case_id = booked(app, vendor, due=DUE, gross_cents=10000)
    built = build(app, fresh_run())
    insert = text(
        "insert into payment_transfer (run_id, vendor_account, currency, amount_minor, iban,"
        " reference, invoice_numbers) values (:r, :v, 'EUR', 10000, :iban, 'RE', '{RE}')"
    )
    params = {"r": built.run_id, "v": vendor, "iban": DATEV_IBAN}
    for actor in (BENJAMIN, Actor.system("wise-handover")):
        with (
            pytest.raises(CaseRuleBroken, match="only the payment run job"),
            unit_of_work(app, actor) as db,
        ):
            db.execute(insert, params)
    with (
        pytest.raises(CaseRuleBroken, match="only the payment run job"),
        unit_of_work(app, BENJAMIN) as db,
    ):
        db.execute(text("select payment_run_leave(:c, 'no_iban')"), {"c": case_id})
    with (
        pytest.raises(CaseRuleBroken, match="written by the database"),
        unit_of_work(app, RUN_ACTOR) as db,
    ):
        db.execute(
            text(
                "insert into audit_event (event_type, details)"
                " values ('payment_transfer_prepared', '{}')"
            )
        )


def test_a_transfer_must_add_up_to_its_cases(app: Engine, vendor: str) -> None:
    case_id = booked(app, vendor, due=DUE, gross_cents=10000)
    built = build(app, fresh_run())
    with (
        pytest.raises(CaseRuleBroken, match="does not add up"),
        unit_of_work(app, RUN_ACTOR) as db,
    ):
        tid: int = db.execute(
            text(
                "insert into payment_transfer (run_id, vendor_account, currency, amount_minor,"
                " iban, reference, invoice_numbers)"
                " values (:r, :v, 'EUR', 99999, :iban, 'RE', '{RE}') returning id"
            ),
            {"r": built.run_id, "v": vendor, "iban": DATEV_IBAN},
        ).scalar_one()
        db.execute(
            text(
                "insert into payment_transfer_case (transfer_id, case_id, signed_minor)"
                " values (:t, :c, 10000)"
            ),
            {"t": tid, "c": case_id},
        )
    with (
        pytest.raises(CaseRuleBroken, match="does not belong"),
        unit_of_work(app, RUN_ACTOR) as db,
    ):
        tid = db.execute(
            text(
                "insert into payment_transfer (run_id, vendor_account, currency, amount_minor,"
                " iban, reference, invoice_numbers)"
                " values (:r, :v, 'USD', 10000, :iban, 'RE', '{RE}') returning id"
            ),
            {"r": built.run_id, "v": vendor, "iban": DATEV_IBAN},
        ).scalar_one()
        db.execute(
            text(
                "insert into payment_transfer_case (transfer_id, case_id, signed_minor)"
                " values (:t, :c, 10000)"
            ),
            {"t": tid, "c": case_id},
        )


def test_nothing_changes_after_the_hand_over(app: Engine, owner: Engine, vendor: str) -> None:
    booked(app, vendor, due=DUE, gross_cents=10000)
    built = build(app, fresh_run())
    prepare(app, built)
    (transfer,) = transfers(app, built.run_id, vendor)
    hand_over(app, built.run_id)

    with (
        pytest.raises(CaseRuleBroken, match="already handed over"),
        unit_of_work(app, RUN_ACTOR) as db,
    ):
        db.execute(
            text("update payment_transfer set withdrawn_why = 'cases_changed' where id = :t"),
            {"t": transfer["id"]},
        )
    with (
        pytest.raises(CaseRuleBroken, match="already handed over"),
        unit_of_work(app, RUN_ACTOR) as db,
    ):
        db.execute(
            text(
                "insert into payment_run_note (run_id, kind, vendor_account, currency,"
                " invoices_minor, credits_minor, case_ids)"
                " values (:r, 'credit_exceeds_invoices', :v, 'EUR', 0, 0, '{}')"
            ),
            {"r": built.run_id, "v": vendor},
        )
    # argus_app has no delete right at all; even the owner is refused.
    with pytest.raises(CaseRuleBroken, match="never removed"), unit_of_work(owner, RUN_ACTOR) as db:
        db.execute(text("delete from payment_transfer where id = :t"), {"t": transfer["id"]})
    # Nothing is out of step any more for a handed over run: the pass leaves it alone.
    assert prepare(app, built).prepared == 0
    assert transfers(app, built.run_id, vendor) == [transfer]


def test_a_hold_after_the_hand_over_keeps_the_transfer(app: Engine, vendor: str) -> None:
    """The transfer is with Wise by then; Benjamin removes it there (#47, NF-04)."""
    case_id = booked(app, vendor, due=DUE)
    built = build(app, fresh_run())
    prepare(app, built)
    hand_over(app, built.run_id)

    choose(app, case_id, PaymentChoice.HOLD, "Wrong amount")

    assert status_of(app, case_id) is S.EXCEPTION
    (transfer,) = transfers(app, built.run_id, vendor)
    assert transfer["withdrawn_at"] is None
    send_stop_notices(app, Notes())  # leave no pending notice behind for other tests


# --- The trail, the sweep, and nothing calls Wise ---


def test_the_trail_shows_the_transfer(app: Engine, vendor: str) -> None:
    case_id = booked(app, vendor, due=DUE, gross_cents=123456, document_number="RE-TRAIL")
    built = build(app, fresh_run())
    prepare(app, built)

    with unit_of_work(app, INTAKE) as db:
        trail = case_trail(db, case_id)
    assert trail is not None
    said = [s.what for s in trail.steps]
    assert any(
        w.startswith("ARGUS prepared a transfer of 1,234.56 EUR to vendor account")
        and "IBAN ending 3000" in w
        and f"planned {built.run.planned:%d.%m.%Y}" in w
        for w in said
    ), said


def test_the_sweep_step_prepares_the_transfers_and_calls_nothing_outside(
    app: Engine, vendor: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the payment transfers must not call out")

    hand_over_all(app)  # no run of another test stays open for this sweep to release (#50)
    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)
    case_id = booked(app, vendor, due=DUE, gross_cents=4200)
    run = fresh_run()

    result = run_payments(app, Payments(notifier=None, datev=StubDatev()), run.handover)

    assert result.failed == 0
    assert result.built is not None
    (transfer,) = transfers(app, result.built.run_id, vendor)
    assert transfer["cases"] == [case_id]


def test_without_datev_the_sweep_prepares_no_transfer(app: Engine, vendor: str) -> None:
    hand_over_all(app)  # no run of another test stays open for this sweep to release (#50)
    booked(app, vendor, due=DUE)
    run = fresh_run()

    result = run_payments(app, Payments(notifier=None), run.handover)

    assert result.built is not None
    assert result.transfers == TransferPass()
    assert transfers(app, result.built.run_id, vendor) == []
