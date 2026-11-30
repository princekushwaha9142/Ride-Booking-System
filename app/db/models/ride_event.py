import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, ForeignKey, Identity, Index, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class EventType(str, enum.Enum):
    RIDE_REQUESTED = "RIDE_REQUESTED"
    DRIVER_OFFERED = "DRIVER_OFFERED"
    OFFER_REJECTED = "OFFER_REJECTED"
    OFFER_EXPIRED = "OFFER_EXPIRED"
    DRIVER_ASSIGNED = "DRIVER_ASSIGNED"
    DRIVER_ARRIVED = "DRIVER_ARRIVED"
    RIDE_STARTED = "RIDE_STARTED"
    RIDE_COMPLETED = "RIDE_COMPLETED"
    RIDE_CANCELLED_BY_RIDER = "RIDE_CANCELLED_BY_RIDER"
    DRIVER_RELEASED = "DRIVER_RELEASED"
    RIDE_EXPIRED = "RIDE_EXPIRED"


# Operational detail (who was asked, who declined). Only admins see these.
INTERNAL_EVENT_TYPES = (
    EventType.DRIVER_OFFERED.value,
    EventType.OFFER_REJECTED.value,
    EventType.OFFER_EXPIRED.value,
)


class RideEvent(Base):
    
    __tablename__ = "ride_events"
    __table_args__ = (Index("ix_ride_events_ride_id_id", "ride_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    ride_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("rides.id", ondelete="RESTRICT"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(20))
    to_status: Mapped[str | None] = mapped_column(String(20))
    # Deliberately NOT a foreign key: audit rows must survive user deletion,
    # and an ON DELETE action would try to UPDATE a protected row.
    actor_id: Mapped[uuid.UUID | None] = mapped_column()
    actor_role: Mapped[str] = mapped_column(String(10), nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )