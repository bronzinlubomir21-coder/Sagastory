"""Boutique : formule, nombre de vidéos, achat unique ou abonnement (jour, semaine, mois), crédits."""
import hashlib
import hmac
import json
import time
from types import SimpleNamespace

import pytest
import stripe
from sqlalchemy import select

import saga.routes.app_client as app_client
from saga import scheduler
from saga import settings_store as cfg
from saga.db import new_session
from saga.models import Episode, OutboxEmail, PackPurchase, PromoCode, User
from saga.services import account, billing, partners, shop

from conftest import csrf, signup, user_by_email

IDEA = "Un phare s'allume tout seul chaque nuit sur une île déserte."
SECRET = "secret-webhook-factice-pour-les-tests"


def _set(key, value):
    s = new_session()
    try:
        cfg.set_value(s, key, value)
        s.commit()
    finally:
        s.close()
    cfg.clear_cache()


def _update(email, **fields):
    s = new_session()
    try:
        user = s.scalar(select(User).where(User.email == email))
        for k, v in fields.items():
            setattr(user, k, v)
        s.commit()
    finally:
        s.close()


def _give(email, tier, n, ref, kind="achat", used=0):
    s = new_session()
    try:
        user = s.scalar(select(User).where(User.email == email))
        s.add(PackPurchase(user_id=user.id, kind=kind, tier=tier, credits_total=n, credits_used=used,
                           amount_cents=n * 600, expires_at=account.NEVER, stripe_session_id=ref))
        user.ever_paid = True
        s.commit()
    finally:
        s.close()


def _credits(email):
    s = new_session()
    try:
        return account.credits_by_tier(s, s.scalar(select(User).where(User.email == email)))
    finally:
        s.close()


