"""Tamper-evident audit log: every row stores the SHA-256 of its content plus the
previous row's hash, so editing or deleting a row breaks the chain."""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .gateway import mask_pii
from .models import AuditLog, utcnow

_lock = threading.Lock()


def _ts(value: datetime | None) -> str:
    # Normalise to UTC: SQLite returns naive datetimes, Postgres returns them in the session time zone.
    if value is None:
        return ""
    value = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return value.isoformat()


def _digest(row: AuditLog) -> str:
    body = "|".join([
        _ts(row.ts), row.actor_oid, row.actor_email, row.channel, row.action,
        row.resource, row.decision, row.reason, row.detail, row.correlation_id, row.prev_hash,
    ])
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def record(db: Session, *, action: str, decision: str, principal=None, resource: str = "",
           reason: str = "", detail: dict[str, Any] | None = None, correlation_id: str = "") -> AuditLog:
    detail_json = mask_pii(json.dumps(detail or {}, default=str, ensure_ascii=False))[0]
    with _lock:
        last = db.scalar(select(AuditLog).order_by(AuditLog.id.desc()).limit(1))
        row = AuditLog(
            ts=utcnow().replace(microsecond=0),
            actor_oid=getattr(principal, "oid", "") or "",
            actor_email=getattr(principal, "email", "") or "",
            channel=getattr(principal, "channel", "api") or "api",
            action=action, resource=resource, decision=decision, reason=reason[:2000],
            detail=detail_json, correlation_id=correlation_id, prev_hash=last.hash if last else "GENESIS",
        )
        row.hash = _digest(row)
        db.add(row)
        db.commit()
    return row


def verify_chain(db: Session) -> dict:
    prev = "GENESIS"
    count = 0
    for row in db.scalars(select(AuditLog).order_by(AuditLog.id)):
        if row.prev_hash != prev or _digest(row) != row.hash:
            return {"valid": False, "broken_at_id": row.id, "checked": count}
        prev = row.hash
        count += 1
    return {"valid": True, "checked": count}
