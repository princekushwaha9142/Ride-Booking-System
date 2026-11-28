import json
from decimal import Decimal

import pytest

from app.services.fare_service import calculate_fare, money
from tests.helpers import TEST_FARE_CONFIG as CFG


def fare(distance: str, minutes: int, *, estimate: bool = True):
    return calculate_fare(
        Decimal(distance), minutes, CFG, is_estimate=estimate, distance_source="test"
    )


def test_standard_fare_matches_hand_calculation() -> None:
    b = fare("10", 25)
    assert b.base_fare == Decimal("30.00")
    assert b.distance_charge == Decimal("120.00")
    assert b.time_charge == Decimal("37.50")
    assert b.subtotal == Decimal("187.50")
    assert b.minimum_fare_applied is False
    assert b.booking_fee == Decimal("5.00")
    assert b.tax == Decimal("9.63")  # (187.50 + 5.00) x 5% = 9.625 -> half up
    assert b.total == Decimal("202.13")


def test_minimum_fare_applies_to_short_trips() -> None:
    b = fare("1", 3)  # 30 + 12 + 4.50 = 46.50, below the 50.00 minimum
    assert b.subtotal == Decimal("46.50")
    assert b.minimum_fare_applied is True
    assert b.fare_before_tax == Decimal("50.00")
    assert b.tax == Decimal("2.75")
    assert b.total == Decimal("57.75")


def test_zero_distance_still_charges_minimum_fare() -> None:
    assert fare("0", 1).fare_before_tax == Decimal("50.00")


@pytest.mark.parametrize("distance, minutes", [("0.5", 2), ("3.33", 11), ("10", 25), ("42.17", 90)])
def test_total_is_the_sum_of_its_parts(distance: str, minutes: int) -> None:
    b = fare(distance, minutes)
    assert b.total == b.fare_before_tax + b.booking_fee + b.tax


def test_money_rounds_half_up_not_bankers_and_not_float() -> None:
    assert money(Decimal("2.675")) == Decimal("2.68")  # float 2.675 would give 2.67
    assert money(Decimal("0.005")) == Decimal("0.01")
    assert money(Decimal("0.004")) == Decimal("0.00")


def test_decimal_arithmetic_has_no_float_drift() -> None:
    assert 0.1 + 0.2 != 0.3  # the reason money is never a float
    assert Decimal("0.1") + Decimal("0.2") == Decimal("0.3")


def test_estimate_flag_and_snapshot_are_json_safe_strings() -> None:
    estimate, final = fare("10", 25, estimate=True), fare("10", 25, estimate=False)
    assert estimate.is_estimate is True and final.is_estimate is False
    snapshot = estimate.to_dict()
    assert snapshot["total"] == "202.13"
    assert snapshot["rates"]["per_km"] == "12.00"
    assert json.loads(json.dumps(snapshot)) == snapshot  # survives a JSONB round trip


@pytest.mark.parametrize("distance, minutes", [("-1", 5), ("5", -1)])
def test_negative_inputs_are_rejected(distance: str, minutes: int) -> None:
    with pytest.raises(ValueError):
        fare(distance, minutes)