import hashlib
import json
import uuid

from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.db.models.idempotency import IdempotencyRecord


def fingerprint(payload: BaseModel) -> str:
    """Stable hash of the request body, to detect a key reused with a different request."""
    canonical = json.dumps(payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def claim(
    db: Session, *, user_id: uuid.UUID, endpoint: str, key: str, request_hash: str
) -> tuple[uuid.UUID | None, IdempotencyRecord | None]:
    """Atomically claim the key inside the CALLER'S transaction.

    Returns (record_id, None) if we claimed it, or (None, existing_record) if the key
    was already used. If another transaction is claiming the same key right now, the
    INSERT waits for it to commit or roll back (unique-index semantics), so we never
    observe a half-finished claim.
    """
    claimed_id = db.execute(
        pg_insert(IdempotencyRecord)
        .values(
            user_id=user_id, endpoint=endpoint, idempotency_key=key, request_hash=request_hash
        )
        .on_conflict_do_nothing(index_elements=["user_id", "endpoint", "idempotency_key"])
        .returning(IdempotencyRecord.id)
    ).scalar_one_or_none()
    if claimed_id is not None:
        return claimed_id, None

    existing = db.execute(
        select(IdempotencyRecord).where(
            IdempotencyRecord.user_id == user_id,
            IdempotencyRecord.endpoint == endpoint,
            IdempotencyRecord.idempotency_key == key,
        )
    ).scalar_one()
    return None, existing


def attach_resource(db: Session, record_id: uuid.UUID, resource_id: uuid.UUID) -> None:
    db.execute(
        update(IdempotencyRecord)
        .where(IdempotencyRecord.id == record_id)
        .values(resource_id=resource_id)
    )