"""Exact checkout pricing from a time-stamped rate snapshot."""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import re


RATE_MAX_AGE = 180
INVOICE_WINDOW = 15 * 60


RATE = re.compile(r"(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,18})?")


@dataclass(frozen=True)
class RateSnapshot:
    source: str
    fiat_per_coin: str
    observed_at: int
    fiat_decimals: int = 2

    def __post_init__(self):
        if (
            not isinstance(self.source, str) or not 1 <= len(self.source) <= 80
            or self.source != self.source.strip() or not self.source.isprintable()
            or not isinstance(self.fiat_per_coin, str) or not RATE.fullmatch(self.fiat_per_coin)
            or type(self.observed_at) is not int or self.observed_at < 0
            or type(self.fiat_decimals) is not int or not 0 <= self.fiat_decimals <= 4
            or Fraction(self.fiat_per_coin) <= 0
        ):
            raise ValueError("Invalid exchange rate snapshot")

    def fresh(self, now: int, max_age: int = RATE_MAX_AGE) -> bool:
        return 0 <= now - self.observed_at <= max_age

    def allocations(self, unit_minor: int, count: int, native_decimals: int) -> list[int]:
        # Price the basket once. Hand out any single-atom remainder by line order.
        total = Fraction(unit_minor * count * 10**native_decimals, 10**self.fiat_decimals)
        total /= Fraction(self.fiat_per_coin)
        rounded = -(-total.numerator // total.denominator)
        amount, remainder = divmod(rounded, count)
        return [amount + int(index < remainder) for index in range(count)]
