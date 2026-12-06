"""Voix off : OpenAI (synthèse vocale) ou démonstration (silence de la bonne durée)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import httpx

from .. import settings_store as cfg
from ..plans import Tier

TONE = {
    "mystere": "a captivating mystery narrator: low, intriguing, measured pace, with suspenseful pauses",
    "horreur": "a chilling horror storyteller: hushed, tense, slow, letting the dread build",
    "romance": "a warm romantic storyteller: tender, gentle, emotional, smiling voice",
}


class VoiceError(Exception):
    """Échec de la voix. retryable : panne passagère qui mérite un second essai."""

    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def instructions(genre: str, tier: Tier) -> str:
    base = f"Narrate a short vertical video story as {TONE.get(genre, TONE['mystere'])}."
    if tier.voice_style == "expressive":
        base += " Be highly expressive: vary rhythm and intensity, whisper the secrets, give the cliffhanger real weight."
    else:
        base += " Keep a clear, natural and engaging delivery."
    return base + " Pronounce the text exactly as written, in its own language."


def demo_voice(text: str, out: Path) -> float:
    words = max(1, len(text.split()))
    seconds = max(1.5, words / 2.6)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "anullsrc=channel_layout=mono:sample_rate=44100", "-t", f"{seconds:.2f}",
                    "-c:a", "libmp3lame", "-b:a", "64k", str(out)], check=True)
    return 0.0


def openai_voice(text: str, voice: str, genre: str, tier: Tier, out: Path, api_key: str) -> float:
    premium = tier.voice_style == "expressive"
    model = cfg.get("voice_model_premium" if premium else "voice_model_standard")
    payload = {"model": model, "voice": voice, "input": text[:4000], "response_format": "mp3"}
    if "gpt-4o" in model or "tts-2" in model:
        payload["instructions"] = instructions(genre, tier)
    try:
        r = httpx.post("https://api.openai.com/v1/audio/speech", json=payload, timeout=120,
                       headers={"Authorization": f"Bearer {api_key}"})
    except httpx.HTTPError as exc:
        raise VoiceError("OpenAI voix injoignable", retryable=True) from exc
    if r.status_code == 401:
        raise VoiceError("Clé OpenAI invalide : vérifie-la dans Réglages.")
    if r.status_code >= 400:
        raise VoiceError(f"Erreur OpenAI voix ({r.status_code}) : {r.text[:200]}",
                         retryable=r.status_code == 429 or r.status_code >= 500)
    out.write_bytes(r.content)
    return len(text) / 1000 * cfg.get_float("price_voice_per_1k_chars")


def generate(provider: str, *, text: str, voice: str, genre: str, tier: Tier, out: Path) -> float:
    if provider == "demo":
        return demo_voice(text, out)
    key = cfg.get("openai_api_key")
    if not key:
        raise VoiceError("Clé OpenAI manquante : ajoute-la dans Réglages.")
    return openai_voice(text, voice, genre, tier, out, key)
