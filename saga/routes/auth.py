"""Comptes : inscription, confirmation de l'e-mail, connexion, mot de passe,
création de l'admin, double vérification et suppression sans accès au compte."""
from __future__ import annotations

import base64
import hmac
import io
import re
import time
from datetime import timedelta

import pyotp
import qrcode
import qrcode.image.svg
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import audit, emails, ratelimit
from .. import settings_store as cfg
from ..config import get_settings
from ..db import get_db, utcnow
from ..i18n import UI_LANGS
from ..models import User, UserSession
from ..security import (LANG_COOKIE, decrypt, encrypt, hash_ip, hash_password, password_problem,
                        verify_password)
from ..services import account, company, deletion, early, profile, registry, tokens
from ..web import (LoginRequired, client_ip, cookie_secure, csrf_guard, end_session, optional_user,
                   redirect, render, require_user, safe_next, start_session)

router = APIRouter(dependencies=[Depends(csrf_guard)])

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
PASSWORD_ERRORS = {
    "too_short": "Le mot de passe doit faire au moins 10 caractères.",
    "too_long": "Le mot de passe est trop long.",
    "too_common": "Ce mot de passe est trop courant : choisis-en un autre.",
}
_dummy_hash: str | None = None


def check_lang(lang: str) -> None:
    if lang not in UI_LANGS:
        raise HTTPException(status_code=404)


def base_url() -> str:
    return get_settings().base_url.rstrip("/")


def _dummy() -> str:
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password("mot-de-passe-factice-pour-le-temps")
    return _dummy_hash


def _ip(request: Request) -> str:
    return hash_ip(client_ip(request)) or "?"


# --- Inscription -------------------------------------------------------------------

@router.get("/{lang}/inscription")
def signup_form(request: Request, lang: str, db: Session = Depends(get_db),
                user: User | None = Depends(optional_user)):
    check_lang(lang)
    if user:
        return redirect("/app")
    form = {}
    if not early.site_open(db):  # site fermé : on arrive ici avec un lien d'invitation
        inv = early.find(db, request.cookies.get(early.INVITE_COOKIE))
        form = {"email": inv.email} if inv else {}
    return render(request, "auth/signup.html", min_age=cfg.get_int("min_age", db), errors={}, form=form,
                  countries=company.COUNTRIES)


@router.get("/invitation/{token}")
def open_invitation(request: Request, token: str, db: Session = Depends(get_db)):
    """Lien reçu par e-mail : ouvre la page d'inscription même si le site est fermé."""
    inv = early.find(db, token)
    if inv is None:
        return redirect(f"/{request.state.lang}/connexion", "link_invalid")
    if db.scalar(select(User.id).where(User.email == inv.email)):
        return redirect(f"/{request.state.lang}/connexion")
    resp = redirect(f"/{request.state.lang}/inscription")
    resp.set_cookie(early.INVITE_COOKIE, token, max_age=early.INVITE_DAYS * 86400, httponly=True,
                    samesite="lax", secure=cookie_secure())
    return resp


