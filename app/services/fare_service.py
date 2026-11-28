from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.core.config import Settings

_CENT = Decimal("0.01")


def money(value: Decimal) -> Decimal:
    """The ONE place where money is rounded: 2 decimal places, half up."""
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _s(value: Decimal) -> str:
    return format(value, "f")  # plain notation, never scientific


@dataclass(frozen=True)
class FareConfig:
    currency: str
    base_fare: Decimal
    per_km: Decimal
    per_minute: Decimal
    minimum_fare: Decimal
    booking_fee: Decimal
    tax_rate: Decimal  # 0.05 means 5%
    cancellation_fee: Decimal

    @classmethod
    def from_settings(cls, s: Settings) -> "FareConfig":
        return cls(
            currency=s.fare_currency,
            base_fare=money(s.fare_base),
            per_km=s.fare_per_km,
            per_minute=s.fare_per_minute,
            minimum_fare=money(s.fare_minimum),
            booking_fee=money(s.fare_booking_fee),
            tax_rate=s.fare_tax_rate,
            cancellation_fee=money(s.fare_cancellation_fee),
        )


@dataclass(frozen=True)
class FareBreakdown:
    currency: str
    distance_km: Decimal
    duration_min: int
    distance_source: str
    is_estimate: bool
    rates: dict[str, Decimal]
    base_fare: Decimal
    distance_charge: Decimal
    time_charge: Decimal
    subtotal: Decimal
    minimum_fare_applied: bool
    fare_before_tax: Decimal
    booking_fee: Decimal
    tax: Decimal
    total: Decimal

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe snapshot (Decimals as strings) stored on the ride."""
        return {
            "currency": self.currency,
            "distance_km": _s(self.distance_km),
            "duration_min": self.duration_min,
            "distance_source": self.distance_source,
            "is_estimate": self.is_estimate,
            "rates": {name: _s(value) for name, value in self.rates.items()},
            "base_fare": _s(self.base_fare),
            "distance_charge": _s(self.distance_charge),
            "time_charge": _s(self.time_charge),
            "subtotal": _s(self.subtotal),
            "minimum_fare_applied": self.minimum_fare_applied,
            "fare_before_tax": _s(self.fare_before_tax),
            "booking_fee": _s(self.booking_fee),
            "tax": _s(self.tax),
            "total": _s(self.total),
        }


def calculate_fare(
    distance_km: Decimal,
    duration_min: int,
    config: FareConfig,
    *,
    is_estimate: bool,
    distance_source: str,
) -> FareBreakdown:
    """Fare = base + distance x per-km + minutes x per-minute, with a minimum fare,
    a flat booking fee, and tax on (fare + booking fee). Pure function: no I/O."""
    if distance_km < 0 or duration_min < 0:
        raise ValueError("distance and duration must not be negative")

    base = money(config.base_fare)
    distance_charge = money(distance_km * config.per_km)
    time_charge = money(Decimal(duration_min) * config.per_minute)
    subtotal = base + distance_charge + time_charge

    minimum_applied = subtotal < config.minimum_fare
    fare_before_tax = config.minimum_fare if minimum_applied else subtotal
    tax = money((fare_before_tax + config.booking_fee) * config.tax_rate)
    total = fare_before_tax + config.booking_fee + tax

    return FareBreakdown(
        currency=config.currency,
        distance_km=distance_km,
        duration_min=duration_min,
        distance_source=distance_source,
        is_estimate=is_estimate,
        rates={
            "base_fare": config.base_fare,
            "per_km": config.per_km,
            "per_minute": config.per_minute,
            "minimum_fare": config.minimum_fare,
            "booking_fee": config.booking_fee,
            "tax_rate": config.tax_rate,
        },
        base_fare=base,
        distance_charge=distance_charge,
        time_charge=time_charge,
        subtotal=subtotal,
        minimum_fare_applied=minimum_applied,
        fare_before_tax=fare_before_tax,
        booking_fee=config.booking_fee,
        tax=tax,
        total=total,
    )