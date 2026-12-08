"""Forfait en cours, vidéo gratuite du mois, crédits (achetés ou offerts), création illimitée
et espace de stockage d'un client."""
from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import utcnow
from ..models import Episode, PackPurchase, User, VideoUsage
from ..plans import FORMULES, PACKS, PAID_STORAGE, PLANS, TIER_RANK, TIERS, Plan

ACTIVE_SUB = ("active", "trialing", "past_due")
# Crédits de la boutique : ils n'expirent pas (la colonne exige une date).
NEVER = datetime(9999, 12, 31)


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


# Choix « création illimitée » (accordée par l'admin) dans la liste des façons de payer une vidéo
UNLIMITED = "illimite"
# Crédits offerts par l'admin en une fois
MAX_GIFT = 1000
# Vidéos faites avec un crédit ou la création illimitée : sans filigrane, voix au choix, gardées
PAID_SOURCES = ("pack", UNLIMITED)


def is_unlimited(user: User, now: datetime | None = None) -> bool:
    """Création illimitée accordée par l'admin (un compte admin est déjà sans limite)."""
    return bool(user.unlimited) and user.role != "admin"


def unlimited_tier(user: User, now: datetime | None = None) -> str | None:
    """Formule de la création illimitée (Pro pour un accord d'avant la boutique), ou None."""
    if not is_unlimited(user, now):
        return None
    return user.unlimited_tier if user.unlimited_tier in TIERS else "premium"


def set_unlimited(user: User, tier: str | None) -> None:
    """L'admin accorde la création illimitée dans une formule (tier), ou l'arrête (None).
    Après l'arrêt, le client garde l'espace d'un client qui a payé."""
    if tier is None:
        user.unlimited = False
        return
    user.unlimited, user.unlimited_tier, user.gifted = True, tier, True


def gift_credits(db: Session, user: User, tier: str, n: int, now: datetime | None = None) -> PackPurchase:
    """L'admin offre n crédits d'une formule : sans date limite, comme des crédits achetés."""
    pack = PackPurchase(user_id=user.id, kind="offert", tier=tier, credits_total=n, credits_used=0,
                        amount_cents=0, purchased_at=now or utcnow(), expires_at=NEVER)
    db.add(pack)
    user.gifted = True
    return pack


def plan_allowance(user: User, now: datetime | None = None) -> int | None:
    """Vidéos de la période : le quota du mois (None = sans limite)."""
    return effective_plan(user, now).monthly_videos


def remaining_plan_videos(db: Session, user: User, now: datetime | None = None) -> int | None:
    allowance = plan_allowance(user, now)
    if allowance is None:
        return None
    return max(0, allowance - used_plan_videos(db, user, now))


def usable_packs(db: Session, user: User, now: datetime | None = None) -> list[PackPurchase]:
    now = now or utcnow()
    rows = db.scalars(select(PackPurchase).where(
        PackPurchase.user_id == user.id, PackPurchase.expires_at > now,
        PackPurchase.credits_used < PackPurchase.credits_total)
        .order_by(PackPurchase.expires_at, PackPurchase.purchased_at, PackPurchase.id)).all()
    return list(rows)


def pack_credits(db: Session, user: User, now: datetime | None = None) -> int:
    return sum(p.credits_total - p.credits_used for p in usable_packs(db, user, now))


def credit_tier(pack: PackPurchase) -> str:
    """Formule des crédits : celle de l'achat, ou celle d'un ancien pack."""
    if pack.tier in TIERS:
        return pack.tier
    legacy = PACKS.get(pack.kind)
    return legacy.tier if legacy else "standard"


def credits_by_tier(db: Session, user: User, now: datetime | None = None) -> dict[str, int]:
    out = {t: 0 for t in FORMULES}
    for p in usable_packs(db, user, now):
        out[credit_tier(p)] += p.credits_total - p.credits_used
    return out


def has_credit_sub(user: User) -> bool:
    """Abonnement de la boutique en cours (prélèvements automatiques)."""
    return bool(user.credit_sub_id and user.credit_sub_status in ACTIVE_SUB)


def stored_episodes(db: Session, user: User) -> list[Episode]:
    """Vidéos qui occupent l'espace : finies ou en cours de fabrication."""
    return list(db.scalars(select(Episode).where(
        Episode.user_id == user.id,
        Episode.status.in_(("queued", "writing", "images", "voice", "rendering", "done")))
        .order_by(Episode.created_at)).all())


def storage_limit(user: User, now: datetime | None = None) -> int | None:
    """Vidéos gardées : celles du forfait, et au moins 50 pour un client qui a déjà payé des vidéos
    (ou reçu un cadeau de l'admin). Sans limite pendant une création illimitée."""
    if is_unlimited(user, now):
        return None
    limit = effective_plan(user, now).stored_videos
    if limit is not None and (user.ever_paid or user.gifted):
        limit = max(limit, PAID_STORAGE)
    return limit


