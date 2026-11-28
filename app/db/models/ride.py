import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, Numeric, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.db.models.driver_profile import DriverProfile
    from app.db.models.user import User


class RideStatus(str, enum.Enum):
    REQUESTED = "REQUESTED"
    DRIVER_ASSIGNED = "DRIVER_ASSIGNED"
    ARRIVED = "ARRIVED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class Ride(Base, TimestampMixin):
    __tablename__ = "rides"
    __table_args__ = (
        CheckConstraint(
            "status IN ('REQUESTED','DRIVER_ASSIGNED','ARRIVED','IN_PROGRESS',"
            "'COMPLETED','CANCELLED','EXPIRED')",
            name="status_valid",
        ),
        CheckConstraint(
            "pickup_lat BETWEEN -90 AND 90 AND dest_lat BETWEEN -90 AND 90 "
            "AND pickup_lng BETWEEN -180 AND 180 AND dest_lng BETWEEN -180 AND 180",
            name="coordinates_valid",
        ),
        CheckConstraint(
            "distance_km >= 0 AND estimated_fare >= 0 AND cancellation_fee >= 0 "
            "AND (final_fare IS NULL OR final_fare >= 0)",
            name="amounts_valid",
        ),
        CheckConstraint(
            "status NOT IN ('DRIVER_ASSIGNED','ARRIVED','IN_PROGRESS','COMPLETED') "
            "OR driver_id IS NOT NULL",
            name="driver_required_once_assigned",
        ),
        CheckConstraint(
            "status <> 'COMPLETED' OR final_fare IS NOT NULL", name="completed_has_final_fare"
        ),
        CheckConstraint(
            "status <> 'CANCELLED' OR cancelled_at IS NOT NULL", name="cancelled_has_timestamp"
        ),
        Index("ix_rides_rider_created", "rider_id", "created_at"),
        Index("ix_rides_driver_created", "driver_id", "created_at"),
        Index("ix_rides_status_created", "status", "created_at"),
        # Business invariants as indexes: a rider has at most one LIVE ride,
        # and a driver is committed to at most one ride at a time.
        Index(
            "uq_rides_one_active_per_rider",
            "rider_id",
            unique=True,
            postgresql_where=text(
                "status IN ('REQUESTED','DRIVER_ASSIGNED','ARRIVED','IN_PROGRESS')"
            ),
        ),
        Index(
            "uq_rides_one_active_per_driver",
            "driver_id",
            unique=True,
            postgresql_where=text("status IN ('DRIVER_ASSIGNED','ARRIVED','IN_PROGRESS')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    rider_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    driver_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("driver_profiles.id", ondelete="RESTRICT"), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=RideStatus.REQUESTED.value,
        server_default=RideStatus.REQUESTED.value,
    )

    pickup_lat: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    pickup_lng: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    dest_lat: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    dest_lng: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    pickup_address: Mapped[str | None] = mapped_column(String(255))
    dest_address: Mapped[str | None] = mapped_column(String(255))

    distance_km: Mapped[Decimal] = mapped_column(Numeric(8, 2), nullable=False)
    estimated_duration_min: Mapped[int] = mapped_column(Integer, nullable=False)

    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, default="INR", server_default="INR"
    )
    estimated_fare: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    fare_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    final_fare: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    final_fare_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    cancelled_by: Mapped[str | None] = mapped_column(String(10))
    cancellation_reason: Mapped[str | None] = mapped_column(String(255))
    cancellation_fee: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("0.00"), server_default="0"
    )

    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    arrived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    rider: Mapped["User"] = relationship(foreign_keys="Ride.rider_id")
    driver: Mapped["DriverProfile | None"] = relationship(foreign_keys="Ride.driver_id")