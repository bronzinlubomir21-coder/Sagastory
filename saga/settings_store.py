"""Réglages modifiables depuis l'espace admin.

Les valeurs secrètes (clés d'API, mot de passe SMTP) sont chiffrées en base.
Une valeur saisie en admin prend le dessus sur la variable d'environnement.
"""
from __future__ import annotations

import time

from sqlalchemy.orm import Session

from .config import get_settings
from .db import new_session, utcnow
from .models import Setting
from .security import decrypt, encrypt

# clé -> (valeur par défaut, secret ?, variable d'environnement de repli)
DEFAULTS: dict[str, tuple[str, bool, str | None]] = {
    # Fournisseurs d'IA
    "anthropic_api_key": ("", True, "anthropic_api_key"),
    "openai_api_key": ("", True, "openai_api_key"),
    "fal_api_key": ("", True, "fal_key"),
    "text_model": ("claude-opus-5-5", False, None),
    "text_effort": ("medium", False, None),
    "image_provider": ("openai", False, None),           # openai | fal | demo
    "image_model_standard": ("gpt-image-1-mini", False, None),
    "image_model_premium": ("gpt-image-1-mini", False, None),
    "image_quality_standard": ("low", False, None),
    "image_quality_premium": ("medium", False, None),
    "fal_model_standard": ("fal-ai/flux/schnell", False, None),
    "fal_model_premium": ("fal-ai/flux/dev", False, None),
    # Vraie vidéo IA (fal.ai) : off | admin (test, seulement les vidéos de l'admin) | all
    "ai_video_mode": ("admin", False, None),
    "fal_video_model": ("fal-ai/ltx-2.3/text-to-video/fast", False, None),
    "video_clip_seconds": ("6", False, None),
    "ai_video_style": ("cartoon3d", False, None),         # cartoon3d | cartoon2d | realiste
    # Bruitages d'ambiance sous la voix (fal.ai) : on | off
    "sfx_mode": ("on", False, None),
    "dialogue_voices": ("on", False, None),
    "own_voice_mode": ("admin", False, None),
    "fal_clone_model": ("fal-ai/chatterbox/text-to-speech/multilingual", False, None),
    "price_clone_per_1k_chars": ("0.025", False, None),
    "fal_sfx_model": ("fal-ai/elevenlabs/sound-effects/v3", False, None),
    "voice_provider": ("openai", False, None),           # openai | demo
    "voice_model_standard": ("gpt-4o-mini-tts", False, None),
    "voice_model_premium": ("gpt-4o-mini-tts", False, None),
    # Coûts estimés (en dollars), modifiables si les fournisseurs changent leurs prix
    "usd_to_eur": ("0.92", False, None),
    "price_text_in_per_mtok": ("4.00", False, None),
    "price_text_out_per_mtok": ("20.00", False, None),
    "price_image_standard": ("0.006", False, None),
    "price_image_premium": ("0.02", False, None),
    "price_voice_per_1k_chars": ("0.015", False, None),
    "price_video_per_second": ("0.06", False, None),
    "price_sfx_per_second": ("0.002", False, None),
    # Alerte de dépense de l'admin
    "spend_alert_eur": ("20", False, None),
    "spend_alert_last_day": ("", False, None),
    # Contenu
    "enabled_genres": ("mystere", False, None),
    "min_age": ("15", False, None),
    "max_signups_per_ip": ("3", False, None),
    "indexing_enabled": ("0", False, None),
    # Site fermé : le public voit « Bientôt disponible », l'admin voit tout
    "site_public": ("0", False, None),
    # Paiement (« 0 » : nouveaux achats en pause, les abonnements en cours continuent)
    "payments_enabled": ("1", False, None),
    "stripe_secret_key": ("", True, "stripe_secret_key"),
    "stripe_webhook_secret": ("", True, "stripe_webhook_secret"),
    "stripe_price_essentiel": ("", False, None),
    "stripe_price_createur": ("", False, None),
    "stripe_price_pro": ("", False, None),
    "stripe_price_pack_hd": ("", False, None),
    "stripe_price_pack_premium": ("", False, None),
    "stripe_portal_config": ("", False, None),
    # Boutique : prix d'une vidéo par formule (euros TTC), produits Stripe créés au premier achat
    "shop_price_standard": ("6", False, None),
    "shop_price_hd": ("8", False, None),
    "shop_price_premium": ("9", False, None),
    "shop_price_elite": ("20", False, None),
    "shop_price_prestige": ("35", False, None),
    "shop_price_diamant": ("45", False, None),
    "stripe_product_standard": ("", False, None),
    "stripe_product_hd": ("", False, None),
    "stripe_product_premium": ("", False, None),
    "stripe_product_elite": ("", False, None),
    "stripe_product_prestige": ("", False, None),
    "stripe_product_diamant": ("", False, None),
    # E-mail
    "smtp_host": ("smtp.hostinger.com", False, None),
    "smtp_port": ("465", False, None),
    "smtp_user": ("contact@sagastory.fr", False, None),
    "smtp_password": ("", True, "smtp_password"),
    "mail_from": ("SagaStory <contact@sagastory.fr>", False, None),
    "contact_email": ("contact@sagastory.fr", False, None),
    # Identité légale (pages légales) : vide = affiché entre crochets
    "legal_editor": ("", False, None),
    "legal_address": ("", False, None),
    "legal_registration": ("", False, None),
    "legal_vat": ("", False, None),
    "legal_phone": ("", False, None),
    "legal_director": ("", False, None),
    "legal_host": ("Hostinger International Ltd, 61 Lordou Vironos Street, 6023 Larnaca, Chypre", False, None),
    "legal_mediator_name": ("", False, None),
    "legal_mediator_url": ("", False, None),
    "legal_ai_providers": ("Anthropic (texte), OpenAI (images et voix)", False, None),
    "legal_email_provider": ("Hostinger (e-mail)", False, None),
    # Création de l'admin
    "setup_done": ("0", False, None),
}

