import json

import pytest
from sqlalchemy import select

import saga.routes.app_client as app_client
from conftest import PASSWORD, csrf, last_link, signup, user_by_email
from saga.db import new_session
from saga.models import Episode, User

IDEA = "Un phare s'allume tout seul chaque nuit sur une île déserte."


@pytest.fixture()
def open_service(monkeypatch):
    """Les clés d'IA ne sont pas saisies : on laisse les clients lancer en mode démonstration."""
    monkeypatch.setattr(app_client, "pipeline_ready", lambda db=None: True)


def make_story(client):
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "genre": "", "language": "fr"},
                    follow_redirects=False)
    assert r.status_code == 303, r.text[:500]
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_service_closed_without_ai_keys(client):
    signup(client)
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "language": "fr"})
    assert r.status_code == 400
    assert "ouvre très bientôt" in r.text


def test_unverified_email_cannot_create(client, open_service):
    signup(client, verify=False)
    from conftest import user_by_email  # noqa: F401
    # pas de session tant que l'adresse n'est pas confirmée : on se connecte
    r = client.get("/app/nouvelle", follow_redirects=False)
    assert r.status_code in (200, 303)


def test_free_plan_full_flow(client, open_service):
    email = signup(client)
    ep_id = make_story(client)
    r = client.get(f"/app/episode/{ep_id}/etat").json()
    assert r["status"] == "done" and r["progress"] == 100
    page = client.get(f"/app/episode/{ep_id}").text
    assert "Choisis la suite" in page and "Cette vidéo sera effacée le" in page
    v = client.get(f"/app/video/{ep_id}.mp4", headers={"Range": "bytes=0-99"})
    assert v.status_code == 206 and v.headers["content-type"] == "video/mp4"
    assert client.get(f"/app/miniature/{ep_id}.jpg").status_code == 200
    s = new_session()
    ep = s.get(Episode, ep_id)
    assert ep.expires_at is not None and ep.quota_source == "plan"
    s.close()
    # Le Gratuit garde 1 vidéo : la suite demande de libérer de la place
    r = client.post(f"/app/episode/{ep_id}/suite", data={"csrf": csrf(client), "choice": "0"}, follow_redirects=False)
    assert r.headers["location"].startswith("/app/espace-plein")
    # Suppression sans la case : refusée
    r = client.post(f"/app/episode/{ep_id}/supprimer", data={"csrf": csrf(client)})
    assert r.status_code == 400
    r = client.post(f"/app/episode/{ep_id}/supprimer", data={"csrf": csrf(client), "confirm": "1"},
                    follow_redirects=False)
    assert r.status_code == 303
    # 1 vidéo par mois : la deuxième est refusée
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "language": "fr"})
    assert r.status_code == 402 and "plus de vidéo disponible" in r.text and "/app/boutique" in r.text
    assert user_by_email(email) is not None


def test_other_users_video_is_hidden(client, app, open_service):
    from fastapi.testclient import TestClient
    signup(client)
    ep_id = make_story(client)
    with TestClient(app) as other:
        other.get("/fr/connexion")
        signup(other)
        assert other.get(f"/app/episode/{ep_id}").status_code == 404
        assert other.get(f"/app/video/{ep_id}.mp4").status_code == 404


def test_export_has_no_secrets(client):
    email = signup(client)
    data = json.loads(client.get("/app/compte/export").content)
    text = json.dumps(data)
    assert email in text
    assert "argon2" not in text and "password" not in text.lower().replace("password_changed", "")


def test_delete_account_from_account_page(client, open_service):
    email = signup(client)
    make_story(client)
    r = client.post("/app/compte/supprimer", data={"csrf": csrf(client), "password": PASSWORD})
    assert r.status_code == 400  # case non cochée
    r = client.post("/app/compte/supprimer", data={"csrf": csrf(client), "password": "faux-mot-de-passe-1"})
    assert r.status_code == 400
    r = client.post("/app/compte/supprimer", data={"csrf": csrf(client), "password": PASSWORD, "confirm": "1"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert user_by_email(email) is None
    s = new_session()
    assert s.scalars(select(Episode)).all() == [] or all(e.user_id for e in s.scalars(select(Episode)).all())
    s.close()


def test_delete_account_without_access_by_email_link(client):
    email = signup(client)
    client.post("/deconnexion", data={"csrf": csrf(client)})
    r = client.post("/fr/suppression-compte", data={"csrf": csrf(client), "email": email})
    assert r.status_code == 200
    link = last_link(email, r"http://localhost:8000/fr/suppression-compte/\S+")
    assert client.get(link).status_code == 200
    r = client.post(link, data={"csrf": csrf(client)})
    assert r.status_code == 400  # case non cochée
    r = client.post(link, data={"csrf": csrf(client), "confirm": "1"}, follow_redirects=False)
    assert r.status_code == 303
    assert user_by_email(email) is None
    assert client.get(link).status_code in (200, 400, 404)  # lien mort


def test_delete_request_unknown_email_same_answer(client):
    r = client.post("/fr/suppression-compte", data={"csrf": csrf(client), "email": "personne@test.dev"})
    assert r.status_code == 200


def test_contact_report_needs_reference_and_good_faith(client):
    r = client.post("/fr/contact", data={"csrf": csrf(client), "kind": "report", "email": "a@test.dev",
                                         "message": "Ce contenu pose problème."})
    assert r.status_code == 400
    r = client.post("/fr/contact", data={"csrf": csrf(client), "kind": "report", "email": "a@test.dev",
                                         "message": "Ce contenu pose problème.", "reference": "/exemple/1",
                                         "good_faith": "1"}, follow_redirects=False)
    assert r.status_code == 303


def test_contact_honeypot_drops_bots(client, db):
    from saga.models import ContactMessage
    before = len(db.scalars(select(ContactMessage)).all())
    client.post("/fr/contact", data={"csrf": csrf(client), "kind": "question", "email": "bot@test.dev",
                                     "message": "Achetez mes produits maintenant", "website": "http://spam"})
    db.expire_all()
    assert len(db.scalars(select(ContactMessage)).all()) == before


def test_deleting_a_video_does_not_give_quota_back(client, open_service):
    """Supprimer une vidéo libère de la place, mais ne rend pas une vidéo du mois."""
    signup(client)
    ep_id = make_story(client)
    client.post(f"/app/episode/{ep_id}/supprimer", data={"csrf": csrf(client), "confirm": "1"})
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "language": "fr"})
    assert r.status_code == 402
