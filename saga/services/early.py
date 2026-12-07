"""Accès avant l'ouverture : quand le site est fermé, l'admin choisit qui peut quand même entrer.

Deux façons : cocher un compte existant, ou inviter une adresse e-mail. L'invité reçoit un lien
qui lui ouvre la page d'inscription ; son compte reçoit l'accès dès sa création.
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .. import settings_store as cfg
from ..db import utcnow
from ..models import Invitation, User
from ..security import new_token, token_hash

INVITE_COOKIE = "saga_invite"
INVITE_DAYS = 30


def site_open(db: Session | None = None) -> bool:
    return cfg.get_bool("site_public", db)


def has_access(user: User | None) -> bool:
    """Compte invité avant l'ouverture (l'admin est traité à part, avec sa double vérification)."""
    return bool(user is not None and user.early_access and user.status != "suspended")


def invite(db: Session, email: str) -> str:
    """Crée une invitation pour une adresse sans compte. Renvoie le jeton à mettre dans le lien."""
    email = email.strip().lower()
    db.execute(delete(Invitation).where(Invitation.email == email, Invitation.used_at.is_(None)))
    token = new_token()
    db.add(Invitation(email=email, token_hash=token_hash(token),
                      expires_at=utcnow() + timedelta(days=INVITE_DAYS)))
    return token


def find(db: Session, token: str | None) -> Invitation | None:
    if not token or len(token) > 200:
        return None
    row = db.scalar(select(Invitation).where(Invitation.token_hash == token_hash(token)))
    if row is None or row.used_at is not None or row.expires_at <= utcnow():
        return None
    return row


def pending(db: Session) -> list[Invitation]:
    return db.scalars(select(Invitation).where(Invitation.used_at.is_(None), Invitation.expires_at > utcnow())
                      .order_by(Invitation.created_at.desc())).all()


def members(db: Session) -> list[User]:
    return db.scalars(select(User).where(User.early_access.is_(True)).order_by(User.created_at.desc())).all()


def purge(db: Session) -> None:
    """Invitations utilisées ou expirées : effacées après 30 jours (l'adresse n'est pas gardée)."""
    old = utcnow() - timedelta(days=30)
    db.execute(delete(Invitation).where((Invitation.expires_at <= old) | (Invitation.used_at <= old)))