_cache: dict[str, tuple[float, str]] = {}
_TTL = 10.0


def _read(db: Session, key: str) -> str | None:
    row = db.get(Setting, key)
    if row is None or row.value == "":
        return None
    if row.is_secret:
        return decrypt(row.value)
    return row.value


def get(key: str, db: Session | None = None) -> str:
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and now - hit[0] < _TTL:
        return hit[1]
    default, _secret, env = DEFAULTS.get(key, ("", False, None))
    own = db is None
    db = db or new_session()
    try:
        value = _read(db, key)
    finally:
        if own:
            db.close()
    if value is None and env:
        value = getattr(get_settings(), env, None) or None
    if value is None:
        value = default
    _cache[key] = (now, value)
    return value


def get_int(key: str, db: Session | None = None) -> int:
    try:
        return int(float(get(key, db)))
    except ValueError:
        return int(float(DEFAULTS[key][0] or 0))


def get_float(key: str, db: Session | None = None) -> float:
    try:
        return float(get(key, db))
    except ValueError:
        return float(DEFAULTS[key][0] or 0)


def get_bool(key: str, db: Session | None = None) -> bool:
    return get(key, db) in ("1", "true", "yes", "on")


def is_secret(key: str) -> bool:
    return DEFAULTS.get(key, ("", False, None))[1]


def set_value(db: Session, key: str, value: str) -> None:
    if key not in DEFAULTS:
        raise KeyError(key)
    secret = DEFAULTS[key][1]
    row = db.get(Setting, key)
    stored = encrypt(value) if (secret and value) else value
    if row is None:
        db.add(Setting(key=key, value=stored, is_secret=secret, updated_at=utcnow()))
    else:
        row.value = stored
        row.is_secret = secret
        row.updated_at = utcnow()
    _cache.pop(key, None)


def is_set(key: str, db: Session | None = None) -> bool:
    return bool(get(key, db))


def clear_cache() -> None:
    _cache.clear()
