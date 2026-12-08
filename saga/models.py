"""Tables de la base. Toutes les dates sont en UTC (sans fuseau)."""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (Boolean, Date, DateTime, ForeignKey, Integer, String, Text,
                        UniqueConstraint, Float)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base, utcnow


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_no: Mapped[str] = mapped_column(String(12), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    # Identité (demandée à l'inscription ; vide pour les comptes créés avant)
    first_name: Mapped[str | None] = mapped_column(String(80))
    last_name: Mapped[str | None] = mapped_column(String(80))
    phone: Mapped[str | None] = mapped_column(String(20))
    birth_date: Mapped[date | None] = mapped_column(Date)
    role: Mapped[str] = mapped_column(String(10), default="user")  # user | admin
    lang: Mapped[str] = mapped_column(String(5), default="fr")
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(12), default="active")  # active | suspended
    suspended_reason: Mapped[str | None] = mapped_column(Text)
    signup_ip_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    sessions_valid_after: Mapped[datetime | None] = mapped_column(DateTime)
    # Compte inactif depuis 2 ans : prévenu par e-mail, puis supprimé 30 jours après
    inactivity_warned_at: Mapped[datetime | None] = mapped_column(DateTime)

    # Abonnement Stripe
    stripe_customer_id: Mapped[str | None] = mapped_column(String(64), index=True)
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(64), index=True)
    sub_plan: Mapped[str | None] = mapped_column(String(16))      # forfait payé pour la période en cours
    sub_status: Mapped[str | None] = mapped_column(String(20))
    sub_period_start: Mapped[datetime | None] = mapped_column(DateTime)
    sub_period_end: Mapped[datetime | None] = mapped_column(DateTime)
    sub_cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, default=False)
    pending_plan: Mapped[str | None] = mapped_column(String(16))  # baisse prévue au prochain mois
    past_due_since: Mapped[datetime | None] = mapped_column(DateTime)
    ever_paid: Mapped[bool] = mapped_column(Boolean, default=False)
    active_promo_id: Mapped[int | None] = mapped_column(Integer)  # code promo en cours (un seul à la fois)

    # Abonnement de la boutique : N crédits d'une formule, achetés chaque jour, semaine ou mois.
    # Les crédits déjà reçus restent au client après l'arrêt.
    credit_sub_id: Mapped[str | None] = mapped_column(String(64), index=True)
    credit_sub_tier: Mapped[str | None] = mapped_column(String(12))      # standard | hd | premium
    credit_sub_qty: Mapped[int | None] = mapped_column(Integer)
    credit_sub_interval: Mapped[str | None] = mapped_column(String(8))   # day | week | month
    credit_sub_status: Mapped[str | None] = mapped_column(String(20))
    credit_sub_period_end: Mapped[datetime | None] = mapped_column(DateTime)  # prochain prélèvement
    credit_sub_amount: Mapped[int | None] = mapped_column(Integer)       # dernier prélèvement payé (centimes)
    credit_sub_since: Mapped[datetime | None] = mapped_column(DateTime)  # création (le plus récent l'emporte)

    # Forfait offert (partenaire) ou imposé par l'admin
    comp_plan: Mapped[str | None] = mapped_column(String(16))
    comp_until: Mapped[datetime | None] = mapped_column(DateTime)
    comp_reason: Mapped[str | None] = mapped_column(String(16))  # partner | admin
    # Compte entreprise (B2B) : les factures portent ces informations
    is_business: Mapped[bool | None] = mapped_column(Boolean, default=False)
    company_name: Mapped[str | None] = mapped_column(String(120))
    siret: Mapped[str | None] = mapped_column(String(14), index=True)
    vat_number: Mapped[str | None] = mapped_column(String(20))
    address_line: Mapped[str | None] = mapped_column(String(200))
    postal_code: Mapped[str | None] = mapped_column(String(12))
    city: Mapped[str | None] = mapped_column(String(80))
    country: Mapped[str | None] = mapped_column(String(2))
    # Création illimitée accordée par l'admin : les vidéos de cette formule ne prennent pas de
    # crédit, et l'espace est sans limite (formule vide = Pro, pour un accord d'avant la boutique)
    unlimited: Mapped[bool | None] = mapped_column(Boolean, default=False)
    unlimited_tier: Mapped[str | None] = mapped_column(String(12))   # standard | hd | premium
    # A reçu des crédits ou la création illimitée de l'admin : même espace qu'un client qui a payé
    gifted: Mapped[bool | None] = mapped_column(Boolean, default=False)
    # Accès avant l'ouverture : voit le site même quand il est fermé au public
    early_access: Mapped[bool | None] = mapped_column(Boolean, default=False)
    # Fin d'un accès payant ou offert : les vidéos en trop restent 30 jours
    paid_ended_at: Mapped[datetime | None] = mapped_column(DateTime)

    # Double vérification (admin)
    totp_secret_enc: Mapped[str | None] = mapped_column(Text)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    totp_last_step: Mapped[int | None] = mapped_column(Integer)

    stories: Mapped[list["Story"]] = relationship(back_populates="user", cascade="all, delete-orphan",
                                                  passive_deletes=True)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


