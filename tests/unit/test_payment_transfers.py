"""How a payment run becomes transfers (#48): grouping, offsets, IBAN choice, reference rule.

The rules are pure, so they are tested here without a database. The database rules and the
job are tested in tests/integration/test_payment_transfers.py.
"""

import pytest

from argus.cases.model import CaseKind
from argus.datev.models import Account, BankAccount
from argus.payments.transfers import (
    DEFAULT_REFERENCE_LIMIT,
    REFERENCE_LIMITS,
    Item,
    NoIban,
    iban_for,
    plan,
    reference_limit,
    shorten_reference,
    valid_iban,
)

pytestmark = pytest.mark.req("PY-07", "BK-05", "VM-04")

INVOICE = CaseKind.INCOMING_INVOICE
CREDIT = CaseKind.INCOMING_CREDIT_NOTE
DE_IBAN = "DE89370400440532013000"  # the well known test IBAN
GB_IBAN = "GB29NWBK60161331926819"
OTHER_IBAN = "DE02120300000000202051"


def vendor(*accounts: tuple[str, str], number: int = 70001) -> Account:
    return Account(
        number=number,
        name="Test Vendor GmbH",
        bank_accounts=tuple(BankAccount(iban=i, currency=c) for i, c in accounts),
    )


def item(
    case_id: int,
    minor: int,
    *,
    kind: CaseKind = INVOICE,
    currency: str = "EUR",
    vendor_account: str | None = "70001",
    number: str | None = None,
) -> Item:
    return Item(
        case_id,
        kind,
        vendor_account,
        currency,
        minor,
        number if number is not None else f"RE-{case_id}",
    )


# --- AC: two invoices of one vendor and currency become one transfer, both numbers in it ---


def test_two_invoices_one_vendor_become_one_transfer() -> None:
    result = plan([item(1, 10000), item(2, 2550)], {"70001": vendor((DE_IBAN, "EUR"))})

    (transfer,) = result.transfers
    assert transfer.amount_minor == 12550
    assert transfer.reference == "RE-1 RE-2"
    assert transfer.invoice_numbers == ("RE-1", "RE-2")
    assert [i.case_id for i in transfer.items] == [1, 2]


# --- AC: credit notes of the same vendor and currency reduce the transfer ---


def test_a_credit_note_reduces_the_transfer() -> None:
    result = plan(
        [item(1, 10000), item(2, 2500, kind=CREDIT, number="GS-9")],
        {"70001": vendor((DE_IBAN, "EUR"))},
    )

    (transfer,) = result.transfers
    assert transfer.amount_minor == 7500
    assert transfer.invoice_numbers == ("RE-1",)  # the credit note is no invoice to pay
    assert {i.case_id for i in transfer.items} == {1, 2}
    assert sum(i.signed_minor for i in transfer.items) == transfer.amount_minor


def test_a_credit_note_with_a_minus_sign_still_counts_as_a_minus() -> None:
    result = plan(
        [item(1, 10000), item(2, -2500, kind=CREDIT)], {"70001": vendor((DE_IBAN, "EUR"))}
    )

    assert result.transfers[0].amount_minor == 7500


# --- AC: each currency gets its own transfer ---


def test_each_currency_gets_its_own_transfer() -> None:
    result = plan(
        [item(1, 10000), item(2, 5000, currency="USD")],
        {"70001": vendor((DE_IBAN, "EUR"), (OTHER_IBAN, "USD"))},
    )

    by_currency = {t.currency: t for t in result.transfers}
    assert set(by_currency) == {"EUR", "USD"}
    assert by_currency["EUR"].amount_minor == 10000
    assert by_currency["EUR"].iban == DE_IBAN
    assert by_currency["USD"].amount_minor == 5000
    assert by_currency["USD"].iban == OTHER_IBAN


def test_a_credit_note_in_another_currency_does_not_reduce_the_transfer() -> None:
    result = plan(
        [item(1, 10000), item(2, 2500, kind=CREDIT, currency="USD")],
        {"70001": vendor((DE_IBAN, "EUR"))},
    )

    (transfer,) = result.transfers
    assert transfer.amount_minor == 10000
    (credit,) = result.credit_exceeds
    assert (credit.currency, credit.invoices_minor, credit.credits_minor) == ("USD", 0, 2500)


