"""Codes promo de la boutique : vérification avant le paiement.

Un code donne une réduction en % sur une formule (ou plusieurs) : sur tout l'achat
pour un achat unique, et sur chaque prélèvement pendant N mois (ou à vie) pour un
abonnement. Un code « suivi » (partenaire) sert seulement à compter les clients amenés.
Les anciens codes « mois offerts » ne s'appliquent pas à la boutique.
"""
from __future__ import annotations

import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import utcnow
from ..models import PromoCode, PromoRedemption, User
from ..plans import FORMULES, PLAN_TO_FORMULE

CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,39}$")


def normalize(code: str | None) -> str:
    return (code or "").strip().upper().replace(" ", "")


def discounted(price_cents: int, percent: int) -> int:
    """Prix après réduction, arrondi au centime comme le fait Stripe."""
    return price_cents - round(price_cents * percent / 100)


def formules_of(promo: PromoCode) -> list[str]:
    """Formules visées par le code (les anciens noms de forfaits valent leur formule équivalente)."""
    out = []
    for key in (promo.plans or "").split(","):
        key = PLAN_TO_FORMULE.get(key.strip(), key.strip())
        if key in FORMULES and key not in out:
            out.append(key)
    return out


def promo_in_progress(db: Session, user: User) -> bool:
    """Un seul code à la fois : vrai tant qu'un code court sur un abonnement en cours."""
    if not user.active_promo_id:
        return False
    return bool(user.credit_sub_id or user.stripe_subscription_id)


def check(db: Session, code: str, user: User, formule: str) -> tuple[PromoCode | None, str | None]:
    """Renvoie (code, None) s'il s'applique à cette formule, sinon (None, raison en français)."""
    code = normalize(code)
    now = utcnow()
    promo = db.scalar(select(PromoCode).where(PromoCode.code == code)) if code else None
    if (promo is None or not promo.active or (promo.valid_from and promo.valid_from > now)
            or (promo.valid_until and promo.valid_until < now)):
        return None, "Ce code n'existe pas ou n'est plus valable."
    if promo.kind not in ("percent", "none"):
        return None, "Ce code ne s'applique pas aux achats de la boutique."
    if formule not in formules_of(promo):
        return None, "Ce code ne s'applique pas à cette formule."
    used = db.scalar(select(func.count(PromoRedemption.id)).where(PromoRedemption.promo_id == promo.id)) or 0
    if promo.max_redemptions is not None and used >= promo.max_redemptions:
        return None, "Ce code a déjà été utilisé le nombre maximum de fois."
    if promo.once_per_customer and db.scalar(select(PromoRedemption.id).where(
            PromoRedemption.promo_id == promo.id, PromoRedemption.user_id == user.id)):
        return None, "Tu as déjà utilisé ce code."
    if promo.new_customers_only and user.ever_paid:
        return None, "Ce code est réservé aux nouveaux clients."
    if promo_in_progress(db, user):
        return None, "Un code est déjà en cours sur ton abonnement : un seul code à la fois."
    return promo, None


def summary(promo: PromoCode) -> str:
    """Résumé court pour l'admin."""
    if promo.kind == "none":
        return "suivi seulement (sans réduction)"
    if promo.kind == "percent":
        if promo.forever:
            return f"-{promo.percent} % (abonnement : à vie)"
        return f"-{promo.percent} % (abonnement : pendant {promo.months} mois)"
    if promo.paid_months:
        return f"ancien code : {promo.paid_months} mois payé(s) puis {promo.free_months} mois offert(s)"
    return f"ancien code : {promo.free_months} mois offert(s)"
