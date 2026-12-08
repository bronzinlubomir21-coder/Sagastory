"""Application web SagaStory (FastAPI)."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import settings_store as cfg
from .config import get_settings
from .db import create_all, new_session
from .i18n import UI_LANGS, best_lang
from .security import CSRF_COOKIE, LANG_COOKIE, new_token
from .web import (ROOT, LoginRequired, TwoFactorRequired, _load, cookie_secure, redirect, render)

log = logging.getLogger("saga")

# Adresses qui restent ouvertes quand le site est fermé au public
OPEN_PREFIXES = ("/static/", "/setup/", "/admin", "/reinitialiser/", "/langue/", "/stripe/", "/invitation/",
                 "/verifier/", "/voix-ref/")
OPEN_PATHS = {"/sante", "/robots.txt", "/deconnexion", "/favicon.ico", "/manifest.webmanifest",
              "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"}
OPEN_LANG_PAGES = {"connexion", "mot-de-passe-oublie"}


def always_open(path: str) -> bool:
    if path in OPEN_PATHS or path.startswith(OPEN_PREFIXES):
        return True
    parts = path.strip("/").split("/")
    return len(parts) == 2 and parts[0] in UI_LANGS and parts[1] in OPEN_LANG_PAGES


def _viewer_has_access(request: Request, signup_page: bool) -> bool:
    """Site fermé : l'admin (double vérification faite), les comptes invités, et la page d'inscription
    pour qui a ouvert un lien d'invitation encore valable."""
    from .services import early
    db = new_session()
    try:
        user, sess = _load(request, db)
        db.commit()
        if user is not None and user.is_admin:
            return sess is not None and sess.twofa_ok
        if early.has_access(user):
            return True
        return signup_page and user is None and early.find(db, request.cookies.get(early.INVITE_COOKIE)) is not None
    finally:
        db.close()

ERRORS = {
    403: ("Accès refusé", "Cette page ne t'est pas accessible. Recharge la page puis réessaie."),
    404: ("Page introuvable", "Cette page n'existe pas ou n'existe plus."),
    429: ("Trop de demandes", "Trop d'essais en peu de temps. Attends quelques minutes."),
    500: ("Oups", "Une erreur est survenue de notre côté. Réessaie dans un instant."),
}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    Path(get_settings().data_dir).mkdir(parents=True, exist_ok=True)
    create_all()
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="SagaStory", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(ROOT / "static")), name="static")

    from .routes import admin, app_client, auth, billing, donate, myvoice, public
    app.include_router(billing.webhook_router)
    app.include_router(auth.router)
    app.include_router(app_client.router)
    app.include_router(myvoice.router)
    app.include_router(myvoice.public_router)
    app.include_router(billing.router)
    app.include_router(billing.legacy_router)
    app.include_router(donate.router)
    app.include_router(admin.router)
    app.include_router(public.router)

    @app.middleware("http")
    async def site_middleware(request: Request, call_next):
        path = request.url.path
        prefix = path.split("/")[1]
        if prefix in UI_LANGS:
            lang = prefix
        elif request.cookies.get(LANG_COOKIE) in UI_LANGS:
            lang = request.cookies[LANG_COOKIE]
        else:
            lang = best_lang(request.headers.get("accept-language"))
        request.state.lang = lang
        csrf = request.cookies.get(CSRF_COOKIE)
        fresh = None
        if not csrf or len(csrf) < 20:
            csrf = fresh = new_token()
        request.state.csrf = csrf

        parts = path.strip("/").split("/")
        signup = len(parts) == 2 and parts[0] in UI_LANGS and parts[1] == "inscription"
        if not always_open(path) and not cfg.get_bool("site_public") \
                and not await run_in_threadpool(_viewer_has_access, request, signup):
            response = render(request, "public/soon.html", signup_closed=signup)
        else:
            response = await call_next(request)

        if fresh:
            response.set_cookie(CSRF_COOKIE, fresh, max_age=30 * 86400, httponly=True, samesite="lax",
                                secure=cookie_secure())
        h = response.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        mic = "(self)" if request.url.path == "/app/ma-voix" else "()"  # le micro : seulement pour « Ma voix »
        h.setdefault("Permissions-Policy", f"camera=(), microphone={mic}, geolocation=(), payment=()")
        h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        h.setdefault("Content-Security-Policy",
                     "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
                     "script-src 'self'; style-src 'self'; object-src 'none'; base-uri 'self'; "
                     "frame-ancestors 'none'; form-action 'self' https://checkout.stripe.com "
                     "https://billing.stripe.com")
        if get_settings().is_production:
            h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        private = prefix in ("app", "admin", "setup", "verifier", "reinitialiser")
        if private:
            h["Cache-Control"] = "no-store"
        if private or path.startswith("/stripe") or not cfg.get_bool("indexing_enabled"):
            h["X-Robots-Tag"] = "noindex, nofollow"
        return response

    @app.exception_handler(LoginRequired)
    async def _login(request: Request, _exc):
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        if request.method != "GET":
            target = "/app"
        return redirect(f"/{request.state.lang}/connexion?next={quote(target)}")

    @app.exception_handler(TwoFactorRequired)
    async def _twofa(_request: Request, _exc):
        return redirect("/admin/2fa")

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException):
        code = exc.status_code if exc.status_code in ERRORS else (404 if exc.status_code < 500 else 500)
        if request.url.path.endswith("/etat") or request.headers.get("accept") == "application/json":
            return PlainTextResponse(str(exc.detail), status_code=exc.status_code)
        if not hasattr(request.state, "lang"):
            request.state.lang = "fr"
        if not hasattr(request.state, "csrf"):
            request.state.csrf = ""
        title, text = ERRORS[code]
        return render(request, "error.html", status_code=exc.status_code, title=title, text=text,
                      code=exc.status_code)

    @app.exception_handler(Exception)
    async def _crash(request: Request, exc: Exception):
        log.exception("erreur sur %s", request.url.path, exc_info=exc)
        if not hasattr(request.state, "lang"):
            request.state.lang = "fr"
        if not hasattr(request.state, "csrf"):
            request.state.csrf = ""
        title, text = ERRORS[500]
        return render(request, "error.html", status_code=500, title=title, text=text, code=500)

    settings = get_settings()
    if settings.is_production:
        # Le site ne répond que sous son propre nom de domaine (BASE_URL, ex. sagastory.fr) :
        # même si le serveur web partagé envoyait ici un autre domaine, la page serait refusée.
        host = urlparse(settings.base_url).hostname or ""
        app.add_middleware(TrustedHostMiddleware,
                           allowed_hosts=[host, f"www.{host}", "127.0.0.1", "localhost"])
    return app


app = create_app()
