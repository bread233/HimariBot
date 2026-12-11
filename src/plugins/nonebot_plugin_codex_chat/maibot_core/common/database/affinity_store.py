"""Persistent per-QQ affinity operations; mood remains in memory."""

from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.dialects.sqlite import insert

from src.common.database.database import get_db_session
from src.common.database.database_model import HimariBotAffinity


def effective_score(record: HimariBotAffinity, now: datetime) -> float:
    score = record.affinity_score
    if score <= 100 or record.affinity_decay_at is None:
        return score
    anchor = record.affinity_decay_at
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=timezone.utc)
    excess = (score - 100) * 2 ** (-max(0, (now - anchor).total_seconds()) / 86400)
    return 100 + excess if excess >= 0.1 else 100.0


def apply_score(record: HimariBotAffinity, delta: float, now: datetime) -> None:
    record.affinity_score = min(150.0, max(-20.0, effective_score(record, now) + delta))
    if record.affinity_score > 100:
        anchor = record.affinity_decay_at
        if anchor is not None and anchor.tzinfo is None:
            anchor = anchor.replace(tzinfo=timezone.utc)
        record.affinity_decay_at = max(now, anchor) if anchor else now
    else:
        record.affinity_decay_at = None


def lock_affinity_write(session) -> None:
    session.execute(text("BEGIN IMMEDIATE"))


def get_or_create_affinity(qq_id: str) -> HimariBotAffinity:
    """Create the initial relationship once; never reset an existing score."""
    qq_id = str(qq_id).strip()
    if not qq_id or not qq_id.isdecimal():
        raise ValueError("qq_id must be a nonempty numeric QQ identifier")
    with get_db_session() as session:
        statement = (
            insert(HimariBotAffinity)
            .values(qq_id=qq_id, affinity_score=10.0)
            .on_conflict_do_nothing(index_elements=["qq_id"])
        )
        session.execute(statement)
        session.flush()
        record = session.get(HimariBotAffinity, qq_id)
        if record is None:
            raise RuntimeError("Unable to load affinity record")
        session.expunge(record)
        record.affinity_score = effective_score(record, datetime.now(timezone.utc))
        return record


def change_affinity(qq_id: str, delta: float) -> HimariBotAffinity:
    """Atomically apply a bounded score delta after event evaluation."""
    import math

    if not math.isfinite(delta):
        raise ValueError("delta must be finite")
    get_or_create_affinity(qq_id)
    with get_db_session() as session:
        lock_affinity_write(session)
        now = datetime.now(timezone.utc)
        record = session.get(HimariBotAffinity, str(qq_id).strip())
        if record is None:
            raise RuntimeError("Unable to load updated affinity record")
        if delta:
            apply_score(record, delta, now)
        record.interaction_count += 1
        record.last_interaction_at = now
        record.updated_at = now
        session.flush()
        session.expunge(record)
        record.affinity_score = effective_score(record, now)
        return record
