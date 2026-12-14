"""The pure rules of the hand over to Wise (#50): source currency, amounts, recipients and the
read back. The hand over itself is tested against a database in
tests/integration/test_wise_handover.py."""

from datetime import date

import pytest

from argus.payments.handover import (
    Payment,
    batch_group_name,
    read_back_matches,
    recipient_body,
    recipient_iban,
    source_currency,
    wise_amount,
)

pytestmark = pytest.mark.req("PY-08", "VM-04", "NF-04")


def payment(**changes: object) -> Payment:
    values: dict[str, object] = {
        "id": 1,
        "transfer_id": 10,
        "customer_transaction_id": "8f0e2a52-6b7c-4b8e-9d1a-0c2f3e4d5a6b",
        "recipient_id": 70000001,
        "wise_transfer_id": 70000003,
        "group_id": 5,
        "group_wise_id": "0f9e8d7c-6b5a-4f3e-8d2c-1b0a9f8e7d6c",
        "source_currency": "EUR",
        "vendor_account": "70001",
        "vendor_name": "Test Vendor GmbH",
        "currency": "EUR",
        "amount_minor": 95000,
        "iban": "DE89370400440532013000",
        "reference": "RE-1",
    }
    return Payment(**{**values, **changes})  # type: ignore[arg-type]


def wise_transfer(p: Payment, **changes: object) -> dict[str, object]:
    return {
        "id": p.wise_transfer_id,
        "customerTransactionId": p.customer_transaction_id,
        "targetAccount": p.recipient_id,
        "targetCurrency": p.currency,
        "targetValue": 950.0,
        **changes,
    }


def test_a_transfer_is_paid_from_its_own_balance_or_from_eur() -> None:
    assert source_currency("USD", {"EUR", "USD"}) == "USD"
    assert source_currency("GBP", {"EUR", "USD"}) == "EUR"
    assert source_currency("EUR", {"EUR"}) == "EUR"


def test_amounts_go_to_wise_as_two_place_strings() -> None:
    assert wise_amount(95000) == "950.00"
    assert wise_amount(1) == "0.01"
    assert wise_amount(123456789) == "1234567.89"


def test_the_batch_group_name_names_the_run_and_currency() -> None:
    assert batch_group_name(12, date(2026, 11, 15), "EUR") == "ARGUS run 12 of 2026-11-15 EUR"


def test_a_recipient_uses_the_datev_iban_and_reads_back_in_any_case() -> None:
    body = recipient_body("Test Vendor GmbH", "EUR", "DE89370400440532013000")
    assert body["details"] == {"legalType": "BUSINESS", "IBAN": "DE89370400440532013000"}
    assert "profile" not in body  # the client adds ARGUS's own profile
    assert recipient_iban({"details": {"iban": "DE89 3704 0044 0532 0130 00"}}) == (
        "DE89370400440532013000"
    )
    assert recipient_iban({"details": {}}) is None
    assert recipient_iban({}) is None


def test_the_read_back_matches_only_what_was_handed_over() -> None:
    p = payment()
    group = {"status": "COMPLETED", "transferIds": [p.wise_transfer_id]}
    assert read_back_matches(group, [p], {70000003: wise_transfer(p)})

    assert not read_back_matches({**group, "status": "NEW"}, [p], {70000003: wise_transfer(p)})
    slipped_in = {**group, "transferIds": [p.wise_transfer_id, 1]}
    assert not read_back_matches(slipped_in, [p], {70000003: wise_transfer(p)})
    for change in (
        {"targetValue": 951.0},
        {"targetAccount": 1},
        {"targetCurrency": "USD"},
        {"customerTransactionId": "another"},
    ):
        assert not read_back_matches(group, [p], {70000003: wise_transfer(p, **change)})
    assert not read_back_matches(group, [p], {})
