import hashlib
import hmac
import json
import time

from saga import settings_store as cfg
from saga.db import new_session
from saga.models import User


def _signed(payload: bytes, secret: str) -> str:
    t = int(time.time())
    sig = hmac.new(secret.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


def test_webhook_signature_and_idempotency(client):
    """Signature du webhook, avis en double, et suivi d'un ancien abonnement mensuel (d'avant la boutique)."""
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