class UserSession(Base):
    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    twofa_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    ip_hash: Mapped[str | None] = mapped_column(String(64))


class EmailToken(Base):
    __tablename__ = "email_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    purpose: Mapped[str] = mapped_column(String(16))  # verify | reset | email_change
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    new_email: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)


class Invitation(Base):
    """Invitation à découvrir le site avant son ouverture (envoyée par l'admin)."""
    __tablename__ = "invitations"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)


class Story(Base):
    __tablename__ = "stories"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    genre: Mapped[str] = mapped_column(String(20))
    language: Mapped[str] = mapped_column(String(10))
    voice: Mapped[str] = mapped_column(String(40), default="")
    voice_cast: Mapped[str | None] = mapped_column(Text)  # voix des personnages (JSON), gardées d'un épisode à l'autre
    # Mini-résumé (3 à 4 lignes) : personnages, lieu, dernier rebondissement
    summary: Mapped[str] = mapped_column(Text, default="")
    # Description visuelle des personnages, pour garder les mêmes visages
    visual_bible: Mapped[str] = mapped_column(Text, default="")
    # Vidéo seule : une histoire complète, avec sa fin, en une seule vidéo (pas de suites)
    single: Mapped[bool | None] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    user: Mapped[User] = relationship(back_populates="stories")
    episodes: Mapped[list["Episode"]] = relationship(back_populates="story", cascade="all, delete-orphan",
                                                     order_by="Episode.number", passive_deletes=True)
    shares: Mapped[list["StoryShare"]] = relationship(back_populates="story", cascade="all, delete-orphan",
                                                      order_by="StoryShare.id", passive_deletes=True)


