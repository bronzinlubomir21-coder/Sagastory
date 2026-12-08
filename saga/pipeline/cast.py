"""Distribution des voix d'une histoire : le narrateur et chaque personnage qui parle.

Le narrateur garde la voix choisie par l'auteur. Chaque personnage qui parle reçoit sa
propre voix, de son genre, jamais celle du narrateur ni celle d'un autre personnage.
Quand il n'y a plus de voix libre de ce genre, une voix déjà prise est reprise un peu
plus aiguë ou plus grave (variante), pour qu'on ne l'entende jamais deux fois à
l'identique. La distribution est gardée avec l'histoire : un personnage garde sa voix
d'un épisode à l'autre.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from ..plans import VOICE_INFO

NARRATOR = "narrator"
OWN = "me"  # la voix enregistrée par le client
# Ma voix pour tout le monde : chaque personnage la reçoit transformée (plus aiguë pour une femme,
# plus grave pour un homme), jamais deux fois la même variante
OWN_PITCHES = {"f": (3, 5, 7, 2, 9), "m": (-3, -5, -7, -2, -9), "x": (4, -4, 6, -6, 8, -8)}
MAX_ROLES = 8  # personnages avec une voix, par histoire
# Ordre de préférence des voix de personnage, par genre
POOL = {
    "m": ("echo", "ash", "fable", "verse", "ballad", "onyx"),
    "f": ("nova", "shimmer", "sage", "coral"),
    "x": ("alloy",),
}
PITCHES = (2, -2, 4, -4)  # variantes : demi-tons au-dessus ou au-dessous


@dataclass
class Role:
    name: str
    voice: str
    gender: str = "x"
    pitch: int = 0
    hint: str = ""


def key(name: str) -> str:
    return " ".join(str(name).split()).casefold()


def load(text: str | None) -> dict[str, Role]:
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return {}
    roles = {}
    for k, v in (data.items() if isinstance(data, dict) else []):
        if isinstance(v, dict) and (v.get("voice") in VOICE_INFO or v.get("voice") == OWN):
            roles[k] = Role(name=str(v.get("name") or k)[:60], voice=v["voice"], gender=str(v.get("gender", "x"))[:1],
                            pitch=int(v.get("pitch") or 0), hint=str(v.get("hint", ""))[:120])
    return roles


def dump(roles: dict[str, Role]) -> str:
    return json.dumps({k: asdict(r) for k, r in roles.items()}, ensure_ascii=False)


def _pick(gender: str, narrator: str, taken: set[tuple[str, int]]) -> tuple[str, int]:
    """Une voix libre du bon genre, sinon une variante d'une voix de ce genre."""
    pool = POOL.get(gender) or tuple(VOICE_INFO)
    busy = {v for v, _ in taken} | {narrator}
    for v in pool:
        if v not in busy:
            return v, 0
    if gender == "x":  # genre inconnu : n'importe quelle voix libre
        for v in VOICE_INFO:
            if v not in busy:
                return v, 0
    # Plus de voix libre : une variante, en reprenant d'abord les voix des personnages, la voix du narrateur en dernier
    order = [v for v in pool if v != narrator] + [v for v in pool if v == narrator]
    for pitch in PITCHES:
        for v in order:
            if (v, pitch) not in taken:
                return v, pitch
    return order[0], PITCHES[-1]


def _pick_own(gender: str, taken: set[tuple[str, int]]) -> tuple[str, int]:
    """Ma voix pour tout le monde : une variante pas encore prise."""
    for pitch in OWN_PITCHES.get(gender, OWN_PITCHES["x"]) + OWN_PITCHES["x"]:
        if (OWN, pitch) not in taken:
            return OWN, pitch
    return OWN, 10


def assign(roles: dict[str, Role], narrator: str, cast: list[dict], speakers: list[str]) -> dict[str, Role]:
    """Donne une voix à chaque personnage qui parle et n'en a pas encore.

    cast : les personnages décrits par l'écriture (name, gender f/m, voice = indication de ton).
    speakers : les noms qui parlent vraiment dans cet épisode."""
    roles = dict(roles)
    described = {key(c.get("name", "")): c for c in cast if isinstance(c, dict) and key(c.get("name", ""))}
    taken = {("me" if narrator == "me_all" else narrator, 0)} | {(r.voice, r.pitch) for r in roles.values()}
    for name in speakers:
        k = key(name)
        if not k or k == NARRATOR or k in roles or len(roles) >= MAX_ROLES:
            continue
        info = described.get(k, {})
        gender = info.get("gender") if info.get("gender") in ("f", "m") else "x"
        voice, pitch = _pick_own(gender, taken) if narrator == "me_all" else _pick(gender, narrator, taken)
        roles[k] = Role(name=" ".join(str(name).split())[:60], voice=voice, gender=gender, pitch=pitch,
                        hint=" ".join(str(info.get("voice", "")).split())[:120])
        taken.add((voice, pitch))
    return roles


def segments(lines: list, roles: dict[str, Role]) -> list[tuple[Role | None, str]]:
    """Les répliques d'une scène, regroupées quand la même voix parle plusieurs fois de suite.

    None = le narrateur (ou un nom inconnu, lu par le narrateur)."""
    out: list[tuple[Role | None, str]] = []
    for line in lines:
        role = roles.get(key(line.speaker))
        text = " ".join(line.text.split())
        if not text:
            continue
        if out and out[-1][0] is role:
            out[-1] = (role, f"{out[-1][1]} {text}")
        else:
            out.append((role, text))
    return out


def label(roles: dict[str, Role]) -> list[tuple[str, str, bool]]:
    """Pour l'affichage : (personnage, voix, variante ou non)."""
    return [(r.name, r.voice, bool(r.pitch)) for r in roles.values()]
