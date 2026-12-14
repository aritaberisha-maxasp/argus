"""The wording of the payment run summary to Benjamin (#49, PY-09, NF-03). Pure, no database."""

from datetime import date

import pytest

from argus.payments.summary import (
    SHADOW_LINE,
    NoIbanLine,
    NothingPaidLine,
    RunSummary,
    TransferLine,
    mask_iban,
)

pytestmark = pytest.mark.req("PY-09", "NF-03")

IBAN = "DE89370400440532013000"  # the well known test IBAN
GB_IBAN = "GB29NWBK60161331926819"  # the well known example IBAN


def transfer(
    tid: int,
    account: str,
    currency: str,
    amount: int,
    iban: str = IBAN,
    *,
    name: str | None = "Test Vendor GmbH",
    reference: str = "RE-1",
    invoices: tuple[str, ...] = ("RE-1",),
    credit_notes: tuple[str, ...] = (),
) -> TransferLine:
    return TransferLine(
        transfer_id=tid,
        vendor_account=account,
        vendor_name=name,
        currency=currency,
        amount_minor=amount,
        iban=iban,
        reference=reference,
        invoices=invoices,
        credit_notes=credit_notes,
    )


def summary(**kw: object) -> RunSummary:
    return RunSummary(
        run_id=7,
        planned_on=date(2026, 12, 15),
        handover_on=date(2026, 12, 14),
        shadow=bool(kw.pop("shadow", False)),
        **kw,  # type: ignore[arg-type]
    )


def test_an_iban_shows_only_its_last_four_characters() -> None:
    assert mask_iban(IBAN) == "…3000"


def test_totals_per_currency_and_the_count_of_transfers() -> None:
    s = summary(
        transfers=(
            transfer(1, "70001", "EUR", 100050),
            transfer(2, "70002", "EUR", 2000),
            transfer(3, "70002", "GBP", 999, GB_IBAN),
        )
    )

    assert s.totals == {"EUR": 102050, "GBP": 999}
    assert s.transfer_ids == [1, 2, 3]
    totals = s.body.split("TOTALS")[1]
    assert "1.020,50 EUR" in totals
    assert "9,99 GBP" in totals
    assert "Transfers: 3" in totals
    assert s.subject == "ARGUS: payment run of 15.12.2026, 3 transfers before Wise"


def test_no_full_iban_anywhere() -> None:
    s = summary(
        transfers=(transfer(1, "70001", "EUR", 100), transfer(2, "70002", "GBP", 5, GB_IBAN))
    )
    for full in (IBAN, GB_IBAN):
        assert full not in s.body and full not in s.subject
    assert "IBAN: …3000" in s.body and "IBAN: …6819" in s.body


def test_one_transfer_with_its_numbers_and_reference() -> None:
    s = summary(
        transfers=(
            transfer(
                1,
                "70001",
                "EUR",
                115000,
                reference="RE-1 RE-2",
                invoices=("RE-1", "RE-2"),
                credit_notes=("GS-1",),
            ),
        )
    )
    assert s.subject.endswith("1 transfer before Wise")
    assert "Test Vendor GmbH (vendor account 70001), EUR" in s.body
    assert "  Amount: 1.150,00 EUR" in s.body
    assert "  Reference: RE-1 RE-2" in s.body
    assert "  Invoices: RE-1, RE-2" in s.body
    assert "  Credit notes offset: GS-1" in s.body


def test_a_vendor_without_name_is_named_by_account() -> None:
    s = summary(transfers=(transfer(1, "70001", "EUR", 100, name=None),))
    assert "Vendor account 70001, EUR" in s.body


def test_a_run_with_nothing_to_pay_says_so() -> None:
    s = summary(
        nothing_paid=(NothingPaidLine("70001", None, "EUR", 10000, 15000, ("RE-1",), ("GS-1",)),),
        no_iban=(NoIbanLine("70002", "EUR", "GS-9", credit_note=True),),
    )
    assert "No transfers in this run." in s.body
    assert "Nothing to pay." in s.body
    assert "Transfers: 0" in s.body
    assert "NOTHING PAID: CREDIT NOTES NOT SMALLER THAN INVOICES" in s.body
    assert "Invoices: 100,00 EUR (RE-1)" in s.body
    assert "Credit notes: 150,00 EUR (GS-1)" in s.body
    assert "Credit note GS-9, vendor account 70002, EUR" in s.body


def test_the_extra_headings_only_when_needed() -> None:
    s = summary(transfers=(transfer(1, "70001", "EUR", 100),))
    assert "NOTHING PAID" not in s.body
    assert "TAKEN OUT" not in s.body


def test_shadow_mode_is_the_first_line() -> None:
    s = summary(shadow=True, transfers=(transfer(1, "70001", "EUR", 100),))
    assert s.body.splitlines()[0] == SHADOW_LINE == "Shadow mode: nothing will be handed to Wise."
    assert s.subject.endswith("(shadow mode)")
    assert SHADOW_LINE not in summary(transfers=(transfer(1, "70001", "EUR", 100),)).body
