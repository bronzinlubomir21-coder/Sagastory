"""Tâches automatiques, toutes les 10 minutes (conteneur « scheduler »).

- effacement des vidéos à la date prévue (vidéo gratuite : 7 jours ; vidéos en
  trop dans l'espace : 30 jours ; les vidéos payées avec des crédits restent) ;
- fabrications bloquées marquées en échec (et rendues au quota) ;
- impayé depuis plus de 7 jours : abonnement arrêté (crédits déjà payés gardés) ;
- partenaires : rappel 7 jours avant la fin, puis fin de la période offerte ;
- « Ma voix » commencée puis abandonnée depuis 7 jours : enregistrements effacés ;
- purge des données dont la durée de conservation est passée.
"""
from __future__ import annotations

import logging
import shutil
import time
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from . import audit
from .config import get_settings
from .db import create_all, new_session, utcnow
from .models import (AuditLog, ContactMessage, EmailToken, Episode, ModerationEvent, OutboxEmail,
                     StripeEvent, User, UserSession, UserVoice, VideoUsage)
from .pipeline import costs
from .plans import FREE_RETENTION_DAYS, GRACE_DAYS, TIERS
from .services import account, billing, early, myvoice, partners, registry, stories

log = logging.getLogger("saga.scheduler")
IN_PROGRESS = ("queued", "writing", "images", "voice", "rendering")
EVERY_SECONDS = 600


def expire_videos(db: Session) -> int:
    now = utcnow()
    count = 0
    for ep in db.scalars(select(Episode).where(Episode.expires_at.is_not(None), Episode.expires_at <= now,
                                               Episode.status == "done")).all():
        stories.delete_episode(db, ep)
        count += 1
    # Idées refusées et fabrications en échec : retirées de la liste après 24 h.
    old = now - timedelta(hours=24)
    for ep in db.scalars(select(Episode).where(Episode.status.in_(("refused", "failed")),
                                               Episode.created_at <= old)).all():
        stories.delete_episode(db, ep)
        count += 1
    db.commit()
    return count


def enforce_storage(db: Session) -> int:
    """Espace de chaque client.

    Vidéo gratuite du mois : effacée après 7 jours (30 jours après la fin d'un forfait offert).
    Vidéos payées avec des crédits (ou faites avec la création illimitée), et vidéos d'un forfait en
    cours : gardées sans date, dans la limite de l'espace ; au-delà, les plus anciennes en trop sont
    effacées après 30 jours.
    """
    now = utcnow()
    count = 0
    for user in db.scalars(select(User).where(User.role == "user")).all():
        plan = account.effective_plan(user, now)
        done = [e for e in account.stored_episodes(db, user) if e.status == "done"]
        for ep in done:
            if ep.quota_source in account.PAID_SOURCES or plan.key != "free":
                ep.expires_at = None
            elif ep.expires_at is None:
                start = user.paid_ended_at or now
                days = GRACE_DAYS if user.paid_ended_at else FREE_RETENTION_DAYS
                ep.expires_at = max(now + timedelta(hours=1), start + timedelta(days=days))
        kept = [e for e in done if e.expires_at is None]
        limit = account.storage_limit(user, now)
        if limit is None or len(kept) <= limit:
            user.paid_ended_at = None
            continue
        user.paid_ended_at = user.paid_ended_at or now
        if now - user.paid_ended_at >= timedelta(days=GRACE_DAYS):
            for ep in sorted(kept, key=lambda e: e.created_at)[:len(kept) - limit]:
                stories.delete_episode(db, ep)
                count += 1
            user.paid_ended_at = None
    db.commit()
    return count


def unstick_jobs(db: Session) -> int:
    now = utcnow()
    count = 0
    for ep in db.scalars(select(Episode).where(Episode.status.in_(IN_PROGRESS))).all():
        started = ep.started_at or ep.created_at
        # Une vidéo longue attend son tour dans sa propre file, et sa fabrication dure jusqu'à environ 1 h
        long = ep.tier in TIERS and TIERS[ep.tier].is_long
        if ep.status == "queued":
            limit = timedelta(hours=12 if long else 3)
        else:
            limit = timedelta(hours=3 if long else 1)
        if now - started > limit:
            ep.status = "failed"
            ep.error = "Fabrication interrompue (délai dépassé)."
            ep.finished_at = now
            account.refund(db, ep)
            count += 1
    db.commit()
    return count


def end_unpaid(db: Session) -> int:
    """Paiement refusé : Stripe réessaie pendant 7 jours, puis retour en Gratuit."""
    limit = utcnow() - timedelta(days=7)
    count = 0
    for user in db.scalars(select(User).where(User.past_due_since.is_not(None),
                                              User.past_due_since <= limit)).all():
        if user.sub_status == "past_due" and user.stripe_subscription_id:
            billing.cancel_now(db, user)
            count += 1
        if user.credit_sub_status == "past_due" and user.credit_sub_id:
            billing.end_credit_subscription(db, user)  # les crédits déjà payés restent
            audit.log(db, "système", "abonnement_arrete_impaye", user.customer_no)
            count += 1
        user.past_due_since = None
    db.commit()
    return count


