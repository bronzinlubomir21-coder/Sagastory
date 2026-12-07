"""Paiements avec Stripe : forfaits, packs, codes promo, changements de forfait.

Les cartes bancaires ne passent jamais par SagaStory : le client paie sur la
page de Stripe. Stripe prévient le site par « webhook » de chaque paiement.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import stripe
from sqlalchemy import select
from sqlalchemy.orm import Session
from stripe import SignatureVerificationError, StripeError

from .. import audit
from .. import settings_store as cfg
from ..config import get_settings
from ..db import utcnow
from ..models import Donation, PackPurchase, Partner, PromoCode, PromoRedemption, StripeEvent, User
from ..plans import PACKS, PAID_PLANS, PLANS
from . import registry

log = logging.getLogger("saga.billing")

LOOKUP = {"essentiel": "saga_essentiel_monthly", "createur": "saga_createur_monthly",
          "pro": "saga_pro_monthly", "pack_hd": "saga_pack_hd", "pack_premium": "saga_pack_premium"}
PRODUCT_NAMES = {"essentiel": "SagaStory Essentiel", "createur": "SagaStory Créateur", "pro": "SagaStory Pro",
                 "pack_hd": "SagaStory Pack 5 vidéos 1080p", "pack_premium": "SagaStory Pack 5 vidéos premium"}
WEBHOOK_EVENTS = ["checkout.session.completed", "customer.subscription.created",
                  "customer.subscription.updated", "customer.subscription.deleted",
                  "invoice.paid", "invoice.payment_failed"]
TRIAL_MIN = timedelta(hours=49)  # Stripe exige au moins 48 h d'essai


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


def price_id(key: str, db: Session | None = None) -> str:
    pid = cfg.get(f"stripe_price_{key}", db)
    if not pid:
        raise BillingError("Le paiement n'est pas encore configuré (prix Stripe manquant).")
    return pid


def plan_for_price(price: dict | None, db: Session | None = None) -> str | None:
    if not price:
        return None
    lookup = price.get("lookup_key")
    for plan in PAID_PLANS:
        if lookup == LOOKUP[plan] or price.get("id") == cfg.get(f"stripe_price_{plan}", db):
            return plan
    return None


# --- Mise en place (bouton « Initialiser Stripe » de l'admin) ---------------------

def _price_ok(price, key: str) -> bool:
    """Un forfait se paie chaque mois ; un pack se paie une seule fois."""
    want = "recurring" if key in PLANS else "one_time"
    return bool(price.active) and price.type == want


def _create_price(c, key: str, product: str | None = None) -> str:
    """Crée le bon prix (et le produit s'il manque) ; la clé de recherche passe au nouveau prix."""
    cents = PLANS[key].price_cents if key in PLANS else PACKS[key].price_cents
    if not product:
        product = c.v1.products.create({"name": PRODUCT_NAMES[key], "metadata": {"saga_key": key}}).id
    params = {"product": product, "currency": "eur", "unit_amount": cents, "lookup_key": LOOKUP[key],
              "transfer_lookup_key": True, "tax_behavior": "inclusive", "metadata": {"saga_key": key}}
    if key in PLANS:
        params["recurring"] = {"interval": "month"}
    return c.v1.prices.create(params).id


def _product_id(price) -> str | None:
    prod = getattr(price, "product", None)
    return prod if isinstance(prod, str) or prod is None else prod.id


def pack_price_id(db: Session, key: str) -> str:
    """Prix d'un pack, réparé s'il a été créé par erreur comme un abonnement mensuel."""
    pid = price_id(key, db)
    c = client(db)
    price = c.v1.prices.retrieve(pid)
    if _price_ok(price, key):
        return pid
    log.warning("prix du pack %s inutilisable (%s) : création d'un prix unique", key, price.type)
    pid = _create_price(c, key, _product_id(price))
    cfg.set_value(db, f"stripe_price_{key}", pid)
    db.commit()
    return pid


def setup_stripe(db: Session) -> list[str]:
    """Crée les produits, les prix, le webhook et le portail client s'ils manquent."""
    c = client(db)
    done = []
    existing = {p.lookup_key: p for p in c.v1.prices.list({"lookup_keys": list(LOOKUP.values()),
                                                             "limit": 20}).data}
    for key, lookup in LOOKUP.items():
        price = existing.get(lookup)
        if price is not None and _price_ok(price, key):
            pid = price.id
        else:
            pid = _create_price(c, key, _product_id(price) if price is not None else None)
            done.append(f"prix {key}")
        cfg.set_value(db, f"stripe_price_{key}", pid)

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


def active_partner(db: Session, user: User) -> Partner | None:
    return db.scalar(select(Partner).where(Partner.user_id == user.id, Partner.active.is_(True)))


# --- Paiement d'un forfait ou d'un pack (page Stripe) ------------------------------

def _urls() -> tuple[str, str]:
    base = get_settings().base_url.rstrip("/")
    return (f"{base}/app/abonnement/merci?session_id={{CHECKOUT_SESSION_ID}}", f"{base}/app/abonnement")


# SagaStory vend en son nom (voir les CGV) : on n'utilise pas « Managed Payments », où Stripe
# devient le vendeur. Cette option, active par défaut sur les nouveaux comptes, exige un code
# fiscal par produit et bloquait la page de paiement.
NO_MANAGED_PAYMENTS = {"enabled": False}


def _withdrawal_note(user: User) -> str:
    if user.is_business:
        return f"sans objet : achat professionnel ({user.company_name}, SIRET {user.siret or '—'})"
    return "renonciation pour la vidéo fabriquée immédiatement"


def checkout_plan(db: Session, user: User, plan: str, promo: PromoCode | None) -> str:
    """Crée la page de paiement Stripe d'un nouvel abonnement et renvoie son adresse."""
    if plan not in PAID_PLANS:
        raise BillingError("Forfait inconnu.")
    success, cancel = _urls()
    meta = {"user_id": str(user.id), "plan": plan, "kind": "plan", "waiver_at": utcnow().isoformat()}
    params: dict = {
        "mode": "subscription", "customer": ensure_customer(db, user), "client_reference_id": str(user.id),
        "line_items": [{"price": price_id(plan, db), "quantity": 1}], "success_url": success,
        "cancel_url": cancel, "locale": user.lang if user.lang in ("fr", "en") else "auto",
        "metadata": meta, "managed_payments": NO_MANAGED_PAYMENTS,
        "subscription_data": {"metadata": meta},
    }
    discounts = []
    partner = active_partner(db, user)
    if partner and partner.plan == plan:
        # Partenaire : la carte est enregistrée, le premier prélèvement a lieu à la fin des mois offerts.
        if partner.free_until - utcnow() > TRIAL_MIN:
            params["subscription_data"]["trial_end"] = to_ts(partner.free_until)
        coupon = ensure_partner_coupon(db, partner)
        if coupon:
            discounts.append({"coupon": coupon})
        meta["partner_id"] = str(partner.id)
    else:
        # Essai gratuit (1er abonnement d'une adresse jamais vue) : carte enregistrée maintenant,
        # 1er prélèvement à la fin de l'essai, sauf résiliation avant.
        days = registry.trial_days(db, user, plan)
        if days:
            params["subscription_data"]["trial_period_days"] = days
            params["subscription_data"]["trial_settings"] = {
                "end_behavior": {"missing_payment_method": "cancel"}}
            params["payment_method_collection"] = "always"
            meta["trial_days"] = str(days)
    if not (partner and partner.plan == plan) and promo is not None:
        meta["promo_id"] = str(promo.id)
        coupon = ensure_coupon(db, promo)
        # « 1 mois payé puis 2 offerts » : la réduction est posée après le 1er paiement.
        if coupon and not (promo.kind == "free_months" and promo.paid_months):
            discounts.append({"coupon": coupon})
    if discounts:
        params["discounts"] = discounts
    session = client(db).v1.checkout.sessions.create(params)
    audit.log(db, user.customer_no, "consentement_paiement", plan,
              cgv="acceptées", retractation=_withdrawal_note(user))
    db.commit()
    return session.url


def checkout_pack(db: Session, user: User, pack: str) -> str:
    if pack not in PACKS:
        raise BillingError("Pack inconnu.")
    success, cancel = _urls()
    meta = {"user_id": str(user.id), "pack": pack, "kind": "pack", "waiver_at": utcnow().isoformat()}
    session = client(db).v1.checkout.sessions.create({
        "mode": "payment", "customer": ensure_customer(db, user), "client_reference_id": str(user.id),
        "line_items": [{"price": pack_price_id(db, pack), "quantity": 1}], "success_url": success,
        "cancel_url": cancel, "locale": user.lang if user.lang in ("fr", "en") else "auto",
        "invoice_creation": {"enabled": True}, "metadata": meta, "managed_payments": NO_MANAGED_PAYMENTS,
    })
    audit.log(db, user.customer_no, "consentement_paiement", pack,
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
                    "return_url": get_settings().base_url.rstrip("/") + "/app/abonnement"}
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


# --- Changements d'abonnement ------------------------------------------------------

def _subscription(db: Session, user: User) -> dict:
    if not user.stripe_subscription_id:
        raise BillingError("Aucun abonnement en cours.")
    return client(db).v1.subscriptions.retrieve(user.stripe_subscription_id).to_dict()


def change_plan(db: Session, user: User, plan: str) -> str:
    """Hausse : immédiate, au prorata. Baisse : au début du mois suivant.

    Renvoie "upgraded", "downgrade_planned", "downgrade_cancelled" ou l'adresse
    d'une facture à confirmer (paiement qui demande une validation bancaire).
    """
    if plan not in PAID_PLANS:
        raise BillingError("Forfait inconnu.")
    sub = _subscription(db, user)
    item = sub["items"]["data"][0]
    current = user.sub_plan
    c = client(db)
    if user.pending_plan and plan == current:
        # Annule la baisse prévue : on remet le prix actuel, sans facturation.
        c.v1.subscriptions.update(sub["id"], {"items": [{"id": item["id"], "price": price_id(current, db)}],
                                              "proration_behavior": "none"})
        user.pending_plan = None
        db.commit()
        return "downgrade_cancelled"
    if plan == current:
        raise BillingError("C'est déjà ton forfait.")
    if PLANS[plan].rank > PLANS[current].rank:
        updated = c.v1.subscriptions.update(sub["id"], {
            "items": [{"id": item["id"], "price": price_id(plan, db)}],
            "proration_behavior": "always_invoice", "payment_behavior": "pending_if_incomplete",
            "expand": ["latest_invoice"]}).to_dict()
        if updated.get("pending_update"):
            invoice = updated.get("latest_invoice") or {}
            return invoice.get("hosted_invoice_url") or "pending"
        user.pending_plan = None
        sync_subscription(db, user, updated)
        db.commit()
        return "upgraded"
    # Baisse : Stripe facturera le nouveau prix au renouvellement ; le client garde
    # son forfait actuel jusque-là (il l'a payé).
    c.v1.subscriptions.update(sub["id"], {"items": [{"id": item["id"], "price": price_id(plan, db)}],
                                          "proration_behavior": "none"})
    user.pending_plan = plan
    db.commit()
    return "downgrade_planned"


def cancel_at_period_end(db: Session, user: User, cancel: bool = True) -> None:
    sub = client(db).v1.subscriptions.update(user.stripe_subscription_id,
                                             {"cancel_at_period_end": cancel}).to_dict()
    sync_subscription(db, user, sub)
    db.commit()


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
    if status in ("trialing", "active", "past_due", "incomplete"):
        registry.on_subscription(db, user)  # l'essai gratuit ne sera plus proposé à cette adresse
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
    if obj.get("mode") == "payment" and meta.get("kind") == "pack":
        if obj.get("payment_status") != "paid" or meta.get("pack") not in PACKS:
            return
        if db.scalar(select(PackPurchase.id).where(PackPurchase.stripe_session_id == obj["id"])):
            return
        pack = PACKS[meta["pack"]]
        db.add(PackPurchase(user_id=user.id, kind=pack.key, credits_total=pack.credits,
                            expires_at=utcnow() + timedelta(days=round(pack.valid_months * 30.44)),
                            stripe_session_id=obj["id"]))
        user.ever_paid = True
        return
    if obj.get("mode") == "subscription" and obj.get("subscription"):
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
        user = _user_for(db, obj.get("customer"), (obj.get("metadata") or {}).get("user_id"))
        if user is not None and (user.stripe_subscription_id in (None, obj.get("id"))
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
    _on_checkout(db, obj)
    db.commit()
    return True
