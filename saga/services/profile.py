"""Identité du client : prénom, nom, téléphone, date de naissance (contrôle de l'âge)."""
from __future__ import annotations

import re
from datetime import date

NAME_RE = re.compile(r"^[^\W\d_](?:[^\W\d_]|[ '’\-.])*$")


def clean_name(value: str) -> str | None:
    """Prénom ou nom : lettres (accents compris), espaces, tirets, apostrophes ; 80 caractères max."""
    value = " ".join((value or "").split())
    if not value or len(value) > 80 or not NAME_RE.match(value):
        return None
    return value


def clean_phone(value: str) -> str | None:
    """Numéro de téléphone : « + » facultatif puis 6 à 15 chiffres (espaces, points, tirets ignorés)."""
    value = (value or "").strip()
    if not value:
        return ""
    if not re.fullmatch(r"\+?[\d\s.\-()]{6,25}", value):
        return None
    digits = re.sub(r"\D", "", value)
    if not 6 <= len(digits) <= 15:
        return None
    return ("+" if value.startswith("+") else "") + digits


def parse_birth_date(value: str) -> date | None:
    try:
        born = date.fromisoformat((value or "").strip())
    except ValueError:
        return None
    if born > date.today() or born.year < 1900:
        return None
    return born


def age_on(born: date, today: date | None = None) -> int:
    today = today or date.today()
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


def is_adult(user) -> bool:
    """18 ans ou plus (date de naissance connue), ou l'admin. Sans date connue : non."""
    if getattr(user, "is_admin", False):
        return True
    born = getattr(user, "birth_date", None)
    return born is not None and age_on(born) >= 18
