"""Abonnement : forfaits, packs, codes promo, changement, résiliation en 3 clics."""
from __future__ import annotations

import logging
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from stripe import StripeError

from .. import emails
from .. import settings_store as cfg
from ..db import get_db, utcnow
from ..models import User
from ..plans import PACKS, PAID_PLANS, PLANS, TIERS, trial_videos
from ..services import account, billing, promo, registry
from ..web import csrf_guard, fmt_date, redirect, render, require_user

log = logging.getLogger("saga.billing")

router = APIRouter(prefix="/app/abonnement", dependencies=[Depends(csrf_guard)])
webhook_router = APIRouter()


def _subscribed(user: User) -> bool:
    return bool(user.stripe_subscription_id and user.sub_status in account.ACTIVE_SUB)


PAUSED_TITLE = "Paiements momentanément indisponibles"
PAUSED_TEXT = ("Les paiements ne sont pas accessibles momentanément suite à des problèmes techniques. "
               "Merci de bien vouloir nous excuser pour la gêne occasionnée.")


def payments_open() -> bool:
    """L'admin peut mettre les nouveaux paiements en pause (les abonnements en cours continuent)."""
    return cfg.get_bool("payments_enabled")


def _paused(request: Request, back: str):
    return render(request, "app/notice.html", status_code=503, title=PAUSED_TITLE, text=PAUSED_TEXT, back=back)


