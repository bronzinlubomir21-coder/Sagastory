"""Paiements avec Stripe : la boutique de crédits vidéo (achat unique ou abonnement), les dons.

Les cartes bancaires ne passent jamais par SagaStory : le client paie sur la
page de Stripe. Stripe prévient le site par « webhook » de chaque paiement ; chaque
paiement de la boutique ajoute des crédits (une seule fois, même si l'avis arrive deux fois).

Les anciens forfaits mensuels ne sont plus vendus : leur synchronisation reste en place
pour un éventuel ancien abonnement.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import stripe
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from stripe import SignatureVerificationError, StripeError

from .. import audit
from .. import settings_store as cfg
from ..config import get_settings
from ..db import utcnow
from ..models import Donation, PackPurchase, Partner, PromoCode, PromoRedemption, StripeEvent, User
from ..plans import FORMULES, INTERVALS, MAX_CREDITS_PER_ORDER, PAID_PLANS, formule_name
from . import account, registry

log = logging.getLogger("saga.billing")

# Anciens forfaits mensuels (plus vendus) : sert à reconnaître un ancien abonnement.
LOOKUP = {"essentiel": "saga_essentiel_monthly", "createur": "saga_createur_monthly",
          "pro": "saga_pro_monthly"}
# Produits Stripe de la boutique (un par formule) : le prix d'une vidéo est envoyé à chaque achat.
CREDIT_PRODUCT_NAMES = {"standard": "SagaStory : vidéo Standard (720p, 30 s)",
                        "hd": "SagaStory : vidéo HD (2K, 60 s)",
                        "premium": "SagaStory : vidéo Pro (2K premium, 90 s)",
                        "elite": "SagaStory : vidéo Élite (2K, 3 min)",
                        "prestige": "SagaStory : vidéo Prestige (4K UHD, 6 min)",
                        "diamant": "SagaStory : vidéo Diamant (4K UHD 60 fps, 6 min)"}
ENDED = ("canceled", "incomplete_expired")
WEBHOOK_EVENTS = ["checkout.session.completed", "customer.subscription.created",
                  "customer.subscription.updated", "customer.subscription.deleted",
                  "invoice.paid", "invoice.payment_failed"]


class BillingError(Exception):
    pass


def configured(db: Session | None = None) -> bool:
    return cfg.is_set("stripe_secret_key", db)


def client(db: Session | None = None) -> stripe.StripeClient:
    key = cfg.get("stripe_secret_key", db)
    if not key:
        raise BillingError("Le paiement n'est pas encore configuré.")
    return stripe.StripeClient(key, max_network_retries=2)


def ts(value) -> datetime | None:
    if not value:
        return None
    return datetime.fromtimestamp(int(value), tz=timezone.utc).replace(tzinfo=None)


def to_ts(dt: datetime) -> int:
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


def plan_for_price(price: dict | None, db: Session | None = None) -> str | None:
    if not price:
        return None
    lookup = price.get("lookup_key")
    for plan in PAID_PLANS:
        if lookup == LOOKUP[plan] or price.get("id") == cfg.get(f"stripe_price_{plan}", db):
            return plan
    return None


# --- Mise en place (bouton « Initialiser Stripe » de l'admin) ---------------------

def credit_product(db: Session, tier: str, c=None) -> str:
    """Produit Stripe d'une formule : créé au premier besoin, recréé s'il a été archivé ou supprimé."""
    c = c or client(db)
    pid = cfg.get(f"stripe_product_{tier}", db)
    if pid:
        try:
            if c.v1.products.retrieve(pid).active:
                return pid
        except StripeError as exc:
            log.warning("produit %s introuvable (%s) : création d'un nouveau", tier, exc)
    pid = c.v1.products.create({"name": CREDIT_PRODUCT_NAMES[tier],
                                "metadata": {"saga_key": f"credits_{tier}"}}).id
    cfg.set_value(db, f"stripe_product_{tier}", pid)
    db.commit()
    return pid


def rename_product(c, pid: str, name: str) -> bool:
    """Remet à jour le nom d'un produit (affiché au paiement et sur les factures) s'il a changé."""
    try:
        if c.v1.products.retrieve(pid).name == name:
            return False
        c.v1.products.update(pid, {"name": name})
        return True
    except StripeError as exc:
        log.warning("nom du produit %s non mis à jour (%s)", pid, exc)
        return False


def setup_stripe(db: Session) -> list[str]:
    """Crée les produits de la boutique, le webhook et le portail client s'ils manquent.

    Un produit qui existe déjà reprend le nom de sa formule (qualité ou durée changée)."""
    c = client(db)
    done = []
    for tier in FORMULES:
        before = cfg.get(f"stripe_product_{tier}", db)
        pid = credit_product(db, tier, c)
        if pid != before:
            done.append(f"produit {formule_name(tier)}")
        elif rename_product(c, pid, CREDIT_PRODUCT_NAMES[tier]):
            done.append(f"nom du produit {formule_name(tier)}")

    url = get_settings().base_url.rstrip("/") + "/stripe/webhook"
    have_secret = cfg.is_set("stripe_webhook_secret", db)
    endpoints = [e for e in c.v1.webhook_endpoints.list({"limit": 100}).data if e.url == url]
    if not (endpoints and have_secret):
        for e in endpoints:
            c.v1.webhook_endpoints.delete(e.id)
        endpoint = c.v1.webhook_endpoints.create({"url": url, "enabled_events": WEBHOOK_EVENTS,
                                                  "description": "SagaStory"})
        cfg.set_value(db, "stripe_webhook_secret", endpoint.secret)
        done.append("webhook")

    if not cfg.get("stripe_portal_config", db):
        conf = c.v1.billing_portal.configurations.create({
            "business_profile": {"headline": "SagaStory"},
            "features": {"invoice_history": {"enabled": True},
                         "payment_method_update": {"enabled": True}},
        })
        cfg.set_value(db, "stripe_portal_config", conf.id)
        done.append("portail client")
    db.commit()
    return done


# --- Clients, coupons --------------------------------------------------------------

def billing_details(user: User) -> dict:
    """Ce que les factures affichent : la personne, ou l'entreprise (raison sociale, adresse, SIRET, TVA)."""
    person = " ".join(p for p in (user.first_name, user.last_name) if p)
    if not user.is_business:
        return {"name": person or "", "address": "", "invoice_settings": {"custom_fields": ""},
                "metadata": {"type": "particulier", "siret": "", "tva": ""}}
    fields = []
    if user.siret:
        fields.append({"name": "SIRET", "value": user.siret})
    if user.vat_number:
        fields.append({"name": "N° TVA intracom.", "value": user.vat_number})
    if person:
        fields.append({"name": "Contact", "value": person[:140]})
    return {"name": user.company_name or person,
            "address": {"line1": user.address_line or "", "postal_code": user.postal_code or "",
                        "city": user.city or "", "country": user.country or "FR"},
            "invoice_settings": {"custom_fields": fields or ""},
            "metadata": {"type": "entreprise", "siret": user.siret or "", "tva": user.vat_number or ""}}


