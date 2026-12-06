"""Configuration lue dans les variables d'environnement (fichier .env en local).

Les clés des fournisseurs (IA, Stripe, SMTP) peuvent aussi être saisies dans
l'espace admin : elles sont alors chiffrées en base et prennent le dessus.
"""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_SECRET = "dev-secret-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "SagaStory"
    base_url: str = "http://localhost:8000"
    database_url: str = "sqlite:///./data/saga.db"
    redis_url: str | None = None
    secret_key: str = DEV_SECRET
    # rq : file Redis + worker séparé (production) ; thread : fabrication dans
    # un fil du serveur web (développement) ; inline : immédiat (tests).
    jobs_mode: str = "thread"
    data_dir: str = "./data"
    cookie_secure: bool = False
    default_lang: str = "fr"
    # Création du compte admin : lien /setup/<SETUP_TOKEN>, utilisable une fois.
    setup_token: str | None = None
    admin_email: str = "contact@sagastory.fr"
    # Clés optionnelles par variables d'environnement (l'admin peut les saisir
    # dans Réglages ; la valeur saisie en admin est prioritaire).
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    fal_key: str | None = None
    stripe_secret_key: str | None = None
    stripe_webhook_secret: str | None = None
    smtp_password: str | None = None
    testing: bool = False

    @property
    def is_production(self) -> bool:
        return self.base_url.startswith("https://")


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    if s.is_production and s.secret_key == DEV_SECRET and not s.testing:
        raise RuntimeError("SECRET_KEY doit être défini en production")
    return s
