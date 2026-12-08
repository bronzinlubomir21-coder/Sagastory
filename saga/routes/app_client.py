"""Espace client : mes histoires, nouvelle histoire, épisodes, suites, compte."""
from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import audit, emails, ratelimit
from .. import settings_store as cfg
from ..config import get_settings
from ..db import get_db, utcnow
from ..i18n import UI_LANGS, translate
from ..models import Episode, Story, User, UserSession
from ..pipeline import cast, clone
from ..pipeline.providers import pipeline_ready
from ..pipeline.queue import enqueue_episode
from ..plans import (DEFAULT_VOICE, GENRES, STORY_LANGUAGES, TIERS, VOICE_INFO, VOICE_SAMPLE, VOICES,
                     formule_name, plan_name, quality_label)
from ..security import LANG_COOKIE, hash_password, password_problem, verify_password
from ..services import account, billing, company, deletion, myvoice, profile, sharing, stories, tokens
from ..web import cookie_secure, csrf_guard, redirect, render, require_user, start_session
from .auth import EMAIL_RE, PASSWORD_ERRORS

router = APIRouter(prefix="/app", dependencies=[Depends(csrf_guard)])

MAX_IN_PROGRESS = 2
STATUS_LABELS = {
    "queued": "En attente…",
    "writing": "Écriture de l'histoire…",
    "images": "Création des images…",
    "voice": "Enregistrement de la voix…",
    "rendering": "Montage de la vidéo…",
    "filming": "Tournage des scènes par l'IA…",
    "done": "Ta vidéo est prête !",
    "failed": "La fabrication a échoué.",
    "refused": "Cette idée ne peut pas devenir une vidéo.",
}


def enabled_genres(db: Session) -> list[str]:
    wanted = [g.strip() for g in cfg.get("enabled_genres", db).split(",")]
    return [g for g in GENRES if g in wanted] or ["mystere"]


def own_episode(db: Session, user: User, episode_id: int) -> Episode:
    ep = db.get(Episode, episode_id)
    if ep is None or ep.user_id != user.id:
        raise HTTPException(status_code=404)
    return ep


def own_story(db: Session, user: User, story_id: int) -> Story:
    story = db.get(Story, story_id)
    if story is None or story.user_id != user.id:
        raise HTTPException(status_code=404)
    return story


def visible_episode(db: Session, user: User, episode_id: int) -> Episode:
    """Une vidéo à soi, ou d'un projet partagé avec soi (lecture et téléchargement seulement)."""
    ep = db.get(Episode, episode_id)
    if ep is None or not (ep.user_id == user.id or sharing.can_view(db, user, ep.story)):
        raise HTTPException(status_code=404)
    return ep


def owner_name(lang: str, owner: User) -> str:
    """Qui partage : « L'équipe SagaStory » pour l'admin (jamais son adresse), le nom du partenaire sinon."""
    return translate(lang, "L'équipe SagaStory") if owner.is_admin else sharing.person(owner)


def quota_view(db: Session, user: User) -> dict:
    plan = account.effective_plan(user)
    stored = account.stored_episodes(db, user)
    credits = account.credits_by_tier(db, user)
    return {
        "plan": plan,
        "remaining": account.remaining_plan_videos(db, user),
        "credits": credits,
        "packs": sum(credits.values()),
        "stored": len(stored),
        "limit": account.storage_limit(user),
        "full": account.storage_full(db, user),
        "sub": account.has_credit_sub(user),
        "unlimited": account.unlimited_tier(user),
    }


def can_start(db: Session, user: User) -> str | None:
    """Raison qui empêche de lancer une vidéo, ou None."""
    if not user.email_verified_at:
        return "Confirme d'abord ton adresse e-mail : le lien est dans ta boîte de réception."
    if not user.is_admin and not pipeline_ready(db):
        return "Le service ouvre très bientôt : la fabrication des vidéos n'est pas encore activée."
    busy = db.scalar(select(func.count(Episode.id)).where(
        Episode.user_id == user.id, Episode.status.in_(("queued", "writing", "images", "voice", "rendering"))))
    if not user.is_admin and busy >= MAX_IN_PROGRESS:
        return "Une vidéo est déjà en fabrication : attends qu'elle soit prête."
    if not ratelimit.hit(f"create:{user.id}", 30, 3600):
        return "Trop de demandes en peu de temps. Attends quelques minutes."
    return None


