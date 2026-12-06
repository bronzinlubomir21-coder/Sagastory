"""Adresses e-mail déjà connues (empreinte seulement) : numéro client et essai gratuit.

- Quelqu'un qui supprime son compte puis se réinscrit avec la même adresse retrouve
  son ancien numéro client (et sa fiche client Stripe, donc ses anciennes factures).
- L'essai gratuit n'est offert qu'à une adresse jamais vue : ni compte supprimé avant,
  ni abonnement déjà pris.

L'adresse est d'abord « normalisée » (majuscules, « +étiquette », points de Gmail)
pour que nom+1@gmail.com et n.om@gmail.com comptent comme la même adresse.
"""
from __future__ import annotations

import hashlib
import hmac
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import utcnow
from ..models import EmailRecord, User
from ..plans import TRIAL_DAYS

KEEP_AFTER_DELETION = timedelta(days=3 * 365)
GMAIL = ("gmail.com", "googlemail.com")


def normalize(email: str) -> str:
    email = (email or "").strip().lower()
    local, _, domain = email.partition("@")
    local = local.split("+", 1)[0]
    if domain in GMAIL:
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}"


def email_hash(email: str) -> str:
    key = get_settings().secret_key.encode()
    return hmac.new(key, b"email:" + normalize(email).encode(), hashlib.sha256).hexdigest()


def find(db: Session, email: str) -> EmailRecord | None:
    return db.scalar(select(EmailRecord).where(EmailRecord.email_hash == email_hash(email)))


def on_signup(db: Session, email: str, new_no: str) -> tuple[str, str | None]:
    """À la création d'un compte : renvoie (numéro client, fiche Stripe à reprendre)."""
    rec = find(db, email)
    if rec is None:
        db.add(EmailRecord(email_hash=email_hash(email), customer_no=new_no, signups=1))
        return new_no, None
    rec.signups = (rec.signups or 1) + 1
    rec.deleted_at = None
    # Le numéro est repris s'il est libre (l'ancien compte a bien été supprimé).
    taken = db.scalar(select(User.id).where(User.customer_no == rec.customer_no))
    if taken:
        return new_no, None
    return rec.customer_no, rec.stripe_customer_id


def remember(db: Session, user: User) -> EmailRecord:
    """Fiche de l'adresse du compte (créée si le compte date d'avant cette fonction)."""
    rec = find(db, user.email)
    if rec is None:
        rec = EmailRecord(email_hash=email_hash(user.email), customer_no=user.customer_no, signups=1)
        db.add(rec)
        db.flush()
    if user.stripe_customer_id and not rec.stripe_customer_id:
        rec.stripe_customer_id = user.stripe_customer_id
    return rec


def on_email_change(db: Session, user: User, previous: EmailRecord) -> None:
    """Nouvelle adresse : même numéro client ; elle garde les droits (ou non) à l'essai de l'ancienne."""
    rec = find(db, user.email)
    if rec is previous:
        return  # même adresse une fois normalisée (majuscules, points Gmail…)
    if rec is None:
        db.add(EmailRecord(email_hash=email_hash(user.email), customer_no=user.customer_no,
                           signups=previous.signups or 1, stripe_customer_id=user.stripe_customer_id,
                           trial_used_at=previous.trial_used_at))
        return
    # Adresse déjà vue (ancien compte supprimé) : pas de nouvel essai.
    rec.signups = max(rec.signups or 1, previous.signups or 1, 2)
    rec.deleted_at = None
    rec.trial_used_at = rec.trial_used_at or previous.trial_used_at


def on_subscription(db: Session, user: User) -> None:
    """Premier abonnement (essai compris) : l'essai ne sera plus proposé à cette adresse."""
    rec = remember(db, user)
    if rec.trial_used_at is None:
        rec.trial_used_at = utcnow()


def on_delete(db: Session, user: User) -> None:
    rec = remember(db, user)
    rec.deleted_at = utcnow()


def trial_days(db: Session, user: User, plan: str) -> int:
    """Jours d'essai offerts pour ce forfait, ou 0 si l'adresse n'y a pas droit."""
    days = TRIAL_DAYS.get(plan, 0)
    if not days or user.is_admin or user.ever_paid or user.sub_status or user.stripe_subscription_id:
        return 0
    rec = find(db, user.email)
    if rec is None:
        return days  # compte d'avant cette fonction, jamais abonné
    if rec.trial_used_at is not None or (rec.signups or 1) > 1:
        return 0
    return days


def purge(db: Session) -> int:
    """Efface les fiches des adresses sans compte depuis plus de 3 ans."""
    limit = utcnow() - KEEP_AFTER_DELETION
    result = db.execute(delete(EmailRecord).where(EmailRecord.deleted_at.is_not(None),
                                                  EmailRecord.deleted_at <= limit))
    return result.rowcount or 0
