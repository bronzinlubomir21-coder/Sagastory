"""Ma voix : le client enregistre sa voix en direct, avec son accord, pour ses propres vidéos."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.orm import Session

from .. import audit, ratelimit
from ..db import get_db
from ..i18n import translate
from ..models import User
from ..services import myvoice
from ..web import csrf_guard, redirect, render, require_user

router = APIRouter(prefix="/app", dependencies=[Depends(csrf_guard)])
public_router = APIRouter()


def _who(user: User) -> str:
    return user.email if user.is_admin else user.customer_no


def _allowed(db: Session, user: User) -> None:
    if not myvoice.allowed(db, user):
        raise HTTPException(status_code=404)


@router.get("/ma-voix")
def page(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    _allowed(db, user)
    row = myvoice.get(db, user)
    return render(request, "app/myvoice.html", row=row,
                  lines=myvoice.script(row) if row else [], takes=myvoice.takes(row) if row else {})


@router.post("/ma-voix/commencer")
def begin(db: Session = Depends(get_db), user: User = Depends(require_user)):
    _allowed(db, user)
    myvoice.start(db, user)
    db.commit()
    return redirect("/app/ma-voix")


@router.post("/ma-voix/prise/{index}")
async def take(request: Request, index: int, audio: UploadFile, db: Session = Depends(get_db),
               user: User = Depends(require_user)):
    _allowed(db, user)
    lang = request.state.lang
    row = myvoice.get(db, user)
    if row is None:
        raise HTTPException(status_code=404)
    if not ratelimit.hit(f"voice-take:{user.id}", 120, 3600):
        return JSONResponse({"ok": False, "error": translate(lang, "Trop d'essais. Réessaie dans une heure.")},
                            status_code=429)
    data = await audio.read(myvoice.MAX_UPLOAD + 1)
    try:
        seconds = myvoice.save_take(db, row, index, data)
    except myvoice.TakeError as exc:
        db.rollback()
        return JSONResponse({"ok": False, "error": translate(lang, str(exc))}, status_code=400)
    db.commit()
    return JSONResponse({"ok": True, "seconds": round(seconds, 1), "done": len(myvoice.takes(row)),
                         "total": len(myvoice.script(row))})


@router.post("/ma-voix/terminer")
def finish(accord: str | None = Form(None), db: Session = Depends(get_db), user: User = Depends(require_user)):
    _allowed(db, user)
    row = myvoice.get(db, user)
    if row is None:
        raise HTTPException(status_code=404)
    if not accord:
        return redirect("/app/ma-voix", "voice_consent")
    try:
        myvoice.finish(db, row)
    except myvoice.TakeError:
        db.rollback()
        return redirect("/app/ma-voix", "voice_missing")
    audit.log(db, _who(user), "voix_enregistree", f"{row.seconds} s")
    db.commit()
    return redirect("/app/ma-voix", "voice_ready")


@router.post("/ma-voix/supprimer")
def remove(db: Session = Depends(get_db), user: User = Depends(require_user)):
    # Toujours permis, même si la fonction a été coupée entre-temps
    if myvoice.delete(db, user):
        audit.log(db, _who(user), "voix_supprimee", "")
    db.commit()
    return redirect("/app/compte", "voice_deleted")


@router.get("/ma-voix/ecouter.mp3")
def listen(db: Session = Depends(get_db), user: User = Depends(require_user)):
    path = myvoice.reference_path(user.id)
    row = myvoice.get(db, user)
    if row is None or row.status != "ready" or not path.exists():
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@public_router.get("/voix-ref/{token}.mp3")
def reference(token: str, db: Session = Depends(get_db)):
    """Lien temporaire (15 min) donné au service qui fabrique la voix ; rien d'autre n'y a accès."""
    user_id = myvoice.check_token(token)
    user = db.get(User, user_id) if user_id else None
    if user is None or not myvoice.ready(db, user):
        raise HTTPException(status_code=404)
    return FileResponse(myvoice.reference_path(user.id), media_type="audio/mpeg",
                        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})
