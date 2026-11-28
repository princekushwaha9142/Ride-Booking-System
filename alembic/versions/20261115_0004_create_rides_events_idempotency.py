import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

_ACTIVE = "status IN ('REQUESTED','DRIVER_ASSIGNED','ARRIVED','IN_PROGRESS')"
_DRIVER_BOUND = "status IN ('DRIVER_ASSIGNED','ARRIVED','IN_PROGRESS')"


def upgrade() -> None:
    op.create_table(
        "rides",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("rider_id", sa.Uuid(), nullable=False),
        sa.Column("driver_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="REQUESTED", nullable=False),
        sa.Column("pickup_lat", sa.Numeric(9, 6), nullable=False),
        sa.Column("pickup_lng", sa.Numeric(9, 6), nullable=False),
        sa.Column("dest_lat", sa.Numeric(9, 6), nullable=False),
        sa.Column("dest_lng", sa.Numeric(9, 6), nullable=False),
        sa.Column("pickup_address", sa.String(length=255), nullable=True),
        sa.Column("dest_address", sa.String(length=255), nullable=True),
        sa.Column("distance_km", sa.Numeric(8, 2), nullable=False),
        sa.Column("estimated_duration_min", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(length=3), server_default="INR", nullable=False),
        sa.Column("estimated_fare", sa.Numeric(10, 2), nullable=False),
        sa.Column("fare_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("final_fare", sa.Numeric(10, 2), nullable=True),
        sa.Column("final_fare_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("cancelled_by", sa.String(length=10), nullable=True),
        sa.Column("cancellation_reason", sa.String(length=255), nullable=True),
        sa.Column("cancellation_fee", sa.Numeric(10, 2), server_default="0", nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("arrived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "status IN ('REQUESTED','DRIVER_ASSIGNED','ARRIVED','IN_PROGRESS',"
            "'COMPLETED','CANCELLED','EXPIRED')",
            name=op.f("ck_rides_status_valid"),
        ),
        sa.CheckConstraint(
            "pickup_lat BETWEEN -90 AND 90 AND dest_lat BETWEEN -90 AND 90 "
            "AND pickup_lng BETWEEN -180 AND 180 AND dest_lng BETWEEN -180 AND 180",
            name=op.f("ck_rides_coordinates_valid"),
        ),
        sa.CheckConstraint(
            "distance_km >= 0 AND estimated_fare >= 0 AND cancellation_fee >= 0 "
            "AND (final_fare IS NULL OR final_fare >= 0)",
            name=op.f("ck_rides_amounts_valid"),
        ),
        sa.CheckConstraint(
            "status NOT IN ('DRIVER_ASSIGNED','ARRIVED','IN_PROGRESS','COMPLETED') "
            "OR driver_id IS NOT NULL",
            name=op.f("ck_rides_driver_required_once_assigned"),
        ),
        sa.CheckConstraint(
            "status <> 'COMPLETED' OR final_fare IS NOT NULL",
            name=op.f("ck_rides_completed_has_final_fare"),
        ),
        sa.CheckConstraint(
            "status <> 'CANCELLED' OR cancelled_at IS NOT NULL",
            name=op.f("ck_rides_cancelled_has_timestamp"),
        ),
        sa.ForeignKeyConstraint(
            ["rider_id"], ["users.id"],
            name=op.f("fk_rides_rider_id_users"), ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["driver_id"], ["driver_profiles.id"],
            name=op.f("fk_rides_driver_id_driver_profiles"), ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_rides")),
    )
    op.create_index("ix_rides_rider_created", "rides", ["rider_id", "created_at"])
    op.create_index("ix_rides_driver_created", "rides", ["driver_id", "created_at"])
    op.create_index("ix_rides_status_created", "rides", ["status", "created_at"])
    op.create_index(
        "uq_rides_one_active_per_rider", "rides", ["rider_id"],
        unique=True, postgresql_where=sa.text(_ACTIVE),
    )
    op.create_index(
        "uq_rides_one_active_per_driver", "rides", ["driver_id"],
        unique=True, postgresql_where=sa.text(_DRIVER_BOUND),
    )

    op.create_table(
        "ride_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("ride_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=40), nullable=False),
        sa.Column("from_status", sa.String(length=20), nullable=True),
        sa.Column("to_status", sa.String(length=20), nullable=True),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("actor_role", sa.String(length=10), nullable=False),
        sa.Column(
            "details", postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"), nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["ride_id"], ["rides.id"],
            name=op.f("fk_ride_events_ride_id_rides"), ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ride_events")),
    )
    op.create_index("ix_ride_events_ride_id_id", "ride_events", ["ride_id", "id"])

    # Append-only: the audit trail can be added to, never rewritten.
    op.execute(
        """
        CREATE FUNCTION prevent_ride_events_mutation() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'ride_events is append-only'
                USING ERRCODE = 'restrict_violation';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_ride_events_append_only
        BEFORE UPDATE OR DELETE ON ride_events
        FOR EACH ROW EXECUTE FUNCTION prevent_ride_events_mutation();
        """
    )

    op.create_table(
        "idempotency_records",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("endpoint", sa.String(length=100), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("resource_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"],
            name=op.f("fk_idempotency_records_user_id_users"), ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_idempotency_records")),
        sa.UniqueConstraint(
            "user_id", "endpoint", "idempotency_key", name=op.f("uq_idempotency_records_scope")
        ),
    )

    # Close the loop left open in Phase 4: the driver's active ride is a real ride now.
    op.create_foreign_key(
        op.f("fk_driver_profiles_active_ride_id_rides"),
        "driver_profiles", "rides", ["active_ride_id"], ["id"], ondelete="SET NULL",
    )
    op.create_index(
        "uq_driver_profiles_active_ride", "driver_profiles", ["active_ride_id"],
        unique=True, postgresql_where=sa.text("active_ride_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_driver_profiles_active_ride", table_name="driver_profiles")
    op.drop_constraint(
        op.f("fk_driver_profiles_active_ride_id_rides"), "driver_profiles", type_="foreignkey"
    )
    op.drop_table("idempotency_records")
    op.drop_table("ride_events")  
    op.execute("DROP FUNCTION IF EXISTS prevent_ride_events_mutation()")
    op.drop_table("rides")