@router.post("/{lang}/inscription")
def signup(request: Request, lang: str, email: str = Form(""), password: str = Form(""),
           last_name: str = Form(""), first_name: str = Form(""), phone: str = Form(""),
           birth_date: str = Form(""), terms_ok: str | None = Form(None), account_type: str = Form("person"),
           company_name: str = Form(""), siret: str = Form(""), vat_number: str = Form(""),
           address_line: str = Form(""), postal_code: str = Form(""), city: str = Form(""),
           country: str = Form("FR"), db: Session = Depends(get_db)):
    check_lang(lang)
    email = email.strip().lower()
    min_age = cfg.get_int("min_age", db)
    errors: dict[str, str] = {}
    form = {"last_name": last_name.strip()[:80], "first_name": first_name.strip()[:80], "email": email,
            "phone": phone.strip()[:30], "birth_date": birth_date.strip()[:10],
            "account_type": "business" if account_type == "business" else "person",
            "company_name": company_name.strip()[:120], "siret": siret.strip()[:20],
            "vat_number": vat_number.strip()[:24], "address_line": address_line.strip()[:200],
            "postal_code": postal_code.strip()[:12], "city": city.strip()[:80], "country": country.strip()[:2]}
    biz = None
    if form["account_type"] == "business":
        biz, biz_errors = company.validate(form)
        errors.update(biz_errors)
    last, first = profile.clean_name(last_name), profile.clean_name(first_name)
    if not last:
        errors["last_name"] = "Indique ton nom (lettres, espaces, tirets ou apostrophes)."
    if not first:
        errors["first_name"] = "Indique ton prénom (lettres, espaces, tirets ou apostrophes)."
    if not EMAIL_RE.match(email) or len(email) > 255:
        errors["email"] = "Adresse e-mail invalide."
    tel = profile.clean_phone(phone)
    if tel is None:
        errors["phone"] = "Numéro de téléphone invalide (par exemple 06 12 34 56 78 ou +33 6 12 34 56 78)."
    born = profile.parse_birth_date(birth_date)
    if born is None:
        errors["birth_date"] = "Indique ta date de naissance."
    elif profile.age_on(born) < min_age:
        errors["birth_date"] = "L'inscription est réservée aux personnes d'au moins {age} ans."
    elif profile.age_on(born) > 120:
        errors["birth_date"] = "Vérifie ta date de naissance."
    problem = password_problem(password)
    if problem:
        errors["password"] = PASSWORD_ERRORS[problem]
    if not terms_ok:
        errors["terms"] = "Merci d'accepter les conditions d'utilisation."
    invitation = None
    if not early.site_open(db):  # site fermé : seule l'adresse invitée peut créer son compte
        invitation = early.find(db, request.cookies.get(early.INVITE_COOKIE))
        if invitation is None:
            errors["email"] = "Cette invitation n'est plus valable. Demande un nouveau lien."
        elif email != invitation.email:
            errors["email"] = "Utilise l'adresse e-mail qui a reçu l'invitation."
    ip = _ip(request)
    if not errors and not ratelimit.hit(f"signup:{ip}", 10, 3600):
        errors["email"] = "Trop d'essais. Attends quelques minutes puis réessaie."
    if not errors:
        recent = db.scalar(select(func.count(User.id)).where(
            User.signup_ip_hash == ip, User.created_at >= utcnow() - timedelta(days=30))) or 0
        if recent >= cfg.get_int("max_signups_per_ip", db) and not db.scalar(
                select(User.id).where(User.email == email)):
            errors["email"] = "Trop de comptes ont été créés depuis cette connexion. Écris-nous si besoin."
    if errors:
        return render(request, "auth/signup.html", status_code=400, min_age=min_age, errors=errors, form=form,
                      countries=company.COUNTRIES)

    existing = db.scalar(select(User).where(User.email == email))
    if existing:
        emails.send_account_exists(db, email, existing.lang, f"{base_url()}/{existing.lang}/connexion",
                                   f"{base_url()}/{existing.lang}/mot-de-passe-oublie")
    else:
        # Adresse déjà vue (compte supprimé puis recréé) : même numéro client, pas de nouvel essai.
        number, stripe_id = registry.on_signup(db, email, account.new_customer_no(db))
        user = User(customer_no=number, email=email, password_hash=hash_password(password),
                    lang=lang, signup_ip_hash=ip, last_name=last, first_name=first, phone=tel or None,
                    birth_date=born, stripe_customer_id=stripe_id)
        if biz:
            company.apply(user, biz)
        if invitation is not None:
            user.early_access = True
            invitation.used_at = utcnow()
        db.add(user)
        db.commit()
        if stripe_id:
            from ..services import billing
            billing.relink_customer(db, user)
            billing.sync_customer(db, user)
        token = tokens.issue(db, user, "verify")
        emails.send_verify(db, email, lang, f"{base_url()}/verifier/{token}")
    return render(request, "auth/check_email.html", email=email)


@router.get("/verifier/{token}")
def verify_email(request: Request, token: str, db: Session = Depends(get_db),
                 viewer: User | None = Depends(optional_user)):
    row = tokens.find(db, token, "verify")
    if row is None:
        return redirect(f"/{request.state.lang}/connexion", "link_invalid")
    user = db.get(User, row.user_id)
    tokens.consume(row)
    user.email_verified_at = user.email_verified_at or utcnow()
    db.commit()
    resp = redirect("/app/nouvelle", "email_verified")
    if viewer is None or viewer.id != user.id:
        start_session(db, request, resp, user)
    return resp


