"""Dons volontaires pour soutenir le projet."""
from types import SimpleNamespace

from sqlalchemy import func, select

from saga import settings_store as cfg
from saga.db import new_session
from saga.models import Donation, OutboxEmail, User
from saga.routes.donate import parse_amount
from saga.services import billing

from conftest import csrf, signup, user_by_email


def test_parse_amount():
    assert parse_amount("5", "") == 500
    assert parse_amount("5", "7,50") == 750
    assert parse_amount("", " 12 € ") == 1200
    assert parse_amount("4", "") is None          # pas dans la liste proposée
    assert parse_amount("5", "0,50") is None       # moins de 1 €
    assert parse_amount("5", "501") == 50100       # pas de plafond
    assert parse_amount("", "25000") == 2500000
    assert parse_amount("", "1000000") is None     # au-delà de la limite de Stripe
    assert parse_amount("5", "abc") is None


def _fake(monkeypatch):
    sent = []

    class FakeSessions:
        def create(self, params):
            sent.append(params)
            return SimpleNamespace(url="https://checkout.stripe.com/c/pay/don")

    fake = SimpleNamespace(v1=SimpleNamespace(checkout=SimpleNamespace(sessions=FakeSessions())))
    monkeypatch.setattr(billing, "client", lambda db=None: fake)
    monkeypatch.setattr(billing, "ensure_customer", lambda db, user: "cus_don")
    monkeypatch.setattr(billing, "configured", lambda db=None: True)
    return sent


def test_donation_goes_to_stripe(client, monkeypatch):
    sent = _fake(monkeypatch)
    signup(client)
    page = client.get("/app/soutenir")
    assert page.status_code == 200 and "Faire un don" in page.text
    r = client.post("/app/soutenir", data={"csrf": csrf(client), "amount": "10", "other": ""},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("https://checkout.stripe.com")
    params = sent[-1]
    assert params["mode"] == "payment" and params["submit_type"] == "donate"
    assert params["line_items"][0]["price_data"]["unit_amount"] == 1000
    assert params["metadata"]["kind"] == "donation"
    assert params["invoice_creation"]["invoice_data"]["metadata"] == {"kind": "donation"}
    assert params["managed_payments"] == {"enabled": False}

    r = client.post("/app/soutenir", data={"csrf": csrf(client), "amount": "5", "other": "0,10"})
    assert r.status_code == 400 and len(sent) == 1


def test_donation_blocked_while_payments_paused(client, monkeypatch):
    sent = _fake(monkeypatch)
    signup(client)
    s = new_session()
    cfg.set_value(s, "payments_enabled", "0")
    s.commit()
    try:
        r = client.post("/app/soutenir", data={"csrf": csrf(client), "amount": "5"}, follow_redirects=False)
        assert r.status_code == 503 and not sent
    finally:
        cfg.set_value(s, "payments_enabled", "1")
        s.commit()
        s.close()


def test_paid_donation_is_recorded_once_and_keeps_trial(client):
    email = signup(client)
    user = user_by_email(email)
    obj = {"id": "cs_don_1", "mode": "payment", "payment_status": "paid", "amount_total": 750,
           "customer": None, "client_reference_id": str(user.id),
           "metadata": {"user_id": str(user.id), "kind": "donation", "amount": "750"}}
    s = new_session()
    try:
        billing._on_checkout(s, obj)
        s.commit()
        billing._on_checkout(s, obj)  # webhook + retour de Stripe : un seul don
        s.commit()
        rows = s.scalars(select(Donation).where(Donation.user_id == user.id)).all()
        assert len(rows) == 1 and rows[0].amount_cents == 750
        assert s.scalar(select(func.count(OutboxEmail.id)).where(
            OutboxEmail.to == email, OutboxEmail.subject == "Merci pour ton don")) == 1
        # La facture du don ne compte pas comme un achat (l'essai gratuit reste possible).
        u = s.get(User, user.id)
        u.stripe_customer_id = "cus_donateur"
        s.commit()
        billing._on_invoice_paid(s, {"customer": "cus_donateur", "amount_paid": 750,
                                     "metadata": {"kind": "donation"}})
        s.commit()
        s.refresh(u)
        assert not u.ever_paid
    finally:
        s.close()
