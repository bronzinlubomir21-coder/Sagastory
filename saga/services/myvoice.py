"""La voix du client : enregistrement guidé dans le navigateur, avec son accord.

Le client lit à voix haute une phrase d'accord puis quelques phrases tirées au hasard.
Rien n'est importé : chaque phrase est enregistrée en direct, sur la page. Les phrases
sont vérifiées (durée, volume), puis assemblées en un court extrait de référence qui
sert à faire parler sa voix dans SES vidéos, et seulement les siennes.

Réservé aux personnes majeures. Le client peut tout effacer à tout moment ; tout est
aussi effacé avec son compte. Réglage admin : off, admin (test) ou all.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import random
import shutil
import subprocess
import time
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import settings_store as cfg
from ..config import get_settings
from ..db import utcnow
from ..models import User, UserVoice
from . import profile

SENTENCES = 8               # phrases à lire, en plus de la phrase d'accord
MAX_UPLOAD = 6 * 1024 * 1024
MIN_SECONDS, MAX_SECONDS = 1.5, 30.0
MIN_VOLUME_DB = -45.0       # en dessous : quasi silence
REFERENCE_SECONDS = 25.0
LINK_MINUTES = 15
ABANDON_DAYS = 7          # enregistrement commencé puis abandonné : effacé après 7 jours
OWN_VOICES = ("me", "me_all")  # ma voix pour le narrateur, ou pour tout le monde (avec variantes)

CONSENT = {
    "fr": "Je m'appelle {name}, j'ai plus de dix-huit ans, c'est bien ma voix, et j'accepte que SagaStory "
          "l'utilise pour mes propres vidéos.",
    "en": "My name is {name}, I am over eighteen, this is my own voice, and I agree that SagaStory may use "
          "it for my own videos.",
}
POOL = {
    "fr": [
        "Le vent soufflait si fort ce soir-là que les volets claquaient contre les murs.",
        "Elle ouvrit la lettre lentement, sans savoir qu'elle allait tout changer.",
        "Au bout du couloir, une lumière vacillait derrière la porte entrouverte.",
        "Il faut partir maintenant, avant que la marée ne recouvre le chemin.",
        "Personne au village ne se souvenait d'avoir vu cette maison allumée.",
        "Tu crois vraiment qu'on peut lui faire confiance après tout ça ?",
        "Le train s'arrêta en pleine campagne, et les lumières s'éteignirent d'un coup.",
        "Quelle surprise ! Je ne pensais pas te revoir ici, après toutes ces années.",
        "Doucement, sans un bruit, il referma le carnet et le glissa dans sa poche.",
        "Écoute bien : la réponse est cachée dans la dernière page du livre.",
        "Les étoiles brillaient au-dessus du lac, immobiles et silencieuses.",
        "Non, attends ! Ne touche surtout pas à ce bouton rouge !",
        "Chaque matin, la vieille horloge sonnait sept coups, puis se taisait.",
        "On raconte qu'un trésor dort sous le phare depuis plus de cent ans.",
        "Je suis désolée, je n'aurais jamais dû te mentir.",
        "La pluie tambourinait sur le toit pendant que la ville dormait.",
    ],
    "en": [
        "The wind was blowing so hard that night that the shutters banged against the walls.",
        "She opened the letter slowly, unaware that it would change everything.",
        "At the end of the hallway, a light flickered behind the half-open door.",
        "We have to leave now, before the tide covers the path.",
        "Nobody in the village remembered ever seeing that house lit up.",
        "Do you really think we can trust him after all this?",
        "The train stopped in the middle of the countryside, and the lights went out at once.",
        "What a surprise! I never thought I'd see you here again, after all these years.",
        "Quietly, without a sound, he closed the notebook and slipped it into his pocket.",
        "Listen carefully: the answer is hidden on the last page of the book.",
        "The stars were shining above the lake, still and silent.",
        "No, wait! Whatever you do, don't touch that red button!",
        "Every morning, the old clock struck seven times, then fell silent.",
        "They say a treasure has been sleeping under the lighthouse for over a hundred years.",
        "I'm sorry, I never should have lied to you.",
        "The rain drummed on the roof while the city slept.",
    ],
}


class TakeError(Exception):
    """Un enregistrement refusé, avec un message pour le client (à traduire)."""


def folder(user_id: int) -> Path:
    return Path(get_settings().data_dir).resolve() / "voices" / str(int(user_id))


def reference_path(user_id: int) -> Path:
    return folder(user_id) / "reference.mp3"


def allowed(db: Session, user: User) -> bool:
    mode = cfg.get("own_voice_mode", db)
    if mode == "off" or not profile.is_adult(user):
        return False
    return mode == "all" or user.is_admin


def get(db: Session, user: User) -> UserVoice | None:
    return db.scalar(select(UserVoice).where(UserVoice.user_id == user.id))


def ready(db: Session, user: User) -> bool:
    row = get(db, user)
    return (row is not None and row.status == "ready" and allowed(db, user)
            and reference_path(user.id).exists())


def script(row: UserVoice) -> list[str]:
    return json.loads(row.script_json or "[]")


def takes(row: UserVoice) -> dict[int, float]:
    return {int(k): v for k, v in json.loads(row.takes_json or "{}").items()}


def start(db: Session, user: User) -> UserVoice:
    """Nouvel enregistrement : la phrase d'accord, puis des phrases tirées au hasard."""
    lang = user.lang if user.lang in POOL else "en"
    name = (user.first_name or "").strip() or user.customer_no
    lines = [CONSENT[lang].format(name=name)] + random.sample(POOL[lang], SENTENCES)
    delete_files(user.id)
    row = get(db, user)
    if row is None:
        row = UserVoice(user_id=user.id)
        db.add(row)
    row.status, row.language, row.seconds = "recording", lang, 0.0
    row.script_json = json.dumps(lines, ensure_ascii=False)
    row.takes_json = "{}"
    row.consent_text, row.consent_at = None, None
    row.created_at = row.updated_at = utcnow()
    db.flush()
    return row


