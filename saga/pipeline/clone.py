"""Faire parler la voix enregistrée par le client (fal.ai, modèle multilingue).

Le modèle lit au plus 300 caractères à la fois : le texte est découpé en phrases, chaque
morceau est fabriqué puis les morceaux sont mis bout à bout. L'extrait de référence est
donné par un lien temporaire (15 minutes) vers le site.
"""
from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .. import settings_store as cfg
from .falqueue import FalError, download, run

MAX_CHARS = 300
# Langues des histoires que le modèle sait parler (code -> nom attendu par le modèle)
LANGS = {"fr": "french", "en": "english", "de": "german", "es": "spanish", "it": "italian", "pt": "portuguese",
         "nl": "dutch", "pl": "polish", "ru": "russian", "sv": "swedish", "da": "danish", "fi": "finnish",
         "no": "norwegian", "el": "greek", "tr": "turkish", "ar": "arabic", "he": "hebrew", "hi": "hindi",
         "ja": "japanese", "ko": "korean", "zh": "chinese", "ms": "malay", "sw": "swahili"}


@dataclass(frozen=True)
class Own:
    """La voix du client pour un épisode : lien vers l'extrait, langue de l'histoire, langue enregistrée."""
    url: str
    language: str
    recorded: str


def supports(language: str) -> bool:
    return language in LANGS


def chunks(text: str, limit: int = MAX_CHARS) -> list[str]:
    """Découpe en morceaux de `limit` caractères au plus, aux fins de phrase si possible."""
    text = " ".join(text.split())
    out: list[str] = []
    current = ""
    for sentence in re.split(r"(?<=[.!?…。！？])\s+", text):
        pieces = [sentence]
        if len(sentence) > limit:  # phrase très longue : coupée entre deux mots
            pieces, word_run = [], ""
            for word in sentence.split(" "):
                if word_run and len(word_run) + 1 + len(word) > limit:
                    pieces.append(word_run)
                    word_run = word
                else:
                    word_run = f"{word_run} {word}".strip()
            pieces.append(word_run[:limit])
        for piece in pieces:
            if current and len(current) + 1 + len(piece) > limit:
                out.append(current)
                current = piece
            else:
                current = f"{current} {piece}".strip()
    if current:
        out.append(current)
    return out


def payload(text: str, own: Own) -> dict:
    same = own.language == own.recorded
    return {"text": text, "voice": own.url, "custom_audio_language": LANGS.get(own.recorded, "english"),
            "exaggeration": 0.55, "temperature": 0.8,
            "cfg_scale": 0.5 if same else 0.0}  # autre langue : 0 pour limiter l'accent


def generate(text: str, own: Own, out: Path) -> float:
    """Fabrique la réplique dans la voix du client. Renvoie le coût estimé en dollars."""
    from .voice import VoiceError, join  # évite un import circulaire

    key = cfg.get("fal_api_key")
    if not key:
        raise VoiceError("Clé fal.ai manquante : ajoute-la dans Réglages.")
    model = cfg.get("fal_clone_model").strip().strip("/")
    parts = chunks(text)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        files = []
        for i, part in enumerate(parts):
            try:
                result = run(model, payload(part, own), key, max_wait=180)
                data = download(((result or {}).get("audio") or {}).get("url", ""))
            except FalError as exc:
                raise VoiceError(f"Ta voix n'a pas pu être fabriquée : {exc}", retryable=exc.retryable) from exc
            f = Path(tmp) / f"part_{i:02d}.wav"
            f.write_bytes(data)
            files.append(f)
        join(files, out, gap=0.12)
    return sum(len(p) for p in parts) / 1000 * cfg.get_float("price_clone_per_1k_chars")
