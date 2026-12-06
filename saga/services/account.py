"""Forfait en cours, quota du mois, packs et espace de stockage d'un client."""
from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import utcnow
from ..models import Episode, PackPurchase, User, VideoUsage
from ..plans import PACKS, PLANS, Plan, best_tier, trial_videos

ACTIVE_SUB = ("active", "trialing", "past_due")


def new_customer_no(db: Session) -> str:
    """Numéro client à 6 chiffres au hasard (SG-482913) : ne révèle pas le nombre de clients."""
    while True:
        no = f"SG-{secrets.randbelow(900000) + 100000}"
        if not db.scalar(select(User.id).where(User.customer_no == no)):
            return no


def effective_plan_key(user: User, now: datetime | None = None) -> str:
    now = now or utcnow()
    if user.role == "admin":
        return "admin"
    best = "free"
    if user.sub_plan and user.sub_status in ACTIVE_SUB:
        best = user.sub_plan
    if user.comp_plan and (user.comp_until is None or user.comp_until > now):
        if PLANS[user.comp_plan].rank > PLANS[best].rank:
            best = user.comp_plan
    return best


def effective_plan(user: User, now: datetime | None = None) -> Plan:
    return PLANS[effective_plan_key(user, now)]


def period_start(user: User, now: datetime | None = None) -> datetime:
    """Début de la période de quota : période Stripe pour un abonné, sinon le 1er du mois."""
    now = now or utcnow()
    if user.sub_plan and user.sub_status in ACTIVE_SUB and user.sub_period_start \
            and user.sub_period_start <= now:
        return user.sub_period_start
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def used_plan_videos(db: Session, user: User, now: datetime | None = None) -> int:
    start = period_start(user, now)
    return db.scalar(select(func.count(VideoUsage.id)).where(
        VideoUsage.user_id == user.id, VideoUsage.counted.is_(True),
        VideoUsage.source == "plan", VideoUsage.created_at >= start)) or 0


def in_free_trial(user: User, now: datetime | None = None) -> bool:
    """Essai gratuit d'un 1er abonnement (pas la gratuité d'un partenaire, qui a son propre forfait offert)."""
    now = now or utcnow()
    if user.sub_status != "trialing" or not user.sub_plan:
        return False
    return not (user.comp_plan and (user.comp_until is None or user.comp_until > now))


UNLIMITED_PLAN = "pro"


def is_unlimited(user: User, now: datetime | None = None) -> bool:
    """Limites levées par l'admin : seulement tant que le client a le forfait Pro."""
    return bool(user.unlimited) and effective_plan_key(user, now) == UNLIMITED_PLAN


def plan_allowance(user: User, now: datetime | None = None) -> int | None:
    """Vidéos de la période : le quota du mois, ou la part de l'essai gratuit (None = sans limite)."""
    key = effective_plan_key(user, now)
    plan = PLANS[key]
    if plan.monthly_videos is None or is_unlimited(user, now):
        return None
    if key == user.sub_plan and in_free_trial(user, now):
        return trial_videos(key)
    return plan.monthly_videos


def remaining_plan_videos(db: Session, user: User, now: datetime | None = None) -> int | None:
    allowance = plan_allowance(user, now)
    if allowance is None:
        return None
    return max(0, allowance - used_plan_videos(db, user, now))


def usable_packs(db: Session, user: User, now: datetime | None = None) -> list[PackPurchase]:
    now = now or utcnow()
    rows = db.scalars(select(PackPurchase).where(
        PackPurchase.user_id == user.id, PackPurchase.expires_at > now,
        PackPurchase.credits_used < PackPurchase.credits_total).order_by(PackPurchase.expires_at)).all()
    return list(rows)


def pack_credits(db: Session, user: User, now: datetime | None = None) -> int:
    return sum(p.credits_total - p.credits_used for p in usable_packs(db, user, now))


def stored_episodes(db: Session, user: User) -> list[Episode]:
    """Vidéos qui occupent l'espace : finies ou en cours de fabrication."""
    return list(db.scalars(select(Episode).where(
        Episode.user_id == user.id,
        Episode.status.in_(("queued", "writing", "images", "voice", "rendering", "done")))
        .order_by(Episode.created_at)).all())


def storage_limit(user: User, now: datetime | None = None) -> int | None:
    if is_unlimited(user, now):
        return None
    return effective_plan(user, now).stored_videos


def storage_full(db: Session, user: User, now: datetime | None = None) -> bool:
    limit = storage_limit(user, now)
    return limit is not None and len(stored_episodes(db, user)) >= limit


@dataclass
class Reservation:
    source: str            # plan | pack | admin
    tier: str
    watermark: bool
    pack: PackPurchase | None = None


def reserve(db: Session, user: User, admin_tier: str | None = None,
            now: datetime | None = None) -> Reservation | None:
    """Réserve une vidéo du quota (forfait d'abord, puis pack). None si plus rien."""
    plan = effective_plan(user, now)
    if plan.key == "admin":
        return Reservation("admin", admin_tier or "premium", False)
    remaining = remaining_plan_videos(db, user, now)
    if remaining is None or remaining > 0:
        return Reservation("plan", plan.tier, plan.watermark)
    packs = usable_packs(db, user, now)
    if packs:
        pack = packs[0]
        pack.credits_used += 1
        return Reservation("pack", best_tier(plan.tier, PACKS[pack.kind].tier), False, pack)
    return None


def refund(db: Session, episode: Episode) -> None:
    """Une fabrication refusée ou en échec ne compte pas dans le quota."""
    if not episode.counted:
        return
    episode.counted = False
    for usage in db.scalars(select(VideoUsage).where(VideoUsage.episode_id == episode.id)).all():
        usage.counted = False
    if episode.quota_source == "pack" and episode.pack_id:
        pack = db.get(PackPurchase, episode.pack_id)
        if pack and pack.credits_used > 0:
            pack.credits_used -= 1
