"""Adresses déjà connues : numéro client repris après suppression du compte, purge après 3 ans."""
from datetime import timedelta

from sqlalchemy import select

from saga.db import new_session, utcnow
from saga.models import EmailRecord
from saga.services import registry

from conftest import PASSWORD, csrf, signup, user_by_email


def test_normalize_catches_simple_aliases():
    assert registry.normalize(" Lea.Dupont+essai@GoogleMail.com ") == "leadupont@gmail.com"
    assert registry.normalize("lea.dupont+x@exemple.fr") == "lea.dupont@exemple.fr"
    assert registry.email_hash("a.b@gmail.com") == registry.email_hash("ab+1@gmail.com")


def test_deleted_account_gets_back_its_number(client):
    email = "revient.souvent+abc@gmail.com"
    signup(client, email)
    first = user_by_email(email)
    assert first.customer_no.startswith("SG-")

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

    # Même adresse avec un alias : même numéro client.
    again = "revientsouvent@gmail.com"
    signup(client, again)
    back = user_by_email(again)
    assert back.customer_no == first.customer_no
    s = new_session()
    try:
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
