"""Liens à usage unique envoyés par e-mail (confirmation, mot de passe, suppression)."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import utcnow
from ..models import EmailToken, User
from ..security import new_token, token_hash

LIFETIME_HOURS = {"verify": 48, "reset": 1, "email_change": 48, "delete": 24}


def issue(db: Session, user: User, purpose: str, new_email: str | None = None) -> str:
    token = new_token()
    db.add(EmailToken(user_id=user.id, purpose=purpose, token_hash=token_hash(token), new_email=new_email,
                      expires_at=utcnow() + timedelta(hours=LIFETIME_HOURS[purpose])))
    db.commit()
    return token


def find(db: Session, token: str, purpose: str) -> EmailToken | None:
    row = db.scalar(select(EmailToken).where(EmailToken.token_hash == token_hash(token),
                                             EmailToken.purpose == purpose))
    if row is None or row.used_at is not None or row.expires_at <= utcnow():
        return None
    return row


def consume(row: EmailToken) -> None:
    row.used_at = utcnow()
