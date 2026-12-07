"""Site fermé : l'admin choisit des personnes qui voient quand même le site."""
from sqlalchemy import select

from conftest import PASSWORD, csrf, last_link, new_email, signup, user_by_email
from saga import settings_store as cfg
from saga.db import new_session, utcnow
from saga.models import Invitation, User
from saga.services import early


def _set(value):
    s = new_session()
    cfg.set_value(s, "site_public", value)
    s.commit()
    s.close()


def _update(email, **fields):
    s = new_session()
    user = s.scalar(select(User).where(User.email == email))
    for k, v in fields.items():
        setattr(user, k, v)
    s.commit()
    s.close()


def _login(client, email):
    return client.post("/fr/connexion", data={"csrf": csrf(client), "email": email, "password": PASSWORD},
                       follow_redirects=False)


def test_chosen_account_sees_the_closed_site(client):
    email = signup(client)
    _set("0")
    try:
        assert "Bientôt disponible" in client.get("/fr/").text
        assert "Bientôt disponible" in client.get("/app").text
        _update(email, early_access=True)
        assert "Bientôt disponible" not in client.get("/fr/").text
        r = client.get("/app", follow_redirects=False)
        assert "Bientôt disponible" not in r.text
        # connecté avec l'accès : « Connexion » mène au site, pas au formulaire
        assert client.get("/fr/connexion", follow_redirects=False).status_code == 303
        # suspendu : plus d'accès
        _update(email, status="suspended")
        assert "Bientôt disponible" in client.get("/fr/").text
    finally:
        _set("1")


def test_invitation_opens_signup_for_that_address_only(client):
    email = new_email()
    s = new_session()
    try:
        token = early.invite(s, email)
        s.commit()
    finally:
        s.close()
    _set("0")
    try:
        assert "en construction" in client.get("/fr/inscription").text  # sans lien : fermé
        r = client.get(f"/invitation/{token}", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/fr/inscription"
        page = client.get("/fr/inscription").text
        assert "Bientôt disponible" not in page and email in page
        assert "Bientôt disponible" in client.get("/fr/tarifs").text  # le reste reste fermé avant le compte

        form = {"csrf": csrf(client), "password": PASSWORD, "last_name": "Martin", "first_name": "Léa",
                "birth_date": "1995-04-12", "terms_ok": "1"}
        r = client.post("/fr/inscription", data={**form, "email": "autre-" + email})
        assert r.status_code == 400 and "qui a reçu l" in r.text
        r = client.post("/fr/inscription", data={**form, "email": email})
        assert r.status_code == 200, r.text[:300]
        user = user_by_email(email)
        assert user is not None and user.early_access
        link = last_link(email, r"/verifier/\S+")
        client.get(link)
        assert "Bientôt disponible" not in client.get("/fr/").text
        s = new_session()
        assert early.find(s, token) is None  # lien utilisé une seule fois
        s.close()
    finally:
        _set("1")


def test_admin_page_invites_and_grants(client, monkeypatch):
    from saga.routes import admin as admin_routes
    from saga.web import require_admin
    existing = signup(client)
    client.post("/deconnexion", data={"csrf": csrf(client)})
    s = new_session()
    boss = s.scalar(select(User).where(User.role == "admin")) or s.scalar(select(User))
    s.close()
    client.app.dependency_overrides[require_admin] = lambda: boss
    try:
        assert "Accès avant ouverture" in client.get("/admin/acces").text
        r = client.post("/admin/acces/inviter", data={"csrf": csrf(client), "email": existing.upper()},
                        follow_redirects=False)
        assert r.status_code == 303
        assert user_by_email(existing).early_access
        fresh = new_email()
        client.post("/admin/acces/inviter", data={"csrf": csrf(client), "email": fresh})
        assert last_link(fresh, r"/invitation/\S+")
        page = client.get("/admin/acces").text
        assert fresh in page and existing in page
        user_id = user_by_email(existing).id
        client.post(f"/admin/clients/{user_id}/acces", data={"csrf": csrf(client), "action": "off"})
        assert not user_by_email(existing).early_access
        s = new_session()
        inv = s.scalar(select(Invitation).where(Invitation.email == fresh))
        s.close()
        client.post(f"/admin/acces/invitation/{inv.id}/annuler", data={"csrf": csrf(client)})
        assert fresh not in client.get("/admin/acces").text
    finally:
        client.app.dependency_overrides.pop(require_admin, None)
    assert admin_routes._mask("lea@exemple.fr") == "l***@exemple.fr"


def test_purge_forgets_old_invitations(db):
    from datetime import timedelta
    db.add(Invitation(email="vieux@exemple.fr", token_hash="a" * 64, expires_at=utcnow() - timedelta(days=31)))
    db.add(Invitation(email="neuf@exemple.fr", token_hash="b" * 64, expires_at=utcnow() + timedelta(days=5)))
    db.commit()
    early.purge(db)
    db.commit()
    emails = {i.email for i in db.scalars(select(Invitation))}
    assert "vieux@exemple.fr" not in emails and "neuf@exemple.fr" in emails
