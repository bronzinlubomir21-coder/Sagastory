"""Cadeaux de l'admin : crédits offerts (une formule, un nombre) et création illimitée dans une formule."""
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from saga import scheduler
from saga.db import new_session
from saga.models import AuditLog, Episode, PackPurchase, User, VideoUsage
from saga.plans import PAID_STORAGE
from saga.routes import app_client
from saga.services import account
from saga.web import require_admin

from conftest import csrf, signup, user_by_email

IDEA = "Un phare s'allume tout seul chaque nuit sur une île déserte."


@pytest.fixture()
def open_service(monkeypatch):
    """Fabrication en mode démonstration (les clés d'IA ne sont pas saisies dans les tests)."""
    monkeypatch.setattr(app_client, "pipeline_ready", lambda db=None: True)


def _as_admin(client):
    s = new_session()
    try:
        boss = s.scalar(select(User).where(User.role == "admin")) or s.scalar(select(User))
    finally:
        s.close()
    client.app.dependency_overrides[require_admin] = lambda: boss


def _credits(uid):
    s = new_session()
    try:
        return account.credits_by_tier(s, s.get(User, uid))
    finally:
        s.close()


def _bought(uid, tier, n):
    """Crédits achetés (sans toucher à « client payant », pour voir l'effet du cadeau seul)."""
    s = new_session()
    try:
        s.add(PackPurchase(user_id=uid, kind="achat", tier=tier, credits_total=n, credits_used=0,
                           amount_cents=n * 600, expires_at=account.NEVER))
        s.commit()
    finally:
        s.close()


def _create(client, **extra):
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "language": "fr", **extra},
                    follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_admin_gives_credits(client, open_service):
    email = signup(client)
    uid = user_by_email(email).id
    _as_admin(client)
    try:
        page = client.get(f"/admin/clients/{uid}").text
        assert "Offrir des crédits" in page and "Création illimitée en" in page
        # Refusés : nombre ou formule qui ne vont pas
        for bad in ({"tier": "hd", "qty": "0"}, {"tier": "hd", "qty": "1001"}, {"tier": "hd", "qty": "beaucoup"},
                    {"tier": "ultra", "qty": "3"}):
            r = client.post(f"/admin/clients/{uid}/credits/offrir", data={"csrf": csrf(client), **bad},
                            follow_redirects=False)
            assert r.status_code == 303
        assert _credits(uid) == {"standard": 0, "hd": 0, "premium": 0, "elite": 0, "prestige": 0, "diamant": 0}

        r = client.post(f"/admin/clients/{uid}/credits/offrir",
                        data={"csrf": csrf(client), "tier": "hd", "qty": "3"}, follow_redirects=False)
        assert r.status_code == 303
        assert _credits(uid) == {"standard": 0, "hd": 3, "premium": 0, "elite": 0, "prestige": 0, "diamant": 0}
        s = new_session()
        try:
            user = s.get(User, uid)
            pack = s.scalar(select(PackPurchase).where(PackPurchase.user_id == uid))
            assert (pack.kind, pack.amount_cents, pack.expires_at) == ("offert", 0, account.NEVER)
            assert user.gifted and not user.ever_paid
            assert account.storage_limit(user) == PAID_STORAGE  # même espace qu'un client qui a payé
            assert s.scalar(select(AuditLog).where(AuditLog.action == "credits_offerts",
                                                   AuditLog.target == user.customer_no)) is not None
        finally:
            s.close()
        page = client.get(f"/admin/clients/{uid}").text
        assert "Offert (admin)" in page and "Retirer les 3 restant(s)" in page and "crédit(s) offert(s)" in page
    finally:
        client.app.dependency_overrides.pop(require_admin, None)

    # Le client les voit et les utilise comme des crédits achetés : HD, sans filigrane, vidéo gardée
    assert "HD 3" in client.get("/app").text
    assert "Crédit HD" in client.get("/app/nouvelle").text
    ep_id = _create(client, use="hd")
    s = new_session()
    try:
        ep = s.get(Episode, ep_id)
        assert (ep.quota_source, ep.tier, ep.watermark, ep.expires_at) == ("pack", "hd", False, None)
    finally:
        s.close()
    assert _credits(uid)["hd"] == 2