def launch(db: Session, user: User, story: Story, prompt: str, reservation: account.Reservation,
           final: bool = False) -> Episode:
    ep = stories.create_episode(db, user, story, prompt, reservation, final=final)
    db.commit()
    # Fabrication prioritaire : forfait qui la donne, ou vidéo de la formule Pro (crédit ou création illimitée)
    priority = account.effective_plan(user).priority or (reservation.source in account.PAID_SOURCES
                                                         and reservation.tier == "premium")
    enqueue_episode(ep.id, priority=priority, long=TIERS[reservation.tier].is_long)
    return ep


def voice_allowed(user: User, reservation: account.Reservation | None = None) -> bool:
    """Choix de la voix : avec un forfait qui le permet, ou pour une vidéo payée avec un crédit
    (ou faite avec la création illimitée)."""
    if account.effective_plan(user).voice_choice:
        return True
    return reservation is not None and reservation.source in account.PAID_SOURCES


def use_options(db: Session, user: User, lang: str, prefer: str | None = None) -> tuple[list[dict], str]:
    """Choix proposés au client pour payer la vidéo, et celui coché par défaut."""
    plan = account.effective_plan(user)
    options = account.choices(db, user)
    picked = account.default_choice(options, prefer)

    def left(n: int | None, feminine: bool) -> str:
        if n is None:
            return "∞"
        if feminine:
            return translate(lang, "{n} restante", n=n) if n == 1 else translate(lang, "{n} restantes", n=n)
        return translate(lang, "{n} restant", n=n) if n == 1 else translate(lang, "{n} restants", n=n)

    out = []
    for c in options:
        tier = TIERS[c.tier]
        quality = quality_label(c.tier)
        if c.is_unlimited and tier.is_long:
            label = translate(lang, "Création illimitée {f} · {q}, {m} min", f=formule_name(c.tier, lang),
                              q=quality, m=tier.max_seconds // 60)
            count = "∞"
        elif c.is_unlimited:
            label = translate(lang, "Création illimitée {f} · {q}, {s} s", f=formule_name(c.tier, lang),
                              q=quality, s=tier.max_seconds)
            count = "∞"
        elif c.is_credit and tier.is_long:
            label = translate(lang, "Crédit {f} · {q}, {m} min", f=formule_name(c.key, lang), q=quality,
                              m=tier.max_seconds // 60)
            count = left(c.count, False)
        elif c.is_credit:
            label = translate(lang, "Crédit {f} · {q}, {s} s", f=formule_name(c.key, lang), q=quality,
                              s=tier.max_seconds)
            count = left(c.count, False)
        elif plan.key == "free":
            label = translate(lang, "Vidéo gratuite du mois · {q}, {s} s, avec filigrane", q=quality,
                              s=tier.max_seconds)
            count = left(c.count, True)
        else:
            label = translate(lang, "Vidéo de ton forfait {plan} · {q}, {s} s", plan=plan_name(plan.key, lang),
                              q=quality, s=tier.max_seconds)
            count = left(c.count, True)
        out.append({"key": c.key, "label": label, "count": count, "tier": c.tier})
    return out, (picked.key if picked else "")


# --- Mes histoires -----------------------------------------------------------------

@router.get("")
def home(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    rows = db.scalars(select(Story).where(Story.user_id == user.id).order_by(Story.updated_at.desc())).all()
    partner = billing.active_partner(db, user)
    lang = request.state.lang
    shared_out = {s.id: [owner_name(lang, r.user) for r in sharing.shares_of(db, s)] for s in rows if s.shares}
    received = sharing.received(db, user)
    return render(request, "app/home.html", stories=[s for s in rows if s.episodes], q=quota_view(db, user),
                  partner=partner, ready=user.is_admin or pipeline_ready(db), shared_out=shared_out,
                  received=received, from_names={s.id: owner_name(lang, s.user) for s in received})


# --- Extraits de voix -------------------------------------------------------------

def voice_sample_path(voice: str, lang: str) -> Path:
    model = re.sub(r"[^a-z0-9.-]", "-", cfg.get("voice_model_standard").lower())[:60]
    return Path(get_settings().data_dir).resolve() / "voice-samples" / f"{model}-{voice}-{lang}.mp3"


@router.get("/voix/{voice}/{lang}.mp3")
def voice_sample(request: Request, voice: str, lang: str, db: Session = Depends(get_db),
                 user: User = Depends(require_user)):
    """Court extrait d'une voix, pour la choisir. Fabriqué une seule fois, puis gardé sur le serveur."""
    if voice not in VOICES or lang not in STORY_LANGUAGES:
        raise HTTPException(status_code=404)
    lang = lang if lang in VOICE_SAMPLE else "en"
    path = voice_sample_path(voice, lang)
    if not path.exists():
        from ..pipeline import costs, voice as tts
        from ..pipeline.providers import providers
        key = cfg.get("openai_api_key", db)
        if providers(db)["voice"] != "openai" or not key:
            raise HTTPException(status_code=404)
        if not ratelimit.hit(f"voice-sample:{user.id}", 30, 3600):
            raise HTTPException(status_code=429)
        path.parent.mkdir(parents=True, exist_ok=True)
        text = VOICE_SAMPLE[lang].format(name=voice.capitalize())
        tmp = path.with_suffix(f".{user.id}.tmp")
        try:
            usd = tts.openai_voice(text, voice, "mystere", TIERS["standard"], tmp, key)
        except tts.VoiceError:
            tmp.unlink(missing_ok=True)
            raise HTTPException(status_code=503) from None
        tmp.replace(path)
        costs.record(db, provider="openai", kind="voice", usd=usd, detail=f"extrait {voice}", user_id=user.id)
        db.commit()
    return FileResponse(path, media_type="audio/mpeg", headers={"Cache-Control": "private, max-age=86400"})


# --- Nouvelle histoire -------------------------------------------------------------

def _new_form(request: Request, db: Session, user: User, error: str | None = None, status: int = 200, **values):
    plan = account.effective_plan(user)
    uses, use_default = use_options(db, user, request.state.lang)
    credits = any(u["key"] != "plan" for u in uses)  # crédit ou création illimitée : voix au choix
    with_free = any(u["key"] == "plan" for u in uses)
    return render(request, "app/new.html", status_code=status, error=error, q=quota_view(db, user),
                  genres=enabled_genres(db), languages=STORY_LANGUAGES, voices=VOICES, voice_info=VOICE_INFO,
                  default_voice=DEFAULT_VOICE, uses=uses, use=values.get("use") or use_default,
                  no_video=not uses and not user.is_admin,
                  voice_choice=plan.voice_choice or credits,
                  voice_credit_only=credits and with_free and not plan.voice_choice,
                  tier=TIERS[plan.tier], blocked=can_start_preview(db, user),
                  idea=values.get("idea", ""), genre=values.get("genre", ""),
                  language=values.get("language", user.lang), voice=values.get("voice", ""),
                  kind=values.get("kind", "series"), own_ready=myvoice.ready(db, user),
                  own_allowed=myvoice.allowed(db, user), own_voice=values.get("own_voice", ""))


def can_start_preview(db: Session, user: User) -> str | None:
    if not user.email_verified_at:
        return "Confirme d'abord ton adresse e-mail : le lien est dans ta boîte de réception."
    if not user.is_admin and not pipeline_ready(db):
        return "Le service ouvre très bientôt : la fabrication des vidéos n'est pas encore activée."
    return None


@router.get("/nouvelle")
def new_story_form(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    return _new_form(request, db, user)


@router.post("/nouvelle")
def new_story(request: Request, idea: str = Form(""), genre: str = Form(""), language: str = Form(""),
              voice: str = Form(""), kind: str = Form("series"), own_voice: str = Form(""), use: str = Form(""),
              db: Session = Depends(get_db), user: User = Depends(require_user)):
    idea = " ".join(idea.split())
    single = kind == "single"  # vidéo seule : une histoire complète, avec sa fin
    values = {"idea": idea, "genre": genre, "language": language, "voice": voice,
              "kind": "single" if single else "series", "own_voice": own_voice, "use": use}
    genres = enabled_genres(db)
    if genre not in genres:
        genre = genres[0]
    if language not in STORY_LANGUAGES:
        language = user.lang
    if voice not in VOICES:
        voice = ""
    if own_voice in myvoice.OWN_VOICES:
        if not myvoice.ready(db, user):
            own_voice = ""
        elif not clone.supports(language):
            return _new_form(request, db, user, "Ta voix ne sait pas encore parler cette langue : choisis une "
                                                "autre langue ou une autre voix.", 400, **values)
        else:
            voice = own_voice  # ma voix (narrateur) ou ma voix pour tout le monde
    if len(idea) < 5:
        return _new_form(request, db, user, "Décris ton idée en une phrase (au moins 5 caractères).", 400, **values)
    if len(idea) > 500:
        return _new_form(request, db, user, "Ton idée est trop longue : 500 caractères au plus.", 400, **values)
    reason = can_start(db, user)
    if reason:
        return _new_form(request, db, user, reason, 400, **values)
    if account.storage_full(db, user):
        return redirect("/app/espace-plein")
    reservation = account.reserve(db, user, use=use or None)
    if reservation is None:
        if use and account.choices(db, user):
            return _new_form(request, db, user, "Ce choix n'est plus disponible : choisis une autre façon de "
                                                "payer la vidéo.", 409, **{**values, "use": ""})
        return _new_form(request, db, user, "Tu n'as plus de vidéo disponible. Ajoute des vidéos dans la "
                                            "Boutique : tu choisis la formule et le nombre.", 402, **values)
    if voice in VOICES and not voice_allowed(user, reservation):
        voice = ""  # la vidéo gratuite garde la voix prévue pour le genre
    story = stories.new_story(db, user, genre, language, voice or DEFAULT_VOICE.get(genre, "onyx"), single=single)
    ep = launch(db, user, story, idea, reservation, final=single)
    return redirect(f"/app/episode/{ep.id}")


# --- Épisode : suivi, lecture, suites ------------------------------------------------

@router.get("/episode/{episode_id}")
def episode_page(request: Request, episode_id: int, db: Session = Depends(get_db),
                 user: User = Depends(require_user)):
    found = db.get(Episode, episode_id)
    if found is not None and found.user_id != user.id and sharing.can_view(db, user, found.story):
        return redirect(f"/app/partage/{found.story_id}?ep={found.id}")  # projet partagé avec moi
    ep = own_episode(db, user, episode_id)
    story = ep.story
    latest_done = max((e.number for e in story.episodes if e.status == "done"), default=0)
    busy = any(e.in_progress for e in story.episodes)
    uses, use_default = use_options(db, user, request.state.lang, prefer=ep.tier)
    return render(request, "app/episode.html", ep=ep, story=story, sequels=stories.sequels(ep),
                  uses=uses, use_default=use_default, no_video=not uses and not user.is_admin,
                  can_continue=(ep.status == "done" and ep.number == latest_done and not busy
                                and not stories.finished(story)),
                  q=quota_view(db, user), label=STATUS_LABELS.get(_stage(ep), ""),
                  share=_share_box(request, db, user, story), voices=cast.label(cast.load(story.voice_cast)))


def _share_box(request: Request, db: Session, user: User, story: Story) -> dict | None:
    """Bloc « Partager ce projet » : pour l'admin (avec ses partenaires) et pour un partenaire (avec l'admin)."""
    if not sharing.can_share(db, user):
        return None
    lang = request.state.lang
    current = sharing.shares_of(db, story)
    taken = {r.user_id for r in current}
    choices = [u for u in sharing.targets(db, user) if u.id not in taken]
    return {"admin": user.is_admin,
            "current": [{"id": r.id, "name": owner_name(lang, r.user)} for r in current],
            "choices": [{"id": u.id, "name": sharing.person(u)} for u in choices]}


def _stage(ep) -> str:
    """Avec la vraie vidéo IA, l'étape « images » est le tournage des plans."""
    return "filming" if ep.status == "images" and ep.ai_video else ep.status


@router.get("/episode/{episode_id}/etat")
def episode_state(request: Request, episode_id: int, db: Session = Depends(get_db),
                  user: User = Depends(require_user)):
    ep = own_episode(db, user, episode_id)
    return JSONResponse({"status": ep.status, "progress": ep.progress,
                         "label": translate(request.state.lang, STATUS_LABELS.get(_stage(ep), ""))},
                        headers={"Cache-Control": "no-store"})


@router.post("/episode/{episode_id}/suite")
def continue_story(request: Request, episode_id: int, choice: int = Form(-1), end: str | None = Form(None),
                   wish: str = Form(""), use: str = Form(""), db: Session = Depends(get_db),
                   user: User = Depends(require_user)):
    """Fabrique la suite choisie. Avec « end » : l'épisode final, qui termine l'histoire
    (dans la direction de la suite choisie, ou selon l'envie écrite par l'auteur)."""
    ep = own_episode(db, user, episode_id)
    options = stories.sequels(ep)
    story = ep.story
    final = bool(end)
    latest_done = max((e.number for e in story.episodes if e.status == "done"), default=0)
    valid = 0 <= choice < len(options) or (final and choice == -1)
    if ep.status != "done" or ep.number != latest_done or not valid or stories.finished(story):
        return redirect(f"/app/episode/{ep.id}")
    if any(e.in_progress for e in story.episodes):
        return redirect(f"/app/episode/{ep.id}")
    reason = can_start(db, user)
    if reason:
        return render(request, "app/notice.html", status_code=400, title="Pas tout de suite", text=reason,
                      back=f"/app/episode/{ep.id}")
    if account.storage_full(db, user):
        return redirect(f"/app/espace-plein?suite={ep.id}")
    reservation = account.reserve(db, user, use=use or None, prefer=ep.tier)
    if reservation is None and use:
        reservation = account.reserve(db, user, prefer=ep.tier)  # choix plus disponible : le choix par défaut
    if reservation is None:
        return render(request, "app/notice.html", status_code=402, title="Plus de vidéo disponible",
                      text="Chaque épisode compte pour 1 vidéo. Ajoute des vidéos dans la Boutique : tu choisis "
                           "la formule et le nombre.", back="/app/boutique")
    if choice >= 0:
        chosen = options[choice]
        prompt = f"{chosen['title']} — {chosen['pitch']}"
    else:
        prompt = " ".join(wish.split())[:300]  # envie pour la fin (facultative)
    new = launch(db, user, story, prompt, reservation, final=final)
    return redirect(f"/app/episode/{new.id}")


@router.post("/episode/{episode_id}/reessayer")
def retry(request: Request, episode_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    ep = own_episode(db, user, episode_id)
    if ep.status != "failed":
        return redirect(f"/app/episode/{ep.id}")
    reason = can_start(db, user)
    if reason:
        return render(request, "app/notice.html", status_code=400, title="Pas tout de suite", text=reason,
                      back=f"/app/episode/{ep.id}")
    story, prompt, final, tier = ep.story, ep.prompt, bool(ep.final), ep.tier
    stories.delete_episode(db, ep, keep_story=True)
    db.commit()
    reservation = account.reserve(db, user, prefer=tier)  # même formule si possible
    if reservation is None:
        return redirect("/app/boutique")
    new = launch(db, user, story, prompt, reservation, final=final)
    return redirect(f"/app/episode/{new.id}")


@router.post("/episode/{episode_id}/supprimer")
def delete_episode(request: Request, episode_id: int, confirm: str | None = Form(None),
                   next: str = Form(""), db: Session = Depends(get_db), user: User = Depends(require_user)):
    ep = own_episode(db, user, episode_id)
    if ep.in_progress:
        return redirect(f"/app/episode/{ep.id}")
    if ep.status == "done" and not confirm:
        return render(request, "app/notice.html", status_code=400, title="Confirme d'abord",
                      text="Coche la case « J'ai téléchargé ma vidéo » : une vidéo supprimée ne peut pas revenir.",
                      back=f"/app/episode/{ep.id}")
    stories.delete_episode(db, ep)
    db.commit()
    allowed = next in ("/app/espace-plein", "/app/nouvelle") or re.fullmatch(r"/app/espace-plein\?suite=\d+", next)
    return redirect(next if allowed else "/app", "video_deleted")


@router.post("/histoire/{story_id}/supprimer")
def delete_story(request: Request, story_id: int, confirm: str | None = Form(None), db: Session = Depends(get_db),
                 user: User = Depends(require_user)):
    story = own_story(db, user, story_id)
    if any(e.in_progress for e in story.episodes):
        return redirect("/app")
    if not confirm:
        return render(request, "app/notice.html", status_code=400, title="Confirme d'abord",
                      text="Coche la case « J'ai téléchargé mes vidéos » : une histoire supprimée ne peut pas revenir.",
                      back="/app")
    stories.delete_story(db, story)
    db.commit()
    return redirect("/app", "story_deleted")


# --- Partage d'un projet entre l'admin et ses partenaires ------------------------------

def _back(story: Story, episode_id: int) -> str:
    return f"/app/episode/{episode_id}" if any(e.id == episode_id for e in story.episodes) else "/app"


@router.post("/histoire/{story_id}/partager")
def share_story(request: Request, story_id: int, to: str = Form(""), back: int = Form(0),
                db: Session = Depends(get_db), user: User = Depends(require_user)):
    """Partage sans copie : les vidéos restent chez leur créateur et ne comptent que dans son espace."""
    story = own_story(db, user, story_id)
    if not sharing.can_share(db, user):
        raise HTTPException(status_code=404)
    back_url = _back(story, back)
    if not ratelimit.hit(f"share:{user.id}", 30, 3600):
        return redirect(back_url, "too_many")
    choices = sharing.targets(db, user)
    picked = [u for u in choices if str(u.id) == to.strip()] if user.is_admin else choices
    added = [u for u in picked if sharing.share(db, story, u)]
    if not added:
        return redirect(back_url)
    actor = user.email if user.is_admin else user.customer_no
    for u in added:
        audit.log(db, actor, "projet_partage", f"histoire {story.id}", avec=u.customer_no)
    db.commit()
    base = get_settings().base_url.rstrip("/")
    for u in added:
        emails.send_shared(db, u.email, u.lang, owner_name(u.lang, user),
                           story.title or translate(u.lang, "Histoire sans titre"), f"{base}/app/partage/{story.id}")
    return redirect(back_url, "shared")


@router.post("/histoire/{story_id}/partage/{share_id}/arreter")
def stop_share(request: Request, story_id: int, share_id: int, back: int = Form(0),
               db: Session = Depends(get_db), user: User = Depends(require_user)):
    story = own_story(db, user, story_id)
    if not sharing.stop(db, story, share_id):
        return redirect(_back(story, back))
    audit.log(db, user.email if user.is_admin else user.customer_no, "partage_arrete", f"histoire {story.id}")
    db.commit()
    return redirect(_back(story, back), "share_stopped")


@router.get("/partage/{story_id}")
def shared_story(request: Request, story_id: int, ep: int = 0, db: Session = Depends(get_db),
                 user: User = Depends(require_user)):
    """Projet partagé avec moi : regarder et télécharger ses vidéos (sans place prise dans mon espace)."""
    story = db.get(Story, story_id)
    if story is None or not sharing.can_view(db, user, story):
        raise HTTPException(status_code=404)
    if story.user_id == user.id:  # le créateur garde sa page habituelle
        mine = next((e for e in story.episodes if e.id == ep), None) or (story.episodes[0] if story.episodes else None)
        return redirect(f"/app/episode/{mine.id}" if mine else "/app")
    done = [e for e in story.episodes if e.status == "done"]
    if not done:
        raise HTTPException(status_code=404)
    current = next((e for e in done if e.id == ep), done[0])
    return render(request, "app/shared.html", story=story, ep=current, episodes=done,
                  who=owner_name(request.state.lang, story.user),
                  making=any(e.in_progress for e in story.episodes))


@router.post("/partage/{story_id}/retirer")
def hide_shared(request: Request, story_id: int, db: Session = Depends(get_db),
                user: User = Depends(require_user)):
    """Celui qui reçoit le partage le retire de sa liste. Les vidéos du créateur ne sont pas touchées."""
    if not sharing.hide(db, user, story_id):
        return redirect("/app")
    db.commit()
    return redirect("/app", "share_hidden")


@router.get("/espace-plein")
def storage_full(request: Request, suite: int | None = None, db: Session = Depends(get_db),
                 user: User = Depends(require_user)):
    eps = [e for e in account.stored_episodes(db, user) if e.status == "done"]
    next_url = f"/app/espace-plein?suite={suite}" if suite else "/app/espace-plein"
    return render(request, "app/storage_full.html", episodes=eps, q=quota_view(db, user), next_url=next_url,
                  suite=suite)


# --- Fichiers vidéo (lecture et téléchargement, avec reprise pour l'iPhone) ----------

def _media(ep: Episode, kind: str) -> Path:
    rel = ep.video_path if kind == "video" else ep.thumb_path
    if ep.status != "done" or not rel:
        raise HTTPException(status_code=404)
    root = stories.media_root()
    path = (root / rel).resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(status_code=404)
    return path


def download_name(ep: Episode) -> str:
    base = re.sub(r"[^A-Za-z0-9]+", "-", (ep.story.title or "sagastory")).strip("-").lower()[:40] or "sagastory"
    return f"sagastory-{base}-ep{ep.number}.mp4"


@router.get("/video/{episode_id}.mp4")
def video(episode_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    ep = visible_episode(db, user, episode_id)
    return FileResponse(_media(ep, "video"), media_type="video/mp4",
                        headers={"Cache-Control": "private, max-age=3600"})


@router.get("/video/{episode_id}/telecharger")
def download(episode_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    ep = visible_episode(db, user, episode_id)
    return FileResponse(_media(ep, "video"), media_type="video/mp4", filename=download_name(ep),
                        headers={"Cache-Control": "private, max-age=3600"})


@router.get("/miniature/{episode_id}.jpg")
def thumbnail(episode_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    ep = visible_episode(db, user, episode_id)
    return FileResponse(_media(ep, "thumb"), media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})


# --- Mon compte ----------------------------------------------------------------------

def _account(request: Request, db: Session, user: User, errors: dict | None = None, status: int = 200,
             biz_form: dict | None = None):
    return render(request, "app/account.html", status_code=status, errors=errors or {},
                  q=quota_view(db, user), min_age=cfg.get_int("min_age", db),
                  countries=company.COUNTRIES, biz_form=biz_form or _biz_form(user),
                  voice_allowed=myvoice.allowed(db, user), voice_row=myvoice.get(db, user))


def _biz_form(user: User) -> dict:
    return {"account_type": "business" if user.is_business else "person", "company_name": user.company_name,
            "siret": user.siret, "vat_number": user.vat_number, "address_line": user.address_line,
            "postal_code": user.postal_code, "city": user.city, "country": user.country or "FR"}


@router.get("/compte")
def account_page(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    return _account(request, db, user)


@router.post("/compte/infos")
def account_profile(request: Request, last_name: str = Form(""), first_name: str = Form(""),
                    phone: str = Form(""), birth_date: str = Form(""), db: Session = Depends(get_db),
                    user: User = Depends(require_user)):
    last, first = profile.clean_name(last_name), profile.clean_name(first_name)
    tel = profile.clean_phone(phone)
    born = profile.parse_birth_date(birth_date)
    min_age = cfg.get_int("min_age", db)
    error = None
    if not last or not first:
        error = "Indique ton nom et ton prénom (lettres, espaces, tirets ou apostrophes)."
    elif tel is None:
        error = "Numéro de téléphone invalide (par exemple 06 12 34 56 78 ou +33 6 12 34 56 78)."
    elif born is None or profile.age_on(born) > 120:
        error = "Indique ta date de naissance."
    elif profile.age_on(born) < min_age and not user.is_admin:
        error = "L'inscription est réservée aux personnes d'au moins {age} ans."
    if error:
        return _account(request, db, user, {"profile": error}, 400)
    user.last_name, user.first_name, user.phone, user.birth_date = last, first, tel or None, born
    db.commit()
    return redirect("/app/compte", "saved")


@router.post("/compte/entreprise")
def account_company(request: Request, account_type: str = Form("person"), company_name: str = Form(""),
                    siret: str = Form(""), vat_number: str = Form(""), address_line: str = Form(""),
                    postal_code: str = Form(""), city: str = Form(""), country: str = Form("FR"),
                    db: Session = Depends(get_db), user: User = Depends(require_user)):
    """Passer le compte en entreprise (factures au nom de l'entreprise), modifier ses informations, ou revenir."""
    form = {"account_type": "business" if account_type == "business" else "person",
            "company_name": company_name.strip()[:120], "siret": siret.strip()[:20],
            "vat_number": vat_number.strip()[:24], "address_line": address_line.strip()[:200],
            "postal_code": postal_code.strip()[:12], "city": city.strip()[:80], "country": country.strip()[:2]}
    if form["account_type"] == "business":
        data, errors = company.validate(form)
        if errors:
            return _account(request, db, user, {"company": errors}, 400, biz_form=form)
        company.apply(user, data)
    else:
        company.apply(user, None)
    db.commit()
    billing.sync_customer(db, user)
    return redirect("/app/compte", "saved")


@router.post("/compte/email")
def change_email(request: Request, email: str = Form(""), password: str = Form(""),
                 db: Session = Depends(get_db), user: User = Depends(require_user)):
    email = email.strip().lower()
    if not verify_password(password, user.password_hash):
        return _account(request, db, user, {"email": "Mot de passe incorrect."}, 400)
    if not EMAIL_RE.match(email) or len(email) > 255:
        return _account(request, db, user, {"email": "Adresse e-mail invalide."}, 400)
    if not ratelimit.hit(f"email-change:{user.id}", 5, 3600):
        return redirect("/app/compte", "too_many")
    if email != user.email and not db.scalar(select(User.id).where(User.email == email)):
        token = tokens.issue(db, user, "email_change", new_email=email)
        emails.send_email_change(db, email, user.lang,
                                 f"{get_settings().base_url.rstrip('/')}/email/confirmer/{token}")
    return redirect("/app/compte", "email_change_sent")


@router.post("/compte/mot-de-passe")
def change_password(request: Request, current: str = Form(""), password: str = Form(""),
                    password2: str = Form(""), db: Session = Depends(get_db), user: User = Depends(require_user)):
    if not verify_password(current, user.password_hash):
        return _account(request, db, user, {"password": "Mot de passe actuel incorrect."}, 400)
    problem = password_problem(password)
    if problem or password != password2:
        msg = PASSWORD_ERRORS[problem] if problem else "Les deux mots de passe ne sont pas identiques."
        return _account(request, db, user, {"password": msg}, 400)
    user.password_hash = hash_password(password)
    user.sessions_valid_after = utcnow()
    for sess in db.scalars(select(UserSession).where(UserSession.user_id == user.id)).all():
        db.delete(sess)
    db.commit()
    resp = redirect("/app/compte", "password_changed")
    start_session(db, request, resp, user, twofa_ok=user.is_admin)
    return resp


@router.post("/compte/langue")
def change_language(request: Request, lang: str = Form("fr"), db: Session = Depends(get_db),
                    user: User = Depends(require_user)):
    if lang in UI_LANGS:
        user.lang = lang
        db.commit()
    resp = redirect("/app/compte", "lang_changed")
    resp.set_cookie(LANG_COOKIE, user.lang, max_age=365 * 86400, samesite="lax", secure=cookie_secure())
    return resp


@router.get("/compte/export")
def export(db: Session = Depends(get_db), user: User = Depends(require_user)):
    return Response(deletion.export_data(db, user), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="sagastory-{user.customer_no}.json"',
                             "Cache-Control": "no-store"})


@router.post("/compte/supprimer")
def delete_account(request: Request, password: str = Form(""), confirm: str | None = Form(None),
                   db: Session = Depends(get_db), user: User = Depends(require_user)):
    if user.is_admin:
        return _account(request, db, user, {"delete": "Le compte admin ne se supprime pas ici."}, 400)
    if not verify_password(password, user.password_hash):
        return _account(request, db, user, {"delete": "Mot de passe incorrect."}, 400)
    if not confirm:
        return _account(request, db, user, {"delete": "Coche la case pour confirmer."}, 400)
    lang = user.lang
    deletion.delete_account(db, user, f"{user.customer_no} (depuis son compte)")
    resp = redirect(f"/{lang}/", "account_deleted")
    resp.delete_cookie("ss_session")
    return resp

