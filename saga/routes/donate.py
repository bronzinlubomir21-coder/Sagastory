"""Dons volontaires pour soutenir le projet."""
from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy.orm import Session
from stripe import StripeError

from ..db import get_db
from ..models import User
from ..services import billing
from ..web import csrf_guard, redirect, render, require_user
from .billing import _paused, payments_open

log = logging.getLogger("saga.donate")

router = APIRouter(prefix="/app/soutenir", dependencies=[Depends(csrf_guard)])

CHOICES = (3, 5, 10, 20)


def parse_amount(choice: str, other: str) -> int | None:
    """Montant en centimes : le montant libre s'il est rempli, sinon le montant choisi."""
    text = (other or "").strip().replace("€", "").replace(" ", "").replace(",", ".")
    if text:
        if not re.fullmatch(r"\d{1,4}(\.\d{1,2})?", text):
            return None
        cents = round(float(text) * 100)
    elif choice.isdigit() and int(choice) in CHOICES:
        cents = int(choice) * 100
    else:
        return None
    return cents if billing.DONATION_MIN <= cents <= billing.DONATION_MAX else None


def _page(request: Request, db: Session, error: str | None = None, status_code: int = 200):
    return render(request, "app/donate.html", status_code=status_code, choices=CHOICES, error=error,
                  ready=billing.configured(db), payments_on=payments_open(),
                  min_eur=billing.DONATION_MIN // 100, max_eur=billing.DONATION_MAX // 100)


@router.get("")
def donate_page(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    return _page(request, db)


@router.post("")
def donate(request: Request, amount: str = Form(""), other: str = Form(""), db: Session = Depends(get_db),
           user: User = Depends(require_user)):
    if not payments_open():
        return _paused(request, "/app/soutenir")
    cents = parse_amount(amount, other)
    if cents is None:
        return _page(request, db, "Choisis un montant entre 1 € et 500 €.", 400)
    try:
        url = billing.checkout_donation(db, user, cents)
    except (billing.BillingError, StripeError) as exc:
        log.warning("don impossible : %s", exc)
        return render(request, "app/notice.html", status_code=503, title="Paiement indisponible",
                      text="Le paiement n'est pas disponible pour le moment. Réessaie plus tard.",
                      back="/app/soutenir")
    return redirect(url)


@router.get("/merci")
def thanks(request: Request, session_id: str = "", db: Session = Depends(get_db),
           user: User = Depends(require_user)):
    billing.fulfill_session(db, user, session_id)
    return redirect("/app/soutenir", "donation_ok")
