from conftest import PASSWORD, csrf, last_link, new_email, signup, user_by_email


def test_public_pages_render(client):
    for path in ["/fr/", "/en/", "/fr/tarifs", "/fr/exemples", "/fr/partenaires", "/fr/aide", "/fr/contact",
                 "/fr/suppression-compte", "/fr/mentions-legales", "/fr/cgu", "/fr/cgv", "/fr/confidentialite",
                 "/fr/cookies", "/en/cgv", "/en/confidentialite"]:
        r = client.get(path)
        assert r.status_code == 200, path
        assert "script-src 'self'" in r.headers["content-security-policy"]


def test_robots_blocks_until_launch(client):
    assert "Disallow: /\n" in client.get("/robots.txt").text


def test_private_pages_need_login(client):
    r = client.get("/app", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/fr/connexion")
    assert client.get("/admin", follow_redirects=False).status_code == 303


def test_signup_verify_and_login(client):
    email = signup(client)
    u = user_by_email(email)
    assert u.email_verified_at is not None and u.customer_no.startswith("SG-")
    assert client.get("/app").status_code == 200
    client.post("/deconnexion", data={"csrf": csrf(client)})
    r = client.post("/fr/connexion", data={"csrf": csrf(client), "email": email, "password": "mauvais-mot-de-passe"})
    assert r.status_code == 400
    r = client.post("/fr/connexion", data={"csrf": csrf(client), "email": email, "password": PASSWORD, "next": "/app"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/app"


def test_signup_requires_age_and_terms(client):
    email = new_email()
    r = client.post("/fr/inscription", data={"csrf": csrf(client), "email": email, "password": PASSWORD})
    assert r.status_code == 400
    assert user_by_email(email) is None


def test_signup_existing_email_sends_notice_not_error(client):
    email = signup(client, verify=False)
    r = client.post("/fr/inscription", data={"csrf": csrf(client), "email": email, "password": PASSWORD,
                                             "last_name": "Dupont", "first_name": "Léa",
                                             "birth_date": "1995-04-12", "terms_ok": "1"})
    assert r.status_code == 200  # même réponse : on ne révèle pas que le compte existe
    assert last_link(email, r"http://localhost:8000/fr/connexion")


def test_open_redirect_refused(client):
    email = signup(client)
    client.post("/deconnexion", data={"csrf": csrf(client)})
    r = client.post("/fr/connexion", data={"csrf": csrf(client), "email": email, "password": PASSWORD,
                                           "next": "https://evil.example/"}, follow_redirects=False)
    assert r.headers["location"] == "/app"


def test_csrf_required(client):
    signup(client)
    r = client.post("/app/nouvelle", data={"csrf": "x" * 40, "idea": "Une idée assez longue"})
    assert r.status_code == 403


def test_password_reset_invalidates_old_link(client):
    email = signup(client)
    client.post("/deconnexion", data={"csrf": csrf(client)})
    client.post("/fr/mot-de-passe-oublie", data={"csrf": csrf(client), "email": email})
    link = last_link(email, r"http://localhost:8000/reinitialiser/\S+")
    new = "Nouveau-mot-de-passe-77"
    r = client.post(link, data={"csrf": csrf(client), "password": new, "password2": new}, follow_redirects=False)
    assert r.status_code == 303
    assert client.get(link, follow_redirects=False).status_code == 303  # lien utilisé une seule fois
    r = client.post("/fr/connexion", data={"csrf": csrf(client), "email": email, "password": new}, follow_redirects=False)
    assert r.status_code == 303


def test_admin_setup_then_2fa_required(client):
    import re
    import pyotp
    r = client.post("/setup/setup-token-pour-les-tests-0123456789",
                    data={"csrf": csrf(client), "password": PASSWORD, "password2": PASSWORD}, follow_redirects=False)
    assert r.headers["location"] == "/admin/2fa"
    assert client.get("/admin", follow_redirects=False).headers["location"] == "/admin/2fa"
    page = client.get("/admin/2fa").text
    secret = re.search(r'class="secret">([A-Z2-7]+)<', page).group(1)
    r = client.post("/admin/2fa", data={"csrf": csrf(client), "code": "000000"})
    assert r.status_code == 400
    r = client.post("/admin/2fa", data={"csrf": csrf(client), "code": pyotp.TOTP(secret).now()}, follow_redirects=False)
    assert r.headers["location"] == "/admin"
    for path in ["/admin", "/admin/clients", "/admin/partenaires", "/admin/codes", "/admin/videos",
                 "/admin/moderation", "/admin/journal", "/admin/reglages"]:
        assert client.get(path).status_code == 200, path
    # Le lien de création ne marche plus une fois l'admin créé
    assert client.get("/setup/setup-token-pour-les-tests-0123456789").status_code == 404


def test_client_cannot_open_admin(client):
    signup(client)
    assert client.get("/admin").status_code == 404


def test_signup_asks_identity_and_checks_age(client):
    from datetime import date

    from saga.services import profile
    page = client.get("/fr/inscription").text
    for field in ("last_name", "first_name", "email", "phone", "birth_date", "password"):
        assert f'name="{field}"' in page, field
    base = {"csrf": csrf(client), "email": new_email(), "password": PASSWORD, "last_name": "Dupont",
            "first_name": "Léa", "phone": "", "birth_date": "1995-04-12", "terms_ok": "1"}
    # trop jeune
    young = date.today().replace(year=date.today().year - 10).isoformat()
    r = client.post("/fr/inscription", data={**base, "birth_date": young})
    assert r.status_code == 400 and "au moins 15 ans" in r.text
    assert user_by_email(base["email"]) is None
    # nom manquant, téléphone faux : erreurs et champs déjà remplis gardés
    r = client.post("/fr/inscription", data={**base, "last_name": "", "phone": "abc"})
    assert r.status_code == 400 and "Indique ton nom" in r.text and "Numéro de téléphone invalide" in r.text
    assert 'value="Léa"' in r.text
    # téléphone facultatif : inscription réussie sans
    r = client.post("/fr/inscription", data=base)
    assert r.status_code == 200
    u = user_by_email(base["email"])
    assert (u.last_name, u.first_name, u.phone, u.birth_date) == ("Dupont", "Léa", None, date(1995, 4, 12))
    # avec téléphone : gardé sous forme normalisée
    email = signup(client)
    assert user_by_email(email).phone == "0612345678"
    assert profile.clean_phone("+33 6 12 34 56 78") == "+33612345678"
    assert profile.clean_name("Jean-Pierre O'Neil") == "Jean-Pierre O'Neil"
    assert profile.clean_name("Robert1") is None
    assert profile.age_on(date(2000, 12, 31), date(2015, 12, 30)) == 14


def test_client_can_edit_details(client):
    email = signup(client)
    r = client.post("/app/compte/infos", data={"csrf": csrf(client), "last_name": "Martin", "first_name": "Zoé",
                                                "phone": "", "birth_date": "1990-01-02"}, follow_redirects=False)
    assert r.status_code == 303
    u = user_by_email(email)
    assert (u.last_name, u.first_name, u.phone) == ("Martin", "Zoé", None)
    assert "Martin" in client.get("/app/compte").text
    export = client.get("/app/compte/export").text
    assert '"nom": "Martin"' in export and '"date_de_naissance": "1990-01-02"' in export


def test_new_columns_are_added_to_an_existing_table():
    from sqlalchemy import inspect, text

    from saga.db import add_missing_columns, engine
    with engine().begin() as conn:
        conn.execute(text('ALTER TABLE users DROP COLUMN phone'))
    assert "phone" not in {c["name"] for c in inspect(engine()).get_columns("users")}
    assert "users.phone" in add_missing_columns()
    assert "phone" in {c["name"] for c in inspect(engine()).get_columns("users")}
    assert add_missing_columns() == []