# --- AC: credit notes equal to or larger than the invoices: nothing paid, a note ---


@pytest.mark.parametrize("credit", [10000, 12000])
def test_credit_equal_or_larger_than_invoices_pays_nothing(credit: int) -> None:
    result = plan(
        [item(1, 10000), item(2, credit, kind=CREDIT)], {"70001": vendor((DE_IBAN, "EUR"))}
    )

    assert result.transfers == []
    (note,) = result.credit_exceeds
    assert (note.vendor, note.currency, note.invoices_minor, note.credits_minor) == (
        "70001",
        "EUR",
        10000,
        credit,
    )
    assert {i.case_id for i in note.items} == {1, 2}


def test_credit_one_cent_smaller_pays_one_cent() -> None:
    result = plan([item(1, 10000), item(2, 9999, kind=CREDIT)], {"70001": vendor((DE_IBAN, "EUR"))})

    assert result.transfers[0].amount_minor == 1


# --- AC: the DATEV IBAN, never one from the invoice; no IBAN means no transfer ---


def test_the_iban_comes_from_datev_only() -> None:
    """Item carries no IBAN at all: the only place one can come from is DATEV (VM-04)."""
    assert "iban" not in Item.__dataclass_fields__
    result = plan([item(1, 100), item(2, 200)], {"70001": vendor((DE_IBAN, "EUR"))})
    assert [t.iban for t in result.transfers] == [DE_IBAN]


def test_iban_choice() -> None:
    assert iban_for(vendor((DE_IBAN, "EUR")), "EUR") == DE_IBAN
    assert iban_for(vendor(("de89 3704 0044 0532 0130 00", "EUR")), "EUR") == DE_IBAN
    # One IBAN only, in another currency: that one.
    assert iban_for(vendor((DE_IBAN, "EUR")), "USD") == DE_IBAN
    # One IBAN in the transfer's currency wins over others.
    assert iban_for(vendor((DE_IBAN, "EUR"), (GB_IBAN, "GBP")), "GBP") == GB_IBAN
    # Several and none in the currency: ARGUS does not guess.
    assert iban_for(vendor((DE_IBAN, "EUR"), (GB_IBAN, "GBP")), "USD") is NoIban.SEVERAL_OTHER_IBANS
    assert iban_for(vendor((DE_IBAN, "EUR"), (OTHER_IBAN, "EUR")), "EUR") is NoIban.SEVERAL_IBANS
    assert iban_for(vendor(), "EUR") is NoIban.NO_IBAN


@pytest.mark.parametrize(
    ("lookup", "why"),
    [
        (None, NoIban.NO_VENDOR_ACCOUNT),
        (vendor(), NoIban.NO_IBAN),
        (vendor(("DE00370400440532013000", "EUR")), NoIban.INVALID_IBAN),
        (vendor(("DE89-3704-0044", "EUR")), NoIban.INVALID_IBAN),
    ],
)
def test_no_iban_means_no_transfer(lookup: Account | None, why: NoIban) -> None:
    result = plan(
        [item(1, 100), item(2, 50, kind=CREDIT), item(3, 70, vendor_account="70002")],
        {"70001": lookup, "70002": vendor((OTHER_IBAN, "EUR"), number=70002)},
    )

    (group,) = result.without_iban
    assert (group.vendor, group.why) == ("70001", why)
    assert {i.case_id for i in group.items} == {1, 2}
    assert [t.vendor for t in result.transfers] == ["70002"]  # the other vendor carries on


def test_the_iban_check_digits() -> None:
    for good in (DE_IBAN, GB_IBAN, OTHER_IBAN):
        assert valid_iban(good)
    assert not valid_iban("DE00370400440532013000")  # wrong check digits
    assert not valid_iban("DE89370400440532013001")  # one digit mistyped
    assert not valid_iban("DE89-3704-0044")
    assert not valid_iban("")
    assert iban_for(vendor(("DE00370400440532013000", "EUR")), "EUR") is NoIban.INVALID_IBAN


def test_the_sentences_name_the_problem() -> None:
    from datetime import date

    from argus.payments.transfers import WithoutIban, no_iban_text

    def said(why: NoIban) -> str:
        return no_iban_text(WithoutIban("70001", "USD", why, ()), date(2031, 1, 15))

    assert "more than one USD IBAN" in said(NoIban.SEVERAL_IBANS)
    assert "more than one IBAN for vendor account 70001, none of them in USD" in said(
        NoIban.SEVERAL_OTHER_IBANS
    )
    assert "IBAN for vendor account 70001 that is not valid" in said(NoIban.INVALID_IBAN)
    assert "planned 15.01.2031" in said(NoIban.NO_IBAN)