def _signed(payload: bytes) -> str:
    t = int(time.time())
    sig = hmac.new(SECRET.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


def _send(client, event_id, kind, obj):
    event = {"id": event_id, "object": "event", "type": kind, "api_version": "2026-11-18",
             "data": {"object": obj}}
    payload = json.dumps(event).encode()
    return client.post("/stripe/webhook", content=payload, headers={"stripe-signature": _signed(payload)})


class _Obj(dict):
    def to_dict(self):
        return dict(self)


@pytest.fixture()
def stripe_keys():
    _set("stripe_secret_key", "cle-stripe-factice-pour-les-tests")
    _set("stripe_webhook_secret", SECRET)
    yield
    _set("stripe_secret_key", "")
    _set("stripe_webhook_secret", "")


@pytest.fixture()
def open_service(monkeypatch):
    monkeypatch.setattr(app_client, "pipeline_ready", lambda db=None: True)


def _fake_checkout(monkeypatch):
    sent = []

    class FakeSessions:
        def create(self, params):
            sent.append(params)
            return SimpleNamespace(url="https://checkout.stripe.com/c/pay/test")

    fake = SimpleNamespace(v1=SimpleNamespace(checkout=SimpleNamespace(sessions=FakeSessions())))
    monkeypatch.setattr(billing, "client", lambda db=None: fake)
    monkeypatch.setattr(billing, "ensure_customer", lambda db, user: "cus_test")
    monkeypatch.setattr(billing, "credit_product", lambda db, tier, c=None: f"prod_{tier}")
    return sent


# --- Prix et commande ---------------------------------------------------------------

def test_prices_per_video_follow_admin_settings(client, db):
    assert shop.prices(db) == {"standard": 600, "hd": 800, "premium": 900, "elite": 2000, "prestige": 3500, "diamant": 4500}
    try:
        _set("shop_price_hd", "8,50")
        assert shop.unit_price("hd", db) == 850
        _set("shop_price_hd", "0.10")  # trop bas pour une carte : le prix prévu reste
        assert shop.unit_price("hd", db) == 800
    finally:
        _set("shop_price_hd", "8")


def test_parse_accepts_only_real_orders():
    assert shop.parse("hd", "10", "unique", "") == ("hd", 10, None)
    assert shop.parse("premium", 3, "abonnement", "week") == ("premium", 3, "week")
    assert shop.parse("standard", "100", "abonnement", "day") == ("standard", 100, "day")
    for args in [("gold", "1", "unique", ""), ("hd", "0", "unique", ""), ("hd", "101", "unique", ""),
                 ("hd", "deux", "unique", ""), ("hd", "1", "abonnement", "year"), ("hd", "1", "autre", ""),
                 ("hd", "1", "abonnement", "")]:
        assert shop.parse(*args) is None, args


def test_same_price_per_video_once_or_by_subscription(client, db):
    email = signup(client)
    user = db.scalar(select(User).where(User.email == email))
    once = shop.quote(db, user, "hd", 10, None)
    daily = shop.quote(db, user, "hd", 10, "day")
    assert once.unit == daily.unit == 800 and once.total == daily.total == 8000
    assert not once.recurring and daily.recurring and once.error is None and daily.error is None

    db.add(PromoCode(code="BOUTIQUE30", kind="percent", percent=30, months=0, forever=True, paid_months=0,
                     free_months=0, plans="hd", active=True))
    db.add(PromoCode(code="VIEUXMOIS", kind="free_months", percent=0, months=0, forever=False, paid_months=1,
                     free_months=2, plans="pro", active=True))
    db.commit()
    q = shop.quote(db, user, "hd", 3, None, "boutique30")
    assert q.error is None and q.percent == 30 and q.unit_paid == 560 and q.total == 1680 and q.regular == 2400
    q = shop.quote(db, user, "hd", 2, "month", "BOUTIQUE30")
    assert q.total == 1120 and q.regular == 1600 and q.months is None
    assert shop.quote(db, user, "premium", 3, None, "BOUTIQUE30").error == "Ce code ne s'applique pas à cette formule."
    assert shop.quote(db, user, "premium", 3, None, "VIEUXMOIS").error == \
        "Ce code ne s'applique pas aux achats de la boutique."


def test_partner_discount_is_the_only_benefit(client, db):
    email = signup(client)
    user = db.scalar(select(User).where(User.email == email))
    partners.activate(db, "test", user, plan="pro", months=1, end_choice="lifetime_discount", end_percent=20,
                      end_months=0, code="", code_percent=0, code_months=0)
    db.commit()
    q = shop.quote(db, user, "premium", 2, None)
    assert q.partner and q.percent == 20 and q.months is None and q.total == 1440
    q = shop.quote(db, user, "premium", 2, None, "BOUTIQUE30")
    assert q.error == "Ta réduction partenaire s'applique déjà : un seul avantage à la fois."


def test_checkout_sends_the_order_to_stripe(client, monkeypatch):
    sent = _fake_checkout(monkeypatch)
    email = signup(client)
    s = new_session()
    try:
        user = s.scalar(select(User).where(User.email == email))
        url = billing.checkout_credits(s, user, shop.quote(s, user, "hd", 10, None))
        assert url.startswith("https://checkout.stripe.com")
        p = sent[-1]
        assert p["mode"] == "payment" and p["invoice_creation"]["enabled"] is True
        assert p["line_items"] == [{"quantity": 10, "price_data": {
            "currency": "eur", "product": "prod_hd", "tax_behavior": "inclusive", "unit_amount": 800}}]
        assert p["metadata"]["kind"] == "credits" and p["metadata"]["tier"] == "hd" and p["metadata"]["qty"] == "10"
        assert "payment_method_types" not in p and p["managed_payments"] == {"enabled": False}

        billing.checkout_credits(s, user, shop.quote(s, user, "premium", 5, "week"))
        p = sent[-1]
        item = p["line_items"][0]
        assert p["mode"] == "subscription" and "invoice_creation" not in p and "discounts" not in p
        assert item["quantity"] == 5 and item["price_data"]["unit_amount"] == 900
        assert item["price_data"]["recurring"] == {"interval": "week"}
        assert p["subscription_data"]["metadata"]["interval"] == "week"
    finally:
        s.close()

    # Par la Boutique : les deux cases sont obligatoires.
    r = client.post("/app/boutique/payer", data={"csrf": csrf(client), "tier": "standard", "qty": "3",
                                                 "mode": "unique"}, follow_redirects=False)
    assert r.status_code == 400 and len(sent) == 2
    r = client.post("/app/boutique/payer", data={"csrf": csrf(client), "tier": "standard", "qty": "3",
                                                 "mode": "abonnement", "interval": "day", "cgv": "1", "waiver": "1"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("https://checkout.stripe.com")
    assert sent[-1]["line_items"][0]["price_data"]["recurring"] == {"interval": "day"}
    assert sent[-1]["line_items"][0]["quantity"] == 3


def test_paused_payments_block_new_purchases_only(client, monkeypatch):
    monkeypatch.setattr(billing, "configured", lambda db=None: True)
    monkeypatch.setattr(billing, "invoices", lambda db, user: [])
    email = signup(client)
    _set("payments_enabled", "0")
    try:
        r = client.post("/app/boutique/payer", data={"csrf": csrf(client), "tier": "premium", "qty": "1",
                                                     "mode": "unique", "cgv": "1", "waiver": "1"},
                        follow_redirects=False)
        assert r.status_code == 503 and "gêne occasionnée" in r.text
        assert "checkout.stripe.com" not in r.headers.get("location", "")
        assert "pas accessibles momentanément" in client.get("/app/boutique").text
        # Un abonnement en cours continue, et peut toujours être arrêté.
        _update(email, credit_sub_id="sub_pause", credit_sub_status="active", credit_sub_tier="hd",
                credit_sub_qty=2, credit_sub_interval="month")
        assert "continue normalement" in client.get("/app/boutique").text
        assert client.get("/app/boutique/arreter").status_code == 200
    finally:
        _set("payments_enabled", "1")
    assert "pas accessibles momentanément" not in client.get("/app/boutique").text


# --- Crédits donnés par Stripe -------------------------------------------------------

def test_one_off_purchase_adds_credits_once(client, stripe_keys):
    email = signup(client)
    uid = user_by_email(email).id
    session = {"id": "cs_test_achat1", "object": "checkout.session", "mode": "payment", "payment_status": "paid",
               "status": "complete", "customer": "cus_achat1", "client_reference_id": str(uid), "amount_total": 3200,
               "metadata": {"user_id": str(uid), "kind": "credits", "tier": "hd", "qty": "4", "interval": ""}}
    assert _send(client, "evt_achat_1", "checkout.session.completed", session).status_code == 200
    # Même paiement annoncé deux fois (autre avis) : rien n'est crédité en double.
    assert _send(client, "evt_achat_2", "checkout.session.completed", session).status_code == 200
    assert _credits(email) == {"standard": 0, "hd": 4, "premium": 0, "elite": 0, "prestige": 0, "diamant": 0}
    user = user_by_email(email)
    assert user.ever_paid and account.storage_limit(user) == 50 and user.stripe_customer_id == "cus_achat1"


def test_subscription_adds_credits_at_each_charge(client, stripe_keys, monkeypatch):
    email = signup(client)
    uid = user_by_email(email).id
    now = int(time.time())
    meta = {"user_id": str(uid), "kind": "credits", "tier": "premium", "qty": "2", "interval": "week"}

    def invoice(inv_id, reason):
        return {"id": inv_id, "object": "invoice", "customer": "cus_abo1", "status": "paid", "amount_paid": 1800,
                "billing_reason": reason, "parent": {"type": "subscription_details", "subscription_details": {
                    "subscription": "sub_abo1", "metadata": meta}}}

    sub = _Obj({"id": "sub_abo1", "object": "subscription", "customer": "cus_abo1", "status": "active",
                "created": now, "metadata": meta, "latest_invoice": invoice("in_abo_1", "subscription_create"),
                "items": {"data": [{"quantity": 2, "price": {"recurring": {"interval": "week"}},
                                    "current_period_end": now + 7 * 86400}]}})
    older = _Obj({"id": "sub_ancien", "status": "active", "metadata": {"kind": "credits"}})
    cancelled = []
    real = stripe.StripeClient("cle-stripe-factice-pour-les-tests")
    subs = SimpleNamespace(retrieve=lambda sid, params=None: sub,
                           list=lambda params: SimpleNamespace(data=[older, sub]),
                           cancel=lambda sid: cancelled.append(sid))
    fake = SimpleNamespace(construct_event=real.construct_event, v1=SimpleNamespace(subscriptions=subs))
    monkeypatch.setattr(billing, "client", lambda db=None: fake)

    session = {"id": "cs_test_abo1", "object": "checkout.session", "mode": "subscription", "status": "complete",
               "customer": "cus_abo1", "client_reference_id": str(uid), "subscription": "sub_abo1",
               "metadata": meta}
    assert _send(client, "evt_abo_1", "checkout.session.completed", session).status_code == 200
    user = user_by_email(email)
    assert user.credit_sub_id == "sub_abo1" and user.credit_sub_tier == "premium" and user.credit_sub_qty == 2
    assert user.credit_sub_interval == "week" and user.credit_sub_amount == 1800
    assert _credits(email)["premium"] == 2
    assert cancelled == ["sub_ancien"]  # un seul abonnement à la fois : l'ancien est remplacé

    # Le premier prélèvement annoncé à nouveau ne donne rien de plus ; le suivant ajoute 2 vidéos.
    _send(client, "evt_abo_2", "invoice.paid", invoice("in_abo_1", "subscription_create"))
    assert _credits(email)["premium"] == 2
    _send(client, "evt_abo_3", "invoice.paid", invoice("in_abo_2", "subscription_cycle"))
    _send(client, "evt_abo_4", "invoice.paid", invoice("in_abo_2", "subscription_cycle"))
    assert _credits(email)["premium"] == 4

    # Arrêt chez Stripe : plus d'abonnement, les crédits restent.
    ended = dict(sub, status="canceled")
    ended.pop("latest_invoice")
    _send(client, "evt_abo_5", "customer.subscription.deleted", ended)
    user = user_by_email(email)
    assert user.credit_sub_id is None and _credits(email)["premium"] == 4


def test_late_events_of_a_replaced_subscription_are_ignored():
    user = User(customer_no="SG-990001", email="ordre@test.dev", password_hash="x")
    now = int(time.time())

    def sub(sid, created, status="active", qty=2):
        return {"id": sid, "status": status, "created": created,
                "metadata": {"kind": "credits", "tier": "hd", "qty": str(qty), "interval": "week"},
                "items": {"data": [{"quantity": qty, "price": {"recurring": {"interval": "week"}},
                                    "current_period_end": now + 86400}]}}

    billing.sync_credit_subscription(None, user, sub("sub_nouveau", now, qty=3))
    billing.sync_credit_subscription(None, user, sub("sub_vieux", now - 3600))
    billing.sync_credit_subscription(None, user, sub("sub_vieux", now - 3600, status="canceled"))
    assert user.credit_sub_id == "sub_nouveau" and user.credit_sub_qty == 3
    billing.sync_credit_subscription(None, user, sub("sub_nouveau", now, status="canceled"))
    assert user.credit_sub_id is None and not account.has_credit_sub(user)


# --- Utiliser ses crédits ------------------------------------------------------------

def test_choices_default_and_reserve(client):
    email = signup(client)
    _give(email, "premium", 2, "cs_test_choix1")
    _give(email, "standard", 1, "cs_test_choix2")
    s = new_session()
    try:
        user = s.scalar(select(User).where(User.email == email))
        options = account.choices(s, user)
        assert [c.key for c in options] == ["plan", "premium", "standard"]
        assert account.default_choice(options).key == "premium"  # mieux que la vidéo gratuite avec filigrane
        assert account.default_choice(options, prefer="standard").key == "standard"
        res = account.reserve(s, user, use="plan")
        assert res.source == "plan" and res.watermark
        res = account.reserve(s, user, use="standard")
        assert res.source == "pack" and res.tier == "standard" and not res.watermark
        assert account.reserve(s, user, use="standard") is None
        assert account.credits_by_tier(s, user) == {"standard": 0, "hd": 0, "premium": 2, "elite": 0, "prestige": 0, "diamant": 0}
        s.rollback()
    finally:
        s.close()


def test_video_paid_with_a_credit_has_no_watermark_and_stays(client, open_service):
    email = signup(client)
    _give(email, "hd", 1, "cs_test_video1")
    page = client.get("/app/nouvelle").text
    assert "Payer la vidéo avec" in page and "Crédit HD" in page and "Vidéo gratuite du mois" in page
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "genre": "", "language": "fr",
                                           "use": "hd"}, follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    paid_id = int(r.headers["location"].rsplit("/", 1)[1])
    assert _credits(email)["hd"] == 0
    # Plus de crédit : la vidéo gratuite du mois sert ensuite.
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "genre": "", "language": "fr",
                                           "use": "hd"})
    assert r.status_code == 409 and "plus disponible" in r.text
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "genre": "", "language": "fr"},
                    follow_redirects=False)
    assert r.status_code == 303
    free_id = int(r.headers["location"].rsplit("/", 1)[1])
    s = new_session()
    try:
        paid, free = s.get(Episode, paid_id), s.get(Episode, free_id)
        assert paid.tier == "hd" and not paid.watermark and paid.quota_source == "pack"
        assert free.tier == "standard" and free.watermark and free.quota_source == "plan"
        scheduler.enforce_storage(s)
        s.expire_all()
        assert s.get(Episode, paid_id).expires_at is None  # vidéo payée : gardée
        assert s.get(Episode, free_id).expires_at is not None  # vidéo gratuite : 7 jours
    finally:
        s.close()


