import enum
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class OfferStatus(str, enum.Enum):
    OFFERED = "OFFERED"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


class RideOffer(Base):
    """One row per offer of one ride to one driver."""

    __tablename__ = "ride_offers"
    __table_args__ = (
        CheckConstraint(
            "status IN ('OFFERED','ACCEPTED','REJECTED','EXPIRED','CANCELLED')",
            name="status_valid",
        ),
        CheckConstraint("expires_at > offered_at", name="expiry_after_offer"),
        CheckConstraint(
            "status = 'OFFERED' OR resolved_at IS NOT NULL", name="resolved_when_closed"
        ),
        # A driver is never offered the same ride twice.
        UniqueConstraint("ride_id", "driver_id", name="uq_ride_offers_ride_driver"),
        # At most ONE live offer per ride: only one driver can ever win it.
        Index(
            "uq_ride_offers_one_live_per_ride",
            "ride_id",
            unique=True,
            postgresql_where=text("status = 'OFFERED'"),
        ),
        # At most ONE pending offer per driver: no flooding, no double commitment.
        Index(
            "uq_ride_offers_one_pending_per_driver",
            "driver_id",
            unique=True,
            postgresql_where=text("status = 'OFFERED'"),
        ),
        # The expiry sweep only ever looks at live offers.
        Index(
            "ix_ride_offers_live_expiry",
            "expires_at",
            postgresql_where=text("status = 'OFFERED'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    ride_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("rides.id", ondelete="RESTRICT"), nullable=False
    )
    driver_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("driver_profiles.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(12),
        nullable=False,
        default=OfferStatus.OFFERED.value,
        server_default=OfferStatus.OFFERED.value,
    )
    distance_to_pickup_km: Mapped[Decimal] = mapped_column(Numeric(8, 2), nullable=False)
    offered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))