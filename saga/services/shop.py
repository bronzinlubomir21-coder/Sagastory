"""Boutique : prix d'une vidéo par formule, total d'une commande et réductions.

Le client choisit une formule (Standard, HD, Pro), un nombre de vidéos, puis un achat
unique ou un abonnement (chaque jour, semaine ou mois). Le prix d'une vidéo est le
même dans les deux cas : seule la formule le change.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import settings_store as cfg
from ..db import utcnow
from ..models import Partner, PromoCode, User
from ..plans import DEFAULT_CREDIT_PRICES, FORMULES, INTERVALS, MAX_CREDITS_PER_ORDER
from . import promo

MIN_CHARGE = 50  # Stripe : un paiement par carte fait au moins 0,50 €


def unit_price(tier: str, db: Session | None = None) -> int:
    """Prix d'une vidéo de la formule, en centimes TTC (réglage de l'admin, sinon le prix prévu)."""
    try:
        euros = float(cfg.get(f"shop_price_{tier}", db).replace(",", "."))
    except ValueError:
        euros = 0.0
    cents = round(euros * 100)
    if not 50 <= cents <= 100_000:
        return DEFAULT_CREDIT_PRICES[tier]
    return cents


def prices(db: Session | None = None) -> dict[str, int]:
    return {t: unit_price(t, db) for t in FORMULES}


def _months_between(start: datetime, end: datetime) -> int:
    """Mois entamés entre deux dates (au moins 1)."""
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day > start.day:
        months += 1
    return max(1, months)


def partner_discount(db: Session, user: User, now: datetime | None = None) -> tuple[int, int | None]:
    """Réduction partenaire sur la boutique : (pourcentage, mois restants ; None = à vie).

    Réduction à vie : toujours. Réduction temporaire : jusqu'à N mois après la fin de la période offerte.
    """
    partner = db.scalar(select(Partner).where(Partner.user_id == user.id))
    if partner is None or partner.end_percent <= 0:
        return 0, None
    now = now or utcnow()
    if partner.end_choice == "lifetime_discount":
        return partner.end_percent, None
    if partner.end_choice == "temp_discount" and partner.end_months:
        from .partners import add_months
        until = add_months(partner.free_until, partner.end_months)
        if now < until:
            return partner.end_percent, _months_between(now, until)
    return 0, None


@dataclass
class Quote:
    """Une commande de la boutique, avec ce que le client paie."""
    tier: str
    qty: int
    interval: str | None          # None : achat unique ; sinon day | week | month
    unit: int                     # prix normal d'une vidéo
    percent: int = 0              # réduction en %
    months: int | None = None     # durée de la réduction d'un abonnement (None : toujours)
    promo: PromoCode | None = None
    partner: bool = False
    code: str = ""
    error: str | None = None

    @property
    def recurring(self) -> bool:
        return self.interval is not None

    @property
    def regular(self) -> int:
        """Prix normal de la commande (d'un prélèvement pour un abonnement)."""
        return self.unit * self.qty

    @property
    def unit_paid(self) -> int:
        """Prix d'une vidéo après réduction (achat unique : c'est le prix envoyé à Stripe)."""
        return promo.discounted(self.unit, self.percent) if self.percent else self.unit

    @property
    def total(self) -> int:
        """À payer aujourd'hui. Abonnement : la réduction s'applique au total de chaque prélèvement."""
        if self.recurring:
            return promo.discounted(self.regular, self.percent) if self.percent else self.regular
        return self.unit_paid * self.qty


def parse(tier: str, qty: str | int, mode: str, interval: str) -> tuple[str, int, str | None] | None:
    """Lit le choix du client ; None s'il n'est pas valable."""
    if tier not in FORMULES:
        return None
    try:
        n = int(str(qty).strip())
    except ValueError:
        return None
    if not 1 <= n <= MAX_CREDITS_PER_ORDER:
        return None
    if mode == "abonnement":
        if interval not in INTERVALS:
            return None
        return tier, n, interval
    if mode != "unique":
        return None
    return tier, n, None


def quote(db: Session, user: User, tier: str, qty: int, interval: str | None, code: str = "",
          now: datetime | None = None) -> Quote:
    q = Quote(tier=tier, qty=qty, interval=interval, unit=unit_price(tier, db))
    code = promo.normalize(code)
    percent, months = partner_discount(db, user, now)
    if percent:
        q.percent, q.months, q.partner = percent, months, True
        if code:
            q.code = code
            q.error = "Ta réduction partenaire s'applique déjà : un seul avantage à la fois."
    elif code:
        q.code = code
        chosen, error = promo.check(db, code, user, tier)
        if error:
            q.error = error
        else:
            q.promo = chosen
            if chosen.kind == "percent":
                q.percent = chosen.percent
                q.months = None if chosen.forever else max(1, chosen.months)
    if not q.error and q.total < MIN_CHARGE and not q.recurring:
        q.error = "Le montant est trop faible pour un paiement par carte (0,50 € au moins)."
    return q
