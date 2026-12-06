"""Quel fournisseur sert à quoi, selon les clés saisies dans Réglages.

Sans clé, une étape passe en mode démonstration (texte type, images de
démonstration, voix muette). Les clients ne peuvent lancer une vidéo que si
toutes les étapes ont un vrai fournisseur ; l'admin peut toujours tester.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from .. import settings_store as cfg


def providers(db: Session | None = None) -> dict[str, str]:
    text = "anthropic" if cfg.is_set("anthropic_api_key", db) else "demo"

    wanted = cfg.get("image_provider", db)
    if wanted == "fal":
        image = "fal" if cfg.is_set("fal_api_key", db) else "demo"
    elif wanted == "openai":
        image = "openai" if cfg.is_set("openai_api_key", db) else "demo"
    else:
        image = "demo"

    wanted = cfg.get("voice_provider", db)
    voice = "openai" if wanted == "openai" and cfg.is_set("openai_api_key", db) else "demo"
    return {"text": text, "image": image, "voice": voice}


def pipeline_ready(db: Session | None = None) -> bool:
    return "demo" not in providers(db).values()
