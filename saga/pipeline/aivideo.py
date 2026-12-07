"""Vraie vidéo IA : chaque scène est filmée directement à partir du texte par un modèle vidéo de fal.ai.

Aucune image n'est fabriquée : le modèle reçoit la description de la scène et des personnages,
avec le style choisi (dessin animé par défaut) et la consigne de faire bouger
franchement les personnages (gestes, marche, expressions, bouche qui parle). Le son du modèle est coupé : la voix off et la
musique de SagaStory sont ajoutées au montage. Si un plan échoue deux fois, l'épisode échoue
(la vidéo est rendue au quota) : il n'y a pas de repli sur des photos.
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .. import settings_store as cfg
from ..plans import Tier
from .images import ALLOWED_FAL_HOSTS

log = logging.getLogger("saga.aivideo")

QUEUE = "https://queue.fal.run"
POLL_EVERY = 4.0
MAX_WAIT = 15 * 60
ATTEMPTS = 2

# Styles proposés en admin. Décrits avec des mots génériques (pas de studio ni d'œuvre précise).
STYLES = {
    "cartoon3d": ("Colorful 3D animated cartoon, family animated feature film look, stylized expressive characters "
                  "with big eyes, soft rounded shapes, smooth clean shading, bright cinematic lighting"),
    "cartoon2d": ("Hand-drawn 2D cartoon animation, clean bold outlines, flat vibrant colors, expressive "
                  "characters, painted backgrounds, classic animated series look"),
    "realiste": "Cinematic live-action film shot, realistic lighting, natural colors, shallow depth of field",
}
STYLE_NAMES = {"cartoon3d": "Dessin animé 3D", "cartoon2d": "Dessin animé 2D", "realiste": "Réaliste (film)"}
# Les personnages doivent bouger franchement : un plan où seule la caméra glisse ressemble à une photo.
MOTION = ("The characters are clearly animated and act out the scene with full-body movement: they walk, turn, "
          "gesture with their hands, react, talk with visible mouth movement and changing facial expressions. "
          "Continuous lively motion from the first to the last frame, never a still image, dynamic camera that "
          "follows the action")
SAFE = ("Vertical 9:16 framing, the same characters keep the same look in every shot, all characters are adults, "
        "no nudity. "
        "No text, no letters, no captions, no subtitles, no logo, no watermark.")


class VideoError(Exception):
    """Échec d'un plan. retryable : panne passagère qui mérite un second essai."""

    def __init__(self, message: str, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class Shot:
    """Réglages lus une fois en base, puis passés aux fils de fabrication (pas de session partagée)."""
    api_key: str
    model: str
    seconds: int
    price_per_second: float


def enabled_for(user, db=None) -> bool:
    """Qui reçoit la vraie vidéo IA : personne, l'admin seul (mode test) ou tout le monde."""
    mode = cfg.get("ai_video_mode", db)
    if mode == "all":
        return True
    return mode == "admin" and getattr(user, "is_admin", False)


def available(db=None) -> bool:
    return cfg.is_set("fal_api_key", db) and cfg.get("ai_video_mode", db) != "off"


def clip_seconds(db=None) -> int:
    try:
        value = int(cfg.get("video_clip_seconds", db))
    except ValueError:
        return 6
    return value if value in (6, 8, 10) else 6


def style(db=None) -> str:
    key = cfg.get("ai_video_style", db)
    return key if key in STYLES else "cartoon3d"


def scene_count(tier: Tier, db=None) -> int:
    """Une scène par plan vidéo : 30 s en plans de 6 s = 5 plans."""
    return max(2, math.ceil((tier.max_seconds - 1) / clip_seconds(db)))


def estimate_usd(tier: Tier, db=None) -> float:
    return scene_count(tier, db) * clip_seconds(db) * cfg.get_float("price_video_per_second", db)


def settings(db) -> Shot:
    return Shot(api_key=cfg.get("fal_api_key", db), model=cfg.get("fal_video_model", db).strip().strip("/"),
                seconds=clip_seconds(db), price_per_second=cfg.get_float("price_video_per_second", db))


def build_prompt(scene: str, characters: str, style_key: str) -> str:
    parts = [STYLES.get(style_key, STYLES["cartoon3d"]), f"Scene: {' '.join(scene.split())[:2500]}"]
    if characters:
        parts.append(f"Characters: {' '.join(characters.split())[:1500]}")
    parts += [MOTION, SAFE]
    return ". ".join(p.strip().rstrip(".") for p in parts if p)[:4900]


def _fal_url(url: str) -> str:
    parsed = urlparse(url or "")
    if parsed.scheme != "https" or not (parsed.hostname or "").endswith(ALLOWED_FAL_HOSTS):
        raise VideoError("Adresse inattendue renvoyée par fal.ai", retryable=False)
    return url


def _once(prompt: str, out: Path, shot: Shot) -> None:
    payload = {"prompt": prompt, "duration": shot.seconds, "aspect_ratio": "9:16", "resolution": "1080p",
               "fps": 25, "generate_audio": False}
    headers = {"Authorization": f"Key {shot.api_key}"}
    try:
        r = httpx.post(f"{QUEUE}/{shot.model}", json=payload, headers=headers, timeout=120)
    except httpx.HTTPError as exc:
        raise VideoError("fal.ai injoignable") from exc
    if r.status_code in (401, 403):
        raise VideoError("Clé fal.ai refusée (ou crédit fal épuisé) : vérifie ton compte fal.", retryable=False)
    if r.status_code in (404, 422):
        raise VideoError(f"Modèle vidéo fal.ai refusé ({r.status_code}) : {r.text[:200]}", retryable=False)
    if r.status_code >= 400:
        raise VideoError(f"Erreur fal.ai vidéo ({r.status_code}) : {r.text[:200]}")
    job = r.json()
    status_url = _fal_url(job.get("status_url", ""))
    response_url = _fal_url(job.get("response_url", ""))

    waited = 0.0
    while True:
        time.sleep(POLL_EVERY)
        waited += POLL_EVERY
        try:
            s = httpx.get(status_url, headers=headers, timeout=60)
        except httpx.HTTPError:
            s = None
        if s is not None and s.status_code < 400 and s.json().get("status") == "COMPLETED":
            break
        if waited > MAX_WAIT:
            raise VideoError("fal.ai n'a pas fini le plan vidéo à temps")

    try:
        res = httpx.get(response_url, headers=headers, timeout=60)
    except httpx.HTTPError as exc:
        raise VideoError("Résultat fal.ai illisible") from exc
    if res.status_code >= 400:
        raise VideoError(f"Plan vidéo refusé par fal.ai ({res.status_code}) : {res.text[:200]}")
    url = _fal_url(((res.json() or {}).get("video") or {}).get("url", ""))
    try:
        video = httpx.get(url, timeout=180)
        video.raise_for_status()
    except httpx.HTTPError as exc:
        raise VideoError("Téléchargement du plan vidéo impossible") from exc
    if len(video.content) < 1000:
        raise VideoError("Plan vidéo vide renvoyé par fal.ai")
    out.write_bytes(video.content)


def generate(prompt: str, out: Path, shot: Shot) -> float:
    """Filme un plan (mp4 sans son) à partir du texte. Renvoie le coût estimé en dollars.

    Un second essai est fait après une panne passagère ; ensuite l'erreur remonte."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            _once(prompt, out, shot)
            return shot.seconds * shot.price_per_second
        except VideoError as exc:
            if not exc.retryable or attempt == ATTEMPTS:
                raise
            log.warning("plan vidéo à refaire (%s)", exc)
    raise VideoError("Plan vidéo impossible")  # pragma: no cover