def purge(db: Session) -> None:
    now = utcnow()
    db.execute(delete(UserSession).where(UserSession.expires_at <= now))
    db.execute(delete(EmailToken).where(EmailToken.expires_at <= now - timedelta(days=7)))
    db.execute(delete(OutboxEmail).where(OutboxEmail.created_at <= now - timedelta(days=30)))
    db.execute(delete(ModerationEvent).where(ModerationEvent.created_at <= now - timedelta(days=90)))
    db.execute(delete(StripeEvent).where(StripeEvent.created_at <= now - timedelta(days=90)))
    db.execute(delete(VideoUsage).where(VideoUsage.created_at <= now - timedelta(days=400)))
    db.execute(delete(AuditLog).where(AuditLog.created_at <= now - timedelta(days=365)))
    db.execute(delete(ContactMessage).where(ContactMessage.created_at <= now - timedelta(days=3 * 365)))
    registry.purge(db)
    early.purge(db)
    db.commit()


def inactive_accounts(db: Session) -> int:
    """Compte sans connexion depuis 2 ans : e-mail de prévenance, puis suppression 30 jours après."""
    from .emails import send_email
    from .i18n import translate
    from .services import deletion
    now = utcnow()
    count = 0
    limit = now - timedelta(days=730)
    for user in db.scalars(select(User).where(User.role == "user")).all():
        last = user.last_login_at or user.created_at
        active_sub = bool(user.sub_plan and user.sub_status in account.ACTIVE_SUB)
        if last > limit or active_sub:
            if user.inactivity_warned_at:
                user.inactivity_warned_at = None
            continue
        if user.inactivity_warned_at is None:
            user.inactivity_warned_at = now
            db.commit()
            send_email(db, user.email, translate(user.lang, "Ton compte SagaStory va être supprimé"),
                       translate(user.lang, "Bonjour,\n\nTu ne t'es pas connecté à SagaStory depuis 2 ans. Sans "
                                            "connexion de ta part, ton compte et tes vidéos seront supprimés dans "
                                            "30 jours.\n\nPour le garder, connecte-toi simplement : {link}",
                                 link=f"{get_settings().base_url.rstrip('/')}/{user.lang}/connexion"))
            count += 1
        elif now - user.inactivity_warned_at >= timedelta(days=30):
            deletion.delete_account(db, user, "système (compte inactif depuis 2 ans)")
            count += 1
    db.commit()
    return count


def forget_ips(db: Session) -> None:
    """L'empreinte d'adresse IP de l'inscription n'est gardée que 12 mois."""
    limit = utcnow() - timedelta(days=365)
    for user in db.scalars(select(User).where(User.signup_ip_hash.is_not(None), User.created_at <= limit)).all():
        user.signup_ip_hash = None
    db.commit()


def sweep_orphans(db: Session) -> int:
    """Dossiers de vidéos sans épisode (fabrication interrompue, compte supprimé...)."""
    root = stories.media_root()
    if not root.is_dir():
        return 0
    known = {(str(u), str(e)) for u, e in db.execute(select(Episode.user_id, Episode.id)).all()}
    count = 0
    cutoff = time.time() - 3600
    for user_dir in root.iterdir():
        if not user_dir.is_dir():
            continue
        for ep_dir in user_dir.iterdir():
            if (user_dir.name, ep_dir.name) not in known and ep_dir.stat().st_mtime < cutoff:
                shutil.rmtree(ep_dir, ignore_errors=True)
                count += 1
        if not any(user_dir.iterdir()):
            user_dir.rmdir()
    return count


def abandoned_voices(db: Session) -> int:
    """« Ma voix » commencée mais pas terminée depuis 7 jours : les enregistrements sont effacés."""
    limit = utcnow() - timedelta(days=myvoice.ABANDON_DAYS)
    rows = db.scalars(select(UserVoice).where(UserVoice.status == "recording", UserVoice.updated_at <= limit)).all()
    for row in rows:
        myvoice.delete_files(row.user_id)
        db.delete(row)
    db.commit()
    return len(rows)


def run_once() -> dict:
    report = {}
    db = new_session()
    try:
        for name, task in (("videos_effacees", expire_videos), ("espace", enforce_storage),
                           ("bloquees", unstick_jobs), ("impayes", end_unpaid), ("partenaires", partners.process),
                           ("inactifs", inactive_accounts), ("ip", forget_ips), ("orphelins", sweep_orphans),
                           ("voix_abandonnees", abandoned_voices)):
            try:
                report[name] = task(db)
            except Exception:  # noqa: BLE001 - une tâche en échec n'arrête pas les autres
                db.rollback()
                log.exception("tâche %s en échec", name)
        purge(db)
        costs.check_spend_alert(db)
    finally:
        db.close()
    return report


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    create_all()
    while True:
        report = run_once()
        if any(report.values()):
            log.info("tâches : %s", report)
        time.sleep(EVERY_SECONDS)


if __name__ == "__main__":
    main()
