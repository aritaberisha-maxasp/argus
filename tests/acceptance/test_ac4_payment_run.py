"""AC-4: a test run on the 15th creates the correct batch in Wise, without releasing it.

A test clock is set to a run date with booked invoices in the pool, on a 15th that is a Sunday,
so the run happens on the Friday before (PY-03). Passes when the Wise stand in receives one
completed batch group per currency with the invoices PY-04 to PY-07 select, one transfer per
vendor net of credit notes, no direct debit invoices (PY-13), and no funding or release call
(test strategy). The sweep's payment step runs as in production: build (#47), transfers (#48),
summary (#49), hand over (#50).

The invoices are synthetic cases walked to Booked, not the fixture emails taken through intake:
booking the fixture invoices in DATEV is AC-2. The same scenario runs against the Wise sandbox
in tests/integration/test_wise_handover.py when its token is set.
"""

import uuid
from datetime import date
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import Engine, text

from argus.payments.daily import Payments, run_payments
from argus.wise import WiseCallRefused
from argus.working_days import working_day_on_or_before
from standins.wise.app import create_app
from tests.integration.conftest import live  # noqa: F401  the fixture
from tests.integration.test_payment_run import (
    Notes,
    build,
    fresh_run,
    hand_over_all,
    settle_wise_transfers,
)
from tests.integration.test_payment_run import booked as booked_case
from tests.integration.test_payment_transfers import (
    CREDIT,
    DATEV_IBAN,
    USD_IBAN,
    StubDatev,
    account,
    in_usd,
)
from tests.unit.wise_helpers import PROFILE_ID, TOKEN, client_for, standin_transport


@pytest.mark.req("AC-4", "PY-02", "PY-03")
def test_the_run_due_on_sunday_15_november_2026_happens_on_friday_13_november() -> None:
    assert working_day_on_or_before(date(2026, 11, 15)) == date(2026, 11, 13)
    assert working_day_on_or_before(date(2026, 11, 30)) == date(2026, 11, 30)


@pytest.mark.req("AC-4", "PY-08", "NF-04")
def test_a_batch_handed_to_wise_waits_for_a_person_to_fund_it() -> None:
    standin = create_app(token=TOKEN)
    with client_for(standin_transport(standin)) as wise:
        recipient = wise.create_recipient(
            {
                "currency": "EUR",
                "type": "iban",
                "accountHolderName": "Muster Bürobedarf GmbH",
                "details": {"legalType": "BUSINESS", "iban": "DE02000010100006820101"},
            }
        )
        group = wise.create_batch_group("ARGUS acceptance run 2026-11-13 EUR", "EUR")
        quote = wise.create_quote("EUR", "EUR", "250.00")
        transfer = wise.add_transfer(group["id"], recipient["id"], quote["id"], "ac4-1", "RE-1")
        group = wise.get_batch_group(group["id"])
        assert wise.complete_batch_group(group["id"], group["version"])["status"] == "COMPLETED"

        funding = f"/v3/profiles/{PROFILE_ID}/batch-payments/{group['id']}/payments"
        with pytest.raises(WiseCallRefused):
            wise._send("POST", funding, {"type": "BALANCE"})
        assert wise.get_transfer(transfer["id"])["status"] == "incoming_payment_waiting"