def _ffmpeg(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["ffmpeg", "-y", "-hide_banner", "-nostats", *args], capture_output=True, text=True)


def _measure(path: Path) -> tuple[float, float]:
    """(durée en secondes, volume moyen en dB)."""
    proc = _ffmpeg(["-i", str(path), "-af", "volumedetect", "-f", "null", "-"])
    duration, volume = 0.0, -99.0
    for line in proc.stderr.splitlines():
        if "Duration:" in line and "N/A" not in line:
            h, m, s = line.split("Duration:")[1].split(",")[0].strip().split(":")
            duration = int(h) * 3600 + int(m) * 60 + float(s)
        if "mean_volume:" in line:
            volume = float(line.split("mean_volume:")[1].split("dB")[0])
    return duration, volume


def save_take(db: Session, row: UserVoice, index: int, data: bytes) -> float:
    """Garde l'enregistrement d'une phrase s'il est utilisable. Renvoie sa durée."""
    if row.status != "recording" or not 0 <= index < len(script(row)):
        raise TakeError("Cet enregistrement n'est plus attendu. Recharge la page.")
    if not data or len(data) > MAX_UPLOAD:
        raise TakeError("Enregistrement vide ou trop long. Réessaie.")
    base = folder(row.user_id)
    base.mkdir(parents=True, exist_ok=True)
    raw, out = base / f"take_{index:02d}.upload", base / f"take_{index:02d}.wav"
    raw.write_bytes(data)
    try:
        proc = _ffmpeg(["-loglevel", "error", "-i", str(raw), "-vn", "-ac", "1", "-ar", "24000", str(out)])
    finally:
        raw.unlink(missing_ok=True)
    if proc.returncode != 0 or not out.exists():
        raise TakeError("Ce son n'a pas pu être lu. Réessaie.")
    seconds, volume = _measure(out)
    if seconds < MIN_SECONDS:
        out.unlink(missing_ok=True)
        raise TakeError("Trop court : lis toute la phrase.")
    if seconds > MAX_SECONDS:
        out.unlink(missing_ok=True)
        raise TakeError("Trop long : lis seulement la phrase.")
    if volume < MIN_VOLUME_DB:
        out.unlink(missing_ok=True)
        raise TakeError("On ne t'entend presque pas : rapproche-toi du micro.")
    done = takes(row)
    done[index] = round(seconds, 2)
    row.takes_json = json.dumps(done)
    row.updated_at = utcnow()
    db.flush()
    return seconds