def sync_customer(db: Session, user: User) -> None:
    """Met à jour la fiche Stripe (nom ou raison sociale, adresse, SIRET, TVA) pour les prochaines factures."""
    if not (user.stripe_customer_id and configured(db)):
        return
    details = billing_details(user)
    details["metadata"].update(customer_no=user.customer_no, user_id=str(user.id))
    try:
        client(db).v1.customers.update(user.stripe_customer_id, details)
    except StripeError as exc:
        log.warning("fiche Stripe non mise à jour : %s", exc)


def ensure_customer(db: Session, user: User) -> str:
    if user.stripe_customer_id:
        return user.stripe_customer_id
    params = {"email": user.email, "preferred_locales": [user.lang]}
    details = billing_details(user)
    if details["name"]:
        params["name"] = details["name"]  # affiché sur les factures
    if user.is_business:
        params["address"] = details["address"]
        params["invoice_settings"] = details["invoice_settings"]
    params["metadata"] = {**details["metadata"], "customer_no": user.customer_no, "user_id": str(user.id)}
    if user.phone:
        params["phone"] = user.phone
    customer = client(db).v1.customers.create(params)
    user.stripe_customer_id = customer.id
    registry.remember(db, user)  # gardée si le compte est supprimé puis recréé
    db.commit()
    return customer.id


def relink_customer(db: Session, user: User) -> None:
    """Compte recréé avec une adresse connue : la fiche Stripe reprise pointe vers ce compte."""
    if not (user.stripe_customer_id and configured(db)):
        return
    try:
        client(db).v1.customers.update(user.stripe_customer_id, {
            "email": user.email, "metadata": {"customer_no": user.customer_no, "user_id": str(user.id)}})
    except StripeError as exc:  # fiche introuvable : une nouvelle sera créée au 1er paiement
        log.warning("fiche Stripe non reprise : %s", exc)
        user.stripe_customer_id = None
        db.commit()


