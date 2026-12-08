"""Fabrication complète d'un épisode : script, images, voix, montage.

Lancée par le worker (file Redis) ou dans un fil du serveur en local. Une idée
refusée ou une fabrication en échec rend la vidéo au quota du client.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import settings_store as cfg
from ..db import new_session, utcnow
from ..i18n import translate
from ..models import Episode, ModerationEvent, Story, User
from ..plans import DEFAULT_VOICE, GENRE_NAMES, TIERS, Tier, scene_count
from ..services import account, myvoice, profile, stories
from . import aivideo, cast, clone, costs, images, render, sfx, voice, writer
from .providers import providers

log = logging.getLogger("saga.job")

WORKERS = 4
REFUSAL_FALLBACK = ("Cette idée ne peut pas devenir une vidéo : elle ne respecte pas nos règles "
                    "de contenu. Essaie avec des personnages adultes inventés ou un monde original.")
DEFAULT_LABELS = {"ai_generated": "AI-generated", "to_be_continued": "To be continued…", "the_end": "The End",
                  "made_with": "Made with SagaStory"}
GENRE_EN = {"mystere": "mysterious", "horreur": "eerie", "romance": "romantic"}


def _save(db: Session, ep: Episode, status: str | None = None, progress: float | None = None) -> None:
    if status:
        ep.status = status
    if progress is not None:
        ep.progress = max(ep.progress or 0, min(99, int(progress)))
    db.commit()


def fit_scenes(scenes: list[writer.Scene], n: int) -> list[writer.Scene]:
    """Si l'IA a écrit trop de scènes, on les regroupe : tout le texte est gardé."""
    if len(scenes) <= n:
        return scenes
    out = []
    size = len(scenes) / n
    for k in range(n):
        group = scenes[round(k * size):round((k + 1) * size)]
        if group:
            out.append(writer.Scene(" ".join(s.narration for s in group), group[0].image_prompt,
                                    next((s.sound for s in group if s.sound), ""),
                                    [line for s in group for line in s.spoken()]))
    return out


def _image(provider: str, genre: str, index: int, prompt: str, characters: str, tier: Tier,
           out: Path) -> float:
    for attempt in (1, 2):
        try:
            return images.generate(provider, genre=genre, index=index, scene_prompt=prompt,
                                   characters=characters, tier=tier, out=out)
        except images.ImageError as exc:
            if str(exc) == "safety":
                break
            if not exc.retryable or attempt == 2:
                raise
            time.sleep(3)
    # Image bloquée par le filtre du fournisseur : un plan d'ambiance sans personnage.
    calm = f"{GENRE_EN.get(genre, 'mysterious')} establishing shot of the place, empty of people, evocative light"
    return images.generate(provider, genre=genre, index=index, scene_prompt=calm, characters="",
                           tier=tier, out=out)


def _voice(provider: str, text: str, voice_name: str, genre: str, tier: Tier, out: Path,
           role: cast.Role | None = None, own: clone.Own | None = None) -> float:
    """Une réplique : le narrateur (role None) ou un personnage, dans sa voix (et sa variante)."""
    raw = out.with_name(out.stem + "_raw.mp3") if role and role.pitch else out
    for attempt in (1, 2):
        try:
            usd = voice.generate(provider, text=text, voice=role.voice if role else voice_name, genre=genre,
                                 tier=tier, out=raw, character=(role.hint or role.name) if role else "",
                                 own=own)
            break
        except voice.VoiceError as exc:
            if not exc.retryable or attempt == 2:
                raise
            time.sleep(3)
    if raw != out:
        voice.shift_pitch(raw, out, role.pitch)
    return usd


def _own_voice(db: Session, user: User, language: str) -> clone.Own | None:
    """La voix enregistrée par l'auteur, si elle est prête et sait parler la langue de l'histoire."""
    row = myvoice.get(db, user)
    if not myvoice.ready(db, user) or not clone.supports(language) or row is None:
        return None
    return clone.Own(url=myvoice.reference_url(user.id), language=language, recorded=row.language)


def _speakers(scenes: list[writer.Scene]) -> list[str]:
    return list(dict.fromkeys(line.speaker for sc in scenes for line in sc.spoken()))


