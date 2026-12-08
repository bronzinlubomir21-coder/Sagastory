"""Voix off : OpenAI (synthèse vocale) ou démonstration (silence de la bonne durée)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import httpx

from .. import settings_store as cfg
from ..plans import Tier
from . import clone

TONE = {
    "mystere": "a captivating mystery narrator: low, intriguing, measured pace, with suspenseful pauses",
    "horreur": "a chilling horror storyteller: hushed, tense, slow, letting the dread build",
    "romance": "a warm romantic storyteller: tender, gentle, emotional, smiling voice",
}


GENRE_WORD = {"mystere": "mystery", "horreur": "horror", "romance": "romance"}


class VoiceError(Exception):
    """Échec de la voix. retryable : panne passagère qui mérite un second essai."""

    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def instructions(genre: str, tier: Tier, character: str = "") -> str:
    if character:  # une réplique de personnage, jouée comme dans une fiction audio
        return (f"Voice one character's line in a short {GENRE_WORD.get(genre, 'mystery')} story told in audio: "
                f"{character}. Act it naturally, with the emotion of the moment, like an actor in an audio drama. "
                "Pronounce the text exactly as written, in its own language.")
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


def openai_voice(text: str, voice: str, genre: str, tier: Tier, out: Path, api_key: str,
                 character: str = "") -> float:
    premium = tier.voice_style == "expressive"
    model = cfg.get("voice_model_premium" if premium else "voice_model_standard")
    payload = {"model": model, "voice": voice, "input": text[:4000], "response_format": "mp3"}
    if "gpt-4o" in model or "tts-2" in model:
        payload["instructions"] = instructions(genre, tier, character)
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


def generate(provider: str, *, text: str, voice: str, genre: str, tier: Tier, out: Path,
             character: str = "", own: "clone.Own | None" = None) -> float:
    """character : quelques mots sur le personnage qui parle ; vide pour le narrateur.

    voice « me » : la voix enregistrée par le client (own donne le lien vers son extrait)."""
    if provider == "demo":
        return demo_voice(text, out)
    if voice == "me":
        if own is None:
            raise VoiceError("Ta voix n'est plus disponible : choisis une autre voix.")
        return clone.generate(text, own, out)
    key = cfg.get("openai_api_key")
    if not key:
        raise VoiceError("Clé OpenAI manquante : ajoute-la dans Réglages.")
    return openai_voice(text, voice, genre, tier, out, key, character)


def _ffmpeg(args: list[str]) -> None:
    proc = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise VoiceError(f"Traitement de la voix impossible : {proc.stderr[-300:]}")


def shift_pitch(src: Path, out: Path, semitones: float) -> None:
    """Même voix, un peu plus aiguë (+) ou plus grave (-), au même débit."""
    rate = 2 ** (semitones / 12)
    _ffmpeg(["-i", str(src), "-af", f"aresample=44100,asetrate={44100 * rate:.0f},aresample=44100,"
             f"atempo={1 / rate:.5f}", "-ac", "1", "-c:a", "libmp3lame", "-b:a", "128k", str(out)])


def join(parts: list[Path], out: Path, gap: float = 0.25) -> None:
    """Met bout à bout les répliques d'une scène, avec un court silence entre deux voix."""
    inputs, chains = [], []
    for i, part in enumerate(parts):
        inputs += ["-i", str(part)]
        pad = f",apad=pad_dur={gap}" if i < len(parts) - 1 else ""
        chains.append(f"[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=mono{pad}[p{i}]")
    labels = "".join(f"[p{i}]" for i in range(len(parts)))
    chains.append(f"{labels}concat=n={len(parts)}:v=0:a=1[out]")
    _ffmpeg([*inputs, "-filter_complex", ";".join(chains), "-map", "[out]", "-ac", "1",
             "-c:a", "libmp3lame", "-b:a", "128k", str(out)])
