"""Journal des actions de l'admin : qui, quoi, quand."""
from __future__ import annotations

import json

from sqlalchemy.orm import Session

from .models import AuditLog


def log(db: Session, actor: str, action: str, target: str = "", **details) -> None:
    db.add(AuditLog(actor=actor[:255], action=action[:60], target=target[:255],
                    details=json.dumps(details, ensure_ascii=False, default=str) if details else ""))
