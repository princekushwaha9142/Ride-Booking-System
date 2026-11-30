import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # --- Latest driver location (written by the Phase 7 endpoint) ----------------
    op.add_column("driver_profiles", sa.Column("last_lat", sa.Numeric(9, 6), nullable=True))
    op.add_column("driver_profiles", sa.Column("last_lng", sa.Numeric(9, 6), nullable=True))
    op.add_column(
        "driver_profiles", sa.Column("last_location_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_driver_profiles_location_complete"),
        "driver_profiles",
        "(last_lat IS NULL) = (last_lng IS NULL) AND (last_lat IS NULL) = (last_location_at IS NULL)",
    )
    op.create_check_constraint(
        op.f("ck_driver_profiles_location_valid"),
        "driver_profiles",
        "last_lat BETWEEN -90 AND 90 AND last_lng BETWEEN -180 AND 180",
    )
    op.create_index(
        "ix_driver_profiles_online",
        "driver_profiles",
        ["last_location_at"],
        postgresql_where=sa.text("availability = 'ONLINE'"),
    )

    # --- Ride offers ------------------------------------------------------------------
    op.create_table(
        "ride_offers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("ride_id", sa.Uuid(), nullable=False),
        sa.Column("driver_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=12), server_default="OFFERED", nullable=False),
        sa.Column("distance_to_pickup_km", sa.Numeric(8, 2), nullable=False),
        sa.Column("offered_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('OFFERED','ACCEPTED','REJECTED','EXPIRED','CANCELLED')",
            name=op.f("ck_ride_offers_status_valid"),
        ),
        sa.CheckConstraint("expires_at > offered_at", name=op.f("ck_ride_offers_expiry_after_offer")),
        sa.CheckConstraint(
            "status = 'OFFERED' OR resolved_at IS NOT NULL",
            name=op.f("ck_ride_offers_resolved_when_closed"),
        ),
        sa.ForeignKeyConstraint(
            ["ride_id"], ["rides.id"], name=op.f("fk_ride_offers_ride_id_rides"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["driver_id"],
            ["driver_profiles.id"],
            name=op.f("fk_ride_offers_driver_id_driver_profiles"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ride_offers")),
        sa.UniqueConstraint("ride_id", "driver_id", name=op.f("uq_ride_offers_ride_driver")),
    )
    op.create_index(
        "uq_ride_offers_one_live_per_ride",
        "ride_offers",
        ["ride_id"],
        unique=True,
        postgresql_where=sa.text("status = 'OFFERED'"),
    )
    op.create_index(
        "uq_ride_offers_one_pending_per_driver",
        "ride_offers",
        ["driver_id"],
        unique=True,
        postgresql_where=sa.text("status = 'OFFERED'"),
    )
    op.create_index(
        "ix_ride_offers_live_expiry",
        "ride_offers",
        ["expires_at"],
        postgresql_where=sa.text("status = 'OFFERED'"),
    )


def downgrade() -> None:
    op.drop_table("ride_offers")  # its indexes go with it
    op.drop_index("ix_driver_profiles_online", table_name="driver_profiles")
    op.drop_constraint(op.f("ck_driver_profiles_location_valid"), "driver_profiles", type_="check")
    op.drop_constraint(op.f("ck_driver_profiles_location_complete"), "driver_profiles", type_="check")
    op.drop_column("driver_profiles", "last_location_at")
    op.drop_column("driver_profiles", "last_lng")
    op.drop_column("driver_profiles", "last_lat")