"""Suivi de la dépense d'IA et alerte au-delà du seuil quotidien."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import settings_store as cfg
from ..db import utcnow
from ..models import CostEntry

log = logging.getLogger("saga.costs")


def usd_to_micros(usd: float, db: Session | None = None) -> int:
    return int(round(usd * cfg.get_float("usd_to_eur", db) * 1_000_000))


def record(db: Session, *, provider: str, kind: str, usd: float, detail: str = "",
           user_id: int | None = None, episode_id: int | None = None) -> int:
    micros = usd_to_micros(usd, db)
    db.add(CostEntry(provider=provider, kind=kind, detail=detail[:120], cost_micros=micros,
                     user_id=user_id, episode_id=episode_id))
    return micros


def spent_since(db: Session, since: datetime) -> int:
    return db.scalar(select(func.coalesce(func.sum(CostEntry.cost_micros), 0))
                     .where(CostEntry.created_at >= since)) or 0


def today_start(now: datetime | None = None) -> datetime:
    now = now or utcnow()
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def month_start(now: datetime | None = None) -> datetime:
    return today_start(now).replace(day=1)


def check_spend_alert(db: Session) -> bool:
    """Envoie un e-mail à l'admin si l'IA a coûté plus que le seuil aujourd'hui."""
    from ..emails import send_email
    now = utcnow()
    day = now.strftime("%Y-%m-%d")
    if cfg.get("spend_alert_last_day", db) == day:
        return False
    spent = spent_since(db, today_start(now))
    threshold = cfg.get_float("spend_alert_eur", db) * 1_000_000
    if spent <= threshold:
        return False
    cfg.set_value(db, "spend_alert_last_day", day)
    db.commit()
    body = (f"La dépense d'IA du jour atteint {spent / 1_000_000:.2f} €, au-delà du seuil de "
            f"{threshold / 1_000_000:.0f} €.\n\nDétail dans l'espace admin : tableau de bord.")
    send_email(db, cfg.get("contact_email", db), "Alerte : dépense d'IA du jour", body)
    log.warning("alerte de dépense : %.2f €", spent / 1_000_000)
    return True


def daily_series(db: Session, days: int = 30) -> list[tuple[str, int]]:
    start = today_start() - timedelta(days=days - 1)
    rows = db.execute(select(CostEntry.created_at, CostEntry.cost_micros)
                      .where(CostEntry.created_at >= start)).all()
    buckets: dict[str, int] = {}
    for created, micros in rows:
        key = created.strftime("%Y-%m-%d")
        buckets[key] = buckets.get(key, 0) + micros
    out = []
    for i in range(days):
        d = (start + timedelta(days=i)).strftime("%Y-%m-%d")
        out.append((d, buckets.get(d, 0)))
    return out
