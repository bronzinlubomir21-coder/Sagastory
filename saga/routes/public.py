"""Pages publiques : accueil, exemples, tarifs, partenaires, aide, contact, pages légales."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import ratelimit
from .. import settings_store as cfg
from ..config import get_settings
from ..db import get_db
from ..emails import send_email
from ..i18n import UI_LANGS
from ..models import ContactMessage, Episode, User
from ..plans import FORMULES, INTERVALS, MAX_CREDITS_PER_ORDER, PAID_STORAGE, PLANS, TIERS
from ..security import hash_ip
from ..services import shop, stories
from ..web import client_ip, csrf_guard, optional_user, redirect, render
from .auth import EMAIL_RE, check_lang

router = APIRouter(dependencies=[Depends(csrf_guard)])

LEGAL = {"mentions-legales": "mentions", "cgu": "cgu", "cgv": "cgv", "confidentialite": "privacy",
         "cookies": "cookies"}
PUBLIC_PAGES = ["", "exemples", "tarifs", "partenaires", "aide", "contact", "suppression-compte",
                *LEGAL.keys()]
CONTACT_KINDS = ("question", "report", "gdpr")
LEGAL_FIELDS = ("legal_editor", "legal_address", "legal_registration", "legal_vat", "legal_phone",
                "legal_director", "legal_host", "legal_mediator_name", "legal_mediator_url",
                "legal_ai_providers", "legal_email_provider", "contact_email", "min_age")


def examples(db: Session, limit: int = 6) -> list[Episode]:
    return list(db.scalars(select(Episode).where(Episode.is_example.is_(True), Episode.status == "done")
                           .order_by(Episode.finished_at.desc()).limit(limit)).all())


@router.get("/")
def root(request: Request):
    return redirect(f"/{request.state.lang}/", status=302)


@router.get("/sante")
def health():
    return PlainTextResponse("ok")


# --- Application web (écran d'accueil) ------------------------------------------------
# Ajouté à l'écran d'accueil, le site s'ouvre en plein écran comme une vraie app,
# sans barre de navigateur (display: standalone).

IMG = Path(__file__).resolve().parent.parent / "static" / "img"


@router.get("/manifest.webmanifest")
def manifest(request: Request):
    from ..web import static_url
    lang = request.state.lang
    body = {
        "id": "/app",
        "name": "SagaStory",
        "short_name": "SagaStory",
        "description": "Ton idée en une phrase. Une série en épisodes." if lang == "fr"
        else "Your idea in one sentence. A series in episodes.",
        "lang": lang,
        "start_url": "/app",
        "scope": "/",
        "display": "standalone",
        "display_override": ["standalone"],
        "orientation": "portrait",
        "background_color": "#0d1016",
        "theme_color": "#0d1016",
        "icons": [
            {"src": static_url("img/icon-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": static_url("img/icon-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": static_url("img/icon-maskable-512.png"), "sizes": "512x512", "type": "image/png",
             "purpose": "maskable"},
        ],
    }
    import json
    return Response(json.dumps(body, ensure_ascii=False), media_type="application/manifest+json",
                    headers={"Cache-Control": "public, max-age=3600"})


@router.get("/apple-touch-icon.png")
@router.get("/apple-touch-icon-precomposed.png")
def apple_touch_icon():
    return FileResponse(IMG / "apple-touch-icon.png", media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


@router.get("/robots.txt")
def robots():
    if not cfg.get_bool("indexing_enabled"):
        return PlainTextResponse("User-agent: *\nDisallow: /\n")
    base = get_settings().base_url.rstrip("/")
    return PlainTextResponse("User-agent: *\nDisallow: /app\nDisallow: /admin\nDisallow: /setup\n"
                             f"Sitemap: {base}/sitemap.xml\n")


@router.get("/sitemap.xml")
def sitemap():
    base = get_settings().base_url.rstrip("/")
    urls = "".join(f"<url><loc>{base}/{lang}/{page}</loc></url>" for lang in UI_LANGS for page in PUBLIC_PAGES)
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/'
                    f'sitemap/0.9">{urls}</urlset>', media_type="application/xml")


@router.get("/exemple/{episode_id}.mp4")
def example_video(episode_id: int, db: Session = Depends(get_db)):
    return FileResponse(_example_file(db, episode_id, "video"), media_type="video/mp4",
                        headers={"Cache-Control": "public, max-age=86400"})


@router.get("/exemple/{episode_id}.jpg")
def example_thumb(episode_id: int, db: Session = Depends(get_db)):
    return FileResponse(_example_file(db, episode_id, "thumb"), media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})


def _example_file(db: Session, episode_id: int, kind: str) -> Path:
    ep = db.get(Episode, episode_id)
    if ep is None or not ep.is_example or ep.status != "done":
        raise HTTPException(status_code=404)
    rel = ep.video_path if kind == "video" else ep.thumb_path
    root = stories.media_root()
    path = (root / (rel or "")).resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(status_code=404)
    return path


@router.get("/{lang}")
@router.get("/{lang}/")
def home(request: Request, lang: str, db: Session = Depends(get_db), user: User | None = Depends(optional_user)):
    check_lang(lang)
    return render(request, "public/home.html", examples=examples(db, 3), formules=FORMULES, tiers=TIERS,
                  prices=shop.prices(db))


@router.get("/{lang}/exemples")
def examples_page(request: Request, lang: str, db: Session = Depends(get_db),
                  user: User | None = Depends(optional_user)):
    check_lang(lang)
    return render(request, "public/examples.html", examples=examples(db, 24))


@router.get("/{lang}/tarifs")
def pricing(request: Request, lang: str, db: Session = Depends(get_db), user: User | None = Depends(optional_user)):
    check_lang(lang)
    return render(request, "public/pricing.html", formules=FORMULES, tiers=TIERS, prices=shop.prices(db),
                  intervals=INTERVALS, max_qty=MAX_CREDITS_PER_ORDER, free=PLANS["free"], storage=PAID_STORAGE)


@router.get("/{lang}/partenaires")
def partners(request: Request, lang: str, user: User | None = Depends(optional_user)):
    check_lang(lang)
    return render(request, "public/partners.html")


@router.get("/{lang}/aide")
def help_page(request: Request, lang: str, user: User | None = Depends(optional_user)):
    check_lang(lang)
    return render(request, "public/help.html", tiers=TIERS, storage=PAID_STORAGE)


@router.get("/{lang}/contact")
def contact_form(request: Request, lang: str, kind: str = "question", ref: str = "",
                 user: User | None = Depends(optional_user)):
    check_lang(lang)
    return render(request, "public/contact.html", kind=kind if kind in CONTACT_KINDS else "question",
                  reference=ref[:500], email=user.email if user else "", message="", errors={})


@router.post("/{lang}/contact")
def contact(request: Request, lang: str, kind: str = Form("question"), email: str = Form(""),
            message: str = Form(""), reference: str = Form(""), good_faith: str | None = Form(None),
            website: str = Form(""), db: Session = Depends(get_db), user: User | None = Depends(optional_user)):
    check_lang(lang)
    kind = kind if kind in CONTACT_KINDS else "question"
    email = email.strip().lower()
    message = message.strip()
    reference = reference.strip()[:500]
    errors: dict[str, str] = {}
    if not EMAIL_RE.match(email) or len(email) > 255:
        errors["email"] = "Adresse e-mail invalide."
    if not 10 <= len(message) <= 5000:
        errors["message"] = "Écris un message de 10 à 5 000 caractères."
    if kind == "report" and not reference:
        errors["reference"] = "Indique où se trouve le contenu (lien, titre ou numéro)."
    if kind == "report" and not good_faith:
        errors["good_faith"] = "Coche la case de bonne foi pour envoyer un signalement."
    if not errors and not ratelimit.hit(f"contact:{hash_ip(client_ip(request))}", 5, 3600):
        errors["message"] = "Trop de messages envoyés. Réessaie dans une heure."
    if errors:
        return render(request, "public/contact.html", status_code=400, kind=kind, reference=reference,
                      email=email, message=message, errors=errors)
    if website:  # case piège invisible : remplie seulement par les robots
        return redirect(f"/{lang}/contact", "message_sent")
    row = ContactMessage(kind=kind, email=email, message=message, reference=reference, lang=lang)
    db.add(row)
    db.commit()
    label = {"question": "Question", "report": "Signalement de contenu", "gdpr": "Demande RGPD"}[kind]
    account_line = f"Compte connecté : {user.customer_no}\n" if user else "Envoyé sans être connecté\n"
    body = (f"{label} n°{row.id}\nDe : {email}\n{account_line}"
            + (f"Contenu signalé : {reference}\n" if reference else "")
            + f"\n{message}\n\nÀ traiter dans l'espace admin : Modération.")
    if kind == "gdpr":
        body += "\nDélai légal de réponse : 1 mois."
    send_email(db, cfg.get("contact_email", db), f"[SagaStory] {label} n°{row.id}", body)
    return redirect(f"/{lang}/contact", "message_sent")


@router.get("/{lang}/{page}")
def legal(request: Request, lang: str, page: str, db: Session = Depends(get_db),
          user: User | None = Depends(optional_user)):
    check_lang(lang)
    if page not in LEGAL:
        raise HTTPException(status_code=404)
    info = {key: cfg.get(key, db) for key in LEGAL_FIELDS}
    return render(request, f"legal/{lang}/{LEGAL[page]}.html", info=info, tiers=TIERS, prices=shop.prices(db),
                  free=PLANS["free"], storage=PAID_STORAGE)