def storage_full(db: Session, user: User, now: datetime | None = None) -> bool:
    limit = storage_limit(user, now)
    return limit is not None and len(stored_episodes(db, user)) >= limit


@dataclass
class Reservation:
    source: str            # plan | pack | illimite | admin
    tier: str
    watermark: bool
    pack: PackPurchase | None = None


@dataclass(frozen=True)
class Choice:
    """Une façon de payer la prochaine vidéo : la création illimitée, la vidéo du forfait, ou un
    crédit d'une formule."""
    key: str               # illimite | plan | standard | hd | premium
    tier: str
    count: int | None      # vidéos disponibles (None : sans limite)
    watermark: bool

    @property
    def is_credit(self) -> bool:
        return self.key in FORMULES

    @property
    def is_unlimited(self) -> bool:
        return self.key == UNLIMITED


def choices(db: Session, user: User, now: datetime | None = None) -> list[Choice]:
    """Ce que le client peut utiliser maintenant : la création illimitée, la vidéo du forfait, puis
    ses crédits (Pro d'abord). Pendant une création illimitée, on ne propose que ce qui donne une
    meilleure formule : la vidéo gratuite et les crédits de même formule ou moins attendent."""
    plan = effective_plan(user, now)
    if plan.key == "admin":
        return []
    out = []
    free_tier = unlimited_tier(user, now)
    floor = TIER_RANK[free_tier] if free_tier else -1
    if free_tier:
        out.append(Choice(UNLIMITED, free_tier, None, False))
    remaining = remaining_plan_videos(db, user, now)
    plan_better = not plan.watermark and TIER_RANK[plan.tier] > floor
    if (remaining is None or remaining > 0) and (free_tier is None or plan_better):
        out.append(Choice("plan", plan.tier, remaining, plan.watermark))
    credits = credits_by_tier(db, user, now)
    for tier in reversed(FORMULES):
        if credits[tier] > 0 and TIER_RANK[tier] > floor:
            out.append(Choice(tier, tier, credits[tier], False))
    return out


def default_choice(options: list[Choice], prefer: str | None = None) -> Choice | None:
    """Par défaut : la création illimitée si l'admin l'a accordée, sinon la meilleure qualité
    disponible. La vidéo gratuite (avec filigrane) passe après les crédits ; un forfait offert sans
    filigrane passe avant les crédits de même qualité ou moins.
    Avec « prefer » (formule de l'épisode précédent), on garde si possible la même formule."""
    if not options:
        return None
    if prefer:
        for c in options:
            if c.is_credit and c.key == prefer:
                return c
        for c in options:
            if not c.is_credit and c.tier == prefer:
                return c
    unlimited = next((c for c in options if c.is_unlimited), None)
    if unlimited is not None:
        return unlimited
    plan = next((c for c in options if not c.is_credit), None)
    credits = [c for c in options if c.is_credit]
    best = max(credits, key=lambda c: TIER_RANK[c.tier]) if credits else None
    if plan is not None and (best is None or (not plan.watermark and TIER_RANK[plan.tier] >= TIER_RANK[best.tier])):
        return plan
    return best or plan


def _take_credit(db: Session, user: User, tier: str, now: datetime | None = None) -> PackPurchase | None:
    """Prend un crédit de la formule : d'abord ceux qui expirent (anciens packs), puis les plus anciens."""
    for pack in usable_packs(db, user, now):
        if credit_tier(pack) == tier:
            pack.credits_used += 1
            return pack
    return None


def reserve(db: Session, user: User, admin_tier: str | None = None, now: datetime | None = None,
            use: str | None = None, prefer: str | None = None) -> Reservation | None:
    """Réserve une vidéo : la création illimitée, la vidéo du forfait (« plan ») ou un crédit d'une
    formule (« use »).
    Sans choix, prend le choix par défaut. None s'il ne reste rien (ou si le choix n'est plus possible)."""
    plan = effective_plan(user, now)
    if plan.key == "admin":
        return Reservation("admin", admin_tier or "premium", False)
    options = choices(db, user, now)
    picked = next((c for c in options if c.key == use), None) if use else default_choice(options, prefer)
    if picked is None:
        return None
    if picked.is_unlimited:
        return Reservation(UNLIMITED, picked.tier, False)
    if not picked.is_credit:
        return Reservation("plan", plan.tier, plan.watermark)
    pack = _take_credit(db, user, picked.tier, now)
    if pack is None:
        return None
    return Reservation("pack", picked.tier, False, pack)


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