def ensure_coupon(db: Session, promo: PromoCode) -> str | None:
    if promo.kind == "none":
        return None
    if promo.stripe_coupon_id:
        return promo.stripe_coupon_id
    params: dict = {"name": promo.code[:40], "metadata": {"promo_id": str(promo.id)}}
    if promo.kind == "percent":
        params["percent_off"] = promo.percent
        if promo.forever:
            params["duration"] = "forever"
        else:
            params.update(duration="repeating", duration_in_months=max(1, promo.months))
    else:
        params.update(percent_off=100, duration="repeating", duration_in_months=max(1, promo.free_months))
    promo.stripe_coupon_id = client(db).v1.coupons.create(params).id
    db.commit()
    return promo.stripe_coupon_id


def ensure_partner_coupon(db: Session, partner: Partner) -> str | None:
    if partner.end_choice not in ("temp_discount", "lifetime_discount") or partner.end_percent <= 0:
        return None
    if partner.end_coupon_id:
        return partner.end_coupon_id
    params: dict = {"name": f"Partenaire -{partner.end_percent}%", "percent_off": partner.end_percent,
                    "metadata": {"partner_id": str(partner.id)}}
    if partner.end_choice == "lifetime_discount":
        params["duration"] = "forever"
    else:
        params.update(duration="repeating", duration_in_months=max(1, partner.end_months))
    partner.end_coupon_id = client(db).v1.coupons.create(params).id
    db.commit()
    return partner.end_coupon_id


def partner_coupon(db: Session, user: User, percent: int, months: int | None) -> str:
    """Coupon de la réduction partenaire pour un abonnement de la boutique : à vie (gardé),
    ou pendant les mois qui restent (un coupon neuf à chaque fois)."""
    partner = db.scalar(select(Partner).where(Partner.user_id == user.id))
    if months is None and partner is not None and partner.end_choice == "lifetime_discount":
        coupon = ensure_partner_coupon(db, partner)
        if coupon:
            return coupon
    params: dict = {"name": f"Partenaire -{percent}%", "percent_off": percent,
                    "metadata": {"partner_id": str(partner.id) if partner else ""}}
    if months is None:
        params["duration"] = "forever"
    else:
        params.update(duration="repeating", duration_in_months=max(1, months))
    return client(db).v1.coupons.create(params).id


def active_partner(db: Session, user: User) -> Partner | None:
    return db.scalar(select(Partner).where(Partner.user_id == user.id, Partner.active.is_(True)))


# --- Paiement d'un achat de la boutique (page Stripe) -------------------------------

def _urls() -> tuple[str, str]:
    base = get_settings().base_url.rstrip("/")
    return (f"{base}/app/boutique/merci?session_id={{CHECKOUT_SESSION_ID}}", f"{base}/app/boutique")


# SagaStory vend en son nom (voir les CGV) : on n'utilise pas « Managed Payments », où Stripe
# devient le vendeur. Cette option, active par défaut sur les nouveaux comptes, exige un code
# fiscal par produit et bloquait la page de paiement.
NO_MANAGED_PAYMENTS = {"enabled": False}


def _withdrawal_note(user: User) -> str:
    if user.is_business:
        return f"sans objet : achat professionnel ({user.company_name}, SIRET {user.siret or '—'})"
    return "renonciation dès la première vidéo fabriquée avec ces crédits"


INTERVAL_WORDS = {"day": "par jour", "week": "par semaine", "month": "par mois"}


