"""Espace admin (double vérification obligatoire) : tableau de bord, clients,
partenaires, codes promo, vidéos sans limite, modération, journal, réglages."""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from stripe import StripeError

from .. import audit, emails
from .. import settings_store as cfg
from ..config import get_settings
from ..db import get_db, utcnow
from ..models import (AuditLog, ContactMessage, CostEntry, Donation, Episode, Invitation, ModerationEvent, OutboxEmail,
                      PackPurchase,
                      Partner, PromoCode, PromoRedemption, Story, User)
from ..pipeline import aivideo, costs
from ..pipeline.providers import providers
from ..pipeline.queue import enqueue_episode
from ..plans import (DEFAULT_VOICE, FORMULES, GENRES, PAID_PLANS, PAID_STORAGE, STORY_LANGUAGES, TIERS,
                     VOICE_INFO, VOICES)
from ..security import mask
from ..services import account, billing, deletion, early, partners, promo, shop, stories
from ..web import csrf_guard, redirect, render, require_admin

router = APIRouter(prefix="/admin", dependencies=[Depends(csrf_guard)])

SETTING_GROUPS = {
    "ia": ["text_model", "text_effort", "image_provider", "image_model_standard", "image_model_premium",
           "image_quality_standard", "image_quality_premium", "fal_model_standard", "fal_model_premium",
           "voice_provider", "voice_model_standard", "voice_model_premium",
           "ai_video_mode", "ai_video_style", "fal_video_model", "video_clip_seconds", "sfx_mode", "fal_sfx_model",
           "dialogue_voices", "own_voice_mode", "fal_clone_model"],
    "prix": ["usd_to_eur", "price_text_in_per_mtok", "price_text_out_per_mtok", "price_image_standard",
             "price_image_premium", "price_voice_per_1k_chars", "price_video_per_second", "price_sfx_per_second",
             "price_clone_per_1k_chars",
             "spend_alert_eur"],
    "boutique": ["shop_price_standard", "shop_price_hd", "shop_price_premium",
                 "shop_price_elite", "shop_price_prestige", "shop_price_diamant"],
    "site": ["enabled_genres", "min_age", "max_signups_per_ip", "indexing_enabled"],
    "mail": ["smtp_host", "smtp_port", "smtp_user", "mail_from", "contact_email"],
    "legal": ["legal_editor", "legal_address", "legal_registration", "legal_vat", "legal_phone",
              "legal_director", "legal_host", "legal_mediator_name", "legal_mediator_url",
              "legal_ai_providers", "legal_email_provider"],
}
SECRET_KEYS = ["anthropic_api_key", "openai_api_key", "fal_api_key", "stripe_secret_key",
               "stripe_webhook_secret", "smtp_password"]
CHOICES = {"image_provider": ("openai", "fal", "demo"), "voice_provider": ("openai", "demo"),
           "ai_video_mode": ("off", "admin", "all"), "video_clip_seconds": ("6", "8", "10"),
           "ai_video_style": tuple(aivideo.STYLES), "sfx_mode": ("on", "off"), "dialogue_voices": ("on", "off"),
           "own_voice_mode": ("off", "admin", "all"),
           "text_effort": ("low", "medium", "high", "xhigh", "max")}
NUMBERS = {"usd_to_eur", "price_text_in_per_mtok", "price_text_out_per_mtok", "price_image_standard",
           "price_image_premium", "price_voice_per_1k_chars", "price_video_per_second", "price_sfx_per_second",
             "price_clone_per_1k_chars",
           "spend_alert_eur", "min_age",
           "max_signups_per_ip", "smtp_port", "shop_price_standard", "shop_price_hd", "shop_price_premium",
           "shop_price_elite", "shop_price_prestige", "shop_price_diamant"}
SHOP_PRICES = ("shop_price_standard", "shop_price_hd", "shop_price_premium",
               "shop_price_elite", "shop_price_prestige", "shop_price_diamant")


def _date(value: str) -> datetime | None:
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d") if value.strip() else None
    except ValueError:
        return None


# --- Tableau de bord -----------------------------------------------------------------

