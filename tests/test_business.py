"""Comptes entreprise (B2B) : inscription, page Compte, factures Stripe, achat professionnel."""
from saga.services import billing, company

from conftest import PASSWORD, csrf, last_link, new_email, user_by_email

SIRET = "73282932000074"
VAT = "FR44732829320"
BIZ = {"account_type": "business", "company_name": "Studio Lumière SAS", "siret": "732 829 320 00074",
       "vat_number": "FR44 732829320", "address_line": "12 rue des Lilas", "postal_code": "75011",
       "city": "Paris", "country": "FR"}


def test_validation_rules():
    assert company.clean_siret("732 829 320 00074") == SIRET
    assert company.clean_siret("73282932000075") is None
    assert company.clean_vat("fr44 732 829 320", "FR") == VAT
    assert company.clean_vat("FR00732829320", "FR") is None
    assert company.clean_vat("", "FR") == ""
    assert company.clean_vat("DE123456789", "DE") == "DE123456789"
    assert company.clean_vat("EL123456789", "GR") == "EL123456789"
    other = 552100554  # TVA valide, mais d'une autre entreprise
    data, errors = company.validate(dict(BIZ, vat_number=f"FR{(12 + 3 * (other % 97)) % 97:02d}{other}"))
    assert errors == {"vat_number": "Ce numéro de TVA ne correspond pas au SIRET indiqué."}
    data, errors = company.validate(dict(BIZ, country="DE", siret="", vat_number="", postal_code="10115"))
    assert "vat_number" in errors and "siret" not in errors
    data, errors = company.validate(dict(BIZ, siret="", vat_number=""))
    assert "siret" in errors


def _signup(client, extra):
    email = new_email()
    data = {"csrf": csrf(client), "email": email, "password": PASSWORD, "last_name": "Martin",
            "first_name": "Inès", "phone": "", "birth_date": "1990-02-03", "terms_ok": "1", **extra}
    return email, client.post("/fr/inscription", data=data)


def test_business_signup(client):
    page = client.get("/fr/inscription").text
    assert 'value="business"' in page and 'name="siret"' in page
    email, r = _signup(client, dict(BIZ, siret="12345678901234"))
    assert r.status_code == 400 and "SIRET valide" in r.text
    assert user_by_email(email) is None
    email, r = _signup(client, BIZ)
    assert r.status_code == 200
    user = user_by_email(email)
    assert user.is_business and user.company_name == "Studio Lumière SAS"
    assert user.siret == SIRET and user.vat_number == VAT and user.country == "FR"
    # Un particulier n'a pas besoin de remplir la partie entreprise.
    email, r = _signup(client, {"account_type": "person", "company_name": "", "siret": ""})
    assert r.status_code == 200 and not user_by_email(email).is_business


def test_switch_account_to_business_and_back(client, monkeypatch):
    email, _r = _signup(client, {})
    client.get(last_link(email, r"http://localhost:8000/verifier/\S+"))
    r = client.post("/app/compte/entreprise", data={"csrf": csrf(client), **dict(BIZ, postal_code="7501")})
    assert r.status_code == 400 and "Code postal invalide" in r.text
    r = client.post("/app/compte/entreprise", data={"csrf": csrf(client), **BIZ}, follow_redirects=False)
    assert r.status_code == 303
    user = user_by_email(email)
    assert user.is_business and user.city == "Paris"
    assert "Studio Lumière SAS" in client.get("/app/compte").text

    # Achat professionnel : la case de rétractation des particuliers est remplacée.
    monkeypatch.setattr(billing, "configured", lambda db=None: True)
    recap = client.get("/app/boutique/recap?tier=premium&qty=2&mode=unique").text
    assert "besoins de mon entreprise" in recap and "droit de rétractation de 14 jours" not in recap

    r = client.post("/app/compte/entreprise", data={"csrf": csrf(client), "account_type": "person"},
                    follow_redirects=False)
    assert r.status_code == 303
    user = user_by_email(email)
    assert not user.is_business and user.siret is None and user.company_name is None


def test_invoices_show_the_company():
    from types import SimpleNamespace
    person = SimpleNamespace(is_business=False, first_name="Inès", last_name="Martin")
    d = billing.billing_details(person)
    assert d["name"] == "Inès Martin" and d["address"] == "" and d["invoice_settings"] == {"custom_fields": ""}
    biz = SimpleNamespace(is_business=True, first_name="Inès", last_name="Martin", company_name="Studio Lumière SAS",
                          siret=SIRET, vat_number=VAT, address_line="12 rue des Lilas", postal_code="75011",
                          city="Paris", country="FR")
    d = billing.billing_details(biz)
    assert d["name"] == "Studio Lumière SAS"
    assert d["address"] == {"line1": "12 rue des Lilas", "postal_code": "75011", "city": "Paris", "country": "FR"}
    fields = {f["name"]: f["value"] for f in d["invoice_settings"]["custom_fields"]}
    assert fields["SIRET"] == SIRET and fields["N° TVA intracom."] == VAT and fields["Contact"] == "Inès Martin"
