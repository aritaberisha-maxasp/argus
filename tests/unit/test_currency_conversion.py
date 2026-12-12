"""Converting another currency to EUR at the Wise rate (#44, BK-04, AR-05), without a database."""

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from argus.booking.currency import InEur, rate_now, to_eur
from argus.invoices_page.trail import describe
from argus.wise.rates import RateUnreadable

pytestmark = pytest.mark.req("BK-04", "AR-05")


def test_gross_and_vat_are_converted_and_net_is_the_rest() -> None:
    assert to_eur(1900, 11900, Decimal("0.92")) == InEur(9200, 1748, 10948)


def test_amounts_round_down_below_half_a_cent() -> None:
    # 12345 * 0.8333 = 10287.0885 and 1971 * 0.8333 = 1642.4343
    assert to_eur(1971, 12345, Decimal("0.8333")) == InEur(10287 - 1642, 1642, 10287)


def test_amounts_round_up_from_half_a_cent() -> None:
    # 10050 * 1.1115 = 11170.575 and 1605 * 1.1115 = 1783.9575
    assert to_eur(1605, 10050, Decimal("1.1115")) == InEur(11171 - 1784, 1784, 11171)
    assert to_eur(1, 1, Decimal("0.5")) == InEur(0, 1, 1)


def test_a_credit_note_below_zero_rounds_like_the_same_amount_above_zero() -> None:
    above = to_eur(1605, 10050, Decimal("1.1115"))
    below = to_eur(-1605, -10050, Decimal("1.1115"))
    assert below == InEur(-above.net_minor, -above.vat_minor, -above.gross_minor)


def test_net_plus_vat_is_always_the_gross() -> None:
    rng = random.Random(44)  # noqa: S311 (test amounts, no secret)
    for _ in range(2000):
        gross = rng.randint(1, 10_000_000)
        vat = rng.randint(0, gross)
        rate = Decimal(rng.randint(1, 5_000_000)) / Decimal(1_000_000)
        converted = to_eur(vat, gross, rate)
        assert converted.net_minor + converted.vat_minor == converted.gross_minor


@pytest.mark.parametrize("rate", [Decimal(0), Decimal(-1), Decimal("NaN")])
def test_no_conversion_without_a_rate_above_zero(rate: Decimal) -> None:
    with pytest.raises(ValueError, match="above 0"):
        to_eur(1900, 11900, rate)


class Wise:
    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.asked: list[tuple[str, str, str | None]] = []

    def get_rate(self, source: str, target: str, at: str | None = None) -> dict[str, Any]:
        self.asked.append((source, target, at))
        return self.answer


NOW = datetime(2026, 12, 12, 13, 0, 7, tzinfo=UTC)


def test_the_rate_is_read_for_now() -> None:
    wise = Wise(
        {"rate": 0.92, "source": "USD", "target": "EUR", "time": "2026-12-12T13:00:00+0000"}
    )

    rate = rate_now(wise, "USD", lambda: NOW)

    assert wise.asked == [("USD", "EUR", "2026-12-12T13:00:07")]
    assert (rate.currency, rate.rate) == ("USD", Decimal("0.92"))
    assert rate.at == datetime(2026, 12, 12, 13, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "answer",
    [
        {"rate": 0.92, "source": "GBP", "target": "EUR", "time": "2026-12-12T13:00:00"},
        {"rate": 0, "source": "USD", "target": "EUR", "time": "2026-12-12T13:00:00"},
        {"rate": 0.92, "source": "USD", "target": "EUR", "time": "2026-12-11T13:00:00"},
        {"source": "USD", "target": "EUR"},
    ],
)
def test_an_answer_that_is_no_rate_of_now_is_refused(answer: dict[str, Any]) -> None:
    with pytest.raises(RateUnreadable):
        rate_now(Wise(answer), "USD", lambda: NOW)


def test_the_trail_shows_the_conversion() -> None:
    details = {
        "document_number": "INV-1",
        "vendor_account": "70001",
        "gl_account": "4930",
        "tax_key": "9",
        "gross_minor": 10948,
        "original_currency": "USD",
        "original_gross_minor": 11900,
        "wise_rate": 0.92,
        "wise_rate_time": (NOW - timedelta(seconds=7)).isoformat(),
    }

    said = describe("datev_booking_sent", None, None, details)

    assert said.endswith(
        ", EUR 109.48 converted from USD 119.00 at the Wise rate 0.92 of 12.12.2026 14:00"
    )
    eur_only = {k: v for k, v in details.items() if not k.startswith(("original", "wise"))}
    assert "converted" not in describe("datev_booking_sent", None, None, eur_only)