def test_stop_subscription_keeps_credits(client, monkeypatch):
    cancelled = []
    fake = SimpleNamespace(v1=SimpleNamespace(subscriptions=SimpleNamespace(cancel=lambda sid: cancelled.append(sid))))
    monkeypatch.setattr(billing, "client", lambda db=None: fake)
    monkeypatch.setattr(billing, "invoices", lambda db, user: [])
    email = signup(client)
    _give(email, "hd", 3, "in_test_arret1", kind="abonnement")
    _update(email, credit_sub_id="sub_arret1", credit_sub_status="active", credit_sub_tier="hd", credit_sub_qty=3,
            credit_sub_interval="day", credit_sub_amount=2400)
    shop_page = client.get("/app/boutique").text
    assert "Mon abonnement" in shop_page and "chaque jour" in shop_page and "Arrêter mon abonnement" in shop_page
    assert "Tu gardes tous tes crédits (3 vidéo(s))" in client.get("/app/boutique/arreter").text
    r = client.post("/app/boutique/arreter", data={"csrf": csrf(client)}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/app/boutique"
    assert cancelled == ["sub_arret1"]
    user = user_by_email(email)
    assert user.credit_sub_id is None and _credits(email)["hd"] == 3
    s = new_session()
    try:
        mail = s.scalar(select(OutboxEmail).where(OutboxEmail.to == email).order_by(OutboxEmail.id.desc()))
        assert mail.subject == "Ton abonnement est arrêté" and "(3 vidéo(s))" in mail.body
    finally:
        s.close()


# --- Pages ---------------------------------------------------------------------------

def test_shop_recap_and_pricing_pages(client, monkeypatch):
    monkeypatch.setattr(billing, "configured", lambda db=None: True)
    monkeypatch.setattr(billing, "invoices", lambda db, user: [])
    for path in ("/fr/tarifs", "/fr/", "/fr/cgv"):
        page = client.get(path).text
        assert "6 €" in page and "8 €" in page and "9 €" in page, path
    assert "per video" in client.get("/en/tarifs").text
    assert "Essentiel" not in client.get("/fr/tarifs").text
    signup(client)
    page = client.get("/app/boutique").text
    assert "1. Ta formule" in page and 'data-price="800"' in page and 'name="interval" value="week"' in page
    recap = client.get("/app/boutique/recap?tier=hd&qty=10&mode=abonnement&interval=week").text
    assert "80 € par semaine" in recap and "ajoutent à tes crédits" in recap
    recap = client.get("/app/boutique/recap?tier=premium&qty=3&mode=unique").text
    assert "27 €" in recap and "droit de rétractation de 14 jours" in recap
    assert client.get("/app/boutique/recap?tier=gold&qty=3&mode=unique", follow_redirects=False).status_code == 303
    # Anciennes adresses
    r = client.get("/app/abonnement", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == "/app/boutique"
    r = client.get("/app/abonnement/merci?session_id=cs_test_ancien", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/app/boutique/merci?session_id=cs_test_ancien"


def test_admin_prices_codes_and_credits(client):
    from saga.routes import admin as admin_routes
    from saga.web import require_admin
    email = signup(client)
    _give(email, "premium", 4, "cs_test_admin1", used=1)
    _update(email, credit_sub_id="sub_admin1", credit_sub_status="active", credit_sub_tier="premium",
            credit_sub_qty=2, credit_sub_interval="week", credit_sub_amount=1800)
    user = user_by_email(email)
    s = new_session()
    boss = s.scalar(select(User).where(User.role == "admin")) or s.scalar(select(User))
    s.close()
    assert admin_routes.shop_price_ok("6,50") and not admin_routes.shop_price_ok("0,10")
    assert not admin_routes.shop_price_ok("beaucoup")
    client.app.dependency_overrides[require_admin] = lambda: boss
    try:
        prices = {"group": "boutique", "shop_price_standard": "0,10", "shop_price_hd": "8", "shop_price_premium": "9",
                  "shop_price_elite": "20", "shop_price_prestige": "35", "shop_price_diamant": "45"}
        client.post("/admin/reglages", data={"csrf": csrf(client), **prices})
        assert shop.unit_price("standard") == 600 and cfg.get("shop_price_standard") == "6"
        client.post("/admin/reglages", data={"csrf": csrf(client), **dict(prices, shop_price_standard="6,5")})
        assert shop.unit_price("standard") == 650
        client.post("/admin/reglages", data={"csrf": csrf(client), **dict(prices, shop_price_standard="6")})
        assert shop.unit_price("standard") == 600
        assert "Boutique : prix d'une vidéo" in client.get("/admin/reglages").text

        r = client.post("/admin/codes", data={"csrf": csrf(client), "code": "PROHD20", "percent": "20",
                                              "months": "2", "plans": ["hd", "premium"], "once": "1"},
                        follow_redirects=False)
        assert r.status_code == 303
        s = new_session()
        row = s.scalar(select(PromoCode).where(PromoCode.code == "PROHD20"))
        assert row.kind == "percent" and row.plans == "hd,premium" and row.months == 2
        s.close()
        assert "HD, Pro" in client.get("/admin/codes").text
        r = client.post("/admin/codes", data={"csrf": csrf(client), "code": "SANSFORMULE", "percent": "20",
                                              "months": "2"})
        assert r.status_code == 400 and "Choisis au moins une formule." in r.text

        dash = client.get("/admin").text
        assert "Ventes ce mois-ci" in dash and "Crédits non utilisés" in dash
        page = client.get(f"/admin/clients/{user.id}").text
        assert "Crédits achetés ou offerts" in page and "Retirer les 3 restant(s)" in page and "chaque semaine" in page
        s = new_session()
        pack = s.scalar(select(PackPurchase).where(PackPurchase.stripe_session_id == "cs_test_admin1"))
        s.close()
        client.post(f"/admin/clients/{user.id}/credits/{pack.id}/retirer", data={"csrf": csrf(client), "confirm": "1"})
        assert _credits(email)["premium"] == 0
    finally:
        client.app.dependency_overrides.pop(require_admin, None)
        _set("shop_price_standard", "6")
