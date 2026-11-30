from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session
from app.schemas.ride import RideResponse, ride_to_response
from app.services import ride_service
from app.api.deps import get_db, require_roles
from app.db.models.driver_profile import DriverProfile
from app.db.models.user import Role, User
from app.schemas.driver import AvailabilityUpdate, DriverCreate, DriverResponse, DriverUpdate
from app.services import driver_service
from app.core.clock import utcnow
from app.schemas.offer import OfferResponse, offer_to_response
from app.services import matching_service

router = APIRouter(prefix="/drivers", tags=["drivers"])
driver_only = require_roles(Role.DRIVER)


@router.post("/me", response_model=DriverResponse, status_code=status.HTTP_201_CREATED)
def submit_application(
    payload: DriverCreate, db: Session = Depends(get_db), user: User = Depends(driver_only)
) -> DriverProfile:
    return driver_service.create_driver_profile(db, user, payload)


@router.get("/me", response_model=DriverResponse)
def read_my_profile(
    db: Session = Depends(get_db), user: User = Depends(driver_only)
) -> DriverProfile:
    return driver_service.get_driver_profile(db, user.id)


@router.patch("/me", response_model=DriverResponse)
def update_my_profile(
    payload: DriverUpdate, db: Session = Depends(get_db), user: User = Depends(driver_only)
) -> DriverProfile:
    return driver_service.update_driver_profile(db, user, payload)


@router.patch("/me/availability", response_model=DriverResponse)
def update_my_availability(
    payload: AvailabilityUpdate, db: Session = Depends(get_db), user: User = Depends(driver_only)
) -> DriverProfile:
    return driver_service.set_availability(db, user, payload.availability)

@router.get("/me/active-ride", response_model=RideResponse)
def read_my_active_ride(
    db: Session = Depends(get_db), user: User = Depends(driver_only)
) -> RideResponse:
    return ride_to_response(ride_service.get_active_ride_for_driver(db, user))


@router.get("/me/offer", response_model=OfferResponse)
def read_my_pending_offer(
    db: Session = Depends(get_db), user: User = Depends(driver_only)
) -> OfferResponse:
    offer, ride = matching_service.get_pending_offer(db, user)
    return offer_to_response(offer, ride, utcnow())