def checklist(db: Session) -> list[tuple[str, bool, str]]:
    prov = providers(db)
    s = get_settings()
    legal_ok = all(cfg.get(k, db) for k in ("legal_editor", "legal_address", "legal_registration",
                                             "legal_director", "legal_mediator_name"))
    return [
        ("Adresse du site en https", s.base_url.startswith("https://"), s.base_url),
        ("Clé Anthropic (écriture des histoires)", prov["text"] != "demo", "Réglages ▸ Clés"),
        ("Images (OpenAI ou fal.ai)", prov["image"] != "demo", "Réglages ▸ Clés et IA"),
        ("Voix (OpenAI)", prov["voice"] != "demo", "Réglages ▸ Clés"),
        ("E-mail (mot de passe SMTP)", cfg.is_set("smtp_password", db), "Réglages ▸ E-mail"),
        ("Paiement Stripe initialisé", bool(all(cfg.get(f"stripe_product_{t}", db) for t in FORMULES)
                                             and cfg.is_set("stripe_webhook_secret", db)), "Réglages ▸ Paiement"),
        ("Identité légale complète", legal_ok, "Réglages ▸ Mentions légales"),
        ("Référencement Google", cfg.get_bool("indexing_enabled", db), "désactivé tant que le site n'est pas ouvert"),
        ("Site ouvert au public", cfg.get_bool("site_public", db), "bouton « Ouvrir le site au public » ci-dessus"),
    ]


@router.post("/site")
def site_access(request: Request, action: str = Form(""), db: Session = Depends(get_db),
                admin: User = Depends(require_admin)):
    """Ouvre ou ferme le site au public (fermé : page « Bientôt disponible »)."""
    if action in ("open", "close"):
        cfg.set_value(db, "site_public", "1" if action == "open" else "0")
        audit.log(db, admin.email, "site_ouvert" if action == "open" else "site_ferme", "site")
        db.commit()
    return redirect("/admin", "saved")


# --- Accès avant l'ouverture --------------------------------------------------------

def _mask(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:1]}***@{domain}"


