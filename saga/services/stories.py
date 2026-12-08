"""Création des histoires et des épisodes, suppression des vidéos."""
from __future__ import annotations

import json
import shutil
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import utcnow
from ..models import Episode, Story, User, VideoUsage
from ..plans import FREE_RETENTION_DAYS, PLANS, TIERS
from . import account


def media_root() -> Path:
    return Path(get_settings().data_dir).resolve() / "videos"


def episode_dir(ep: Episode) -> Path:
    return media_root() / str(ep.user_id) / str(ep.id)


def work_dir(ep_id: int) -> Path:
    return Path(get_settings().data_dir).resolve() / "work" / str(ep_id)


def finished(story: Story) -> bool:
    """Histoire terminée : vidéo seule, ou épisode final fabriqué. Plus de suite possible."""
    return bool(story.single) or any(e.final and e.status == "done" for e in story.episodes)


def sequels(ep: Episode) -> list[dict]:
    if not ep.sequels_json:
        return []
    try:
        data = json.loads(ep.sequels_json)
    except ValueError:
        return []
    return [s for s in data if isinstance(s, dict)][:3]


def _ai_video_for(db: Session, user: User) -> bool:
    from ..pipeline import aivideo
    return aivideo.available(db) and aivideo.enabled_for(user, db)


def create_episode(db: Session, user: User, story: Story, prompt: str,
                   reservation: account.Reservation, final: bool = False) -> Episode:
    number = 1 + max((e.number for e in story.episodes), default=0)
    ep = Episode(story=story, user_id=user.id, number=number, prompt=prompt.strip(),
                 tier=reservation.tier, watermark=reservation.watermark,
                 quota_source=reservation.source,
                 pack_id=reservation.pack.id if reservation.pack else None,
                 counted=reservation.source != "admin", status="queued", progress=0,
                 # jamais de vraie vidéo IA pour une vidéo longue (des dizaines de plans filmés : trop cher)
                 ai_video=_ai_video_for(db, user) and not TIERS[reservation.tier].is_long, final=final)
    db.add(ep)
    story.updated_at = utcnow()
    db.flush()
    if ep.counted:
        db.add(VideoUsage(user_id=user.id, episode_id=ep.id, source=reservation.source))
        db.flush()
    return ep


def new_story(db: Session, user: User, genre: str, language: str, voice: str, single: bool = False) -> Story:
    story = Story(user_id=user.id, genre=genre, language=language, voice=voice, single=single)
    db.add(story)
    db.flush()
    return story


def delete_episode(db: Session, ep: Episode, keep_story: bool = False) -> None:
    """Efface la vidéo et son texte ; l'histoire disparaît avec sa dernière vidéo."""
    shutil.rmtree(episode_dir(ep), ignore_errors=True)
    story = ep.story
    db.delete(ep)
    db.flush()
    if not keep_story and story is not None:
        db.refresh(story)
        if not story.episodes:
            db.delete(story)


def delete_story(db: Session, story: Story) -> None:
    for ep in list(story.episodes):
        shutil.rmtree(episode_dir(ep), ignore_errors=True)
    db.delete(story)


def delete_user_files(user_id: int) -> None:
    shutil.rmtree(media_root() / str(user_id), ignore_errors=True)


def expiry_for(user: User, ep: Episode):
    """En Gratuit, la vidéo est effacée après 7 jours ; sinon elle suit l'abonnement."""
    plan = account.effective_plan(user)
    if plan.key == "free" and ep.quota_source == "plan":
        return utcnow() + timedelta(days=FREE_RETENTION_DAYS)
    return None


def user_episodes(db: Session, user: User):
    return db.scalars(select(Episode).where(Episode.user_id == user.id)
                      .order_by(Episode.created_at.desc())).all()


def plan_of(key: str):
    return PLANS[key]
