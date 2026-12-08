"""Boutique : le client choisit une formule, un nombre de vidéos, puis un achat unique ou un
abonnement (chaque jour, semaine ou mois). Arrêt de l'abonnement en 2 clics, crédits gardés."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from stripe import StripeError

from .. import emails
from .. import settings_store as cfg
from ..db import get_db
from ..models import User
from ..plans import FORMULES, INTERVALS, MAX_CREDITS_PER_ORDER, TIERS
from ..services import account, billing, shop
from ..web import csrf_guard, redirect, render, require_user

log = logging.getLogger("saga.billing")

router = APIRouter(prefix="/app/boutique", dependencies=[Depends(csrf_guard)])
legacy_router = APIRouter()
webhook_router = APIRouter()

PAUSED_TITLE = "Paiements momentanément indisponibles"
PAUSED_TEXT = ("Les paiements ne sont pas accessibles momentanément suite à des problèmes techniques. "
               "Merci de bien vouloir nous excuser pour la gêne occasionnée.")


def payments_open() -> bool:
    """L'admin peut mettre les nouveaux achats en pause (les abonnements en cours continuent)."""
    return cfg.get_bool("payments_enabled")


def _paused(request: Request, back: str):
    return render(request, "app/notice.html", status_code=503, title=PAUSED_TITLE, text=PAUSED_TEXT, back=back)


def credit_sub_view(user: User) -> dict | None:
    """L'abonnement de la boutique en cours, pour l'affichage."""
    if not account.has_credit_sub(user):
        return None
    return {"tier": user.credit_sub_tier or "standard", "qty": user.credit_sub_qty or 0,
            "interval": user.credit_sub_interval or "month", "next": user.credit_sub_period_end,
            "amount": user.credit_sub_amount, "past_due": user.credit_sub_status == "past_due"}


def _order_url(tier: str, qty: int, interval: str | None, code: str = "") -> str:
    mode = "abonnement" if interval else "unique"
    url = f"/app/boutique/recap?tier={tier}&qty={qty}&mode={mode}"
    if interval:
        url += f"&interval={interval}"
    if code:
        url += f"&code={code}"
    return url


# --- Anciennes adresses (page « Abonnement ») ----------------------------------------

@legacy_router.get("/app/abonnement")
def old_shop(request: Request):
    return redirect("/app/boutique", status=301)


@legacy_router.get("/app/abonnement/{rest:path}")
def old_shop_pages(request: Request, rest: str):
    if rest == "merci" and request.url.query:  # retour d'une page de paiement ouverte avant le changement
        return redirect(f"/app/boutique/merci?{request.url.query}", status=302)
    return redirect("/app/boutique", status=301)


# --- La boutique -----------------------------------------------------------------------

@router.get("")
def shop_page(request: Request, tier: str = "hd", db: Session = Depends(get_db), user: User = Depends(require_user)):
    from .app_client import quota_view
    percent, months = shop.partner_discount(db, user)
    return render(request, "app/shop.html", prices=shop.prices(db), formules=FORMULES, tiers=TIERS,
                  intervals=INTERVALS, max_qty=MAX_CREDITS_PER_ORDER, selected=tier if tier in FORMULES else "hd",
                  q=quota_view(db, user), sub=credit_sub_view(user), invoices=billing.invoices(db, user),
                  ready=billing.configured(db), payments_on=payments_open(), unlimited=account.is_unlimited(user),
                  partner=billing.active_partner(db, user), partner_percent=percent, partner_months=months)


@router.get("/recap")
def recap(request: Request, tier: str = "", qty: str = "1", mode: str = "unique", interval: str = "",
          code: str = "", db: Session = Depends(get_db), user: User = Depends(require_user)):
    parsed = shop.parse(tier, qty, mode, interval)
    if parsed is None:
        return redirect("/app/boutique")
    tier, n, every = parsed
    q = shop.quote(db, user, tier, n, every, code)
    return render(request, "app/recap.html", o=q, tier_info=TIERS[tier], ready=billing.configured(db),
                  current=credit_sub_view(user) if every else None, payments_on=payments_open())


@router.post("/payer")
def pay(request: Request, tier: str = Form(""), qty: str = Form("1"), mode: str = Form("unique"),
        interval: str = Form(""), code: str = Form(""), cgv: str | None = Form(None),
        waiver: str | None = Form(None), db: Session = Depends(get_db), user: User = Depends(require_user)):
    parsed = shop.parse(tier, qty, mode, interval)
    if parsed is None:
        return redirect("/app/boutique")
    tier, n, every = parsed
    back = _order_url(tier, n, every, code)
    if not payments_open():
        return _paused(request, "/app/boutique")
    if not cgv or not waiver:
        return render(request, "app/notice.html", status_code=400, title="Il manque une case",
                      text="Coche les deux cases pour continuer vers le paiement.", back=back)
    q = shop.quote(db, user, tier, n, every, code)
    if q.error:
        return redirect(back)
    try:
        url = billing.checkout_credits(db, user, q)
    except (billing.BillingError, StripeError) as exc:
        log.warning("paiement impossible : %s", exc)
        return render(request, "app/notice.html", status_code=503, title="Paiement indisponible",
                      text="Le paiement n'est pas disponible pour le moment. Réessaie plus tard.", back=back)
    return redirect(url)


@router.get("/merci")
def thanks(request: Request, session_id: str = "", db: Session = Depends(get_db),
           user: User = Depends(require_user)):
    billing.fulfill_session(db, user, session_id)
    return redirect("/app/boutique", "payment_ok")


@router.get("/arreter")
def stop_form(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    from .app_client import quota_view
    sub = credit_sub_view(user)
    if sub is None:
        return redirect("/app/boutique")
    return render(request, "app/cancel.html", sub=sub, q=quota_view(db, user))


@router.post("/arreter")
def stop(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    sub = credit_sub_view(user)
    if sub is None:
        return redirect("/app/boutique")
    try:
        billing.stop_credit_subscription(db, user)
    except (billing.BillingError, StripeError) as exc:
        log.warning("arrêt de l'abonnement impossible : %s", exc)
        return render(request, "app/notice.html", status_code=503, title="Arrêt impossible",
                      text="L'arrêt n'a pas pu être enregistré. Réessaie dans un instant ou écris-nous.",
                      back="/app/boutique")
    db.commit()
    emails.send_sub_stopped(db, user.email, user.lang, account.pack_credits(db, user))
    return redirect("/app/boutique", "cancelled")


@router.get("/portail")
def portal(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    try:
        return redirect(billing.portal_url(db, user))
    except (billing.BillingError, StripeError):
        return redirect("/app/boutique", "error")


@webhook_router.post("/stripe/webhook")
async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
    payload = await request.body()
    try:
        kind = await run_in_threadpool(billing.handle_event, db, payload, request.headers.get("stripe-signature"))
    except billing.BillingError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        db.rollback()
        log.exception("webhook Stripe en échec")
        return PlainTextResponse("erreur", status_code=500)
    return PlainTextResponse(kind)