@router.get("/acces")
def early_page(request: Request, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    return render(request, "admin/access.html", members=early.members(db), invitations=early.pending(db),
                  site_public=cfg.get_bool("site_public", db))


@router.post("/acces/inviter")
def early_invite(request: Request, email: str = Form(""), db: Session = Depends(get_db),
                 admin: User = Depends(require_admin)):
    """Invite une personne : un compte existant reçoit l'accès tout de suite, sinon un lien d'inscription."""
    from .auth import EMAIL_RE, base_url
    email = email.strip().lower()
    if not EMAIL_RE.match(email) or len(email) > 255:
        return redirect("/admin/acces", "error")
    user = db.scalar(select(User).where(User.email == email))
    if user is not None:
        if user.is_admin:
            return redirect("/admin/acces")
        user.early_access = True
        audit.log(db, admin.email, "acces_ouvert", user.customer_no)
        db.commit()
        emails.send_access_granted(db, user.email, user.lang, f"{base_url()}/{user.lang}/connexion")
        return redirect("/admin/acces", "admin_ok")
    token = early.invite(db, email)
    audit.log(db, admin.email, "invitation_envoyee", _mask(email))
    db.commit()
    emails.send_invitation(db, email, "fr", f"{base_url()}/invitation/{token}")
    return redirect("/admin/acces", "admin_ok")


@router.post("/acces/invitation/{invitation_id}/annuler")
def early_cancel(request: Request, invitation_id: int, db: Session = Depends(get_db),
                 admin: User = Depends(require_admin)):
    inv = db.get(Invitation, invitation_id)
    if inv is not None and inv.used_at is None:
        audit.log(db, admin.email, "invitation_annulee", _mask(inv.email))
        db.delete(inv)
        db.commit()
    return redirect("/admin/acces", "admin_ok")


@router.post("/clients/{user_id}/acces")
def set_early_access(request: Request, user_id: int, action: str = Form(""), back: str = Form(""),
                     db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    """Donne ou retire l'accès au site fermé pour ce compte."""
    user = _client(db, user_id)
    target = "/admin/acces" if back == "acces" else f"/admin/clients/{user_id}"
    if user.is_admin or action not in ("on", "off"):
        return redirect(target)
    user.early_access = action == "on"
    audit.log(db, admin.email, "acces_ouvert" if action == "on" else "acces_retire", user.customer_no)
    db.commit()
    if action == "on":
        from .auth import base_url
        emails.send_access_granted(db, user.email, user.lang, f"{base_url()}/{user.lang}/connexion")
    return redirect(target, "admin_ok")


@router.post("/paiements")
def payments_switch(request: Request, action: str = Form(""), db: Session = Depends(get_db),
                    admin: User = Depends(require_admin)):
    """Met en pause ou réactive les nouveaux paiements (problème technique)."""
    if action in ("pause", "resume"):
        cfg.set_value(db, "payments_enabled", "0" if action == "pause" else "1")
        audit.log(db, admin.email, "paiements_en_pause" if action == "pause" else "paiements_reactives",
                  "paiement")
        db.commit()
    return redirect("/admin", "saved")


PER_MONTH = {"day": 30, "week": 52 / 12, "month": 1}


def monthly_amount(db: Session, user: User) -> int:
    """Abonnement de la boutique ramené à un mois (dernier prélèvement payé, sinon prix actuel)."""
    amount = user.credit_sub_amount
    if amount is None:
        amount = shop.unit_price(user.credit_sub_tier or "standard", db) * (user.credit_sub_qty or 0)
    return round(amount * PER_MONTH.get(user.credit_sub_interval or "month", 1))


@router.get("")
def dashboard(request: Request, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    now = utcnow()
    today, month = costs.today_start(now), costs.month_start(now)
    users = db.scalars(select(User).where(User.role == "user")).all()
    clients_stats = {"Sans achat": 0, "Clients payants (au moins un achat)": 0,
                     "Avec un abonnement en cours": 0, "Forfait offert en cours": 0}
    mrr = 0
    for u in users:
        clients_stats["Clients payants (au moins un achat)" if u.ever_paid else "Sans achat"] += 1
        if account.effective_plan_key(u, now) not in ("free", "admin"):
            clients_stats["Forfait offert en cours"] += 1
        if account.has_credit_sub(u):
            clients_stats["Avec un abonnement en cours"] += 1
            mrr += monthly_amount(db, u)
    sales = db.execute(select(func.coalesce(func.sum(PackPurchase.amount_cents), 0),
                              func.coalesce(func.sum(PackPurchase.credits_total), 0)).where(
        PackPurchase.kind.in_(("achat", "abonnement")), PackPurchase.purchased_at >= month)).one()
    credits_left = db.scalar(select(func.coalesce(func.sum(PackPurchase.credits_total - PackPurchase.credits_used), 0))
                             .where(PackPurchase.expires_at > now)) or 0
    week = now - timedelta(days=7)
    ep_counts = dict(db.execute(select(Episode.status, func.count(Episode.id)).where(
        Episode.created_at >= week).group_by(Episode.status)).all())
    series = costs.daily_series(db, 30)
    open_msgs = dict(db.execute(select(ContactMessage.kind, func.count(ContactMessage.id)).where(
        ContactMessage.status == "open").group_by(ContactMessage.kind)).all())
    gdpr_due = [(m, m.created_at + timedelta(days=30)) for m in db.scalars(
        select(ContactMessage).where(ContactMessage.kind == "gdpr", ContactMessage.status == "open")
        .order_by(ContactMessage.created_at)).all()]
    donations = db.execute(select(func.count(Donation.id), func.coalesce(func.sum(Donation.amount_cents), 0))).one()
    donations_month = db.scalar(select(func.coalesce(func.sum(Donation.amount_cents), 0)).where(
        Donation.created_at >= month)) or 0
    last_donations = db.scalars(select(Donation).order_by(Donation.created_at.desc()).limit(10)).all()
    return render(request, "admin/dashboard.html", donations_count=donations[0], donations_total=donations[1],
                  donations_month=donations_month, last_donations=last_donations, spent_today=costs.spent_since(db, today),
                  spent_month=costs.spent_since(db, month), alert=cfg.get_float("spend_alert_eur", db),
                  series=series, series_max=max([v for _d, v in series] + [1]), clients_stats=clients_stats,
                  mrr=mrr, sales_month=sales[0], credits_sold_month=sales[1], credits_left=credits_left,
                  ep_counts=ep_counts, in_progress=db.scalar(select(func.count(Episode.id)).where(
                      Episode.status.in_(("queued", "writing", "images", "voice", "rendering")))) or 0,
                  open_msgs=open_msgs, gdpr_due=gdpr_due, checks=checklist(db), prov=providers(db),
                  site_public=cfg.get_bool("site_public", db),
                  payments_on=cfg.get_bool("payments_enabled", db),
                  refused_todo=db.scalar(select(func.count(ModerationEvent.id)).where(
                      ModerationEvent.reviewed.is_(False))) or 0, partners_active=partners.count_active(db))


# --- Clients -------------------------------------------------------------------------

@router.get("/clients")
def clients(request: Request, q: str = "", db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    stmt = select(User).order_by(User.created_at.desc()).limit(100)
    q = q.strip()
    if q:
        like = f"%{q.lower()}%"
        digits = "".join(ch for ch in q if ch.isdigit())
        conds = [func.lower(User.email).like(like), User.customer_no.like(f"%{q.upper()}%"),
                 func.lower(User.last_name).like(like), func.lower(User.first_name).like(like),
                 func.lower(func.coalesce(User.first_name, "") + " " + func.coalesce(User.last_name, "")).like(like),
                 func.lower(User.company_name).like(like)]
        if len(digits) >= 9:
            conds.append(User.siret.like(f"%{digits}%"))
        if len(digits) >= 4:
            conds.append(User.phone.like(f"%{digits[-9:]}%"))
        stmt = select(User).where(or_(*conds)) \
            .order_by(User.created_at.desc()).limit(100)
    rows = db.scalars(stmt).all()
    return render(request, "admin/clients.html", rows=rows, q=q, plan_of=account.effective_plan_key)


def _client(db: Session, user_id: int) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404)
    return user


@router.get("/clients/{user_id}")
def client_detail(request: Request, user_id: int, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    user = _client(db, user_id)
    eps = db.scalars(select(Episode).where(Episode.user_id == user.id).order_by(Episode.created_at.desc())
                     .limit(100)).all()
    packs = db.scalars(select(PackPurchase).where(PackPurchase.user_id == user.id)
                       .order_by(PackPurchase.purchased_at.desc())).all()
    redemptions = db.execute(select(PromoRedemption, PromoCode).join(PromoCode).where(
        PromoRedemption.user_id == user.id)).all()
    partner = db.scalar(select(Partner).where(Partner.user_id == user.id))
    spent = db.scalar(select(func.coalesce(func.sum(CostEntry.cost_micros), 0)).where(CostEntry.user_id == user.id))
    return render(request, "admin/client.html", c=user, episodes=eps, packs=packs, redemptions=redemptions,
                  partner=partner, plan_key=account.effective_plan_key(user),
                  used=account.used_plan_videos(db, user), remaining=account.remaining_plan_videos(db, user),
                  spent=spent, paid_plans=PAID_PLANS, end_choices=partners.END_CHOICES,
                  unlimited_tier=account.unlimited_tier(user), storage_limit=account.storage_limit(user),
                  stored=len(account.stored_episodes(db, user)), max_gift=account.MAX_GIFT, paid_storage=PAID_STORAGE,
                  credits=account.credits_by_tier(db, user), formules=FORMULES, never=account.NEVER)


@router.post("/clients/{user_id}/forfait")
def set_comp_plan(request: Request, user_id: int, plan: str = Form(""), until: str = Form(""),
                  db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    user = _client(db, user_id)
    if user.is_admin:
        return redirect(f"/admin/clients/{user_id}")
    if plan in PAID_PLANS:
        user.comp_plan, user.comp_until, user.comp_reason = plan, _date(until), "admin"
    else:
        if user.comp_plan and not (user.sub_plan and user.sub_status in account.ACTIVE_SUB):
            user.paid_ended_at = utcnow()
        user.comp_plan = user.comp_until = user.comp_reason = None
    audit.log(db, admin.email, "forfait_modifie", user.customer_no, forfait=plan or "aucun", jusqu_au=until or "")
    db.commit()
    return redirect(f"/admin/clients/{user_id}", "admin_ok")


@router.post("/clients/{user_id}/credits/offrir")
def gift_credits(request: Request, user_id: int, tier: str = Form(""), qty: str = Form(""),
                 db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    """L'admin offre des crédits d'une formule : sans date limite, comme des crédits achetés."""
    user = _client(db, user_id)
    try:
        n = int(qty.strip())
    except ValueError:
        n = 0
    if user.is_admin or tier not in FORMULES or not 1 <= n <= account.MAX_GIFT:
        return redirect(f"/admin/clients/{user.id}", "error")
    account.gift_credits(db, user, tier, n)
    audit.log(db, admin.email, "credits_offerts", user.customer_no, nombre=n, formule=tier)
    db.commit()
    return redirect(f"/admin/clients/{user.id}", "admin_ok")


@router.post("/clients/{user_id}/credits/{pack_id}/retirer")
def remove_credits(request: Request, user_id: int, pack_id: int, confirm: str = Form(""),
                   db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    """Rétractation ou remboursement fait dans Stripe : les crédits restants de cet achat sont retirés."""
    user = _client(db, user_id)
    pack = db.get(PackPurchase, pack_id)
    if pack is None or pack.user_id != user.id:
        raise HTTPException(status_code=404)
    left = pack.credits_total - pack.credits_used
    if confirm != "1" or left <= 0:
        return redirect(f"/admin/clients/{user.id}", "error")
    pack.credits_used = pack.credits_total
    audit.log(db, admin.email, "credits_retires", user.customer_no, nombre=left,
              formule=account.credit_tier(pack), achat=pack.stripe_session_id or str(pack.id))
    db.commit()
    return redirect(f"/admin/clients/{user.id}", "admin_ok")


@router.post("/clients/{user_id}/illimite")
def set_unlimited(request: Request, user_id: int, action: str = Form(""), tier: str = Form(""),
                  db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    """Création illimitée dans une formule : les vidéos ne prennent pas de crédit et l'espace est
    sans limite, jusqu'à ce que l'admin l'arrête."""
    user = _client(db, user_id)
    if user.is_admin:
        return redirect(f"/admin/clients/{user_id}")
    if action == "on" and tier in FORMULES:
        account.set_unlimited(user, tier)
        audit.log(db, admin.email, "creation_illimitee", user.customer_no, formule=tier)
    elif action == "off" and user.unlimited:
        account.set_unlimited(user, None)
        audit.log(db, admin.email, "creation_illimitee_arretee", user.customer_no)
    else:
        return redirect(f"/admin/clients/{user_id}", "error")
    db.commit()
    return redirect(f"/admin/clients/{user_id}", "admin_ok")


@router.post("/clients/{user_id}/statut")
def set_status(request: Request, user_id: int, action: str = Form(""), reason: str = Form(""),
               db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    user = _client(db, user_id)
    if user.is_admin:
        return redirect(f"/admin/clients/{user_id}")
    if action == "suspend":
        user.status, user.suspended_reason = "suspended", reason.strip()[:500]
        user.sessions_valid_after = utcnow()
    elif action == "reactivate":
        user.status, user.suspended_reason = "active", None
    elif action == "verify":
        user.email_verified_at = user.email_verified_at or utcnow()
    else:
        return redirect(f"/admin/clients/{user_id}")
    audit.log(db, admin.email, f"client_{action}", user.customer_no, raison=reason.strip()[:200])
    db.commit()
    return redirect(f"/admin/clients/{user_id}", "admin_ok")


@router.post("/clients/{user_id}/supprimer")
def delete_client(request: Request, user_id: int, confirm: str = Form(""), db: Session = Depends(get_db),
                  admin: User = Depends(require_admin)):
    user = _client(db, user_id)
    if user.is_admin or confirm.strip().upper() != user.customer_no:
        return redirect(f"/admin/clients/{user_id}", "error")
    deletion.delete_account(db, user, admin.email)
    return redirect("/admin/clients", "admin_ok")


@router.get("/video/{episode_id}.mp4")
def any_video(episode_id: int, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    ep = db.get(Episode, episode_id)
    if ep is None or ep.status != "done" or not ep.video_path:
        raise HTTPException(status_code=404)
    root = stories.media_root()
    path = (root / ep.video_path).resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(status_code=404)
    if ep.user_id != admin.id:
        audit.log(db, admin.email, "video_consultee", f"vidéo {ep.id}")
        db.commit()
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "no-store"})


@router.post("/videos/{episode_id}/supprimer")
def delete_any_video(request: Request, episode_id: int, reason: str = Form(""), back: str = Form("/admin"),
                     db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    ep = db.get(Episode, episode_id)
    if ep is None or ep.in_progress:
        return redirect(back if back.startswith("/admin") else "/admin", "error")
    owner = db.get(User, ep.user_id)
    audit.log(db, admin.email, "video_supprimee", f"vidéo {ep.id} de {owner.customer_no if owner else '?'}",
              raison=reason.strip()[:300])
    stories.delete_episode(db, ep)
    db.commit()
    return redirect(back if back.startswith("/admin") else "/admin", "admin_ok")


# --- Partenaires ---------------------------------------------------------------------

@router.get("/partenaires")
def partners_page(request: Request, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    rows = db.scalars(select(Partner).order_by(Partner.active.desc(), Partner.free_until)).all()
    return render(request, "admin/partners.html", rows=rows, stats={p.id: partners.stats(db, p) for p in rows},
                  end_choices=partners.END_CHOICES, paid_plans=PAID_PLANS, error=None, form={})


@router.post("/partenaires")
def partner_activate(request: Request, customer_no: str = Form(""), plan: str = Form("pro"),
                     months: int = Form(3), end_choice: str = Form("normal"), end_percent: int = Form(0),
                     end_months: int = Form(0), code: str = Form(""), code_percent: int = Form(0),
                     code_months: int = Form(0), db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    form = {"customer_no": customer_no, "plan": plan, "months": months, "end_choice": end_choice,
            "end_percent": end_percent, "end_months": end_months, "code": code, "code_percent": code_percent,
            "code_months": code_months}
    user = db.scalar(select(User).where(User.customer_no == customer_no.strip().upper()))
    error = None
    if user is None:
        error = "Aucun client avec ce numéro (format SG-123456)."
    elif plan not in PAID_PLANS:
        error = "Forfait inconnu."
    else:
        try:
            partners.activate(db, admin.email, user, plan=plan, months=months, end_choice=end_choice,
                              end_percent=end_percent, end_months=end_months, code=code,
                              code_percent=code_percent, code_months=code_months)
        except ValueError as exc:
            db.rollback()
            error = str(exc)
    if error:
        rows = db.scalars(select(Partner).order_by(Partner.active.desc(), Partner.free_until)).all()
        return render(request, "admin/partners.html", status_code=400, rows=rows,
                      stats={p.id: partners.stats(db, p) for p in rows}, end_choices=partners.END_CHOICES,
                      paid_plans=PAID_PLANS, error=error, form=form)
    return redirect("/admin/partenaires", "admin_ok")


@router.post("/partenaires/{partner_id}/{action}")
def partner_action(request: Request, partner_id: int, action: str, months: int = Form(1),
                   db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    partner = db.get(Partner, partner_id)
    if partner is None:
        raise HTTPException(status_code=404)
    if action == "prolonger" and 1 <= months <= 36:
        partners.extend(db, admin.email, partner, months)
    elif action == "terminer" and partner.active:
        partners.end(db, admin.email, partner, by_admin=True)
    return redirect("/admin/partenaires", "admin_ok")


# --- Codes promo ---------------------------------------------------------------------

def _codes(db: Session):
    rows = db.scalars(select(PromoCode).order_by(PromoCode.created_at.desc())).all()
    used = dict(db.execute(select(PromoRedemption.promo_id, func.count(PromoRedemption.id))
                           .group_by(PromoRedemption.promo_id)).all())
    return rows, used


@router.get("/codes")
def codes_page(request: Request, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    rows, used = _codes(db)
    return render(request, "admin/codes.html", rows=rows, used=used, summary=promo.summary,
                  formules=FORMULES, formules_of=promo.formules_of, error=None, form={})


@router.post("/codes")
def code_create(request: Request, code: str = Form(""), percent: int = Form(0), months: int = Form(0),
                forever: str | None = Form(None), plans: list[str] = Form([]), valid_from: str = Form(""),
                valid_until: str = Form(""), max_redemptions: str = Form(""), once: str | None = Form(None),
                new_only: str | None = Form(None), db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    code = promo.normalize(code)
    form = {"code": code, "percent": percent, "months": months, "forever": forever, "plans": plans,
            "valid_from": valid_from, "valid_until": valid_until, "max_redemptions": max_redemptions,
            "once": once, "new_only": new_only}
    plans = [p for p in FORMULES if p in plans]
    error = None
    if not promo.CODE_RE.match(code):
        error = "Le code doit faire 3 à 40 caractères : lettres, chiffres, tirets."
    elif db.scalar(select(PromoCode.id).where(PromoCode.code == code)):
        error = "Ce code existe déjà."
    elif not (1 <= percent <= 100 and (forever or 1 <= months <= 36)):
        error = "Réduction : un pourcentage de 1 à 100, pendant 1 à 36 mois (ou à vie)."
    elif not plans:
        error = "Choisis au moins une formule."
    elif max_redemptions.strip() and not max_redemptions.strip().isdigit():
        error = "Le nombre maximum d'utilisations doit être un nombre."
    if error:
        rows, used = _codes(db)
        return render(request, "admin/codes.html", status_code=400, rows=rows, used=used, summary=promo.summary,
                      formules=FORMULES, formules_of=promo.formules_of, error=error, form=form)
    row = PromoCode(code=code, kind="percent", percent=percent, months=0 if forever else months,
                    forever=bool(forever), paid_months=0, free_months=0, plans=",".join(plans),
                    valid_from=_date(valid_from), valid_until=_date(valid_until),
                    max_redemptions=int(max_redemptions) if max_redemptions.strip() else None,
                    once_per_customer=bool(once), new_customers_only=bool(new_only))
    db.add(row)
    audit.log(db, admin.email, "code_cree", code, detail=promo.summary(row), formules=row.plans)
    db.commit()
    return redirect("/admin/codes", "admin_ok")


@router.post("/codes/{code_id}/basculer")
def code_toggle(request: Request, code_id: int, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    row = db.get(PromoCode, code_id)
    if row is None:
        raise HTTPException(status_code=404)
    row.active = not row.active
    audit.log(db, admin.email, "code_active" if row.active else "code_desactive", row.code)
    db.commit()
    return redirect("/admin/codes", "admin_ok")


# --- Vidéos sans limite ----------------------------------------------------------------

@router.get("/videos")
def videos_page(request: Request, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    mine = db.scalars(select(Episode).where(Episode.user_id == admin.id).order_by(Episode.created_at.desc())
                      .limit(60)).all()
    return render(request, "admin/videos.html", episodes=mine, genres=GENRES, languages=STORY_LANGUAGES,
                  voices=VOICES, voice_info=VOICE_INFO, default_voice=DEFAULT_VOICE, tiers=TIERS, error=None,
                  prov=providers(db),
                  ai_ready=aivideo.available(db), ai_mode=cfg.get("ai_video_mode", db),
                  ai_cost={k: aivideo.estimate_usd(t, db) for k, t in TIERS.items()},
                  ai_scenes={k: aivideo.scene_count(t, db) for k, t in TIERS.items()},
                  clip_s=aivideo.clip_seconds(db),
                  ai_style=aivideo.STYLE_NAMES[aivideo.style(db)])


@router.post("/videos")
def videos_create(request: Request, idea: str = Form(""), genre: str = Form("mystere"), language: str = Form("fr"),
                  voice: str = Form(""), tier: str = Form("premium"), ai_video: str | None = Form(None),
                  kind: str = Form("series"), db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    idea = " ".join(idea.split())
    if not 5 <= len(idea) <= 500 or genre not in GENRES or language not in STORY_LANGUAGES or tier not in TIERS:
        return redirect("/admin/videos", "error")
    voice = voice if voice in VOICES else DEFAULT_VOICE.get(genre, "onyx")
    reservation = account.reserve(db, admin, admin_tier=tier)
    single = kind == "single"
    story = stories.new_story(db, admin, genre, language, voice, single=single)
    ep = stories.create_episode(db, admin, story, idea, reservation, final=single)
    # Pas de vraie vidéo IA pour une vidéo longue (des dizaines de plans filmés : bien trop cher)
    ep.ai_video = bool(ai_video) and aivideo.available(db) and not TIERS[tier].is_long
    db.commit()
    enqueue_episode(ep.id, priority=True, long=TIERS[tier].is_long)
    return redirect(f"/app/episode/{ep.id}")


@router.post("/videos/{episode_id}/exemple")
def toggle_example(request: Request, episode_id: int, db: Session = Depends(get_db),
                   admin: User = Depends(require_admin)):
    ep = db.get(Episode, episode_id)
    if ep is None or ep.user_id != admin.id or ep.status != "done":
        raise HTTPException(status_code=404)
    ep.is_example = not ep.is_example
    audit.log(db, admin.email, "exemple_publie" if ep.is_example else "exemple_retire", f"vidéo {ep.id}")
    db.commit()
    return redirect("/admin/videos", "admin_ok")


# --- Modération : idées refusées, signalements, messages et demandes RGPD -------------

@router.get("/moderation")
def moderation(request: Request, tab: str = "refus", db: Session = Depends(get_db),
               admin: User = Depends(require_admin)):
    tab = tab if tab in ("refus", "signalements", "messages") else "refus"
    refused = msgs = []
    if tab == "refus":
        refused = db.execute(select(ModerationEvent, User).outerjoin(User, User.id == ModerationEvent.user_id)
                             .order_by(ModerationEvent.reviewed, ModerationEvent.created_at.desc()).limit(200)).all()
    else:
        kinds = ("report",) if tab == "signalements" else ("question", "gdpr")
        msgs = db.scalars(select(ContactMessage).where(ContactMessage.kind.in_(kinds))
                          .order_by(ContactMessage.status.desc(), ContactMessage.created_at.desc()).limit(200)).all()
    return render(request, "admin/moderation.html", tab=tab, refused=refused, msgs=msgs,
                  due=lambda m: m.created_at + timedelta(days=30))


@router.post("/moderation/refus/{event_id}")
def review_refusal(request: Request, event_id: int, note: str = Form(""), db: Session = Depends(get_db),
                   admin: User = Depends(require_admin)):
    ev = db.get(ModerationEvent, event_id)
    if ev is None:
        raise HTTPException(status_code=404)
    ev.reviewed, ev.admin_note = True, note.strip()[:1000]
    audit.log(db, admin.email, "refus_verifie", f"refus {ev.id}")
    db.commit()
    return redirect("/admin/moderation?tab=refus", "admin_ok")


@router.post("/moderation/messages/{msg_id}")
def close_message(request: Request, msg_id: int, decision: str = Form(""), notify: str | None = Form(None),
                  db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    msg = db.get(ContactMessage, msg_id)
    if msg is None:
        raise HTTPException(status_code=404)
    msg.status, msg.decision, msg.decided_at = "closed", decision.strip()[:3000], utcnow()
    if msg.kind == "report" and notify and msg.decision:
        emails.send_report_decision(db, msg.email, msg.lang, msg.decision)
    audit.log(db, admin.email, "message_traite", f"{msg.kind} {msg.id}")
    db.commit()
    tab = "signalements" if msg.kind == "report" else "messages"
    return redirect(f"/admin/moderation?tab={tab}", "admin_ok")


# --- Journal -------------------------------------------------------------------------

@router.get("/journal")
def journal(request: Request, page: int = 1, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    page = max(1, page)
    rows = db.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).offset((page - 1) * 100).limit(100)).all()
    mails = db.scalars(select(OutboxEmail).order_by(OutboxEmail.created_at.desc()).limit(20)).all()
    return render(request, "admin/journal.html", rows=rows, page=page, mails=mails)


# --- Réglages ------------------------------------------------------------------------

@router.get("/reglages")
def settings_page(request: Request, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    values = {k: cfg.get(k, db) for group in SETTING_GROUPS.values() for k in group}
    secrets_view = {k: mask(cfg.get(k, db)) for k in SECRET_KEYS}
    return render(request, "admin/settings.html", values=values, secrets=secrets_view, choices=CHOICES,
                  genres=GENRES, enabled=set(values["enabled_genres"].split(",")), prov=providers(db),
                  stripe_products={t: cfg.get(f"stripe_product_{t}", db) for t in FORMULES},
                  webhook_url=get_settings().base_url.rstrip("/") + "/stripe/webhook")


def shop_price_ok(value: str) -> bool:
    """Prix d'une vidéo en euros : de 0,50 € à 1 000 €."""
    try:
        euros = float(value.strip().replace(",", "."))
    except ValueError:
        return False
    return 0.5 <= euros <= 1000


def key_problem(key: str, value: str) -> str | None:
    """Repère les erreurs de collage les plus courantes (clé publique Stripe au lieu de la secrète...)."""
    if not value:
        return None
    if key == "stripe_secret_key":
        if value.startswith("pk_"):
            return "stripe_pk"
        if not value.startswith(("sk_test_", "sk_live_", "rk_test_", "rk_live_")):
            return "stripe_bad_key"
    if key == "stripe_webhook_secret" and not value.startswith("whsec_"):
        return "stripe_bad_whsec"
    return None


@router.post("/reglages")
async def settings_save(request: Request, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    form = await request.form()
    group = form.get("group", "")
    changed = []
    if group == "cles":
        problem = key_problem("stripe_secret_key", (form.get("stripe_secret_key") or "").strip()) \
            or key_problem("stripe_webhook_secret", (form.get("stripe_webhook_secret") or "").strip())
        if problem:
            return redirect("/admin/reglages", problem)
        for key in SECRET_KEYS:
            value = (form.get(key) or "").strip()
            if form.get(f"clear_{key}"):
                cfg.set_value(db, key, "")
                changed.append(f"{key} effacée")
            elif value:
                cfg.set_value(db, key, value)
                changed.append(f"{key} changée")
    elif group in SETTING_GROUPS:
        if group == "boutique" and not all(shop_price_ok(str(form.get(k, ""))) for k in SHOP_PRICES):
            return redirect("/admin/reglages", "bad_price")
        for key in SETTING_GROUPS[group]:
            if key == "enabled_genres":
                value = ",".join(g for g in GENRES if form.get(f"genre_{g}")) or "mystere"
            elif key == "indexing_enabled":
                value = "1" if form.get(key) else "0"
            else:
                value = str(form.get(key, "")).strip()
            if key in CHOICES and value not in CHOICES[key]:
                continue
            if key in NUMBERS:
                try:
                    float(value.replace(",", "."))
                    value = value.replace(",", ".")
                except ValueError:
                    continue
            if value != cfg.get(key, db):
                cfg.set_value(db, key, value)
                changed.append(key)
    if changed:
        audit.log(db, admin.email, "reglages_modifies", group, champs=", ".join(changed))
    db.commit()
    cfg.clear_cache()
    return redirect("/admin/reglages", "saved")


@router.post("/reglages/stripe")
def stripe_init(request: Request, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    try:
        done = billing.setup_stripe(db)
    except (billing.BillingError, StripeError) as exc:
        db.rollback()
        return render(request, "app/notice.html", status_code=400, title="Stripe n'a pas pu être initialisé",
                      text=f"Message de Stripe : {getattr(exc, 'user_message', None) or exc}", back="/admin/reglages")
    audit.log(db, admin.email, "stripe_initialise", "", fait=", ".join(done) or "déjà prêt")
    db.commit()
    cfg.clear_cache()
    return redirect("/admin/reglages", "stripe_ready")


@router.post("/reglages/test-email")
def test_email(request: Request, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    emails.send_email(db, cfg.get("contact_email", db), "Test SagaStory",
                      "Cet e-mail de test prouve que l'envoi fonctionne.")
    return redirect("/admin/reglages", "test_mail")