@router.post("/verifier/renvoyer")
def resend_verification(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    if user.email_verified_at:
        return redirect("/app")
    if not ratelimit.hit(f"verify:{user.id}", 3, 3600):
        return redirect("/app", "too_many")
    token = tokens.issue(db, user, "verify")
    emails.send_verify(db, user.email, user.lang, f"{base_url()}/verifier/{token}")
    return redirect("/app", "verify_sent")


# --- Connexion ----------------------------------------------------------------------

@router.get("/{lang}/connexion")
def login_form(request: Request, lang: str, next: str = "", user: User | None = Depends(optional_user)):
    check_lang(lang)
    if user:
        if user.is_admin:
            if not request.state.session.twofa_ok:
                return redirect("/admin/2fa")
            return redirect(safe_next(next, "/admin"))
        if cfg.get_bool("site_public") or early.has_access(user):
            return redirect(safe_next(next))
        # Site fermé : un compte client connecté n'a accès à rien. On affiche quand même le
        # formulaire pour pouvoir se connecter avec un autre compte (l'administrateur).
        return render(request, "auth/login.html", next=safe_next(next, ""), error=None, email="",
                      signed_in_as=user.email)
    return render(request, "auth/login.html", next=safe_next(next, ""), error=None, email="")


@router.post("/{lang}/connexion")
def login(request: Request, lang: str, email: str = Form(""), password: str = Form(""), next: str = Form(""),
          db: Session = Depends(get_db)):
    check_lang(lang)
    email = email.strip().lower()
    if not ratelimit.hit(f"login-ip:{_ip(request)}", 30, 900) or not ratelimit.hit(f"login:{email}", 10, 900):
        return render(request, "auth/login.html", status_code=429, next=safe_next(next, ""), email=email,
                      error="Trop d'essais. Attends quelques minutes puis réessaie.")
    user = db.scalar(select(User).where(User.email == email))
    ok = verify_password(password, user.password_hash if user else _dummy())
    if not user or not ok:
        return render(request, "auth/login.html", status_code=400, next=safe_next(next, ""), email=email,
                      error="E-mail ou mot de passe incorrect.")
    if user.status == "suspended":
        return render(request, "auth/login.html", status_code=403, next="", email=email,
                      error="Ce compte est suspendu. Écris-nous depuis la page Contact.")
    ratelimit.reset(f"login:{email}")
    resp = redirect("/admin/2fa" if user.is_admin else safe_next(next))
    start_session(db, request, resp, user)
    return resp


@router.post("/deconnexion")
def logout(request: Request, db: Session = Depends(get_db)):
    # Site fermé : on revient sur la page de connexion (la page d'accueil n'affiche que « Bientôt »).
    home = f"/{request.state.lang}/" if cfg.get_bool("site_public") else f"/{request.state.lang}/connexion"
    resp = redirect(home, "logged_out")
    end_session(db, request, resp)
    return resp


# --- Mot de passe oublié ------------------------------------------------------------

@router.get("/{lang}/mot-de-passe-oublie")
def forgot_form(request: Request, lang: str):
    check_lang(lang)
    return render(request, "auth/forgot.html")


@router.post("/{lang}/mot-de-passe-oublie")
def forgot(request: Request, lang: str, email: str = Form(""), db: Session = Depends(get_db)):
    check_lang(lang)
    email = email.strip().lower()
    if not ratelimit.hit(f"reset-ip:{_ip(request)}", 10, 3600) or not ratelimit.hit(f"reset:{email}", 3, 3600):
        return redirect(f"/{lang}/mot-de-passe-oublie", "too_many")
    user = db.scalar(select(User).where(User.email == email))
    if user:
        token = tokens.issue(db, user, "reset")
        emails.send_reset(db, user.email, user.lang, f"{base_url()}/reinitialiser/{token}")
    return redirect(f"/{lang}/connexion", "reset_sent")


@router.get("/reinitialiser/{token}")
def reset_form(request: Request, token: str, db: Session = Depends(get_db)):
    if tokens.find(db, token, "reset") is None:
        return redirect(f"/{request.state.lang}/mot-de-passe-oublie", "link_invalid")
    return render(request, "auth/reset.html", token=token, error=None)


@router.post("/reinitialiser/{token}")
def reset(request: Request, token: str, password: str = Form(""), password2: str = Form(""),
          db: Session = Depends(get_db)):
    row = tokens.find(db, token, "reset")
    if row is None:
        return redirect(f"/{request.state.lang}/mot-de-passe-oublie", "link_invalid")
    problem = password_problem(password)
    error = PASSWORD_ERRORS[problem] if problem else (
        "Les deux mots de passe ne sont pas identiques." if password != password2 else None)
    if error:
        return render(request, "auth/reset.html", status_code=400, token=token, error=error)
    user = db.get(User, row.user_id)
    tokens.consume(row)
    user.password_hash = hash_password(password)
    user.email_verified_at = user.email_verified_at or utcnow()
    user.sessions_valid_after = utcnow()
    for sess in db.scalars(select(UserSession).where(UserSession.user_id == user.id)).all():
        db.delete(sess)
    db.commit()
    resp = redirect("/admin/2fa" if user.is_admin else "/app", "password_changed")
    start_session(db, request, resp, user)
    return resp


# --- Création du compte admin (lien secret, une seule fois) -------------------------

def _setup_allowed(db: Session, token: str) -> None:
    expected = get_settings().setup_token
    if not expected or len(expected) < 20 or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=404)
    if db.scalar(select(User.id).where(User.role == "admin")):
        raise HTTPException(status_code=404)


