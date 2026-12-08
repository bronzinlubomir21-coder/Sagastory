"""Outils communs aux pages : gabarits, langue, compte connecté, CSRF et messages."""
from __future__ import annotations

import hashlib
from datetime import datetime
from functools import lru_cache, partial
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store as cfg
from .config import get_settings
from .db import get_db, utcnow
from .i18n import UI_LANG_NAMES, UI_LANGS, translate
from .icons import icon
from .models import User, UserSession
from .plans import FORMULES, LONG_FORMULES, formule_name, genre_name, plan_name, quality_label, ready_time
from .security import (CSRF_COOKIE, SESSION_COOKIE, csrf_valid, hash_ip, new_token,
                       session_lifetime, token_hash)

ROOT = Path(__file__).parent
TEMPLATES = Jinja2Templates(directory=str(ROOT / "templates"))
FLASH_COOKIE = "ss_flash"

# Fréquences d'un abonnement de la boutique
PER_INTERVAL = {"day": "par jour", "week": "par semaine", "month": "par mois"}
EACH_INTERVAL = {"day": "chaque jour", "week": "chaque semaine", "month": "chaque mois"}

# Messages affichés après une action (la clé voyage dans un petit cookie).
FLASH = {
    "saved": "C'est enregistré.",
    "verify_sent": "Un e-mail de confirmation vient de partir. Pense à regarder dans les courriers indésirables.",
    "email_verified": "Ton adresse e-mail est confirmée. Tu peux créer ta première histoire !",
    "logged_out": "Tu es déconnecté.",
    "password_changed": "Ton mot de passe est changé.",
    "reset_sent": "Si un compte existe avec cette adresse, un e-mail vient de partir.",
    "video_deleted": "La vidéo est supprimée.",
    "story_deleted": "L'histoire est supprimée.",
    "shared": "Le projet est partagé. La personne a été prévenue par e-mail.",
    "share_stopped": "Le partage est arrêté.",
    "share_hidden": "Le projet partagé est retiré de ta liste.",
    "voice_ready": "Ta voix est prête ! Choisis « Ma voix » en créant une histoire.",
    "voice_deleted": "Ta voix et tes enregistrements sont supprimés.",
    "voice_consent": "Coche la case d'accord pour créer ta voix.",
    "voice_missing": "Il manque des phrases : enregistre-les toutes avant de terminer.",
    "account_deleted": "Ton compte et toutes tes données sont supprimés.",
    "deletion_sent": "Si un compte existe avec cette adresse, un e-mail de confirmation vient de partir.",
    "message_sent": "Message envoyé. Nous te répondons par e-mail.",
    "cancelled": "Ton abonnement est arrêté : plus aucun prélèvement. Tes crédits restent utilisables. "
                 "Un e-mail de confirmation est parti.",
    "payment_ok": "Merci ! Ton paiement est validé : tes vidéos sont ajoutées à tes crédits.",
    "donation_ok": "Merci beaucoup pour ton don ! Un e-mail de remerciement est parti.",
    "lang_changed": "Langue changée.",
    "email_change_sent": "Un e-mail de confirmation est parti vers ta nouvelle adresse.",
    "email_changed": "Ton adresse e-mail est changée.",
    "link_invalid": "Ce lien n'est plus valable. Demande-en un nouveau.",
    "error": "Une erreur est survenue. Réessaie dans un instant.",
    "too_many": "Trop d'essais. Attends quelques minutes puis réessaie.",
    "admin_ok": "Action enregistrée.",
    "twofa_on": "La double vérification est activée.",
    "test_mail": "E-mail de test envoyé (ou noté dans le journal si le SMTP n'est pas réglé).",
    "stripe_ready": "Stripe est prêt : produits de la boutique et webhook créés.",
    "stripe_pk": "Ce n'est pas la bonne clé : celle qui commence par pk_ est la clé publique. "
                 "Dans Stripe ▸ Développeurs ▸ Clés API, touche « Révéler la clé secrète » et colle "
                 "celle qui commence par sk_test_ (en mode test) ou sk_live_ (en réel).",
    "stripe_bad_key": "Clé Stripe refusée : la clé secrète commence par sk_test_ (mode test) ou sk_live_ (réel).",
    "stripe_bad_whsec": "Le secret du webhook commence par whsec_. Le plus simple : laisse ce champ vide "
                        "et clique sur « Initialiser Stripe », il se remplit tout seul.",
    "bad_price": "Prix refusé : chaque prix d'une vidéo doit être entre 0,50 € et 1 000 €. Rien n'a été changé.",
}
FLASH_ERRORS = {"voice_consent", "voice_missing", "link_invalid", "error", "too_many", "stripe_pk", "stripe_bad_key",
                "stripe_bad_whsec", "bad_price"}