@pytest.mark.req("AC-4", "PY-03", "PY-04", "PY-05", "PY-06", "PY-07", "PY-08", "PY-13", "NF-04")
@pytest.mark.usefixtures("live")
def test_the_run_on_the_15th_hands_wise_one_batch_per_currency_with_the_right_transfers(
    app: Engine,
    owner: Engine,
) -> None:
    """The test clock is set to the hand over day of a run planned on a 15th that is a Sunday,
    so the run happens on the Friday before (PY-03). It is 15 Nov 2082, not 15 Nov 2026, because
    the payment run tests build the 2026 run in the same test session and a run is built once.

    In the pool: per vendor invoices that are overdue (PY-06), due on the line (PY-04), due
    after it, with an early payment discount that runs out before the next run (PY-05), a
    credit note (PY-07), an invoice paid by direct debit (PY-13) and one in USD. Passes when
    the Wise stand in holds one completed batch group per currency, with one transfer per
    vendor and currency net of its credit notes, every invoice number in the reference,
    nothing for the direct debit and the invoice due later, and every transfer unfunded: no
    funding or release call reaches Wise (#46 to #50)."""
    hand_over_all(app)  # the runs other tests left open
    hand_over_all(app, [build(app, fresh_run()).run_id])  # and what they left in the pool
    settle_wise_transfers(owner)  # their transfers are not in this test's Wise stand in
    sunday = date(2082, 11, 15)
    friday = date(2082, 11, 13)
    assert working_day_on_or_before(sunday) == friday
    a, b, c, d = (f"7{uuid.uuid4().int % 10**7:07d}" for _ in range(4))

    def booked(vendor: str, **fields: Any) -> int:
        # No source email: the fixture emails of the other scenarios own the email IDs.
        return booked_case(app, vendor, source_email_id=None, **fields)

    overdue = booked(a, due=date(2082, 11, 1), gross_cents=100000, document_number="A-1")
    on_line = booked(a, due=date(2082, 11, 30), gross_cents=50000, document_number="A-2")
    later = booked(a, due=date(2082, 12, 1), gross_cents=70000, document_number="A-3")
    credit = booked(a, kind=CREDIT, gross_cents=10000, document_number="A-GS-1")
    discount = booked(
        b,
        due=date(2083, 1, 15),
        discount=date(2082, 11, 20),
        gross_cents=24000,
        document_number="B-1",
    )
    direct_debit = booked(
        c, due=date(2082, 11, 1), gross_cents=9900, document_number="C-1", direct_debit=True
    )
    usd = booked(d, due=date(2082, 11, 1), gross_cents=31000, document_number="D-1")
    in_usd(owner, usd)
    datev = StubDatev({d: account(d, (DATEV_IBAN, "EUR"), (USD_IBAN, "USD"))})
    standin = create_app(token=TOKEN)
    transport = Recording(standin)

    with client_for(transport) as wise:
        result = run_payments(
            app,
            Payments(notifier=Notes(), datev=datev, wise=wise, balances=frozenset({"EUR", "USD"})),
            friday,
        )

    assert result.failed == 0
    assert result.built is not None and result.built.run.planned == sunday
    assert result.handover.run_ids == [result.built.run_id]
    records = standin.state.records
    groups = {g["sourceCurrency"]: g for g in records.batch_groups.values()}
    assert set(groups) == {"EUR", "USD"}
    assert all(g["status"] == "COMPLETED" for g in groups.values())
    transfers = list(records.transfers.values())
    by_reference = {t["reference"]: t for t in transfers}
    # Vendor A: one transfer, the overdue and the on line invoice, minus the credit note.
    assert by_reference["A-1 A-2"]["targetValue"] == 1400.00
    assert by_reference["A-1 A-2"]["targetCurrency"] == "EUR"
    assert by_reference["B-1"]["targetValue"] == 240.00  # the discount runs out first
    assert by_reference["D-1"]["targetCurrency"] == "USD"
    assert by_reference["D-1"]["sourceCurrency"] == "USD"
    assert not [t for t in transfers if "A-3" in t["reference"] or "C-1" in t["reference"]]
    # Each batch group holds exactly the transfers of its currency, all unfunded.
    for currency, group in groups.items():
        mine = {t["id"] for t in transfers if t["sourceCurrency"] == currency}
        assert set(group["transferIds"]) == mine
    assert all(t["status"] == "incoming_payment_waiting" for t in transfers)
    assert transport.calls and not [
        path for _, path in transport.calls if "payment" in path or "fund" in path
    ]
    with app.connect() as db:
        statuses: dict[int, str] = dict(
            db.execute(
                text("select id, status from invoice_case where id = any(:ids)"),
                {"ids": [overdue, on_line, later, credit, discount, direct_debit, usd]},
            ).all()
        )
        handed_over: Any = db.execute(
            text("select handed_over_at from payment_run where id = :r"),
            {"r": result.built.run_id},
        ).scalar_one()
    assert handed_over is not None
    for case_id in (overdue, on_line, credit, discount, usd):
        assert statuses[case_id] == "in_payment_run"
    assert statuses[later] == statuses[direct_debit] == "booked"


class Recording(httpx.BaseTransport):
    """The Wise stand in, remembering every call ARGUS made."""

    def __init__(self, standin: FastAPI) -> None:
        self.inner = standin_transport(standin)
        self.calls: list[tuple[str, str]] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        return self.inner.handle_request(request)
