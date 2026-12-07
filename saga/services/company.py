"""Comptes entreprise (B2B) : raison sociale, SIRET, n° de TVA et adresse de facturation.

Une entreprise, un indépendant ou un influenceur qui a une structure (micro-entreprise, société)
peut ouvrir un compte à son nom : les factures Stripe portent alors la raison sociale, l'adresse,
le SIRET et le numéro de TVA intracommunautaire.
"""
from __future__ import annotations

import re

# Pays de facturation proposés : Union européenne, plus quelques voisins.
COUNTRIES = {
    "FR": "France", "BE": "Belgique", "LU": "Luxembourg", "CH": "Suisse", "MC": "Monaco",
    "DE": "Allemagne", "AT": "Autriche", "BG": "Bulgarie", "CY": "Chypre", "HR": "Croatie",
    "DK": "Danemark", "ES": "Espagne", "EE": "Estonie", "FI": "Finlande", "GR": "Grèce",
    "HU": "Hongrie", "IE": "Irlande", "IT": "Italie", "LV": "Lettonie", "LT": "Lituanie",
    "MT": "Malte", "NL": "Pays-Bas", "PL": "Pologne", "PT": "Portugal", "CZ": "Tchéquie",
    "RO": "Roumanie", "SK": "Slovaquie", "SI": "Slovénie", "SE": "Suède", "GB": "Royaume-Uni",
}
EU = {"FR", "BE", "LU", "DE", "AT", "BG", "CY", "HR", "DK", "ES", "EE", "FI", "GR", "HU", "IE", "IT",
      "LV", "LT", "MT", "NL", "PL", "PT", "CZ", "RO", "SK", "SI", "SE"}
VAT_PREFIX = {"GR": "EL"}  # la Grèce utilise « EL » dans ses numéros de TVA


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def clean_siret(value: str) -> str | None:
    """SIRET à 14 chiffres (espaces ignorés), avec sa clé de contrôle. None s'il est invalide."""
    digits = re.sub(r"[\s.\-]", "", value or "")
    if not re.fullmatch(r"\d{14}", digits):
        return None
    # La Poste (SIREN 356000000) a des établissements qui ne suivent pas la clé de Luhn.
    if not (_luhn_ok(digits) or digits.startswith("356000000")):
        return None
    return digits


def clean_vat(value: str, country: str) -> str | None:
    """Numéro de TVA intracommunautaire (FR12345678901…). « » s'il est vide, None s'il est invalide."""
    vat = re.sub(r"[\s.\-]", "", value or "").upper()
    if not vat:
        return ""
    prefix = VAT_PREFIX.get(country, country)
    if not re.fullmatch(r"[A-Z]{2}[0-9A-Z+*]{2,12}", vat) or (country in EU and not vat.startswith(prefix)):
        return None
    if vat.startswith("FR"):
        m = re.fullmatch(r"FR(\d{2})(\d{9})", vat)
        if not m or int(m.group(1)) != (12 + 3 * (int(m.group(2)) % 97)) % 97:
            return None
    return vat


def clean_company_name(value: str) -> str | None:
    value = " ".join((value or "").split())
    if not 2 <= len(value) <= 120 or not re.search(r"[^\W_]", value):
        return None
    return value


def clean_line(value: str, limit: int) -> str | None:
    value = " ".join((value or "").split())
    return value if 2 <= len(value) <= limit else None


def clean_postal_code(value: str, country: str) -> str | None:
    value = (value or "").strip().upper()
    if country == "FR":
        return value if re.fullmatch(r"\d{5}", value) else None
    return value if re.fullmatch(r"[0-9A-Z][0-9A-Z \-]{1,10}", value) else None


def validate(form: dict) -> tuple[dict, dict[str, str]]:
    """Vérifie les champs entreprise du formulaire. Renvoie (valeurs propres, erreurs)."""
    errors: dict[str, str] = {}
    country = (form.get("country") or "FR").strip().upper()
    if country not in COUNTRIES:
        errors["country"] = "Choisis le pays de l'entreprise."
        country = "FR"
    name = clean_company_name(form.get("company_name", ""))
    if not name:
        errors["company_name"] = "Indique le nom de l'entreprise (raison sociale ou nom commercial)."
    siret = ""
    if country == "FR":
        siret = clean_siret(form.get("siret", ""))
        if not siret:
            errors["siret"] = "Indique un numéro SIRET valide (14 chiffres, sur l'avis de situation INSEE ou un extrait Kbis)."
    vat = clean_vat(form.get("vat_number", ""), country)
    if vat is None:
        errors["vat_number"] = "Numéro de TVA invalide (par exemple FR12 345678901)."
    elif vat and siret and vat.startswith("FR") and vat[4:] != siret[:9]:
        errors["vat_number"] = "Ce numéro de TVA ne correspond pas au SIRET indiqué."
    elif country != "FR" and country in EU and not vat:
        errors["vat_number"] = "Indique le numéro de TVA intracommunautaire de l'entreprise."
    address = clean_line(form.get("address_line", ""), 200)
    if not address:
        errors["address_line"] = "Indique l'adresse de l'entreprise."
    postal = clean_postal_code(form.get("postal_code", ""), country)
    if not postal:
        errors["postal_code"] = "Code postal invalide."
    city = clean_line(form.get("city", ""), 80)
    if not city:
        errors["city"] = "Indique la ville."
    data = {"company_name": name, "siret": siret or None, "vat_number": vat or None, "address_line": address,
            "postal_code": postal, "city": city, "country": country}
    return data, errors


def apply(user, data: dict | None) -> None:
    """Passe le compte en entreprise avec ces informations, ou le repasse en particulier (data=None)."""
    if data is None:
        user.is_business = False
        user.company_name = user.siret = user.vat_number = None
        user.address_line = user.postal_code = user.city = user.country = None
        return
    user.is_business = True
    for key, value in data.items():
        setattr(user, key, value)