@router.get("")
def subscription_page(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    return render(request, "app/subscription.html", plans=PLANS, paid_plans=PAID_PLANS, packs=PACKS,
                  tiers=TIERS, current=account.effective_plan(user).key, subscribed=_subscribed(user),
                  invoices=billing.invoices(db, user), ready=billing.configured(db),
                  partner=billing.active_partner(db, user), pack_credits=account.pack_credits(db, user),
                  packs_owned=account.usable_packs(db, user), payments_on=payments_open(),
                  in_trial=account.in_free_trial(user), unlimited=account.is_unlimited(user),
                  trials={k: registry.trial_days(db, user, k) for k in PAID_PLANS})


@router.get("/recap")
def recap(request: Request, plan: str = "", pack: str = "", code: str = "", db: Session = Depends(get_db),
          user: User = Depends(require_user)):
    if pack in PACKS:
        return render(request, "app/recap.html", kind="pack", pack=PACKS[pack], tier=TIERS[PACKS[pack].tier],
                      error=None, ready=billing.configured(db))
    if plan not in PAID_PLANS:
        return redirect("/app/abonnement")
    if _subscribed(user):
        return redirect(f"/app/abonnement/changer?plan={plan}")
    partner = billing.active_partner(db, user)
    partner_offer = partner if partner and partner.plan == plan else None
    chosen, error = (None, None)
    code = promo.normalize(code)
    if code and not partner_offer:
        chosen, error = promo.check(db, code, user, plan)
    lang = request.state.lang
    days = 0 if partner_offer else registry.trial_days(db, user, plan)
    return render(request, "app/recap.html", kind="plan", plan=PLANS[plan], tier=TIERS[PLANS[plan].tier],
                  code=code, promo=chosen, error=error, partner=partner_offer,
                  offer=promo.describe(chosen, plan, lang), today=promo.first_payment(chosen, plan),
                  ready=billing.configured(db), trial_days=days, trial_videos=trial_videos(plan),
                  trial_end=utcnow() + timedelta(days=days))


@router.post("/payer")
def pay(request: Request, plan: str = Form(""), pack: str = Form(""), code: str = Form(""),
        cgv: str | None = Form(None), waiver: str | None = Form(None), db: Session = Depends(get_db),
        user: User = Depends(require_user)):
    back = f"/app/abonnement/recap?pack={pack}" if pack else f"/app/abonnement/recap?plan={plan}&code={code}"
    if not payments_open():
        return _paused(request, "/app/abonnement")
    if not cgv or not waiver:
        return render(request, "app/notice.html", status_code=400, title="Il manque une case",
                      text="Coche les deux cases pour continuer vers le paiement.", back=back)
    try:
        if pack in PACKS:
            url = billing.checkout_pack(db, user, pack)
        elif plan in PAID_PLANS and not _subscribed(user):
            chosen = None
            partner = billing.active_partner(db, user)
            if promo.normalize(code) and not (partner and partner.plan == plan):
                chosen, error = promo.check(db, code, user, plan)
                if error:
                    return redirect(back)
            url = billing.checkout_plan(db, user, plan, chosen)
        else:
            return redirect("/app/abonnement")
    except (billing.BillingError, StripeError) as exc:
        log.warning("paiement impossible : %s", exc)
        return render(request, "app/notice.html", status_code=503, title="Paiement indisponible",
                      text="Le paiement n'est pas disponible pour le moment. Réessaie plus tard.", back=back)
    return redirect(url)


@router.get("/merci")
def thanks(request: Request, session_id: str = "", db: Session = Depends(get_db),
           user: User = Depends(require_user)):
    billing.fulfill_session(db, user, session_id)
    return redirect("/app/abonnement", "payment_ok")


@router.get("/changer")
def change_form(request: Request, plan: str = "", db: Session = Depends(get_db), user: User = Depends(require_user)):
    if plan not in PAID_PLANS or not _subscribed(user):
        return redirect("/app/abonnement")
    current = user.sub_plan
    direction = "same" if plan == current else ("up" if PLANS[plan].rank > PLANS[current].rank else "down")
    return render(request, "app/change.html", plan=PLANS[plan], current=PLANS[current], direction=direction,
                  tier=TIERS[PLANS[plan].tier])


@router.post("/changer")
def change(request: Request, plan: str = Form(""), db: Session = Depends(get_db), user: User = Depends(require_user)):
    if plan not in PAID_PLANS or not _subscribed(user):
        return redirect("/app/abonnement")
    if not payments_open() and PLANS[plan].rank > PLANS[user.sub_plan].rank:
        return _paused(request, "/app/abonnement")  # une hausse se paie tout de suite
    try:
        result = billing.change_plan(db, user, plan)
    except (billing.BillingError, StripeError) as exc:
        log.warning("changement de forfait impossible : %s", exc)
        return render(request, "app/notice.html", status_code=400, title="Changement impossible",
                      text="Le changement de forfait n'a pas pu se faire. Vérifie ton moyen de paiement puis réessaie.",
                      back="/app/abonnement")
    if result == "upgraded":
        return redirect("/app/abonnement", "plan_changed")
    if result == "downgrade_planned":
        return redirect("/app/abonnement", "downgrade_planned")
    if result == "downgrade_cancelled":
        return redirect("/app/abonnement", "downgrade_cancelled")
    if result.startswith("https://"):
        return redirect(result)  # paiement à confirmer auprès de la banque
    return redirect("/app/abonnement")


@router.get("/resilier")
def cancel_form(request: Request, user: User = Depends(require_user)):
    if not _subscribed(user) or user.sub_cancel_at_period_end:
        return redirect("/app/abonnement")
    return render(request, "app/cancel.html", trial=account.in_free_trial(user))


@router.post("/resilier")
def cancel(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    if not _subscribed(user):
        return redirect("/app/abonnement")
    try:
        billing.cancel_at_period_end(db, user, True)
    except (billing.BillingError, StripeError) as exc:
        log.warning("résiliation impossible : %s", exc)
        return render(request, "app/notice.html", status_code=503, title="Résiliation impossible",
                      text="La résiliation n'a pas pu être enregistrée. Réessaie dans un instant ou écris-nous.",
                      back="/app/abonnement")
    emails.send_cancel_confirmation(db, user.email, user.lang, fmt_date(user.sub_period_end, user.lang),
                                    trial=account.in_free_trial(user))
    return redirect("/app/abonnement", "cancelled")


@router.post("/reprendre")
def resume(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    if _subscribed(user) and user.sub_cancel_at_period_end:
        try:
            billing.cancel_at_period_end(db, user, False)
        except (billing.BillingError, StripeError):
            return redirect("/app/abonnement", "error")
    return redirect("/app/abonnement", "resumed")


@router.get("/portail")
def portal(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    try:
        return redirect(billing.portal_url(db, user))
    except (billing.BillingError, StripeError):
        return redirect("/app/abonnement", "error")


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
