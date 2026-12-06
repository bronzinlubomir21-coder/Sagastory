"""Pause des paiements, numéro client repris après suppression, essai gratuit d'un premier abonnement."""
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import select

from saga import settings_store as cfg
from saga.db import new_session, utcnow
from saga.models import EmailRecord, User
from saga.services import account, billing, registry

from conftest import PASSWORD, csrf, signup, user_by_email


def _set(key, value):
    s = new_session()
    try:
        cfg.set_value(s, key, value)
        s.commit()
    finally:
        s.close()


def _update(email, **fields):
    s = new_session()
    try:
        user = s.scalar(select(User).where(User.email == email))
        for k, v in fields.items():
            setattr(user, k, v)
        s.commit()
    finally:
        s.close()


def test_normalize_catches_simple_aliases():
    assert registry.normalize(" Lea.Dupont+essai@GoogleMail.com ") == "leadupont@gmail.com"
    assert registry.normalize("lea.dupont+x@exemple.fr") == "lea.dupont@exemple.fr"
    assert registry.email_hash("a.b@gmail.com") == registry.email_hash("ab+1@gmail.com")


def test_paused_payments_block_checkout_but_not_cancel(client, monkeypatch):
    monkeypatch.setattr(billing, "configured", lambda db=None: True)
    monkeypatch.setattr(billing, "invoices", lambda db, user: [])
    email = signup(client)
    _set("payments_enabled", "0")
    try:
        r = client.post("/app/abonnement/payer", data={"csrf": csrf(client), "plan": "pro", "cgv": "1", "waiver": "1"},
                        follow_redirects=False)
        assert r.status_code == 503
        assert "pas accessibles momentanément" in r.text and "gêne occasionnée" in r.text
        assert "checkout.stripe.com" not in r.headers.get("location", "")
        r = client.get("/app/abonnement")
        assert "pas accessibles momentanément" in r.text

        # Un abonné garde son abonnement : il peut toujours résilier, mais pas monter en gamme.
        _update(email, stripe_subscription_id="sub_pause", sub_status="active", sub_plan="essentiel",
                sub_period_end=utcnow() + timedelta(days=20))
        r = client.get("/app/abonnement")
        assert "continue normalement" in r.text
        r = client.post("/app/abonnement/changer", data={"csrf": csrf(client), "plan": "pro"}, follow_redirects=False)
        assert r.status_code == 503
        assert client.get("/app/abonnement/resilier").status_code == 200
    finally:
        _set("payments_enabled", "1")
    assert "pas accessibles momentanément" not in client.get("/app/abonnement").text


def test_deleted_account_gets_back_its_number_and_no_trial(client):
    email = "revient.souvent+abc@gmail.com"
    signup(client, email)
    first = user_by_email(email)
    assert first.customer_no.startswith("SG-")
    s = new_session()
    try:
        user = s.get(User, first.id)
        assert registry.trial_days(s, user, "pro") == 7
        assert registry.trial_days(s, user, "createur") == 5
        assert registry.trial_days(s, user, "essentiel") == 3
    finally:
        s.close()

    r = client.post("/app/compte/supprimer", data={"csrf": csrf(client), "password": PASSWORD, "confirm": "1"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert user_by_email(email) is None
    s = new_session()
    try:
        rec = registry.find(s, email)
        assert rec is not None and rec.deleted_at is not None
        assert email not in (rec.email_hash or "")  # seule l'empreinte est gardée
    finally:
        s.close()

    # Même adresse avec un alias : même numéro client, plus d'essai gratuit.
    again = "revientsouvent@gmail.com"
    signup(client, again)
    back = user_by_email(again)
    assert back.customer_no == first.customer_no
    s = new_session()
    try:
        user = s.get(User, back.id)
        assert registry.trial_days(s, user, "pro") == 0
        assert registry.find(s, again).deleted_at is None
    finally:
        s.close()


def test_registry_purge_after_three_years(db):
    old = EmailRecord(email_hash="0" * 64, customer_no="SG-000001", deleted_at=utcnow() - timedelta(days=3 * 366))
    recent = EmailRecord(email_hash="1" * 64, customer_no="SG-000002", deleted_at=utcnow() - timedelta(days=30))
    db.add_all([old, recent])
    db.commit()
    assert registry.purge(db) == 1
    db.commit()
    assert db.scalar(select(EmailRecord).where(EmailRecord.email_hash == "1" * 64)) is not None


def _fake_checkout(monkeypatch):
    sent = []

    class FakeSessions:
        def create(self, params):
            sent.append(params)
            return SimpleNamespace(url="https://checkout.stripe.com/c/pay/test")

    fake = SimpleNamespace(v1=SimpleNamespace(checkout=SimpleNamespace(sessions=FakeSessions())))
    monkeypatch.setattr(billing, "client", lambda db=None: fake)
    monkeypatch.setattr(billing, "ensure_customer", lambda db, user: "cus_test")
    monkeypatch.setattr(billing, "price_id", lambda key, db=None: "price_test")
    return sent


def test_trial_in_checkout_only_for_a_first_subscription(client, monkeypatch):
    sent = _fake_checkout(monkeypatch)
    email = signup(client)
    s = new_session()
    try:
        user = s.scalar(select(User).where(User.email == email))
        billing.checkout_plan(s, user, "createur", None)
        sub = sent[-1]["subscription_data"]
        assert sub["trial_period_days"] == 5
        assert sub["trial_settings"] == {"end_behavior": {"missing_payment_method": "cancel"}}
        assert sent[-1]["payment_method_collection"] == "always"

        # Abonnement pris (essai compris) : l'essai est consommé pour cette adresse.
        registry.on_subscription(s, user)
        s.commit()
        # Résilié pendant l'essai puis revenu en Gratuit : un nouvel abonnement est payé tout de suite.
        user.sub_status, user.stripe_subscription_id, user.sub_plan = None, None, None
        s.commit()
        assert registry.trial_days(s, user, "pro") == 0
        billing.checkout_plan(s, user, "pro", None)
        assert "trial_period_days" not in sent[-1]["subscription_data"]
        assert "payment_method_collection" not in sent[-1]
    finally:
        s.close()


def test_trial_quota_and_cancel_wording(client):
    email = signup(client)
    _update(email, stripe_subscription_id="sub_essai", sub_status="trialing", sub_plan="pro",
            sub_period_end=utcnow() + timedelta(days=7))
    user = user_by_email(email)
    assert account.in_free_trial(user)
    assert account.plan_allowance(user) == 7
    r = client.get("/app/abonnement")
    assert "Essai gratuit jusqu" in r.text
    r = client.get("/app/abonnement/resilier")
    assert "tu ne seras pas prélevé" in r.text
    # Les vrais abonnés gardent leur quota normal.
    _update(email, sub_status="active")
    assert account.plan_allowance(user_by_email(email)) > 7


def test_pricing_page_shows_trials(client):
    r = client.get("/fr/tarifs")
    assert "Essai gratuit de 7 jours" in r.text and "Essai gratuit de 3 jours" in r.text
    r = client.get("/en/tarifs")
    assert "7-day free trial" in r.text