def checkout_credits(db: Session, user: User, q) -> str:
    """Page de paiement Stripe d'une commande de la boutique (achat unique ou abonnement).

    Achat unique : N vidéos au prix (réduit) d'une vidéo. Abonnement : N vidéos à chaque
    prélèvement (chaque jour, semaine ou mois), avec la réduction en coupon s'il y en a une.
    """
    if q.tier not in FORMULES or not 1 <= q.qty <= MAX_CREDITS_PER_ORDER or q.error:
        raise BillingError("Commande invalide.")
    if q.interval is not None and q.interval not in INTERVALS:
        raise BillingError("Fréquence inconnue.")
    c = client(db)
    success, cancel = _urls()
    meta = {"user_id": str(user.id), "kind": "credits", "tier": q.tier, "qty": str(q.qty),
            "interval": q.interval or "", "waiver_at": utcnow().isoformat()}
    if q.promo is not None:
        meta["promo_id"] = str(q.promo.id)
    if q.partner:
        meta["partner"] = str(q.percent)
    price_data: dict = {"currency": "eur", "product": credit_product(db, q.tier, c), "tax_behavior": "inclusive"}
    params: dict = {
        "customer": ensure_customer(db, user), "client_reference_id": str(user.id),
        "success_url": success, "cancel_url": cancel,
        "locale": user.lang if user.lang in ("fr", "en") else "auto",
        "metadata": meta, "managed_payments": NO_MANAGED_PAYMENTS,
    }
    if q.recurring:
        price_data["unit_amount"] = q.unit
        price_data["recurring"] = {"interval": q.interval}
        params["mode"] = "subscription"
        params["subscription_data"] = {"metadata": meta}
        if q.percent:
            coupon = (partner_coupon(db, user, q.percent, q.months) if q.partner
                      else ensure_coupon(db, q.promo))
            if coupon:
                params["discounts"] = [{"coupon": coupon}]
    else:
        price_data["unit_amount"] = q.unit_paid
        params["mode"] = "payment"
        params["invoice_creation"] = {"enabled": True, "invoice_data": {"metadata": {"kind": "credits"}}}
    params["line_items"] = [{"quantity": q.qty, "price_data": price_data}]
    session = c.v1.checkout.sessions.create(params)
    what = f"{q.qty} vidéo(s) {formule_name(q.tier)} " + (INTERVAL_WORDS[q.interval] if q.recurring else "(achat unique)")
    audit.log(db, user.customer_no, "consentement_paiement", what,
              cgv="acceptées", retractation=_withdrawal_note(user))
    db.commit()
    return session.url


# Pas de plafond choisi par SagaStory : seulement le minimum de 1 € et la limite technique de Stripe
# pour un paiement en euros (999 999,99 €).
DONATION_MIN, DONATION_MAX = 100, 99_999_999
DONATION_NAMES = {"fr": "Don pour soutenir SagaStory", "en": "Donation to support SagaStory"}


def checkout_donation(db: Session, user: User, cents: int) -> str:
    """Page de paiement Stripe d'un don (paiement unique, sans contrepartie)."""
    if not DONATION_MIN <= cents <= DONATION_MAX:
        raise BillingError("Montant de don hors limites.")
    base = get_settings().base_url.rstrip("/")
    meta = {"user_id": str(user.id), "kind": "donation", "amount": str(cents)}
    lang = user.lang if user.lang in ("fr", "en") else "fr"
    session = client(db).v1.checkout.sessions.create({
        "mode": "payment", "customer": ensure_customer(db, user), "client_reference_id": str(user.id),
        "line_items": [{"quantity": 1, "price_data": {
            "currency": "eur", "unit_amount": cents, "tax_behavior": "inclusive",
            "product_data": {"name": DONATION_NAMES[lang], "metadata": {"saga_key": "donation"}}}}],
        "success_url": f"{base}/app/soutenir/merci?session_id={{CHECKOUT_SESSION_ID}}",
        "cancel_url": f"{base}/app/soutenir", "locale": lang,
        "submit_type": "donate", "metadata": meta, "managed_payments": NO_MANAGED_PAYMENTS,
        "invoice_creation": {"enabled": True, "invoice_data": {"metadata": {"kind": "donation"},
                                                                "description": DONATION_NAMES[lang]}},
    })
    return session.url


def _record_donation(db: Session, user: User, obj: dict) -> None:
    if obj.get("payment_status") != "paid":
        return
    if db.scalar(select(Donation.id).where(Donation.stripe_session_id == obj["id"])):
        return
    cents = int(obj.get("amount_total") or 0)
    db.add(Donation(user_id=user.id, customer_no=user.customer_no, amount_cents=cents,
                    stripe_session_id=obj["id"]))
    audit.log(db, user.customer_no, "don_recu", f"{cents / 100:.2f} €")
    from .. import emails
    emails.send_donation_thanks(db, user.email, user.lang, cents)


def portal_url(db: Session, user: User) -> str:
    params: dict = {"customer": ensure_customer(db, user),
                    "return_url": get_settings().base_url.rstrip("/") + "/app/boutique"}
    conf = cfg.get("stripe_portal_config", db)
    if conf:
        params["configuration"] = conf
    return client(db).v1.billing_portal.sessions.create(params).url


