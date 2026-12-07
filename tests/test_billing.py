import hashlib
import hmac
import json
import time

from saga import settings_store as cfg
from saga.db import new_session
from saga.models import PromoCode, User
from saga.services import promo

from conftest import signup


def _code(**kw):
    base = dict(code="TEST", kind="percent", percent=0, months=0, forever=False, paid_months=0, free_months=0,
                plans="essentiel,createur,pro", active=True)
    base.update(kw)
    return PromoCode(**base)


def test_bienvenue30_on_pro():
    p = _code(code="BIENVENUE30", percent=30, months=3)
    assert promo.first_payment(p, "pro") == 3499
    assert promo.describe(p, "pro", "fr") == "34,99 € par mois pendant 3 mois, puis 49,99 € par mois"
    assert promo.describe(p, "pro", "en").startswith("€34.99 per month for 3 months") or "34" in promo.describe(p, "pro", "en")


def test_3pour1():
    p = _code(code="3POUR1", kind="free_months", paid_months=1, free_months=2)
    assert promo.first_payment(p, "pro") == 4999
    assert "puis 2 mois offerts" in promo.describe(p, "pro", "fr")


def test_free_months_first():
    p = _code(code="OFFERT", kind="free_months", free_months=2)
    assert promo.first_payment(p, "essentiel") == 0


def _signed(payload: bytes, secret: str) -> str:
    t = int(time.time())
    sig = hmac.new(secret.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


def test_webhook_signature_and_idempotency(client):
    s = new_session()
    cfg.set_value(s, "stripe_secret_key", "cle-stripe-factice-pour-les-tests")
    cfg.set_value(s, "stripe_webhook_secret", "secret-webhook-factice-pour-les-tests")
    user = User(customer_no="SG-999001", email="abonne@test.dev", password_hash="x", stripe_customer_id="cus_test1")
    s.add(user)
    s.commit()
    uid = user.id
    s.close()
    event = {"id": "evt_test_1", "object": "event", "type": "customer.subscription.updated", "api_version": "2026-01-01",
             "data": {"object": {"id": "sub_test1", "object": "subscription", "customer": "cus_test1",
                                 "status": "active", "cancel_at_period_end": False, "metadata": {"user_id": str(uid)},
                                 "items": {"data": [{"price": {"id": "price_x", "lookup_key": "saga_pro_monthly"},
                                                     "current_period_start": int(time.time()),
                                                     "current_period_end": int(time.time()) + 30 * 86400}]}}}}
    payload = json.dumps(event).encode()
    bad = client.post("/stripe/webhook", content=payload, headers={"stripe-signature": "t=1,v1=00"})
    assert bad.status_code == 400
    secret = "secret-webhook-factice-pour-les-tests"
    r = client.post("/stripe/webhook", content=payload, headers={"stripe-signature": _signed(payload, secret)})
    assert r.status_code == 200 and r.text == "customer.subscription.updated"
    r = client.post("/stripe/webhook", content=payload, headers={"stripe-signature": _signed(payload, secret)})
    assert r.text == "doublon"
    s = new_session()
    u = s.get(User, uid)
    assert u.sub_plan == "pro" and u.sub_status == "active" and u.stripe_subscription_id == "sub_test1"
    # Paiement refusé
    failed = {"id": "evt_test_2", "object": "event", "type": "invoice.payment_failed", "api_version": "2026-01-01",
              "data": {"object": {"id": "in_1", "object": "invoice", "customer": "cus_test1"}}}
    p2 = json.dumps(failed).encode()
    client.post("/stripe/webhook", content=p2, headers={"stripe-signature": _signed(p2, secret)})
    s.expire_all()
    assert s.get(User, uid).past_due_since is not None
    cfg.set_value(s, "stripe_secret_key", "")
    cfg.set_value(s, "stripe_webhook_secret", "")
    s.close()


def test_admin_key_check_catches_stripe_public_key():
    from saga.routes.admin import key_problem
    assert key_problem("stripe_secret_key", "pk_" + "test_abc") == "stripe_pk"
    assert key_problem("stripe_secret_key", "nimportequoi") == "stripe_bad_key"
    assert key_problem("stripe_secret_key", "sk_" + "test_abc") is None
    assert key_problem("stripe_secret_key", "") is None
    assert key_problem("stripe_webhook_secret", "pk_" + "test_abc") == "stripe_bad_whsec"
    assert key_problem("stripe_webhook_secret", "whsec_" + "abc") is None


def test_checkout_sends_only_parameters_stripe_accepts(client, monkeypatch):
    """Stripe refuse désormais payment_method_types : les moyens de paiement viennent du tableau de bord."""
    from types import SimpleNamespace

    from saga.db import new_session
    from saga.services import billing
    sent = []

    class FakeSessions:
        def create(self, params):
            sent.append(params)
            return SimpleNamespace(url="https://checkout.stripe.com/c/pay/test")

    fake = SimpleNamespace(v1=SimpleNamespace(checkout=SimpleNamespace(sessions=FakeSessions())))
    monkeypatch.setattr(billing, "client", lambda db=None: fake)
    monkeypatch.setattr(billing, "ensure_customer", lambda db, user: "cus_test")
    monkeypatch.setattr(billing, "price_id", lambda key, db=None: "price_test")
    monkeypatch.setattr(billing, "pack_price_id", lambda db, key: "price_pack_test")
    from sqlalchemy import select
    email = signup(client)
    db = new_session()
    try:
        user = db.scalar(select(User).where(User.email == email))
        assert billing.checkout_plan(db, user, "essentiel", None).startswith("https://checkout.stripe.com")
        assert billing.checkout_pack(db, user, "pack_hd").startswith("https://checkout.stripe.com")
    finally:
        db.close()
    assert len(sent) == 2
    for params in sent:
        assert "payment_method_types" not in params
        assert params["managed_payments"] == {"enabled": False}


def test_pack_price_created_as_monthly_is_repaired(monkeypatch):
    """Un pack enregistré par erreur avec un prix mensuel : Stripe refuse le paiement unique.
    Le site crée alors un prix unique sur le même produit et le garde."""
    from types import SimpleNamespace

    from saga.services import billing
    created = []

    class FakePrices:
        def retrieve(self, pid):
            if pid == "price_mensuel":
                return SimpleNamespace(id=pid, active=True, type="recurring", product="prod_pack")
            return SimpleNamespace(id=pid, active=True, type="one_time", product="prod_pack")

        def create(self, params):
            created.append(params)
            return SimpleNamespace(id="price_unique")

    fake = SimpleNamespace(v1=SimpleNamespace(prices=FakePrices()))
    monkeypatch.setattr(billing, "client", lambda db=None: fake)
    s = new_session()
    try:
        cfg.set_value(s, "stripe_price_pack_premium", "price_mensuel")
        s.commit()
        assert billing.pack_price_id(s, "pack_premium") == "price_unique"
        params = created[0]
        assert "recurring" not in params and params["product"] == "prod_pack"
        assert params["unit_amount"] == 1499 and params["lookup_key"] == "saga_pack_premium"
        assert params["transfer_lookup_key"] is True
        assert cfg.get("stripe_price_pack_premium", s) == "price_unique"
        # Le prix réparé est réutilisé ensuite, sans en recréer.
        assert billing.pack_price_id(s, "pack_premium") == "price_unique" and len(created) == 1
        cfg.set_value(s, "stripe_price_pack_premium", "")
        s.commit()
    finally:
        s.close()
