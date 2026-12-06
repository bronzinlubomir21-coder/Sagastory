"""Codes promo : vérification, et prix affiché au client avant qu'il paie.

Deux sortes de codes (plus le code « suivi » d'un partenaire, sans réduction) :
- free_months : « mois offerts », par exemple 3POUR1 = 1 mois payé puis 2 offerts ;
- percent : « réduction en % » pendant N mois (ou à vie).
"""
from __future__ import annotations

import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import utcnow
from ..i18n import translate
from ..models import PromoCode, PromoRedemption, User
from ..plans import PLANS
from ..web import fmt_eur

CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,39}$")


def normalize(code: str | None) -> str:
    return (code or "").strip().upper().replace(" ", "")


def discounted(price_cents: int, percent: int) -> int:
    """Prix après réduction, arrondi au centime comme le fait Stripe."""
    return price_cents - round(price_cents * percent / 100)


def plans_of(promo: PromoCode) -> list[str]:
    return [p for p in (promo.plans or "").split(",") if p in PLANS]


def promo_in_progress(db: Session, user: User) -> bool:
    """Un seul code à la fois : vrai tant que la réduction du code en cours court."""
    if not user.active_promo_id:
        return False
    if not user.stripe_subscription_id:
        return False
    return True


def check(db: Session, code: str, user: User, plan: str) -> tuple[PromoCode | None, str | None]:
    """Renvoie (code, None) s'il s'applique, sinon (None, raison en français)."""
    code = normalize(code)
    now = utcnow()
    promo = db.scalar(select(PromoCode).where(PromoCode.code == code)) if code else None
    if (promo is None or not promo.active or (promo.valid_from and promo.valid_from > now)
            or (promo.valid_until and promo.valid_until < now)):
        return None, "Ce code n'existe pas ou n'est plus valable."
    if plan not in plans_of(promo):
        return None, "Ce code ne s'applique pas à ce forfait."
    used = db.scalar(select(func.count(PromoRedemption.id)).where(PromoRedemption.promo_id == promo.id)) or 0
    if promo.max_redemptions is not None and used >= promo.max_redemptions:
        return None, "Ce code a déjà été utilisé le nombre maximum de fois."
    if promo.once_per_customer and db.scalar(select(PromoRedemption.id).where(
            PromoRedemption.promo_id == promo.id, PromoRedemption.user_id == user.id)):
        return None, "Tu as déjà utilisé ce code."
    if promo.new_customers_only and user.ever_paid:
        return None, "Ce code est réservé aux nouveaux clients."
    if promo_in_progress(db, user):
        return None, "Un code est déjà en cours sur ton compte : un seul code à la fois."
    return promo, None


def describe(promo: PromoCode | None, plan: str, lang: str) -> str:
    """Le prix réduit, sa durée, puis le prix normal qui suit."""
    price = PLANS[plan].price_cents
    normal = fmt_eur(price, lang)
    if promo is None or promo.kind == "none":
        return translate(lang, "{price} par mois", price=normal)
    if promo.kind == "percent":
        cut = fmt_eur(discounted(price, promo.percent), lang)
        if promo.forever:
            return translate(lang, "{cut} par mois au lieu de {price}, sans limite de durée", cut=cut, price=normal)
        return translate(lang, "{cut} par mois pendant {n} mois, puis {price} par mois", cut=cut,
                         n=promo.months, price=normal)
    if promo.paid_months:
        return translate(lang, "{paid} mois à {price}, puis {free} mois offerts, puis {price} par mois",
                         paid=promo.paid_months, free=promo.free_months, price=normal)
    return translate(lang, "{free} mois offerts, puis {price} par mois", free=promo.free_months, price=normal)


def first_payment(promo: PromoCode | None, plan: str) -> int:
    """Montant payé aujourd'hui."""
    price = PLANS[plan].price_cents
    if promo is None or promo.kind == "none":
        return price
    if promo.kind == "percent":
        return discounted(price, promo.percent)
    return price if promo.paid_months else 0


def summary(promo: PromoCode) -> str:
    """Résumé court pour l'admin."""
    if promo.kind == "none":
        return "suivi seulement (sans réduction)"
    if promo.kind == "percent":
        return f"-{promo.percent} % " + ("à vie" if promo.forever else f"pendant {promo.months} mois")
    if promo.paid_months:
        return f"{promo.paid_months} mois payé(s) puis {promo.free_months} mois offert(s)"
    return f"{promo.free_months} mois offert(s)"