class StoryShare(Base):
    """Projet partagé entre l'admin et un partenaire. Rien n'est copié : les vidéos restent
    chez celui qui les a créées et ne comptent qu'une fois, dans son espace à lui."""
    __tablename__ = "story_shares"
    __table_args__ = (UniqueConstraint("story_id", "user_id", name="uq_story_share"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    story_id: Mapped[int] = mapped_column(ForeignKey("stories.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)  # qui reçoit
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    story: Mapped[Story] = relationship(back_populates="shares")
    user: Mapped[User] = relationship()


class VideoUsage(Base):
    """Registre des vidéos fabriquées : il reste quand la vidéo est supprimée.

    Le quota du mois se compte ici, pas sur les vidéos encore présentes : supprimer
    une vidéo libère de l'espace, mais ne rend pas une vidéo du mois.
    """
    __tablename__ = "video_usage"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    episode_id: Mapped[int | None] = mapped_column(ForeignKey("episodes.id", ondelete="SET NULL"), index=True)
    source: Mapped[str] = mapped_column(String(8))  # plan | pack | illimite
    counted: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Episode(Base):
    __tablename__ = "episodes"

    id: Mapped[int] = mapped_column(primary_key=True)
    story_id: Mapped[int] = mapped_column(ForeignKey("stories.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    number: Mapped[int] = mapped_column(Integer, default=1)
    prompt: Mapped[str] = mapped_column(Text)  # idée de départ ou suite choisie
    # queued | writing | images | voice | rendering | done | failed | refused
    status: Mapped[str] = mapped_column(String(12), default="queued", index=True)
    progress: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    refusal_reason: Mapped[str | None] = mapped_column(Text)
    tier: Mapped[str] = mapped_column(String(12), default="standard")  # standard | hd | premium
    watermark: Mapped[bool] = mapped_column(Boolean, default=True)
    ai_video: Mapped[bool | None] = mapped_column(Boolean, default=False)  # plans filmés par l'IA
    final: Mapped[bool | None] = mapped_column(Boolean, default=False)  # cet épisode termine l'histoire
    quota_source: Mapped[str] = mapped_column(String(8), default="plan")  # plan | pack | illimite | admin
    pack_id: Mapped[int | None] = mapped_column(ForeignKey("pack_purchases.id", ondelete="SET NULL"))
    counted: Mapped[bool] = mapped_column(Boolean, default=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    script_json: Mapped[str | None] = mapped_column(Text)
    sequels_json: Mapped[str | None] = mapped_column(Text)
    video_path: Mapped[str | None] = mapped_column(String(500))
    thumb_path: Mapped[str | None] = mapped_column(String(500))
    duration_s: Mapped[float | None] = mapped_column(Float)
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    cost_micros: Mapped[int] = mapped_column(Integer, default=0)  # millionièmes d'euro
    is_example: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)

    story: Mapped[Story] = relationship(back_populates="episodes")

    @property
    def in_progress(self) -> bool:
        return self.status in ("queued", "writing", "images", "voice", "rendering")


class PackPurchase(Base):
    """Crédits vidéo : un achat de la boutique, un prélèvement d'abonnement, des crédits offerts par
    l'admin, ou un ancien pack."""
    __tablename__ = "pack_purchases"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # achat (achat unique) | abonnement (un prélèvement) | offert (par l'admin) | pack_hd | pack_premium (anciens packs)
    kind: Mapped[str] = mapped_column(String(16))
    tier: Mapped[str | None] = mapped_column(String(12))  # formule des crédits (vide pour les anciens packs)
    credits_total: Mapped[int] = mapped_column(Integer, default=5)
    credits_used: Mapped[int] = mapped_column(Integer, default=0)
    amount_cents: Mapped[int | None] = mapped_column(Integer)  # montant payé (TTC)
    purchased_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)  # crédits de la boutique : jamais (an 9999)
    # Paiement Stripe qui a donné ces crédits (page de paiement ou facture) : jamais crédité deux fois
    stripe_session_id: Mapped[str | None] = mapped_column(String(100), unique=True)


class Donation(Base):
    """Don volontaire pour soutenir le projet (sans contrepartie). Gardé 10 ans, comme les factures."""
    __tablename__ = "donations"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    customer_no: Mapped[str] = mapped_column(String(16))
    amount_cents: Mapped[int] = mapped_column(Integer)
    stripe_session_id: Mapped[str] = mapped_column(String(100), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PromoCode(Base):
    __tablename__ = "promo_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(12))  # free_months | percent | none (suivi partenaire)
    paid_months: Mapped[int] = mapped_column(Integer, default=0)   # mois payés avant les mois offerts
    free_months: Mapped[int] = mapped_column(Integer, default=0)
    percent: Mapped[int] = mapped_column(Integer, default=0)
    months: Mapped[int] = mapped_column(Integer, default=0)        # durée de la réduction en %
    forever: Mapped[bool] = mapped_column(Boolean, default=False)  # réduction à vie
    plans: Mapped[str] = mapped_column(String(80), default="standard,hd,premium")  # formules visées
    valid_from: Mapped[datetime | None] = mapped_column(DateTime)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime)
    max_redemptions: Mapped[int | None] = mapped_column(Integer)
    once_per_customer: Mapped[bool] = mapped_column(Boolean, default=True)
    new_customers_only: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("partners.id", ondelete="SET NULL"))
    stripe_coupon_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PromoRedemption(Base):
    __tablename__ = "promo_redemptions"
    __table_args__ = (UniqueConstraint("promo_id", "user_id", "stripe_ref", name="uq_redemption"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    promo_id: Mapped[int] = mapped_column(ForeignKey("promo_codes.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    plan: Mapped[str] = mapped_column(String(16))
    stripe_ref: Mapped[str] = mapped_column(String(100), default="")
    free_applied: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Partner(Base):
    __tablename__ = "partners"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True)
    plan: Mapped[str] = mapped_column(String(16), default="pro")
    free_months: Mapped[int] = mapped_column(Integer, default=3)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    free_until: Mapped[datetime] = mapped_column(DateTime)
    # Suite à la fin de la gratuité : normal | temp_discount | lifetime_discount | extend
    end_choice: Mapped[str] = mapped_column(String(20), default="normal")
    end_percent: Mapped[int] = mapped_column(Integer, default=0)
    end_months: Mapped[int] = mapped_column(Integer, default=0)
    end_coupon_id: Mapped[str | None] = mapped_column(String(64))
    reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    notes: Mapped[str] = mapped_column(Text, default="")

    user: Mapped[User] = relationship()


class ContactMessage(Base):
    __tablename__ = "contact_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(12))  # question | report
    email: Mapped[str] = mapped_column(String(255))
    message: Mapped[str] = mapped_column(Text)
    reference: Mapped[str] = mapped_column(String(500), default="")
    lang: Mapped[str] = mapped_column(String(5), default="fr")
    status: Mapped[str] = mapped_column(String(10), default="open")  # open | closed
    decision: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class ModerationEvent(Base):
    """Idée refusée par la modération (gardée 90 jours pour vérification)."""
    __tablename__ = "moderation_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    idea: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    reviewed: Mapped[bool] = mapped_column(Boolean, default=False)
    admin_note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    actor: Mapped[str] = mapped_column(String(255))  # e-mail de l'admin, ou « système »
    action: Mapped[str] = mapped_column(String(60))
    target: Mapped[str] = mapped_column(String(255), default="")
    details: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    is_secret: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CostEntry(Base):
    """Dépense chez un fournisseur d'IA, en millionièmes d'euro."""
    __tablename__ = "cost_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    episode_id: Mapped[int | None] = mapped_column(ForeignKey("episodes.id", ondelete="SET NULL"))
    provider: Mapped[str] = mapped_column(String(20))
    kind: Mapped[str] = mapped_column(String(10))  # text | image | voice
    detail: Mapped[str] = mapped_column(String(120), default="")
    cost_micros: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class StripeEvent(Base):
    __tablename__ = "stripe_events"

    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    type: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class OutboxEmail(Base):
    """E-mails envoyés (ou en échec) : sert au suivi et aux tests. Purgé après 30 jours."""
    __tablename__ = "outbox_emails"

    id: Mapped[int] = mapped_column(primary_key=True)
    to: Mapped[str] = mapped_column(String(255))
    subject: Mapped[str] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(10), default="sent")  # sent | failed | logged
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class EmailRecord(Base):
    """Adresses e-mail déjà inscrites, sous forme d'empreinte (jamais en clair).

    Sert à redonner le même numéro client à quelqu'un qui supprime son compte puis
    revient, et à n'offrir l'essai gratuit qu'une fois par adresse. Gardée 3 ans
    après la suppression du dernier compte, puis effacée.
    """
    __tablename__ = "email_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    email_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    customer_no: Mapped[str] = mapped_column(String(12), index=True)
    stripe_customer_id: Mapped[str | None] = mapped_column(String(64))
    signups: Mapped[int] = mapped_column(Integer, default=1)          # comptes créés avec cette adresse
    trial_used_at: Mapped[datetime | None] = mapped_column(DateTime)  # 1er abonnement (avec ou sans essai)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)     # dernier compte supprimé
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class UserVoice(Base):
    """La voix d'un client, enregistrée par lui-même dans le navigateur, avec son accord.

    Les fichiers sont rangés hors du site public (voices/<id du compte>/) et effacés dès que
    le client supprime sa voix ou son compte. Seuls ses propres vidéos peuvent l'utiliser."""
    __tablename__ = "user_voices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(12), default="recording")  # recording | ready
    language: Mapped[str] = mapped_column(String(8), default="fr")  # langue des phrases lues
    script_json: Mapped[str] = mapped_column(Text, default="[]")  # phrases à lire (la 1re : l'accord)
    takes_json: Mapped[str] = mapped_column(Text, default="{}")  # n° de phrase -> durée en secondes
    consent_text: Mapped[str | None] = mapped_column(Text)
    consent_at: Mapped[datetime | None] = mapped_column(DateTime)
    seconds: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