def invoices(db: Session, user: User) -> list[dict]:
    if not (user.stripe_customer_id and configured(db)):
        return []
    try:
        rows = client(db).v1.invoices.list({"customer": user.stripe_customer_id, "limit": 12}).data
    except StripeError as exc:
        log.warning("factures illisibles : %s", exc)
        return []
    return [{"date": ts(i.created), "amount": i.amount_paid if i.status == "paid" else i.amount_due,
             "status": i.status, "url": i.hosted_invoice_url, "pdf": i.invoice_pdf} for i in rows
            if i.status in ("paid", "open")]


# --- Arrêts ---------------------------------------------------------------------------

def cancel_now(db: Session, user: User) -> None:
    """Arrêt immédiat (suppression du compte, ou impayé depuis plus de 7 jours)."""
    if not user.stripe_subscription_id or not configured(db):
        return
    try:
        client(db).v1.subscriptions.cancel(user.stripe_subscription_id)
    except StripeError as exc:
        log.warning("résiliation immédiate impossible : %s", exc)
    user.sub_status = "canceled"
    user.sub_plan = None
    user.stripe_subscription_id = None
    user.pending_plan = None
    user.paid_ended_at = utcnow()


def _clear_credit_sub(user: User) -> None:
    user.credit_sub_id = None
    user.credit_sub_status = None
    user.credit_sub_tier = None
    user.credit_sub_qty = None
    user.credit_sub_interval = None
    user.credit_sub_period_end = None
    user.credit_sub_amount = None
    user.credit_sub_since = None
    if not user.stripe_subscription_id:
        user.active_promo_id = None
        user.past_due_since = None


def stop_credit_subscription(db: Session, user: User) -> None:
    """Arrête tout de suite l'abonnement de la boutique : plus aucun prélèvement.
    Les crédits déjà reçus restent au client (ils ont été payés)."""
    if not user.credit_sub_id:
        return
    try:
        client(db).v1.subscriptions.cancel(user.credit_sub_id)
    except stripe.InvalidRequestError as exc:  # déjà arrêté chez Stripe
        log.warning("abonnement de la boutique déjà arrêté : %s", exc)
    _clear_credit_sub(user)


def end_credit_subscription(db: Session, user: User) -> None:
    """Arrêt sans erreur possible (suppression du compte, impayé) : on note l'arrêt même si Stripe ne répond pas."""
    if not user.credit_sub_id:
        return
    if configured(db):
        try:
            client(db).v1.subscriptions.cancel(user.credit_sub_id)
        except StripeError as exc:
            log.warning("arrêt de l'abonnement de la boutique impossible : %s", exc)
    _clear_credit_sub(user)


def _cancel_other_credit_subs(db: Session, user: User, keep: str) -> None:
    """Un seul abonnement de la boutique à la fois : le nouveau remplace l'ancien (crédits gardés)."""
    if not user.stripe_customer_id:
        return
    c = client(db)
    try:
        subs = c.v1.subscriptions.list({"customer": user.stripe_customer_id, "limit": 20}).data
    except StripeError as exc:
        log.warning("abonnements illisibles : %s", exc)
        return
    for sub in subs:
        data = sub.to_dict() if hasattr(sub, "to_dict") else dict(sub)
        if data.get("id") == keep or (data.get("metadata") or {}).get("kind") != "credits":
            continue
        if data.get("status") in ENDED:
            continue
        try:
            c.v1.subscriptions.cancel(data["id"])
            audit.log(db, user.customer_no, "abonnement_remplace", data["id"], par=keep)
        except StripeError as exc:
            log.warning("ancien abonnement de la boutique non arrêté : %s", exc)


# --- Synchronisation (webhooks) ----------------------------------------------------

def sync_subscription(db: Session, user: User, sub: dict) -> None:
    items = (sub.get("items") or {}).get("data") or []
    item = items[0] if items else {}
    plan = plan_for_price(item.get("price"), db)
    status = sub.get("status")
    start = ts(item.get("current_period_start") or sub.get("current_period_start"))
    end = ts(item.get("current_period_end") or sub.get("current_period_end"))
    if user.pending_plan and plan == user.pending_plan:
        if user.sub_period_end and end and end <= user.sub_period_end and user.sub_plan:
            plan = user.sub_plan  # baisse prévue : l'ancien forfait reste jusqu'au renouvellement
        else:
            user.pending_plan = None
    if status in ("canceled", "incomplete_expired"):
        if user.stripe_subscription_id in (None, sub.get("id")):
            if user.sub_plan:
                user.paid_ended_at = utcnow()
            user.stripe_subscription_id = None
            user.sub_plan = None
            user.sub_status = status
            user.pending_plan = None
            user.sub_cancel_at_period_end = False
            user.past_due_since = None
            user.active_promo_id = None
        return
    user.stripe_subscription_id = sub.get("id")
    user.sub_plan = plan
    user.sub_status = status
    user.sub_period_start = start
    user.sub_period_end = end
    user.sub_cancel_at_period_end = bool(sub.get("cancel_at_period_end") or sub.get("cancel_at"))
    if status == "past_due":
        user.past_due_since = user.past_due_since or utcnow()
    elif status in ("active", "trialing"):
        user.past_due_since = None
    if not sub.get("discounts") and not sub.get("discount"):
        pending = db.scalar(select(PromoRedemption).join(PromoCode).where(
            PromoRedemption.user_id == user.id, PromoCode.kind == "free_months",
            PromoCode.paid_months > 0, PromoRedemption.free_applied.is_(False)))
        if pending is None:
            user.active_promo_id = None


