import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel

from app.db.models.ride import Ride
from app.db.models.ride_offer import RideOffer
from app.schemas.ride import Location


class OfferResponse(BaseModel):

    offer_id: uuid.UUID
    ride_id: uuid.UUID
    status: str
    expires_at: datetime
    seconds_remaining: int
    distance_to_pickup_km: Decimal
    pickup: Location
    destination: Location
    trip_distance_km: Decimal
    estimated_duration_min: int
    currency: str
    estimated_fare: Decimal


class OfferDecisionResponse(BaseModel):
    ride_id: uuid.UUID
    status: str


class DispatchTickResponse(BaseModel):
    rides_processed: int
    offers_made: int
    offers_expired: int
    rides_expired: int
    errors: int


def offer_to_response(offer: RideOffer, ride: Ride, now: datetime) -> OfferResponse:
    return OfferResponse(
        offer_id=offer.id,
        ride_id=ride.id,
        status=offer.status,
        expires_at=offer.expires_at,
        seconds_remaining=max(0, int((offer.expires_at - now).total_seconds())),
        distance_to_pickup_km=offer.distance_to_pickup_km,
        pickup=Location(
            latitude=float(ride.pickup_lat),
            longitude=float(ride.pickup_lng),
            address=ride.pickup_address,
        ),
        destination=Location(
            latitude=float(ride.dest_lat),
            longitude=float(ride.dest_lng),
            address=ride.dest_address,
        ),
        trip_distance_km=ride.distance_km,
        estimated_duration_min=ride.estimated_duration_min,
        currency=ride.currency,
        estimated_fare=ride.estimated_fare,
    )