"""Partage d'un projet entre l'admin et ses partenaires : sans copie, un seul crédit de stockage par vidéo."""
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

import saga.routes.app_client as app_client
from conftest import csrf, last_link, signup, user_by_email
from saga.db import new_session
from saga.models import Episode, OutboxEmail, Partner, Story, StoryShare, User, UserSession
from saga.services import account, partners, sharing

IDEA = "Un phare se rallume tout seul chaque nuit de tempête."


@pytest.fixture()
def open_service(monkeypatch):
    monkeypatch.setattr(app_client, "pipeline_ready", lambda db=None: True)


@pytest.fixture()
def second(app):
    """Un deuxième navigateur, pour une deuxième personne."""
    with TestClient(app) as c:
        c.get("/fr/connexion")
        yield c


def _update(email, **fields):
    s = new_session()
    user = s.scalar(select(User).where(User.email == email))
    for key, value in fields.items():
        setattr(user, key, value)
    s.commit()
    s.close()


def _make_admin(email):
    s = new_session()
    user = s.scalar(select(User).where(User.email == email))
    user.role = "admin"
    for sess in s.scalars(select(UserSession).where(UserSession.user_id == user.id)).all():
        sess.twofa_ok = True  # double vérification faite
    s.commit()
    s.close()


def _make_partner(email) -> int:
    s = new_session()
    user = s.scalar(select(User).where(User.email == email))
    partner = partners.activate(s, "test", user, plan="pro", months=3, end_choice="normal", end_percent=0,
                                end_months=0, code="", code_percent=0, code_months=0)
    partner_id = partner.id
    s.close()
    return partner_id