def test_admin_unlimited_creation(client, open_service):
    email = signup(client)
    uid = user_by_email(email).id
    _bought(uid, "standard", 2)
    _bought(uid, "premium", 1)
    _as_admin(client)
    try:
        r = client.post(f"/admin/clients/{uid}/illimite", data={"csrf": csrf(client), "action": "on", "tier": "ultra"},
                        follow_redirects=False)
        assert r.status_code == 303 and not user_by_email(email).unlimited
        client.post(f"/admin/clients/{uid}/illimite", data={"csrf": csrf(client), "action": "on", "tier": "hd"})
        page = client.get(f"/admin/clients/{uid}").text
        assert "oui, en HD" in page and "Arrêter la création illimitée" in page
        assert "illimité" in client.get("/admin/clients").text
    finally:
        client.app.dependency_overrides.pop(require_admin, None)

    s = new_session()
    try:
        user = s.get(User, uid)
        assert account.unlimited_tier(user) == "hd" and user.gifted
        assert account.storage_limit(user) is None and not account.storage_full(s, user)
        options = account.choices(s, user)
        # La vidéo gratuite (filigrane) et les crédits Standard attendent ; le crédit Pro reste proposé
        assert [c.key for c in options] == [account.UNLIMITED, "premium"]
        assert account.default_choice(options).key == account.UNLIMITED
        assert account.default_choice(options, prefer="premium").key == "premium"
        assert account.default_choice(options, prefer="hd").key == account.UNLIMITED
    finally:
        s.close()

    # Le client le voit
    assert "Création illimitée" in client.get("/app").text
    assert "Création illimitée offerte" in client.get("/app/boutique").text
    assert "Création illimitée HD" in client.get("/app/nouvelle").text

    # Une vidéo sans crédit : HD, sans filigrane, gardée ; ni la vidéo gratuite ni les crédits ne bougent
    ep_id = _create(client)
    s = new_session()
    try:
        ep = s.get(Episode, ep_id)
        assert (ep.quota_source, ep.tier, ep.watermark, ep.status) == (account.UNLIMITED, "hd", False, "done")
        assert ep.expires_at is None
        assert s.scalar(select(VideoUsage.source).where(VideoUsage.episode_id == ep_id)) == account.UNLIMITED
        assert account.remaining_plan_videos(s, s.get(User, uid)) == 1
        scheduler.enforce_storage(s)  # le ménage de la nuit la garde (client gratuit, mais vidéo illimitée)
        s.expire_all()
        assert s.get(Episode, ep_id).expires_at is None
    finally:
        s.close()
    assert _credits(uid) == {"standard": 2, "hd": 0, "premium": 1, "elite": 0, "prestige": 0, "diamant": 0}

    # Une suite, sans rien choisir : encore la création illimitée, même formule
    r = client.post(f"/app/episode/{ep_id}/suite", data={"csrf": csrf(client), "choice": "0"},
                    follow_redirects=False)
    assert r.status_code == 303
    s = new_session()
    try:
        last = s.scalar(select(Episode).where(Episode.user_id == uid).order_by(Episode.id.desc()))
        assert last.id != ep_id and (last.quota_source, last.tier) == (account.UNLIMITED, "hd")
    finally:
        s.close()
    assert _credits(uid) == {"standard": 2, "hd": 0, "premium": 1, "elite": 0, "prestige": 0, "diamant": 0}

    # L'admin change la formule, puis arrête : les crédits restent, l'espace d'un client qui a payé aussi
    _as_admin(client)
    try:
        client.post(f"/admin/clients/{uid}/illimite", data={"csrf": csrf(client), "action": "on", "tier": "premium"})
        assert account.unlimited_tier(user_by_email(email)) == "premium"
        client.post(f"/admin/clients/{uid}/illimite", data={"csrf": csrf(client), "action": "off"})
    finally:
        client.app.dependency_overrides.pop(require_admin, None)
    s = new_session()
    try:
        user = s.get(User, uid)
        assert not account.is_unlimited(user) and account.storage_limit(user) == PAID_STORAGE
        assert [c.key for c in account.choices(s, user)] == ["plan", "premium", "standard"]
        assert s.scalar(select(AuditLog).where(AuditLog.action == "creation_illimitee_arretee",
                                               AuditLog.target == user.customer_no)) is not None
    finally:
        s.close()


def test_unlimited_rules():
    # Accord d'avant la boutique (sans formule) : Pro
    assert account.unlimited_tier(SimpleNamespace(unlimited=True, unlimited_tier=None, role="user")) == "premium"
    assert account.unlimited_tier(SimpleNamespace(unlimited=False, unlimited_tier="hd", role="user")) is None
    # Un compte admin est déjà sans limite : le réglage ne change rien
    assert account.unlimited_tier(SimpleNamespace(unlimited=True, unlimited_tier="hd", role="admin")) is None
    user = SimpleNamespace(unlimited=False, unlimited_tier=None, gifted=False)
    account.set_unlimited(user, "standard")
    assert (user.unlimited, user.unlimited_tier, user.gifted) == (True, "standard", True)
    account.set_unlimited(user, None)
    assert user.unlimited is False and user.gifted
