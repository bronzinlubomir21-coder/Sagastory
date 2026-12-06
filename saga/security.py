"""Sécurité : mots de passe, sessions, jetons, chiffrement des secrets, CSRF."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .config import get_settings

_ph = PasswordHasher()

SESSION_COOKIE = "ss_session"
CSRF_COOKIE = "ss_csrf"
LANG_COOKIE = "ss_lang"
SESSION_DAYS = 30
ADMIN_SESSION_HOURS = 12


def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(password: str, hashed: str) -> bool:
    try:
        return _ph.verify(hashed, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_problem(password: str) -> str | None:
    """Renvoie la raison du refus d'un mot de passe, ou None s'il convient."""
    if len(password) < 10:
        return "too_short"
    if len(password) > 200:
        return "too_long"
    if password.lower() in {"motdepasse", "password12", "azertyuiop", "1234567890", "0123456789"}:
        return "too_common"
    return None


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def hash_ip(ip: str | None) -> str | None:
    """Empreinte de l'adresse IP (jamais stockée en clair)."""
    if not ip:
        return None
    key = get_settings().secret_key.encode()
    return hmac.new(key, ip.encode(), hashlib.sha256).hexdigest()[:32]


def _fernet() -> Fernet:
    hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"sagastory", info=b"settings-encryption")
    key = hkdf.derive(get_settings().secret_key.encode())
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(value: str) -> str | None:
    try:
        return _fernet().decrypt(value.encode()).decode()
    except (InvalidToken, ValueError):
        return None


def csrf_valid(cookie_value: str | None, form_value: str | None) -> bool:
    if not cookie_value or not form_value:
        return False
    return hmac.compare_digest(cookie_value, form_value)


def mask(secret: str | None) -> str:
    if not secret:
        return ""
    return "•" * 8 + secret[-4:]


def session_lifetime(is_admin: bool) -> timedelta:
    return timedelta(hours=ADMIN_SESSION_HOURS) if is_admin else timedelta(days=SESSION_DAYS)
