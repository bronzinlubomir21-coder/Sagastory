"""Traductions : le français sert de clé, chaque langue a son fichier JSON.

Dans les gabarits : {{ _("Créer ma première histoire") }} ou
{{ _("Il te reste {n} vidéos", n=3) }}. Une phrase non traduite s'affiche
en français.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

UI_LANGS = ("fr", "en")
UI_LANG_NAMES = {"fr": "Français", "en": "English"}
_DIR = Path(__file__).parent / "i18n"


@lru_cache
def _catalog(lang: str) -> dict[str, str]:
    path = _DIR / f"{lang}.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def translate(lang: str, text: str, **kw) -> str:
    out = text if lang == "fr" else _catalog(lang).get(text, text)
    if kw:
        try:
            out = out.format(**kw)
        except (KeyError, IndexError, ValueError):
            pass
    return out


def best_lang(accept_language: str | None) -> str:
    """Choisit la langue du téléphone parmi celles du site."""
    if not accept_language:
        return "fr"
    weighted = []
    for part in accept_language.split(","):
        bits = part.strip().split(";q=")
        code = bits[0].split("-")[0].lower()
        try:
            q = float(bits[1]) if len(bits) > 1 else 1.0
        except ValueError:
            q = 0.0
        weighted.append((q, code))
    for _q, code in sorted(weighted, reverse=True):
        if code in UI_LANGS:
            return code
    return "en"


def normalize(lang: str | None) -> str:
    return lang if lang in UI_LANGS else "fr"