MONTHS = {
    "fr": ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre",
           "octobre", "novembre", "décembre"],
    "en": ["January", "February", "March", "April", "May", "June", "July", "August", "September",
           "October", "November", "December"],
}


class LoginRequired(Exception):
    pass


class TwoFactorRequired(Exception):
    pass


# --- Mise en forme ---------------------------------------------------------------

def fmt_eur(cents: int | None, lang: str) -> str:
    cents = cents or 0
    euros, rest = divmod(abs(cents), 100)
    sign = "-" if cents < 0 else ""
    if lang == "fr":
        return f"{sign}{euros},{rest:02d} €" if rest else f"{sign}{euros} €"
    return f"{sign}€{euros}.{rest:02d}" if rest else f"{sign}€{euros}"


def fmt_micros(micros: int | None, lang: str) -> str:
    value = (micros or 0) / 1_000_000
    text = f"{value:,.2f}"
    if lang == "fr":
        return text.replace(",", " ").replace(".", ",") + " €"
    return "€" + text


def fmt_date(dt: datetime | None, lang: str, with_time: bool = False) -> str:
    if not dt:
        return ""
    month = MONTHS.get(lang, MONTHS["en"])[dt.month - 1]
    text = f"{dt.day} {month} {dt.year}" if lang == "fr" else f"{month} {dt.day}, {dt.year}"
    if with_time:
        text += f" {dt:%H:%M}" + (" UTC" if lang == "en" else " (UTC)")
    return text


def fmt_size(n: int | None) -> str:
    n = n or 0
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f} Mo"
    return f"{max(1, n // 1000)} ko"


@lru_cache
def _static_version(path: str) -> str:
    file = ROOT / "static" / path
    try:
        return hashlib.sha256(file.read_bytes()).hexdigest()[:10]
    except OSError:
        return "0"


def static_url(path: str) -> str:
    return f"/static/{path}?v={_static_version(path)}"


# --- Requêtes --------------------------------------------------------------------

def client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


def safe_next(url: str | None, default: str = "/app") -> str:
    """N'accepte qu'un chemin interne (pas de redirection vers un autre site)."""
    if not url or not url.startswith("/") or url.startswith("//") or "\\" in url:
        return default
    return url


def cookie_secure() -> bool:
    s = get_settings()
    return s.cookie_secure or s.is_production


def redirect(url: str, flash: str | None = None, status: int = 303) -> RedirectResponse:
    resp = RedirectResponse(url, status_code=status)
    if flash:
        resp.set_cookie(FLASH_COOKIE, flash, max_age=120, httponly=True, samesite="lax",
                        secure=cookie_secure())
    return resp


def lang_path(path: str, lang: str) -> str:
    """Même page dans une autre langue (/fr/tarifs -> /en/tarifs)."""
    parts = path.split("/")
    if len(parts) > 1 and parts[1] in UI_LANGS:
        parts[1] = lang
        return "/".join(parts)
    return f"/langue/{lang}?next={quote(path)}"