def _create(c):
    r = c.post("/app/nouvelle", data={"csrf": csrf(c), "idea": IDEA, "genre": "", "language": "fr",
                                      "kind": "series"}, follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    ep_id = int(r.headers["location"].rsplit("/", 1)[1])
    s = new_session()
    ep = s.get(Episode, ep_id)
    story_id, status = ep.story_id, ep.status
    s.close()
    assert status == "done"
    return ep_id, story_id


def _stored(email) -> int:
    s = new_session()
    user = s.scalar(select(User).where(User.email == email))
    n = len(account.stored_episodes(s, user))
    s.close()
    return n


def _shares(story_id) -> int:
    s = new_session()
    n = s.scalar(select(func.count(StoryShare.id)).where(StoryShare.story_id == story_id))
    s.close()
    return n


def _admin_with_a_project(client):
    boss = signup(client)
    _update(boss, comp_plan="essentiel")
    ep_id, story_id = _create(client)
    _make_admin(boss)  # le projet appartient maintenant à l'admin
    return boss, ep_id, story_id


def test_admin_shares_a_project_with_a_partner(client, second, open_service):
    boss, ep_id, story_id = _admin_with_a_project(client)
    friend = signup(second)
    _make_partner(friend)
    partner = user_by_email(friend)

    page = client.get(f"/app/episode/{ep_id}").text
    assert "Partager ce projet" in page and partner.customer_no in page
    r = client.post(f"/app/histoire/{story_id}/partager",
                    data={"csrf": csrf(client), "to": str(partner.id), "back": str(ep_id)}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/app/episode/{ep_id}"
    assert "Partagé avec Léa Dupont" in client.get(f"/app/episode/{ep_id}").text
    assert "partagé avec 1 partenaire(s)" in client.get("/app").text

    # Le partenaire est prévenu, sans que l'adresse de l'admin apparaisse
    assert last_link(friend, r"http://localhost:8000/app/partage/\d+") == f"/app/partage/{story_id}"
    s = new_session()
    mail = s.scalars(select(OutboxEmail).where(OutboxEmail.to == friend).order_by(OutboxEmail.id.desc())).first()
    s.close()
    assert "L'équipe SagaStory a partagé un projet avec toi" in mail.body and boss not in mail.body

    # Il regarde et télécharge
    home = second.get("/app").text
    assert "Projets partagés avec moi" in home and "Partagé par l&#39;équipe SagaStory" in home
    page = second.get(f"/app/partage/{story_id}").text
    assert "ne prend aucune place dans ton espace" in page and f"/app/video/{ep_id}.mp4" in page
    assert second.get(f"/app/video/{ep_id}.mp4", headers={"Range": "bytes=0-99"}).status_code == 206
    assert second.get(f"/app/video/{ep_id}/telecharger").status_code == 200
    assert second.get(f"/app/miniature/{ep_id}.jpg").status_code == 200
    r = second.get(f"/app/episode/{ep_id}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/app/partage/{story_id}?ep={ep_id}"

    # Lecture seule : ni suite, ni suppression, ni partage à sa place
    token = csrf(second)
    for url, data in ((f"/app/episode/{ep_id}/suite", {"choice": "0"}),
                      (f"/app/episode/{ep_id}/supprimer", {"confirm": "1"}),
                      (f"/app/histoire/{story_id}/supprimer", {"confirm": "1"}),
                      (f"/app/histoire/{story_id}/partager", {"to": str(partner.id)})):
        assert second.post(url, data={"csrf": token, **data}, follow_redirects=False).status_code == 404

    # Un seul crédit de stockage : chez l'admin, rien chez le partenaire
    assert _stored(boss) == 1 and _stored(friend) == 0

    # Partager deux fois ne fait rien de plus
    client.post(f"/app/histoire/{story_id}/partager", data={"csrf": csrf(client), "to": str(partner.id)})
    assert _shares(story_id) == 1


def test_partner_shares_with_the_admin(client, second, open_service):
    boss = signup(client)
    _make_admin(boss)
    friend = signup(second)
    _make_partner(friend)
    ep_id, story_id = _create(second)

    page = second.get(f"/app/episode/{ep_id}").text
    assert "Partager avec l&#39;équipe SagaStory" in page and "restent dans ton espace" in page
    r = second.post(f"/app/histoire/{story_id}/partager", data={"csrf": csrf(second), "back": str(ep_id)},
                    follow_redirects=False)
    assert r.status_code == 303
    page = second.get(f"/app/episode/{ep_id}").text
    assert "Partagé avec l&#39;équipe SagaStory" in page and "Arrêter le partage" in page

    # L'admin le voit dans « Projets partagés avec moi » et le regarde
    assert last_link(boss, r"http://localhost:8000/app/partage/\d+") == f"/app/partage/{story_id}"
    home = client.get("/app").text
    assert "Projets partagés avec moi" in home and "Partagé par Léa Dupont" in home
    assert client.get(f"/app/video/{ep_id}.mp4", headers={"Range": "bytes=0-99"}).status_code == 206

    # Un seul crédit de stockage : chez le partenaire, rien chez l'admin
    assert _stored(friend) == 1 and _stored(boss) == 0

    # Le partenaire arrête le partage : l'admin n'y a plus accès
    s = new_session()
    share_id = s.scalar(select(StoryShare.id).where(StoryShare.story_id == story_id,
                                                    StoryShare.user_id == user_by_email(boss).id))
    s.close()
    r = second.post(f"/app/histoire/{story_id}/partage/{share_id}/arreter",
                    data={"csrf": csrf(second), "back": str(ep_id)}, follow_redirects=False)
    assert r.status_code == 303
    assert client.get(f"/app/video/{ep_id}.mp4").status_code == 404
    assert client.get(f"/app/partage/{story_id}").status_code == 404


def test_sharing_is_only_between_the_admin_and_partners(client, second, open_service):
    # Un client ordinaire ne peut pas partager
    someone = signup(second)
    _update(someone, comp_plan="essentiel")
    ep_id, story_id = _create(second)
    assert "Partager ce projet" not in second.get(f"/app/episode/{ep_id}").text
    r = second.post(f"/app/histoire/{story_id}/partager", data={"csrf": csrf(second)}, follow_redirects=False)
    assert r.status_code == 404
    assert _shares(story_id) == 0

    # L'admin ne peut pas partager avec un client qui n'est pas partenaire
    boss, admin_ep, admin_story = _admin_with_a_project(client)
    other = user_by_email(someone)
    assert other.customer_no not in client.get(f"/app/episode/{admin_ep}").text
    client.post(f"/app/histoire/{admin_story}/partager", data={"csrf": csrf(client), "to": str(other.id)})
    assert _shares(admin_story) == 0
    assert second.get(f"/app/miniature/{admin_ep}.jpg").status_code == 404

    # Ni entre deux partenaires
    s = new_session()
    try:
        a, b = s.get(User, other.id), s.scalar(select(User).where(User.email == boss))
        assert sharing.allowed(s, b, a) is False  # pas partenaire
        assert sharing.allowed(s, a, a) is False
    finally:
        s.close()
    _make_partner(someone)
    third = signup(client)
    _make_partner(third)
    s = new_session()
    try:
        p1, p2 = (s.scalar(select(User).where(User.email == e)) for e in (someone, third))
        assert sharing.allowed(s, p1, p2) is False and sharing.allowed(s, p2, p1) is False
        assert all(u.is_admin for u in sharing.targets(s, p1))
    finally:
        s.close()


def test_share_follows_the_partnership_and_the_owner(client, second, open_service):
    boss, ep_id, story_id = _admin_with_a_project(client)
    friend = signup(second)
    partner_id = _make_partner(friend)
    partner = user_by_email(friend)
    client.post(f"/app/histoire/{story_id}/partager", data={"csrf": csrf(client), "to": str(partner.id)})
    assert second.get(f"/app/miniature/{ep_id}.jpg").status_code == 200

    # Fin du partenariat : plus d'accès ; partenariat prolongé : le partage revient
    s = new_session()
    partners.end(s, "test", s.get(Partner, partner_id))
    s.close()
    assert second.get(f"/app/miniature/{ep_id}.jpg").status_code == 404
    assert "Projets partagés avec moi" not in second.get("/app").text
    s = new_session()
    partners.extend(s, "test", s.get(Partner, partner_id), 1)
    s.close()
    assert second.get(f"/app/miniature/{ep_id}.jpg").status_code == 200

    # Le partenaire le retire de sa liste : l'admin garde tout
    r = second.post(f"/app/partage/{story_id}/retirer", data={"csrf": csrf(second)}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/app"
    assert second.get(f"/app/miniature/{ep_id}.jpg").status_code == 404
    assert client.get(f"/app/miniature/{ep_id}.jpg").status_code == 200

    # Partagé à nouveau, puis l'admin supprime le projet : il disparaît pour tout le monde
    client.post(f"/app/histoire/{story_id}/partager", data={"csrf": csrf(client), "to": str(partner.id)})
    assert _shares(story_id) == 1
    export = json.loads(second.get("/app/compte/export").text)
    assert export["partages"]["projets_partages_avec_moi"][0]["histoire"] is not None
    r = client.post(f"/app/histoire/{story_id}/supprimer", data={"csrf": csrf(client), "confirm": "1"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert second.get(f"/app/partage/{story_id}").status_code == 404
    assert second.get(f"/app/miniature/{ep_id}.jpg").status_code == 404
    assert _shares(story_id) == 0
    s = new_session()
    assert s.get(Story, story_id) is None
    s.close()
