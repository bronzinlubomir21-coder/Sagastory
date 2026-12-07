"""Bruitages d'ambiance (pluie, porte qui grince, rires derrière une porte…) sous la voix off.

Fabriqués à partir d'une courte description par un modèle de fal.ai. Un bruitage n'est
qu'un plus : s'il échoue ou s'il est refusé par le premier modèle, un second modèle est
essayé ; si les deux échouent, la scène reste sans bruitage et l'épisode continue.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from .. import settings_store as cfg
from .falqueue import FalError, download, run

log = logging.getLogger("saga.sfx")

BACKUP_MODEL = "fal-ai/mmaudio-v2/text-to-audio"
MAX_PER_EPISODE = 2
MIN_SECONDS, MAX_SECONDS = 2.0, 20.0


@dataclass(frozen=True)
class Sfx:
    api_key: str
    model: str
    price_per_second: float


def available(db=None) -> bool:
    return cfg.is_set("fal_api_key", db) and cfg.get("sfx_mode", db) != "off"


def settings(db) -> Sfx:
    return Sfx(api_key=cfg.get("fal_api_key", db), model=cfg.get("fal_sfx_model", db).strip().strip("/"),
               price_per_second=cfg.get_float("price_sfx_per_second", db))


def payload(model: str, text: str, seconds: float) -> dict:
    """Chaque famille de modèles a ses propres noms de champs."""
    if "elevenlabs" in model:
        return {"text": text, "duration_seconds": round(min(30.0, seconds), 1), "prompt_influence": 0.5,
                "output_format": "mp3_44100_128"}
    return {"prompt": text, "duration": round(seconds, 1), "negative_prompt": "speech, words, singing, music"}


def _once(model: str, text: str, seconds: float, out: Path, sfx: Sfx) -> None:
    result = run(model, payload(model, text, seconds), sfx.api_key, max_wait=180)
    url = ((result or {}).get("audio") or {}).get("url", "")
    out.write_bytes(download(url))


def generate(text: str, seconds: float, out: Path, sfx: Sfx) -> float:
    """Fabrique le bruitage. Renvoie le coût estimé en dollars ; FalError si rien n'a marché."""
    seconds = max(MIN_SECONDS, min(MAX_SECONDS, seconds))
    text = " ".join(text.split())[:300]
    last: FalError | None = None
    for model in dict.fromkeys((sfx.model, BACKUP_MODEL)):  # sans doublon, dans l'ordre
        try:
            _once(model, text, seconds, out, sfx)
            return seconds * sfx.price_per_second
        except FalError as exc:
            log.warning("bruitage refusé par %s (%s)", model, exc)
            last = exc
            if exc.status in (401, 403):
                break  # clé refusée : l'autre modèle échouerait aussi
    raise last or FalError("Bruitage impossible")
