"""Append-only audit trail for writes made through the API.

``record`` only adds the row to the session: the caller commits it together
with the change it describes, so a change is never stored without its entry.
"""

import json
from datetime import date, datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel
from sqlmodel import Session, col, select

from db.models import AuditLog, AuditLogRead


def _default(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, BaseModel):
        return value.model_dump()
    return str(value)


def snapshot(value: Any) -> Any:
    """A JSON-ready copy of a model or mapping, without SQLAlchemy state."""
    if value is None:
        return None
    if isinstance(value, BaseModel):
        value = value.model_dump()
    return json.loads(json.dumps(value, default=_default))


def record(
    session: Session,
    *,
    user_id: int,
    actor_type: str,
    api_key_id: int | None,
    action: str,
    entity_type: str,
    entity_id: int | None,
    before: Any = None,
    after: Any = None,
    ip: str | None = None,
    peer_ip: str | None = None,
    user_agent: str | None = None,
) -> AuditLog:
    entry = AuditLog(
        user_id=user_id,
        actor_type=actor_type,
        api_key_id=api_key_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        before=json.dumps(snapshot(before)) if before is not None else None,
        after=json.dumps(snapshot(after)) if after is not None else None,
        ip=ip,
        peer_ip=peer_ip,
        user_agent=user_agent[:512] if user_agent else None,
    )
    session.add(entry)
    return entry


def to_read(entry: AuditLog, *, include_client: bool = True) -> AuditLogRead:
    """``include_client=False`` drops IPs and user agents (not shown to API keys)."""
    assert entry.id is not None
    return AuditLogRead(
        id=entry.id,
        created_at=entry.created_at,
        actor_type=entry.actor_type,
        api_key_id=entry.api_key_id,
        action=entry.action,
        entity_type=entry.entity_type,
        entity_id=entry.entity_id,
        before=json.loads(entry.before) if entry.before else None,
        after=json.loads(entry.after) if entry.after else None,
        ip=entry.ip if include_client else None,
        peer_ip=entry.peer_ip if include_client else None,
        user_agent=entry.user_agent if include_client else None,
    )


def list_entries(
    session: Session,
    user_id: int,
    *,
    limit: int,
    offset: int,
    action: str | None = None,
    entity_type: str | None = None,
    entity_id: int | None = None,
    api_key_id: int | None = None,
) -> list[AuditLog]:
    query = select(AuditLog).where(AuditLog.user_id == user_id)
    if action:
        query = query.where(AuditLog.action == action)
    if entity_type:
        query = query.where(AuditLog.entity_type == entity_type)
    if entity_id is not None:
        query = query.where(AuditLog.entity_id == entity_id)
    if api_key_id is not None:
        query = query.where(AuditLog.api_key_id == api_key_id)
    query = query.order_by(col(AuditLog.created_at).desc(), col(AuditLog.id).desc()).limit(limit).offset(offset)
    return list(session.exec(query).all())
