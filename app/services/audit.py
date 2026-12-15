from __future__ import annotations

import json
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.models import AuditLog, User


def log_audit(
    db: Session,
    *,
    action: str,
    entity_type: str,
    summary: str,
    entity_id: Optional[int] = None,
    actor: Optional[User] = None,
    actor_role: Optional[str] = None,
    before: Optional[dict[str, Any]] = None,
    after: Optional[dict[str, Any]] = None,
    ip_address: Optional[str] = None,
) -> AuditLog:
    entry = AuditLog(
        actor_user_id=actor.id if actor else None,
        actor_role=actor_role or (actor.role if actor else "system"),
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        summary=summary[:255],
        before_json=json.dumps(before, ensure_ascii=False, default=str) if before is not None else None,
        after_json=json.dumps(after, ensure_ascii=False, default=str) if after is not None else None,
        ip_address=ip_address,
    )
    db.add(entry)
    return entry