def test_a_vendor_not_read_from_datev_waits() -> None:
    """DATEV did not answer for it: no transfer, no exception, the next pass asks again."""
    result = plan([item(1, 100)], {})

    assert result.transfers == [] and result.without_iban == []
    assert result.not_looked_up == [("70001", "EUR")]


def test_the_transfers_add_up_per_currency() -> None:
    items = [
        item(1, 10000),
        item(2, 2500, kind=CREDIT),
        item(3, 4000, vendor_account="70002"),
        item(4, 999, currency="USD"),
        item(5, 1, currency="USD", vendor_account="70002"),
    ]
    result = plan(
        items,
        {
            "70001": vendor((DE_IBAN, "EUR")),
            "70002": vendor((OTHER_IBAN, "EUR"), number=70002),
        },
    )

    for currency in ("EUR", "USD"):
        assert sum(t.amount_minor for t in result.transfers if t.currency == currency) == sum(
            i.signed_minor for i in items if i.currency == currency
        )


# --- AC: the reference rule ---


def test_the_limits_come_from_one_table() -> None:
    assert reference_limit("EUR") == REFERENCE_LIMITS["EUR"] == 140
    assert reference_limit("GBP") == 18
    assert reference_limit("CHF") == DEFAULT_REFERENCE_LIMIT
    assert min(REFERENCE_LIMITS.values()) >= DEFAULT_REFERENCE_LIMIT


def test_a_reference_exactly_at_the_limit_is_kept_whole() -> None:
    numbers = ["RE-0001", "RE-0002"]  # 15 characters with the space
    assert shorten_reference(numbers, 15) == "RE-0001 RE-0002"


def test_a_reference_just_below_the_limit_is_kept_whole() -> None:
    assert shorten_reference(["RE-0001", "RE-0002"], 16) == "RE-0001 RE-0002"


def test_a_reference_just_above_the_limit_keeps_whole_numbers_then_more() -> None:
    numbers = ["RE-0001", "RE-0002", "RE-0003"]
    # Whole they need 23 characters; "RE-0001 RE-0002 +1 more" is 23 too.
    assert shorten_reference(numbers, 23) == "RE-0001 RE-0002 RE-0003"
    assert shorten_reference(numbers, 22) == "RE-0001 +2 more"
    # A number is never cut: when even the first one does not fit, only the count is left.
    assert shorten_reference(numbers, 14) == "+3 more"


def test_whole_numbers_are_kept_in_order_while_they_fit() -> None:
    numbers = [f"INV-{n:04d}" for n in range(1, 30)]
    said = shorten_reference(numbers, 140)
    assert len(said) <= 140
    kept = said.split(" +")[0].split(" ")
    assert kept == numbers[: len(kept)]
    assert said.endswith(f" +{len(numbers) - len(kept)} more")
    # One more number would not have fitted.
    longer = " ".join(numbers[: len(kept) + 1]) + f" +{len(numbers) - len(kept) - 1} more"
    assert len(longer) > 140


def test_gbp_reference_of_18_characters() -> None:
    assert shorten_reference(["RE-2026-1", "RE-2026-2"], reference_limit("GBP")) == (
        "RE-2026-1 +1 more"
    )


def test_a_long_reference_in_a_plan_is_shortened_but_the_full_list_kept() -> None:
    items = [item(n, 100, currency="GBP", number=f"RE-2026-{n}") for n in range(1, 5)]
    result = plan(items, {"70001": vendor((GB_IBAN, "GBP"))})

    (transfer,) = result.transfers
    assert transfer.reference == "RE-2026-1 +3 more"
    assert transfer.invoice_numbers == ("RE-2026-1", "RE-2026-2", "RE-2026-3", "RE-2026-4")


def test_an_invoice_without_number_is_named_by_its_case() -> None:
    result = plan([item(7, 100, number="  ")], {"70001": vendor((DE_IBAN, "EUR"))})
    assert result.transfers[0].invoice_numbers == ("ARGUS-7",)
