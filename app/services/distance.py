import math
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Protocol

EARTH_RADIUS_KM = 6371.0088  # mean Earth radius


@dataclass(frozen=True)
class Route:
    distance_km: Decimal
    duration_min: int
    source: str  # how this number was obtained, so nobody mistakes it for road data


class DistanceProvider(Protocol):
    """Replaceable seam: a routing API (OSRM, Google, Mapbox) can implement this later."""

    def route(self, origin: tuple[float, float], destination: tuple[float, float]) -> Route: ...


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle (straight-line over the Earth's surface) distance in km."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


class HaversineDistanceProvider:
    """Straight-line distance. Real road distance is always >= this, so fares based
    on it UNDERESTIMATE. Duration uses a configured average speed (an assumption)."""

    source = "haversine_straight_line"

    def __init__(self, avg_speed_kmh: Decimal) -> None:
        self._avg_speed_kmh = avg_speed_kmh

    def route(self, origin: tuple[float, float], destination: tuple[float, float]) -> Route:
        km = Decimal(f"{haversine_km(*origin, *destination):.2f}")
        minutes = (km / self._avg_speed_kmh * 60).to_integral_value(rounding=ROUND_CEILING)
        return Route(distance_km=km, duration_min=max(1, int(minutes)), source=self.source)