def sync_credit_subscription(db: Session, user: User, sub: dict) -> None:
    """Abonnement de la boutique : état, formule, nombre de vidéos, prochain prélèvement.

    Les avis de Stripe peuvent arriver dans le désordre : un abonnement plus ancien que celui
    qui est noté (remplacé) est ignoré ; un arrêt n'efface que l'abonnement noté.
    """
    sid = sub.get("id")
    status = sub.get("status")
    created = ts(sub.get("created"))
    if user.credit_sub_id and user.credit_sub_id != sid:
        newer = created and (user.credit_sub_since is None or created > user.credit_sub_since)
        if status in ENDED or not newer:
            return
    if status in ENDED:
        if user.credit_sub_id == sid:
            _clear_credit_sub(user)
        return
    meta = sub.get("metadata") or {}
    items = (sub.get("items") or {}).get("data") or []
    item = items[0] if items else {}
    price = item.get("price") or {}
    interval = (price.get("recurring") or {}).get("interval") or meta.get("interval")
    tier = meta.get("tier")
    user.credit_sub_id = sid
    user.credit_sub_since = created or user.credit_sub_since or utcnow()
    user.credit_sub_status = status
    user.credit_sub_tier = tier if tier in FORMULES else user.credit_sub_tier
    try:
        user.credit_sub_qty = int(item.get("quantity") or meta.get("qty") or 0) or user.credit_sub_qty
    except (TypeError, ValueError):
        pass
    user.credit_sub_interval = interval if interval in INTERVALS else user.credit_sub_interval
    user.credit_sub_period_end = ts(item.get("current_period_end") or sub.get("current_period_end"))
    if status == "past_due":
        user.past_due_since = user.past_due_since or utcnow()
    elif status in ("active", "trialing") and not (user.sub_status == "past_due" and user.stripe_subscription_id):
        user.past_due_since = None


def grant_credits(db: Session, user: User, tier: str, qty: int, kind: str, ref: str,
                  amount: int | None = None) -> bool:
    """Ajoute des crédits (sans date limite). Une seule fois par paiement Stripe (ref)."""
    if tier not in FORMULES or qty < 1:
        return False
    if db.scalar(select(PackPurchase.id).where(PackPurchase.stripe_session_id == ref)):
        return False
    db.add(PackPurchase(user_id=user.id, kind=kind, tier=tier, credits_total=qty, credits_used=0,
                        amount_cents=amount, expires_at=account.NEVER, stripe_session_id=ref))
    user.ever_paid = True
    db.flush()
    audit.log(db, user.customer_no, "credits_ajoutes", f"{qty} {formule_name(tier)}",
              origine=kind, montant=f"{(amount or 0) / 100:.2f} €")
    return True


def _credit_meta(meta: dict) -> tuple[str, int] | None:
    tier = meta.get("tier")
    try:
        qty = int(meta.get("qty") or 0)
    except (TypeError, ValueError):
        return None
    if tier not in FORMULES or not 1 <= qty <= MAX_CREDITS_PER_ORDER:
        return None
    return tier, qty


def _grant_for_invoice(db: Session, user: User, invoice: dict, meta: dict) -> bool:
    """Un prélèvement payé de l'abonnement de la boutique donne ses crédits (une seule fois)."""
    if invoice.get("status") != "paid":
        return False
    if invoice.get("billing_reason") not in ("subscription_create", "subscription_cycle"):
        return False
    parsed = _credit_meta(meta)
    if parsed is None:
        return False
    tier, qty = parsed
    granted = grant_credits(db, user, tier, qty, "abonnement", invoice["id"], invoice.get("amount_paid"))
    if user.credit_sub_id and user.credit_sub_id == _subscription_of_invoice(invoice):
        user.credit_sub_amount = invoice.get("amount_paid")
        if user.past_due_since and user.credit_sub_status != "past_due":
            user.past_due_since = None
    return granted