@router.get("/setup/{token}")
def setup_form(request: Request, token: str, db: Session = Depends(get_db)):
    _setup_allowed(db, token)
    return render(request, "auth/setup.html", token=token, admin_email=get_settings().admin_email, error=None)


@router.post("/setup/{token}")
def setup(request: Request, token: str, password: str = Form(""), password2: str = Form(""),
          db: Session = Depends(get_db)):
    _setup_allowed(db, token)
    problem = password_problem(password)
    error = PASSWORD_ERRORS[problem] if problem else (
        "Les deux mots de passe ne sont pas identiques." if password != password2 else None)
    if error:
        return render(request, "auth/setup.html", status_code=400, token=token,
                      admin_email=get_settings().admin_email, error=error)
    email = get_settings().admin_email.strip().lower()
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(customer_no=account.new_customer_no(db), email=email, lang="fr")
        db.add(user)
    user.role = "admin"
    user.password_hash = hash_password(password)
    user.email_verified_at = user.email_verified_at or utcnow()
    cfg.set_value(db, "setup_done", "1")
    db.flush()
    audit.log(db, email, "admin_cree", email)
    db.commit()
    resp = redirect("/admin/2fa")
    start_session(db, request, resp, user)
    return resp


# --- Double vérification de l'admin (application d'authentification) ---------------

def _qr(uri: str) -> str:
    img = qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()


