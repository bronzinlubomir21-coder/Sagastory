from saga import settings_store as cfg
from saga.db import new_session


def _set(value):
    s = new_session()
    cfg.set_value(s, "site_public", value)
    s.commit()
    s.close()


def test_closed_site_shows_coming_soon(client):
    _set("0")
    try:
        for path in ["/fr/", "/fr/tarifs", "/fr/inscription", "/app", "/fr/cgu"]:
            r = client.get(path, follow_redirects=False)
            assert r.status_code == 200 and "Bientôt disponible" in r.text, path
            # boutons Connexion et Inscription sur la page d'attente
            assert 'href="/fr/connexion"' in r.text and 'href="/fr/inscription"' in r.text
            assert ("en construction" in r.text) == (path == "/fr/inscription"), path
        # une inscription envoyée quand même est refusée : aucun compte créé
        from tests.conftest import csrf, user_by_email
        r = client.post("/fr/inscription", data={"csrf": csrf(client), "email": "ferme@example.com",
                                                  "password": "motdepasse-solide", "age_ok": "1",
                                                  "cgu": "1"})
        assert "en construction" in r.text
        assert user_by_email("ferme@example.com") is None
        # restent ouverts : santé, connexion de l'admin, création de l'admin, webhook
        assert client.get("/sante").text == "ok"
        assert client.get("/fr/connexion").status_code == 200
        assert "Bientôt" not in client.get("/fr/connexion").text
        assert client.get("/admin", follow_redirects=False).status_code == 303
    finally:
        _set("1")


def test_open_site_shows_home(client):
    assert "Bientôt disponible" not in client.get("/fr/").text


def test_admin_can_log_in_while_site_is_closed(client):
    """Site fermé : l'admin crée son compte, active la double vérification, se déconnecte,
    puis se reconnecte depuis la page d'attente et voit tout le site."""
    import re
    import time

    import pyotp
    from tests.conftest import PASSWORD, csrf
    from sqlalchemy import delete
    from saga.models import User
    db = new_session()
    db.execute(delete(User).where(User.role == "admin"))  # base partagée entre les tests
    db.commit()
    db.close()
    _set("0")
    try:
        r = client.post("/setup/setup-token-pour-les-tests-0123456789",
                        data={"csrf": csrf(client), "password": PASSWORD, "password2": PASSWORD},
                        follow_redirects=False)
        assert r.headers["location"] == "/admin/2fa"
        page = client.get("/admin/2fa").text
        assert 'href="otpauth://totp/SagaStory' in page  # bouton « Ajouter le code sur ce téléphone »
        secret = re.search(r'class="secret">([A-Z2-7]+)<', page).group(1)
        totp = pyotp.TOTP(secret)
        r = client.post("/admin/2fa", data={"csrf": csrf(client), "code": totp.now()}, follow_redirects=False)
        assert r.headers["location"] == "/admin"
        assert "Bientôt disponible" not in client.get("/fr/").text  # l'admin voit le vrai site
        client.post("/deconnexion", data={"csrf": csrf(client)})
        assert "Bientôt disponible" in client.get("/fr/").text

        # Reconnexion par le bouton « Connexion » de la page d'attente
        r = client.post("/fr/connexion", data={"csrf": csrf(client), "email": "contact@sagastory.fr",
                                                "password": PASSWORD}, follow_redirects=False)
        assert r.headers["location"] == "/admin/2fa"
        assert "Bientôt disponible" in client.get("/fr/").text  # pas encore de code 2FA : toujours fermé
        code = totp.at(time.time() + 30)  # code suivant (le précédent ne peut pas resservir)
        r = client.post("/admin/2fa", data={"csrf": csrf(client), "code": code}, follow_redirects=False)
        assert r.headers["location"] == "/admin"
        assert client.get("/admin").status_code == 200
        assert "Bientôt disponible" not in client.get("/fr/").text
    finally:
        _set("1")
