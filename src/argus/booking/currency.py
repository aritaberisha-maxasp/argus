"""Converting an invoice or credit note in another currency to EUR at the Wise rate (#44,
BK-04, AR-05).

DATEV books in EUR. ARGUS reads the Wise rate right before it books (ADR 0004: the rate at
booking time) and converts with :func:`to_eur`, the one conversion for incoming invoices and
credit notes, and for outgoing invoices later (#52). The payment itself stays in the invoice's
currency (#48), and the approval amount of #39 keeps the rate of the first approval.

**Rounding is the same every time.** Gross and VAT are each converted and rounded half up to
cents (half away from zero, so a credit note below zero rounds like the same amount above
zero), and net is gross minus VAT. Net plus VAT is then always the gross in EUR, as DATEV
needs. The database repeats the same sum for every booking attempt (migration 0029), so a
booking that does not follow this rule is refused.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from argus.wise.rates import RateSource, rate_from, wise_time


@dataclass(frozen=True)
class WiseRate:
    """EUR for one unit of ``currency``, and the time Wise gave for it."""

    currency: str
    rate: Decimal
    at: datetime


@dataclass(frozen=True)
class InEur:
    """Amounts in EUR cents, with the sign of the amounts converted."""

    net_minor: int
    vat_minor: int
    gross_minor: int


def _converted(minor: int, rate: Decimal) -> int:
    cents = (Decimal(abs(minor)) * rate).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return int(cents) if minor >= 0 else -int(cents)


def to_eur(vat_minor: int, gross_minor: int, rate: Decimal) -> InEur:
    """Gross and VAT in cents of another currency, in EUR cents at ``rate`` (EUR per unit).
    Net is not converted on its own: it is gross minus VAT, so the three always add up."""
    if not rate.is_finite() or rate <= 0:
        raise ValueError("a rate is above 0")
    gross = _converted(gross_minor, rate)
    vat = _converted(vat_minor, rate)
    return InEur(net_minor=gross - vat, vat_minor=vat, gross_minor=gross)


def rate_now(
    rates: RateSource, currency: str, now: Callable[[], datetime] = lambda: datetime.now(UTC)
) -> WiseRate:
    """The Wise rate from ``currency`` to EUR right now. Raises
    :class:`argus.wise.rates.RateUnreadable` for an answer that is no usable rate, and whatever
    the client raises when Wise does not answer."""
    asked_at = now()
    answer = rates.get_rate(currency, "EUR", at=wise_time(asked_at))
    rate, at = rate_from(answer, currency, asked_at)
    return WiseRate(currency, rate, at)