def matched_step(secret: str, code: str) -> int | None:
    code = re.sub(r"\s", "", code or "")
    if not re.fullmatch(r"\d{6}", code):
        return None
    totp = pyotp.TOTP(secret)
    now = time.time()
    for offset in (0, -1, 1):
        t = now + offset * 30
        if hmac.compare_digest(totp.at(t), code):
            return int(t // 30)
    return None


def _admin_pending(request: Request, user: User | None) -> User:
    if user is None:
        raise LoginRequired()
    if not user.is_admin:
        raise HTTPException(status_code=404)
    return user


def _otp_uri(secret: str, email: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name="SagaStory")


@router.get("/admin/2fa")
def twofa_page(request: Request, db: Session = Depends(get_db), user: User | None = Depends(optional_user)):
    user = _admin_pending(request, user)
    if request.state.session.twofa_ok:
        return redirect("/admin")
    secret = qr = uri = None
    if not user.totp_enabled:
        secret = decrypt(user.totp_secret_enc) if user.totp_secret_enc else None
        if not secret:
            secret = pyotp.random_base32()
            user.totp_secret_enc = encrypt(secret)
            db.commit()
        uri = _otp_uri(secret, user.email)
        qr = _qr(uri)
    return render(request, "auth/twofa.html", enrolling=not user.totp_enabled, secret=secret, qr=qr,
                  otp_uri=uri, error=None)


@router.post("/admin/2fa")
def twofa_check(request: Request, code: str = Form(""), db: Session = Depends(get_db),
                user: User | None = Depends(optional_user)):
    user = _admin_pending(request, user)
    enrolling = not user.totp_enabled
    secret = decrypt(user.totp_secret_enc) if user.totp_secret_enc else None
    error = None
    if not ratelimit.hit(f"2fa:{user.id}", 6, 600):
        error = "Trop d'essais. Attends quelques minutes puis réessaie."
    elif not secret:
        return redirect("/admin/2fa")
    else:
        step = matched_step(secret, code)
        if step is None or (user.totp_last_step is not None and step <= user.totp_last_step):
            error = "Code incorrect. Vérifie l'heure de ton téléphone et réessaie."
    if error:
        uri = _otp_uri(secret, user.email) if enrolling and secret else None
        return render(request, "auth/twofa.html", status_code=400, enrolling=enrolling,
                      secret=secret if enrolling else None, qr=_qr(uri) if uri else None, otp_uri=uri,
                      error=error)
    user.totp_last_step = step
    if enrolling:
        user.totp_enabled = True
        audit.log(db, user.email, "double_verification_activee", user.email)
    request.state.session.twofa_ok = True
    db.commit()
    ratelimit.reset(f"2fa:{user.id}")
    return redirect("/admin", "twofa_on" if enrolling else None)


# --- Langue, changement d'e-mail -----------------------------------------------------

@router.get("/langue/{code}")
def set_language(request: Request, code: str, next: str = "", db: Session = Depends(get_db),
                 user: User | None = Depends(optional_user)):
    if code not in UI_LANGS:
        raise HTTPException(status_code=404)
    if user is not None:
        user.lang = code
        db.commit()
    resp = redirect(safe_next(next, f"/{code}/"))
    resp.set_cookie(LANG_COOKIE, code, max_age=365 * 86400, samesite="lax", secure=cookie_secure())
    return resp


@router.get("/email/confirmer/{token}")
def confirm_email_change(request: Request, token: str, db: Session = Depends(get_db)):
    row = tokens.find(db, token, "email_change")
    if row is None or not row.new_email:
        return redirect("/app/compte", "link_invalid")
    if db.scalar(select(User.id).where(User.email == row.new_email)):
        tokens.consume(row)
        db.commit()
        return redirect("/app/compte", "link_invalid")
    user = db.get(User, row.user_id)
    previous = registry.remember(db, user)
    user.email = row.new_email
    user.email_verified_at = utcnow()
    registry.on_email_change(db, user, previous)
    tokens.consume(row)
    if user.stripe_customer_id:
        try:
            from ..services import billing
            billing.client(db).v1.customers.update(user.stripe_customer_id, {"email": user.email})
        except Exception:  # noqa: BLE001 - l'e-mail chez Stripe sera corrigé plus tard
            pass
    db.commit()
    return redirect("/app/compte", "email_changed")


# --- Suppression du compte quand on n'y a plus accès --------------------------------

@router.get("/{lang}/suppression-compte")
def delete_request_form(request: Request, lang: str, user: User | None = Depends(optional_user)):
    check_lang(lang)
    return render(request, "auth/delete_request.html")


@router.post("/{lang}/suppression-compte")
def delete_request(request: Request, lang: str, email: str = Form(""), db: Session = Depends(get_db)):
    check_lang(lang)
    email = email.strip().lower()
    if not ratelimit.hit(f"delete-ip:{_ip(request)}", 10, 3600) or not ratelimit.hit(f"delete:{email}", 3, 3600):
        return redirect(f"/{lang}/suppression-compte", "too_many")
    user = db.scalar(select(User).where(User.email == email))
    if user and not user.is_admin:
        token = tokens.issue(db, user, "delete")
        emails.send_delete_link(db, user.email, user.lang, f"{base_url()}/{user.lang}/suppression-compte/{token}")
    return redirect(f"/{lang}/suppression-compte", "deletion_sent")


@router.get("/{lang}/suppression-compte/{token}")
def delete_confirm_form(request: Request, lang: str, token: str, db: Session = Depends(get_db)):
    check_lang(lang)
    row = tokens.find(db, token, "delete")
    if row is None:
        return redirect(f"/{lang}/suppression-compte", "link_invalid")
    user = db.get(User, row.user_id)
    return render(request, "auth/delete_confirm.html", token=token, email=user.email, error=None)


@router.post("/{lang}/suppression-compte/{token}")
def delete_confirm(request: Request, lang: str, token: str, confirm: str | None = Form(None),
                   db: Session = Depends(get_db)):
    check_lang(lang)
    row = tokens.find(db, token, "delete")
    if row is None:
        return redirect(f"/{lang}/suppression-compte", "link_invalid")
    user = db.get(User, row.user_id)
    if not confirm:
        return render(request, "auth/delete_confirm.html", status_code=400, token=token, email=user.email,
                      error="Coche la case pour confirmer la suppression.")
    # le lien disparaît avec le compte
    deletion.delete_account(db, user, f"{user.customer_no} (lien de confirmation par e-mail)")
    resp = redirect(f"/{lang}/", "account_deleted")
    resp.delete_cookie("ss_session")
    return resp
