"""Programme partenaires : mois offerts, code personnel, fin de la période offerte."""
from __future__ import annotations

import calendar
import secrets
import string
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import audit
from ..config import get_settings
from ..db import utcnow
from ..emails import send_partner_reminder
from ..models import Partner, PromoCode, PromoRedemption, User
from ..web import fmt_date
from . import account
from .promo import CODE_RE, normalize

END_CHOICES = {
    "normal": "Prix normal",
    "temp_discount": "Réduction temporaire",
    "lifetime_discount": "Réduction à vie",
    "extend": "Gratuité prolongée",
}


def add_months(dt: datetime, months: int) -> datetime:
    month = dt.month - 1 + months
    year = dt.year + month // 12
    month = month % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def new_code(db: Session) -> str:
    alphabet = string.ascii_uppercase + string.digits
    while True:
        code = "SAGA" + "".join(secrets.choice(alphabet) for _ in range(4))
        if not db.scalar(select(PromoCode.id).where(PromoCode.code == code)):
            return code


def activate(db: Session, actor: str, user: User, *, plan: str, months: int, end_choice: str,
             end_percent: int, end_months: int, code: str, code_percent: int, code_months: int) -> Partner:
    if user.is_admin:
        raise ValueError("Le compte admin ne peut pas être partenaire.")
    if end_choice not in END_CHOICES:
        raise ValueError("Choix de fin inconnu.")
    if not 1 <= months <= 36:
        raise ValueError("Le nombre de mois offerts doit être entre 1 et 36.")
    if end_choice in ("temp_discount", "lifetime_discount") and not 1 <= end_percent <= 100:
        raise ValueError("Indique un pourcentage de réduction entre 1 et 100.")
    if end_choice in ("temp_discount", "extend") and not 1 <= end_months <= 36:
        raise ValueError("Indique une durée entre 1 et 36 mois.")
    code = normalize(code) or new_code(db)
    if not CODE_RE.match(code):
        raise ValueError("Le code doit faire 3 à 40 caractères : lettres, chiffres, tirets.")
    if db.scalar(select(PromoCode.id).where(PromoCode.code == code)):
        raise ValueError("Ce code existe déjà.")
    if not 0 <= code_percent <= 100:
        raise ValueError("Réduction du code : entre 0 et 100 %.")
    old = db.scalar(select(Partner).where(Partner.user_id == user.id))
    if old is not None and old.active:
        raise ValueError("Ce client est déjà partenaire.")
    if old is not None:
        db.delete(old)
        db.flush()
    now = utcnow()
    partner = Partner(user_id=user.id, plan=plan, free_months=months, started_at=now,
                      free_until=add_months(now, months), end_choice=end_choice,
                      end_percent=end_percent if end_choice in ("temp_discount", "lifetime_discount") else 0,
                      end_months=end_months if end_choice in ("temp_discount", "extend") else 0)
    db.add(partner)
    db.flush()
    user.comp_plan, user.comp_until, user.comp_reason = plan, partner.free_until, "partner"
    db.add(PromoCode(code=code, kind="percent" if code_percent else "none", percent=code_percent,
                     months=code_months if code_percent else 0, forever=bool(code_percent and not code_months),
                     plans="standard,hd,premium", once_per_customer=True, new_customers_only=True,
                     partner_id=partner.id))
    audit.log(db, actor, "partenaire_active", user.customer_no, forfait=plan, mois_offerts=months,
              fin=END_CHOICES[end_choice], code=code)
    db.commit()
    return partner


def extend(db: Session, actor: str, partner: Partner, months: int) -> None:
    partner.free_until = add_months(max(partner.free_until, utcnow()), months)
    partner.reminder_sent_at = None
    partner.active = True
    partner.ended_at = None
    user = partner.user
    user.comp_plan, user.comp_until, user.comp_reason = partner.plan, partner.free_until, "partner"
    audit.log(db, actor, "partenaire_prolonge", user.customer_no, mois=months,
              jusqu_au=partner.free_until.date().isoformat())
    db.commit()


def end(db: Session, actor: str, partner: Partner, by_admin: bool = False) -> None:
    """Fin de la période offerte. Arrêt décidé par l'admin : la réduction prévue après la fin
    (sur les achats de la boutique) est retirée aussi."""
    now = utcnow()
    partner.active = False
    if by_admin:
        partner.end_choice, partner.end_percent, partner.end_months = "normal", 0, 0
    partner.ended_at = now
    partner.free_until = min(partner.free_until, now)
    user = partner.user
    if user.comp_reason == "partner":
        user.comp_plan = user.comp_until = user.comp_reason = None
    if not (user.sub_plan and user.sub_status in account.ACTIVE_SUB):
        user.paid_ended_at = now  # les vidéos en trop restent 30 jours
    for code in db.scalars(select(PromoCode).where(PromoCode.partner_id == partner.id)).all():
        code.active = False
    audit.log(db, actor, "partenariat_termine", user.customer_no)
    db.commit()


def stats(db: Session, partner: Partner) -> dict:
    codes = db.scalars(select(PromoCode).where(PromoCode.partner_id == partner.id)).all()
    ids = [c.id for c in codes]
    redemptions = db.scalars(select(PromoRedemption).where(PromoRedemption.promo_id.in_(ids))).all() if ids else []
    active = 0
    seen = set()
    for r in redemptions:  # clients amenés qui ont payé des vidéos (chacun compté une fois)
        u = db.get(User, r.user_id) if r.user_id and r.user_id not in seen else None
        if u is not None:
            seen.add(u.id)
            if u.ever_paid or account.has_credit_sub(u):
                active += 1
    return {"codes": codes, "signups": len(redemptions), "active": active}


def process(db: Session) -> int:
    """Rappel 7 jours avant la fin, puis fin (ou prolongation) de la période offerte."""
    now = utcnow()
    count = 0
    for partner in db.scalars(select(Partner).where(Partner.active.is_(True))).all():
        user = partner.user
        subscribed = bool(user.sub_plan and user.sub_status in account.ACTIVE_SUB) or account.has_credit_sub(user)
        if partner.free_until <= now:
            if partner.end_choice == "extend" and partner.end_months:
                months = partner.end_months
                partner.end_choice, partner.end_months = "normal", 0
                extend(db, "système", partner, months)
            else:
                end(db, "système", partner)
            count += 1
            continue
        soon = partner.free_until - now <= timedelta(days=7)
        if soon and not partner.reminder_sent_at and not subscribed and partner.end_choice != "extend":
            link = get_settings().base_url.rstrip("/") + "/app/boutique"
            send_partner_reminder(db, user.email, user.lang, fmt_date(partner.free_until, user.lang), link)
            partner.reminder_sent_at = now
            db.commit()
            count += 1
    return count


def count_active(db: Session) -> int:
    return db.scalar(select(func.count(Partner.id)).where(Partner.active.is_(True))) or 0
