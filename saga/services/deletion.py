"""Suppression d'un compte (RGPD) : tout est effacé tout de suite.

Seules restent les factures chez Stripe, que la loi impose de garder 10 ans,
et une ligne de journal avec le numéro client (sans l'adresse e-mail).
"""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import audit
from ..emails import send_email
from ..i18n import translate
from ..models import Donation, Episode, PackPurchase, StoryShare, User
from . import account, billing, myvoice, registry, stories


def _voice_export(db: Session, user: User) -> dict | None:
    row = myvoice.get(db, user)
    if row is None:
        return None
    return {"etat": "prête" if row.status == "ready" else "enregistrement en cours",
            "accord_lu": row.consent_text, "accord_le": row.consent_at.isoformat() if row.consent_at else None,
            "duree_extrait_secondes": row.seconds,
            "note": "L'extrait de ta voix s'écoute et se supprime depuis « Ma voix »."}


def export_data(db: Session, user: User) -> str:
    """Toutes les données du compte, au format JSON (droit d'accès et de portabilité)."""
    episodes = db.scalars(select(Episode).where(Episode.user_id == user.id).order_by(Episode.created_at)).all()
    data = {
        "compte": {
            "numero_client": user.customer_no, "nom": user.last_name, "prenom": user.first_name,
            "email": user.email, "telephone": user.phone,
            "date_de_naissance": user.birth_date.isoformat() if user.birth_date else None, "langue": user.lang,
            "cree_le": user.created_at.isoformat() if user.created_at else None,
            "email_confirme_le": user.email_verified_at.isoformat() if user.email_verified_at else None,
            "derniere_connexion": user.last_login_at.isoformat() if user.last_login_at else None,
            "forfait_abonnement": user.sub_plan, "statut_abonnement": user.sub_status,
            "fin_de_periode": user.sub_period_end.isoformat() if user.sub_period_end else None,
            "forfait_offert": user.comp_plan,
            "compte_entreprise": bool(user.is_business),
            "entreprise": {"nom": user.company_name, "siret": user.siret, "tva": user.vat_number,
                           "adresse": user.address_line, "code_postal": user.postal_code, "ville": user.city,
                           "pays": user.country} if user.is_business else None,
            "forfait_offert_jusqu_au": user.comp_until.isoformat() if user.comp_until else None,
            "abonnement_boutique": {"formule": user.credit_sub_tier, "videos_par_prelevement": user.credit_sub_qty,
                                    "frequence": user.credit_sub_interval, "statut": user.credit_sub_status,
                                    } if user.credit_sub_id else None,
        },
        "credits": [{"origine": p.kind, "formule": account.credit_tier(p), "videos": p.credits_total,
                     "utilisees": p.credits_used, "montant_centimes": p.amount_cents,
                     "achete_le": p.purchased_at.isoformat() if p.purchased_at else None}
                    for p in db.scalars(select(PackPurchase).where(PackPurchase.user_id == user.id)
                                        .order_by(PackPurchase.purchased_at)).all()],
        "histoires": [
            {"titre": s.title, "genre": s.genre, "langue": s.language, "voix": s.voice,
             "mini_resume": s.summary, "creee_le": s.created_at.isoformat() if s.created_at else None}
            for s in user.stories
        ],
        "videos": [
            {"histoire": e.story.title if e.story else "", "episode": e.number, "idee_ou_suite": e.prompt,
             "statut": e.status, "titre": e.title, "qualite": e.tier, "duree_s": e.duration_s,
             "creee_le": e.created_at.isoformat() if e.created_at else None,
             "effacee_le": e.expires_at.isoformat() if e.expires_at else None}
            for e in episodes
        ],
        "partages": {
            "projets_que_je_partage": [
                {"histoire": st.title, "avec": "équipe SagaStory" if sh.user.is_admin else sh.user.customer_no,
                 "depuis": sh.created_at.isoformat() if sh.created_at else None}
                for st in user.stories for sh in st.shares
            ],
            "projets_partages_avec_moi": [
                {"histoire": sh.story.title, "depuis": sh.created_at.isoformat() if sh.created_at else None}
                for sh in db.scalars(select(StoryShare).where(StoryShare.user_id == user.id)
                                     .order_by(StoryShare.created_at)).all()
            ],
        },
        "ma_voix": _voice_export(db, user),
        "dons": [
            {"montant_euros": d.amount_cents / 100, "le": d.created_at.isoformat() if d.created_at else None}
            for d in db.scalars(select(Donation).where(Donation.user_id == user.id)
                                .order_by(Donation.created_at)).all()
        ],
        "note": "Les vidéos se téléchargent depuis « Mes histoires ». Les factures sont disponibles dans « Boutique ».",
    }
    return json.dumps(data, ensure_ascii=False, indent=2)


def delete_account(db: Session, user: User, actor: str) -> None:
    """Arrête l'abonnement, efface les fichiers puis le compte. Irréversible."""
    lang, email, number = user.lang, user.email, user.customer_no
    billing.cancel_now(db, user)
    billing.end_credit_subscription(db, user)  # plus aucun prélèvement de la boutique
    registry.on_delete(db, user)  # empreinte de l'adresse seulement : numéro client et essai déjà utilisé
    stories.delete_user_files(user.id)
    myvoice.delete_files(user.id)  # la voix enregistrée, s'il y en a une
    db.delete(user)
    audit.log(db, actor, "compte_supprime", number)
    db.commit()
    send_email(db, email, translate(lang, "Ton compte SagaStory est supprimé"),
               translate(lang, "Bonjour,\n\nTon compte SagaStory et toutes ses données (histoires, vidéos, "
                               "résumés) sont supprimés. Ton abonnement est arrêté.\n\nLes factures restent "
                               "conservées 10 ans, comme la loi l'impose.\n\nÀ bientôt peut-être !")
               + "\n\n— " + translate(lang, "L'équipe SagaStory"))