def _previous(story: Story, ep: Episode) -> Episode | None:
    done = [e for e in story.episodes if e.number < ep.number and e.status == "done"]
    return done[-1] if done else None


def _exists(db: Session, episode_id: int) -> bool:
    return db.scalar(select(Episode.id).where(Episode.id == episode_id)) is not None


def run_episode(episode_id: int) -> None:
    db = new_session()
    try:
        ep = db.get(Episode, episode_id)
        if ep is None or ep.status != "queued":
            return
        _make(db, ep)
    except Exception as exc:  # noqa: BLE001 - toute erreur rend la vidéo au quota
        log.exception("épisode %s en échec", episode_id)
        db.rollback()
        ep = db.get(Episode, episode_id)
        if ep is not None and ep.status not in ("done", "refused"):
            ep.status = "failed"
            ep.error = (str(exc) or exc.__class__.__name__)[:1000]
            ep.finished_at = utcnow()
            account.refund(db, ep)
            db.commit()
    finally:
        shutil.rmtree(stories.work_dir(episode_id), ignore_errors=True)
        db.close()


def _make(db: Session, ep: Episode) -> None:
    story = ep.story
    user = db.get(User, ep.user_id)
    tier = TIERS[ep.tier]
    prov = providers(db)
    work = stories.work_dir(ep.id)
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    ep.started_at = utcnow()
    _save(db, ep, "writing", 5)
    spent = 0

    # 1. Script, modération et suites (ou la fin : vidéo seule, ou épisode final choisi par l'auteur)
    single = bool(story.single)
    is_final = single or bool(ep.final)
    if prov["text"] == "demo":
        script = writer.write_demo(idea=ep.prompt, language=story.language, tier=tier,
                                   episode_no=ep.number, genre=story.genre, final=is_final)
    else:
        prev = _previous(story, ep)
        request = writer.build_request(
            idea=ep.prompt, genre=story.genre, language=story.language, ui_language=user.lang,
            tier=tier, episode_no=ep.number, summary=story.summary, characters=story.visual_bible,
            previous_title=prev.title if prev else "", story_title=story.title,
            ending="single" if single else ("finale" if is_final else ""), adult=profile.is_adult(user),
            voices=[(r.name, r.gender) for r in cast.load(story.voice_cast).values()])
        script = writer.write_with_claude(request, cfg.get("anthropic_api_key", db),
                                          translate(user.lang, REFUSAL_FALLBACK),
                                          max_tokens=writer.token_budget(scene_count(tier)))
    if script.cost_usd:
        spent += costs.record(db, provider="anthropic", kind="text", usd=script.cost_usd,
                              detail=script.model, user_id=user.id, episode_id=ep.id)
    if not script.accepted:
        ep.status = "refused"
        ep.refusal_reason = script.refusal_reason or translate(user.lang, REFUSAL_FALLBACK)
        ep.progress = 100
        ep.finished_at = utcnow()
        ep.cost_micros = spent
        db.add(ModerationEvent(user_id=user.id, idea=ep.prompt[:2000], reason=ep.refusal_reason))
        account.refund(db, ep)
        db.commit()
        costs.check_spend_alert(db)
        return
    ai = bool(ep.ai_video) and not tier.is_long  # pas de vraie vidéo IA pour une vidéo longue (trop coûteux)
    if ai and not aivideo.available(db):
        raise aivideo.VideoError("Vidéo IA indisponible : clé fal.ai absente ou vidéo IA coupée dans Réglages.")
    scenes = fit_scenes(script.scenes, aivideo.scene_count(tier, db) if ai else scene_count(tier))
    ep.script_json = json.dumps(dataclasses.asdict(script), ensure_ascii=False)
    ep.title = script.episode_title[:200]
    ep.cost_micros = spent
    _save(db, ep, "images", 12)

    img_paths: list[Path | None] = [None] * len(scenes)
    clip_paths: list[Path | None] = [None] * len(scenes)
    if ai:
        # 2. Vraie vidéo IA : chaque scène est filmée à partir du texte, sans aucune image
        shot = aivideo.settings(db)  # lu ici : pas de session partagée entre les fils
        look = aivideo.style(db)
        pool = ThreadPoolExecutor(max_workers=3)
        try:
            futures = {pool.submit(aivideo.generate, aivideo.build_prompt(sc.image_prompt, script.characters, look),
                                   work / f"ai_{i:03d}.mp4", shot): i for i, sc in enumerate(scenes)}
            for count, fut in enumerate(as_completed(futures), 1):
                i = futures[fut]
                usd = fut.result()  # un plan raté deux fois fait échouer l'épisode (rendu au quota)
                clip_paths[i] = work / f"ai_{i:03d}.mp4"
                spent += costs.record(db, provider="fal", kind="video", usd=usd,
                                      detail=f"{tier.key} plan #{i + 1}", user_id=user.id, episode_id=ep.id)
                ep.cost_micros = spent
                _save(db, ep, progress=12 + 48 * count / len(scenes))
        finally:
            pool.shutdown(wait=True, cancel_futures=True)  # en cas d'échec, les plans pas encore lancés sont annulés
    else:
        # 2. Images (plusieurs en parallèle)
        img_paths = [work / f"scene_{i:03d}.jpg" for i in range(len(scenes))]
        failed: dict[int, images.ImageError] = {}
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {pool.submit(_image, prov["image"], story.genre, i, sc.image_prompt,
                                   script.characters, tier, img_paths[i]): i for i, sc in enumerate(scenes)}
            for count, fut in enumerate(as_completed(futures), 1):
                i = futures[fut]
                try:
                    usd = fut.result()
                    if usd:
                        spent += costs.record(db, provider=prov["image"], kind="image", usd=usd,
                                              detail=f"{tier.key} #{i + 1}", user_id=user.id, episode_id=ep.id)
                except images.ImageError as exc:
                    failed[i] = exc
                ep.cost_micros = spent
                _save(db, ep, progress=12 + 48 * count / len(scenes))
        if failed:
            hard = [e for e in failed.values() if str(e) != "safety"]
            if hard or len(failed) == len(scenes):
                raise hard[0] if hard else images.ImageError("Toutes les images ont été bloquées.")
            ok = [i for i in range(len(scenes)) if i not in failed]
            for i in failed:  # on reprend l'image réussie la plus proche
                nearest = min(ok, key=lambda k: abs(k - i))
                shutil.copyfile(img_paths[nearest], img_paths[i])

    # 3. Voix : le narrateur garde la voix choisie, chaque personnage qui parle a la sienne
    _save(db, ep, "voice", 60)
    voice_name = story.voice or DEFAULT_VOICE.get(story.genre, "onyx")
    own = _own_voice(db, user, story.language) if voice_name in myvoice.OWN_VOICES else None
    if voice_name in myvoice.OWN_VOICES and own is None:  # voix effacée ou plus permise : voix du genre
        voice_name = DEFAULT_VOICE.get(story.genre, "onyx")
    roles = cast.load(story.voice_cast)
    if own is None:
        roles = {k: r for k, r in roles.items() if r.voice != cast.OWN}
    several = cfg.get("dialogue_voices", db) != "off"
    if several:
        roles = cast.assign(roles, voice_name, script.cast, _speakers(scenes))
    narrator = cast.OWN if voice_name in myvoice.OWN_VOICES else voice_name
    audio_paths = [work / f"voice_{i:03d}.mp3" for i in range(len(scenes))]
    pieces: dict[int, list[Path]] = {}
    jobs = []
    for i, sc in enumerate(scenes):
        parts = cast.segments(sc.spoken(), roles) if several else [(None, sc.narration)]
        paths = ([audio_paths[i]] if len(parts) == 1
                 else [work / f"voice_{i:03d}_{j:02d}.mp3" for j in range(len(parts))])
        pieces[i] = paths
        jobs += [(i, text, role, paths[j]) for j, (role, text) in enumerate(parts)]
    scene_usd = [0.0] * len(scenes)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(_voice, prov["voice"], text, narrator, story.genre, tier, path, role, own): i
                   for i, text, role, path in jobs}
        for count, fut in enumerate(as_completed(futures), 1):
            scene_usd[futures[fut]] += fut.result() or 0.0
            _save(db, ep, progress=60 + 15 * count / len(jobs))
    for i, paths in pieces.items():
        if len(paths) > 1:
            voice.join(paths, audio_paths[i])
        if scene_usd[i]:
            spent += costs.record(db, provider="fal" if own else prov["voice"], kind="voice", usd=scene_usd[i],
                                  detail=f"{tier.key} #{i + 1}", user_id=user.id, episode_id=ep.id)
    ep.cost_micros = spent
    db.commit()

    # 3 bis. Bruitages d'ambiance : un plus, jamais bloquant
    sound_paths: list[Path | None] = [None] * len(scenes)
    wanted = [(i, sc.sound) for i, sc in enumerate(scenes) if sc.sound][:sfx.MAX_PER_EPISODE]
    if wanted and sfx.available(db):
        setting = sfx.settings(db)
        lengths = {i: render.probe_duration(audio_paths[i]) + render.LEAD + render.TAIL for i, _ in wanted}
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {pool.submit(sfx.generate, text, lengths[i], work / f"sfx_{i:03d}.mp3", setting): i
                       for i, text in wanted}
            for fut in as_completed(futures):
                i = futures[fut]
                try:
                    usd = fut.result()
                except Exception as exc:  # noqa: BLE001 - la scène reste simplement sans bruitage
                    log.warning("épisode %s : bruitage de la scène %s abandonné (%s)", ep.id, i + 1, exc)
                    continue
                sound_paths[i] = work / f"sfx_{i:03d}.mp3"
                spent += costs.record(db, provider="fal", kind="sound", usd=usd, detail=f"bruitage #{i + 1}",
                                      user_id=user.id, episode_id=ep.id)
        ep.cost_micros = spent
        db.commit()

    # 4. Montage
    _save(db, ep, "rendering", 76)
    labels = {k: (script.labels.get(k) or v) for k, v in DEFAULT_LABELS.items()}
    if is_final:  # carton « Fin » au lieu de « À suivre… »
        labels["to_be_continued"] = labels["the_end"]
        script.sequels = []
    title = script.story_title or story.title or "SagaStory"
    genre_label = GENRE_NAMES["en"].get(story.genre, story.genre)
    metadata = {
        "title": (title if single else f"{title} – {script.episode_title}")[:200],
        "artist": "SagaStory",
        "genre": genre_label,
        "comment": ("AI-generated: story, video and voice were generated by artificial intelligence (SagaStory)."
                    if ai else "AI-generated: story, images and voice were generated by artificial intelligence (SagaStory)."),
        "description": "AI-generated content",
        "ai_generated": "true",
        "generator": "SagaStory",
    }
    final, thumb = work / "final.mp4", work / "thumb.jpg"
    result = render.render(
        scenes=[render.RenderScene(img_paths[i], audio_paths[i], sc.narration, clip_paths[i], sound_paths[i])
                for i, sc in enumerate(scenes)],
        tier=tier, genre=story.genre, language=story.language, labels=labels, watermark=ep.watermark,
        story_title=title, episode_title="" if single else script.episode_title,
        episode_no=0 if single else ep.number, work=work,
        out=final, thumb=thumb, metadata=metadata,
        on_progress=lambda f: _save(db, ep, progress=76 + 22 * f))

    # 5. Rangement : l'épisode a pu être effacé pendant la fabrication
    db.commit()
    if not _exists(db, ep.id):
        return
    dest = stories.episode_dir(ep)
    dest.mkdir(parents=True, exist_ok=True)
    shutil.move(str(final), dest / "video.mp4")
    shutil.move(str(thumb), dest / "thumb.jpg")
    root = stories.media_root()
    ep.video_path = str((dest / "video.mp4").relative_to(root))
    ep.thumb_path = str((dest / "thumb.jpg").relative_to(root))
    ep.duration_s = round(result.duration, 2)
    ep.size_bytes = result.size
    ep.sequels_json = json.dumps(script.sequels, ensure_ascii=False)
    ep.cost_micros = spent
    ep.status = "done"
    ep.progress = 100
    ep.finished_at = utcnow()
    ep.expires_at = stories.expiry_for(user, ep)
    if ep.number == 1 or not story.title:
        story.title = title[:200]
    story.summary = script.summary or story.summary
    story.visual_bible = script.characters or story.visual_bible
    if roles:
        story.voice_cast = cast.dump(roles)
    story.updated_at = utcnow()
    db.commit()
    costs.check_spend_alert(db)
