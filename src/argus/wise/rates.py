"""Reading a Wise rate to EUR (ADR 0004), shared by the approval check (#39) and the booking in
EUR (#44).

Wise answers ``GET /v1/rates`` with the rate of the minute at or before the time asked (at most
the hour). Only an answer for the right currencies, with a rate above 0, from about the time
asked, counts. Anything else is :class:`RateUnreadable`, and the caller waits for the next
sweep: ARGUS never guesses a rate.
"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol


class RateSource(Protocol):
    """The one Wise call needed: the rate from one currency to another at a time.
    :class:`argus.wise.client.WiseClient` is the real one."""

    def get_rate(self, source: str, target: str, at: str | None = None) -> Mapping[str, Any]: ...


class RateUnreadable(ValueError):
    """Wise answered, but not with a rate above 0 and its time."""


# How far the time of a Wise rate may lie from the time asked: Wise answers with the rate of the
# minute (at most the hour) at or before it, and clocks differ a little. The database holds the
# same window (migrations 0023 and 0029).
RATE_BEFORE = timedelta(hours=1)
RATE_AFTER = timedelta(minutes=5)


def wise_time(moment: datetime) -> str:
    """A time as Wise's rate examples write it: UTC, to the second, no offset."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")


def rate_from(
    answer: Mapping[str, Any], currency: str, asked_at: datetime
) -> tuple[Decimal, datetime]:
    """The rate and its time from a Wise answer, or RateUnreadable. Only a rate from the
    currency to EUR, from about the time asked, counts (code review of PR 210)."""
    try:
        rate = Decimal(str(answer["rate"]))
        at = datetime.fromisoformat(str(answer["time"]).strip())
        pair = (str(answer["source"]).upper(), str(answer["target"]).upper())
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise RateUnreadable("Wise gave no rate, time and currencies") from None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)  # Wise writes UTC
    if not rate.is_finite() or rate <= 0:
        raise RateUnreadable("Wise gave no rate above 0")
    if pair != (currency, "EUR"):
        raise RateUnreadable("Wise gave a rate for other currencies")
    if not asked_at - RATE_BEFORE <= at <= asked_at + RATE_AFTER:
        raise RateUnreadable("Wise gave a rate from another time than asked")
    return rate, at
