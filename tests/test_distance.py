from decimal import Decimal

import pytest

from app.services.distance import HaversineDistanceProvider, haversine_km


def test_zero_distance_for_identical_points() -> None:
    assert haversine_km(26.9, 75.8, 26.9, 75.8) == 0.0


def test_one_degree_of_latitude_is_about_111_km() -> None:
    assert haversine_km(0, 0, 1, 0) == pytest.approx(111.19, abs=0.05)


def test_distance_is_symmetric() -> None:
    forward = haversine_km(26.9, 75.8, 28.6, 77.2)
    backward = haversine_km(28.6, 77.2, 26.9, 75.8)
    assert forward == pytest.approx(backward)


def test_provider_returns_distance_duration_and_labels_its_source() -> None:
    provider = HaversineDistanceProvider(Decimal("30"))
    route = provider.route((26.9, 75.8), (26.99, 75.8))
    assert route.distance_km == Decimal("10.01")
    assert route.duration_min == 21  # 10.01 km at 30 km/h = 20.02 min, rounded up
    assert route.source == "haversine_straight_line"


def test_duration_is_at_least_one_minute() -> None:
    provider = HaversineDistanceProvider(Decimal("30"))
    assert provider.route((26.9, 75.8), (26.9, 75.8)).duration_min == 1