def _invoice_sub_meta(invoice: dict) -> dict:
    """Métadonnées de l'abonnement copiées sur la facture (selon la version de l'API Stripe)."""
    parent = invoice.get("parent") or {}
    details = parent.get("subscription_details") or invoice.get("subscription_details") or {}
    return details.get("metadata") or {}


def _record_redemption(db: Session, user: User, meta: dict, ref: str, tier: str, recurring: bool) -> None:
    promo_id = meta.get("promo_id")
    if not (promo_id and str(promo_id).isdigit()):
        return
    promo = db.get(PromoCode, int(promo_id))
    if promo is None:
        return
    exists = db.scalar(select(PromoRedemption.id).where(
        PromoRedemption.promo_id == promo.id, PromoRedemption.user_id == user.id,
        PromoRedemption.stripe_ref == ref))
    if exists:
        return
    db.add(PromoRedemption(promo_id=promo.id, user_id=user.id, plan=tier, stripe_ref=ref, free_applied=True))
    if recurring and promo.kind == "percent":
        user.active_promo_id = promo.id  # un seul code à la fois tant qu'il court sur l'abonnement


def _on_credits_checkout(db: Session, user: User, obj: dict, meta: dict) -> None:
    parsed = _credit_meta(meta)
    if parsed is None:
        log.warning("achat de la boutique illisible : %s", obj.get("id"))
        return
    tier, qty = parsed
    if obj.get("mode") == "payment":
        if obj.get("payment_status") != "paid":
            return
        grant_credits(db, user, tier, qty, "achat", obj["id"], obj.get("amount_total"))
        _record_redemption(db, user, meta, obj["id"], tier, recurring=False)
        return
    sub_ref = obj.get("subscription")
    if obj.get("mode") != "subscription" or not sub_ref:
        return
    sub_id = sub_ref if isinstance(sub_ref, str) else sub_ref.get("id")
    sub = client(db).v1.subscriptions.retrieve(sub_id, {"expand": ["latest_invoice"]}).to_dict()
    sync_credit_subscription(db, user, sub)
    invoice = sub.get("latest_invoice")
    if isinstance(invoice, dict):
        _grant_for_invoice(db, user, invoice, sub.get("metadata") or meta)
    _record_redemption(db, user, meta, obj["id"], tier, recurring=True)
    _cancel_other_credit_subs(db, user, sub_id)


def _user_for(db: Session, customer_id: str | None, user_id: str | None = None) -> User | None:
    if user_id and str(user_id).isdigit():
        user = db.get(User, int(user_id))
        if user is not None:
            return user
    if customer_id:
        return db.scalar(select(User).where(User.stripe_customer_id == customer_id))
    return None


def _subscription_of_invoice(invoice: dict) -> str | None:
    sub = invoice.get("subscription")
    if sub:
        return sub if isinstance(sub, str) else sub.get("id")
    parent = invoice.get("parent") or {}
    details = parent.get("subscription_details") or {}
    sub = details.get("subscription")
    return sub if isinstance(sub, str) or sub is None else sub.get("id")


def _on_checkout(db: Session, obj: dict) -> None:
    meta = obj.get("metadata") or {}
    user = _user_for(db, obj.get("customer"), obj.get("client_reference_id") or meta.get("user_id"))
    if user is None:
        log.warning("paiement sans compte : %s", obj.get("id"))
        return
    if obj.get("customer") and not user.stripe_customer_id:
        user.stripe_customer_id = obj["customer"]
    if obj.get("mode") == "payment" and meta.get("kind") == "donation":
        _record_donation(db, user, obj)
        return
    if meta.get("kind") == "credits":
        _on_credits_checkout(db, user, obj, meta)
        return
    if obj.get("mode") == "subscription" and obj.get("subscription") and meta.get("kind") == "plan":
        sub = client(db).v1.subscriptions.retrieve(obj["subscription"]).to_dict()
        sync_subscription(db, user, sub)
        promo_id = meta.get("promo_id")
        if promo_id and str(promo_id).isdigit():
            promo = db.get(PromoCode, int(promo_id))
            exists = db.scalar(select(PromoRedemption.id).where(
                PromoRedemption.promo_id == int(promo_id), PromoRedemption.user_id == user.id,
                PromoRedemption.stripe_ref == obj["id"]))
            if promo and not exists:
                db.add(PromoRedemption(promo_id=promo.id, user_id=user.id, plan=meta.get("plan", ""),
                                       stripe_ref=obj["id"],
                                       free_applied=not (promo.kind == "free_months" and promo.paid_months)))
                user.active_promo_id = promo.id


