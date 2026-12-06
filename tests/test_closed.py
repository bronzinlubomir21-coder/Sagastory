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
                                                  "password": "motdepasse-solide", "last_name": "Dupont",
                                                  "first_name": "Léa", "birth_date": "1995-04-12",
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
        # « Connexion » renvoie vers le code, pas vers la page d'attente
        assert client.get("/fr/connexion", follow_redirects=False).headers["location"] == "/admin/2fa"
        code = totp.at(time.time() + 30)  # code suivant (le précédent ne peut pas resservir)
        r = client.post("/admin/2fa", data={"csrf": csrf(client), "code": code}, follow_redirects=False)
        assert r.headers["location"] == "/admin"
        assert client.get("/admin").status_code == 200
        assert "Bientôt disponible" not in client.get("/fr/").text
    finally:
        _set("1")


def test_web_app_manifest_and_icons_even_when_closed(client):
    """Ajouté à l'écran d'accueil, le site s'ouvre en plein écran (sans barre de navigateur)."""
    _set("0")
    try:
        r = client.get("/manifest.webmanifest")
        assert r.status_code == 200 and r.headers["content-type"].startswith("application/manifest+json")
        m = r.json()
        assert m["display"] == "standalone" and m["scope"] == "/" and m["start_url"] == "/app"
        for icon in m["icons"]:
            assert client.get(icon["src"]).status_code == 200
        assert client.get("/apple-touch-icon.png").headers["content-type"] == "image/png"
        page = client.get("/fr/").text  # page d'attente
        assert 'rel="manifest"' in page and 'apple-mobile-web-app-capable' in page
    finally:
        _set("1")
    page = client.get("/fr/").text  # site ouvert
    assert 'rel="manifest"' in page and 'black-translucent' in page


def test_client_signed_in_can_still_reach_login_while_closed(client):
    """Un téléphone resté connecté à un compte client doit pouvoir se connecter en admin."""
    from saga import ratelimit
    from tests.conftest import csrf, signup
    ratelimit.clear_all()  # les autres tests ont déjà fait beaucoup d'inscriptions
    email = signup(client, "ferme-connecte@example.com")
    _set("0")
    try:
        r = client.get("/fr/connexion", follow_redirects=False)
        assert r.status_code == 200 and "Bientôt" not in r.text
        assert email in r.text and 'action="/deconnexion"' in r.text
        r = client.post("/deconnexion", data={"csrf": csrf(client)}, follow_redirects=False)
        assert r.headers["location"] == "/fr/connexion"
    finally:
        _set("1")
