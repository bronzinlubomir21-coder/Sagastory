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
            assert "inscription" not in r.text
        # restent ouverts : santé, connexion de l'admin, création de l'admin, webhook
        assert client.get("/sante").text == "ok"
        assert client.get("/fr/connexion").status_code == 200
        assert "Bientôt" not in client.get("/fr/connexion").text
        assert client.get("/admin", follow_redirects=False).status_code == 303
    finally:
        _set("1")


def test_open_site_shows_home(client):
    assert "Bientôt disponible" not in client.get("/fr/").text