def complete(row: UserVoice) -> bool:
    return len(takes(row)) == len(script(row))


def finish(db: Session, row: UserVoice) -> None:
    """Assemble les phrases en un extrait de référence ; l'accord lu est gardé à part."""
    if row.status != "recording" or not complete(row):
        raise TakeError("Il manque des phrases.")
    base = folder(row.user_id)
    parts = [base / f"take_{i:02d}.wav" for i in range(1, len(script(row)))]
    inputs, chains = [], []
    for i, part in enumerate(parts):
        inputs += ["-i", str(part)]
        chains.append(f"[{i}:a]silenceremove=start_periods=1:start_threshold=-45dB:"
                      f"stop_periods=1:stop_duration=0.4:stop_threshold=-45dB,apad=pad_dur=0.3[p{i}]")
    labels = "".join(f"[p{i}]" for i in range(len(parts)))
    chains.append(f"{labels}concat=n={len(parts)}:v=0:a=1,loudnorm=I=-18:TP=-1.5,"
                  f"atrim=0:{REFERENCE_SECONDS}[out]")
    ref = reference_path(row.user_id)
    proc = _ffmpeg(["-loglevel", "error", *inputs, "-filter_complex", ";".join(chains), "-map", "[out]",
                    "-ac", "1", "-ar", "24000", "-c:a", "libmp3lame", "-b:a", "96k", str(ref)])
    if proc.returncode != 0:
        raise TakeError("L'assemblage de ta voix a échoué. Réessaie.")
    # Preuve de l'accord : la phrase lue est gardée ; les autres prises ne servent plus
    _ffmpeg(["-loglevel", "error", "-i", str(base / "take_00.wav"), "-c:a", "libmp3lame", "-b:a", "64k",
             str(base / "consent.mp3")])
    for part in base.glob("take_*.wav"):
        part.unlink(missing_ok=True)
    row.seconds = round(_measure(ref)[0], 1)
    row.status = "ready"
    row.consent_text = script(row)[0]
    row.consent_at = utcnow()
    row.updated_at = utcnow()
    db.flush()


def delete_files(user_id: int) -> None:
    shutil.rmtree(folder(user_id), ignore_errors=True)


def delete(db: Session, user: User) -> bool:
    row = get(db, user)
    delete_files(user.id)
    if row is None:
        return False
    db.delete(row)
    return True


# --- Lien temporaire vers l'extrait de référence (pour le service qui fabrique la voix) ---

def _sign(payload: str) -> str:
    key = hashlib.sha256(("voice-link:" + get_settings().secret_key).encode()).digest()
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()[:40]


def link_token(user_id: int, now: float | None = None) -> str:
    expires = int((now or time.time()) + LINK_MINUTES * 60)
    payload = f"{int(user_id)}.{expires}"
    return f"{payload}.{_sign(payload)}"


def check_token(token: str, now: float | None = None) -> int | None:
    """Renvoie le compte si le lien est authentique et pas encore expiré."""
    try:
        user_id, expires, sig = token.split(".")
        if not hmac.compare_digest(sig, _sign(f"{int(user_id)}.{int(expires)}")):
            return None
        if int(expires) < (now or time.time()):
            return None
        return int(user_id)
    except (ValueError, TypeError):
        return None


def reference_url(user_id: int) -> str:
    return f"{get_settings().base_url.rstrip('/')}/voix-ref/{link_token(user_id)}.mp3"