def render(request: Request, name: str, status_code: int = 200, **ctx):
    lang = request.state.lang
    flash_key = request.cookies.get(FLASH_COOKIE)
    flash = translate(lang, FLASH[flash_key]) if flash_key in FLASH else None
    base = {
        "lang": lang,
        "_": partial(translate, lang),
        "user": getattr(request.state, "user", None),
        "csrf": request.state.csrf,
        "flash": flash,
        "flash_error": flash_key in FLASH_ERRORS,
        "plan_name": lambda key: plan_name(key, lang),
        "formule_name": lambda key: formule_name(key, lang),
        "all_formules": FORMULES,
        "long_formules": LONG_FORMULES,
        "quality_of": quality_label,
        "ready_time": ready_time,
        "per": lambda interval: translate(lang, PER_INTERVAL.get(interval, "")),
        "each": lambda interval: translate(lang, EACH_INTERVAL.get(interval, "")),
        "genre_name": lambda key: genre_name(key, lang),
        "eur": lambda cents: fmt_eur(cents, lang),
        "micros": lambda m: fmt_micros(m, lang),
        "date": lambda dt, with_time=False: fmt_date(dt, lang, with_time),
        "size": fmt_size,
        "lang_path": lambda other: lang_path(request.url.path, other),
        "ui_langs": UI_LANG_NAMES,
        "static": static_url,
        "icon": icon,
        "base_url": get_settings().base_url,
        "contact_email": cfg.get("contact_email"),
        "path": request.url.path,
        "now": utcnow(),
    }
    base.update(ctx)
    resp = TEMPLATES.TemplateResponse(request, name, base, status_code=status_code)
    if flash_key:
        resp.delete_cookie(FLASH_COOKIE)
    return resp


# --- Sessions et comptes ---------------------------------------------------------

def start_session(db: Session, request: Request, response, user: User, twofa_ok: bool = False) -> None:
    token = new_token()
    lifetime = session_lifetime(user.is_admin)
    db.add(UserSession(token_hash=token_hash(token), user_id=user.id, expires_at=utcnow() + lifetime,
                       twofa_ok=twofa_ok, ip_hash=hash_ip(client_ip(request))))
    user.last_login_at = utcnow()
    user.inactivity_warned_at = None
    db.commit()
    response.set_cookie(SESSION_COOKIE, token, max_age=int(lifetime.total_seconds()), httponly=True,
                        samesite="lax", secure=cookie_secure())


def end_session(db: Session, request: Request, response) -> None:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        sess = db.scalar(select(UserSession).where(UserSession.token_hash == token_hash(token)))
        if sess:
            db.delete(sess)
            db.commit()
    response.delete_cookie(SESSION_COOKIE)


def _load(request: Request, db: Session) -> tuple[User | None, UserSession | None]:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None, None
    sess = db.scalar(select(UserSession).where(UserSession.token_hash == token_hash(token)))
    now = utcnow()
    if sess is None or sess.expires_at <= now:
        return None, None
    user = db.get(User, sess.user_id)
    if user is None:
        return None, None
    if user.sessions_valid_after and sess.created_at < user.sessions_valid_after:
        return None, None
    if (now - sess.last_seen_at).total_seconds() > 300:
        sess.last_seen_at = now
        db.commit()
    return user, sess


def optional_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    if not hasattr(request.state, "user"):
        user, sess = _load(request, db)
        request.state.user, request.state.session = user, sess
        prefix = request.url.path.split("/")[1]
        if user is not None and prefix not in UI_LANGS and user.lang in UI_LANGS:
            request.state.lang = user.lang  # l'espace client suit la langue du compte
    return request.state.user


def require_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = optional_user(request, db)
    if user is None:
        raise LoginRequired()
    if user.status == "suspended":
        raise HTTPException(status_code=403, detail="suspended")
    if user.is_admin and not request.state.session.twofa_ok:
        raise TwoFactorRequired()
    return user


def require_admin(request: Request, db: Session = Depends(get_db)) -> User:
    user = optional_user(request, db)
    if user is None:
        raise LoginRequired()
    if not user.is_admin:
        raise HTTPException(status_code=404)
    if not request.state.session.twofa_ok:
        raise TwoFactorRequired()
    return user


async def csrf_guard(request: Request) -> None:
    """Refuse tout envoi de formulaire qui ne vient pas d'une page du site."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    token = request.headers.get("x-csrf-token")
    if not token:
        form = await request.form()
        token = form.get("csrf")
    if not csrf_valid(request.cookies.get(CSRF_COOKIE), token if isinstance(token, str) else None):
        raise HTTPException(status_code=403, detail="csrf")