def _on_invoice_paid(db: Session, invoice: dict) -> None:
    user = _user_for(db, invoice.get("customer"))
    if user is None:
        return
    if (invoice.get("metadata") or {}).get("kind") == "donation":
        return  # un don n'est pas un achat : il ne retire pas l'essai gratuit
    if (invoice.get("amount_paid") or 0) > 0:
        user.ever_paid = True
    sub_id = _subscription_of_invoice(invoice)
    if not sub_id:
        return
    meta = _invoice_sub_meta(invoice)
    if meta.get("kind") != "credits" and sub_id != user.stripe_subscription_id:
        try:  # facture sans les métadonnées : on les lit sur l'abonnement
            meta = client(db).v1.subscriptions.retrieve(sub_id).to_dict().get("metadata") or {}
        except StripeError as exc:
            log.warning("abonnement de la facture illisible : %s", exc)
            meta = {}
    if meta.get("kind") == "credits":
        _grant_for_invoice(db, user, invoice, meta)
        return
    if user.past_due_since and user.stripe_subscription_id == sub_id:
        user.past_due_since = None
    # Code « N mois payés puis M offerts » : la réduction démarre après le N-ième paiement.
    pending = db.scalar(select(PromoRedemption).join(PromoCode).where(
        PromoRedemption.user_id == user.id, PromoCode.kind == "free_months", PromoCode.paid_months > 0,
        PromoRedemption.free_applied.is_(False)))
    if pending is None:
        return
    promo = db.get(PromoCode, pending.promo_id)
    c = client(db)
    paid = [i for i in c.v1.invoices.list({"subscription": sub_id, "status": "paid", "limit": 100}).data
            if (i.amount_paid or 0) > 0 and i.billing_reason in ("subscription_create", "subscription_cycle")]
    if len(paid) >= promo.paid_months:
        coupon = ensure_coupon(db, promo)
        c.v1.subscriptions.update(sub_id, {"discounts": [{"coupon": coupon}]})
        pending.free_applied = True


def handle_event(db: Session, payload: bytes, signature: str | None) -> str:
    secret = cfg.get("stripe_webhook_secret", db)
    if not secret:
        raise BillingError("webhook non configuré")
    try:
        event = client(db).construct_event(payload, signature, secret)
    except (SignatureVerificationError, ValueError) as exc:
        raise BillingError("signature invalide") from exc
    if db.get(StripeEvent, event.id):
        return "doublon"
    db.add(StripeEvent(id=event.id, type=event.type))
    obj = event.data.object.to_dict()
    kind = event.type
    if kind == "checkout.session.completed":
        _on_checkout(db, obj)
    elif kind.startswith("customer.subscription."):
        meta = obj.get("metadata") or {}
        user = _user_for(db, obj.get("customer"), meta.get("user_id"))
        if user is None:
            pass
        elif meta.get("kind") == "credits":
            sync_credit_subscription(db, user, obj)
        elif (user.stripe_subscription_id in (None, obj.get("id"))
              or kind == "customer.subscription.created"):
            sync_subscription(db, user, obj)
    elif kind == "invoice.paid":
        _on_invoice_paid(db, obj)
    elif kind == "invoice.payment_failed":
        user = _user_for(db, obj.get("customer"))
        if user is not None and not user.past_due_since:
            user.past_due_since = utcnow()
    db.commit()
    return kind


def fulfill_session(db: Session, user: User, session_id: str) -> bool:
    """Au retour de la page de paiement : applique tout de suite ce que le webhook fera aussi."""
    if not session_id.startswith("cs_") or not configured(db):
        return False
    try:
        obj = client(db).v1.checkout.sessions.retrieve(session_id).to_dict()
    except StripeError:
        return False
    if str(obj.get("client_reference_id")) != str(user.id) or obj.get("status") != "complete":
        return False
    try:
        _on_checkout(db, obj)
        db.commit()
    except IntegrityError:
        db.rollback()  # déjà crédité par le webhook au même instant
    except StripeError as exc:
        db.rollback()
        log.warning("retour de paiement non appliqué (le webhook le fera) : %s", exc)
        return False
    return True
