"""Envoi des e-mails par SMTP (Hostinger) et journal d'envoi.

Sans mot de passe SMTP configuré, l'e-mail est seulement noté dans le journal
(statut « logged ») : rien ne part.
"""
from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr

from sqlalchemy.orm import Session

from . import settings_store as cfg
from .config import get_settings
from .i18n import translate
from .models import OutboxEmail

log = logging.getLogger("saga.emails")


def send_email(db: Session, to: str, subject: str, body: str) -> str:
    row = OutboxEmail(to=to, subject=subject[:255], body=body, status="logged")
    db.add(row)
    password = cfg.get("smtp_password", db)
    if get_settings().testing or not password:
        db.commit()
        return row.status
    msg = EmailMessage()
    sender_name, sender_addr = parseaddr(cfg.get("mail_from", db))
    msg["From"] = formataddr((sender_name or "SagaStory", sender_addr or cfg.get("smtp_user", db)))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=(sender_addr or "sagastory.fr").split("@")[-1])
    msg.set_content(body)
    try:
        host, port = cfg.get("smtp_host", db), cfg.get_int("smtp_port", db)
        user = cfg.get("smtp_user", db)
        if port == 465:
            with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=15) as s:
                s.login(user, password)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as s:
                s.starttls(context=ssl.create_default_context())
                s.login(user, password)
                s.send_message(msg)
        row.status = "sent"
    except Exception as exc:  # l'échec d'un e-mail ne doit pas casser la page
        log.warning("envoi e-mail échoué vers %s : %s", to, exc)
        row.status = "failed"
        row.error = str(exc)[:500]
    db.commit()
    return row.status


def _sign(lang: str) -> str:
    return "\n\n— " + translate(lang, "L'équipe SagaStory") + "\n" + get_settings().base_url


def send_verify(db: Session, to: str, lang: str, link: str) -> None:
    body = translate(lang, "Bonjour,\n\nConfirme ton adresse e-mail pour activer ton compte SagaStory :\n{link}\n\nCe lien est valable 48 heures. Si tu n'as pas créé de compte, ignore ce message.", link=link)
    send_email(db, to, translate(lang, "Confirme ton adresse e-mail"), body + _sign(lang))


def send_invitation(db: Session, to: str, lang: str, link: str) -> None:
    body = translate(lang, "Bonjour,\n\nTu es invité(e) à découvrir SagaStory avant son ouverture au public. Crée ton compte avec cette adresse e-mail en ouvrant ce lien :\n{link}\n\nIl est valable 30 jours. Si tu ne t'attendais pas à ce message, ignore-le.", link=link)
    send_email(db, to, translate(lang, "Ton invitation à découvrir SagaStory"), body + _sign(lang))


def send_access_granted(db: Session, to: str, lang: str, link: str) -> None:
    body = translate(lang, "Bonjour,\n\nTu as accès à SagaStory avant son ouverture au public. Connecte-toi avec ton compte habituel :\n{link}", link=link)
    send_email(db, to, translate(lang, "Ton accès à SagaStory est ouvert"), body + _sign(lang))


def send_shared(db: Session, to: str, lang: str, who: str, title: str, link: str) -> None:
    body = translate(lang, "Bonjour,\n\n{who} a partagé un projet avec toi : « {title} ». Pour regarder ou télécharger ses vidéos, ouvre ce lien :\n{link}\n\nCe projet ne prend pas de place dans ton espace : les vidéos restent chez la personne qui les a créées.", who=who, title=title, link=link)
    send_email(db, to, translate(lang, "Un projet a été partagé avec toi"), body + _sign(lang))


def send_reset(db: Session, to: str, lang: str, link: str) -> None:
    body = translate(lang, "Bonjour,\n\nPour choisir un nouveau mot de passe, ouvre ce lien :\n{link}\n\nIl est valable 1 heure. Si tu n'as rien demandé, ignore ce message : ton mot de passe ne change pas.", link=link)
    send_email(db, to, translate(lang, "Nouveau mot de passe"), body + _sign(lang))


def send_email_change(db: Session, to: str, lang: str, link: str) -> None:
    body = translate(lang, "Bonjour,\n\nConfirme ta nouvelle adresse e-mail SagaStory en ouvrant ce lien :\n{link}\n\nIl est valable 48 heures.", link=link)
    send_email(db, to, translate(lang, "Confirme ta nouvelle adresse e-mail"), body + _sign(lang))


def send_cancel_confirmation(db: Session, to: str, lang: str, end_date: str, trial: bool = False) -> None:
    if trial:
        body = translate(lang, "Bonjour,\n\nTa résiliation est bien enregistrée. Tu es en essai gratuit : tu ne seras pas prélevé. Ton essai reste actif jusqu'au {date}, puis ton compte repasse en Gratuit.\n\nSi tu reprends un abonnement plus tard, il sera payé dès le premier jour : l'essai gratuit n'est offert qu'une fois.\n\nTélécharge les vidéos que tu veux garder : elles restent disponibles 30 jours après la fin de ton essai.", date=end_date)
        send_email(db, to, translate(lang, "Confirmation de ta résiliation"), body + _sign(lang))
        return
    body = translate(lang, "Bonjour,\n\nTa résiliation est bien enregistrée. Ton forfait reste actif jusqu'au {date}, puis ton compte repasse en Gratuit. Aucun autre paiement ne sera prélevé.\n\nTélécharge les vidéos que tu veux garder : elles restent disponibles 30 jours après la fin de ton forfait.", date=end_date)
    send_email(db, to, translate(lang, "Confirmation de ta résiliation"), body + _sign(lang))


def send_donation_thanks(db: Session, to: str, lang: str, cents: int) -> None:
    amount = f"{cents / 100:.2f}".replace(".", ",") + " €" if lang == "fr" else f"€{cents / 100:.2f}"
    body = translate(lang, "Bonjour,\n\nMerci beaucoup pour ton don de {amount} ! Il nous aide à faire vivre et grandir SagaStory.\n\nTon reçu de paiement t'est envoyé par Stripe. Ce don est un soutien volontaire, sans contrepartie : il ne donne pas droit à une réduction d'impôt.", amount=amount)
    send_email(db, to, translate(lang, "Merci pour ton don"), body + _sign(lang))


def send_partner_reminder(db: Session, to: str, lang: str, end_date: str, link: str) -> None:
    body = translate(lang, "Bonjour,\n\nTa période offerte de partenaire se termine le {date}. Pour garder ton forfait, enregistre ta carte ici :\n{link}\n\nSans carte, ton compte repassera en Gratuit à cette date ; tes vidéos en trop resteront 30 jours.", date=end_date, link=link)
    send_email(db, to, translate(lang, "Ta période offerte se termine dans 7 jours"), body + _sign(lang))


def send_report_decision(db: Session, to: str, lang: str, decision: str) -> None:
    body = translate(lang, "Bonjour,\n\nVoici la décision prise suite à ton signalement :\n\n{decision}\n\nMerci de nous avoir aidés à garder SagaStory sûr.", decision=decision)
    send_email(db, to, translate(lang, "Ton signalement a été traité"), body + _sign(lang))


def send_account_exists(db: Session, to: str, lang: str, login_link: str, reset_link: str) -> None:
    body = translate(lang, "Bonjour,\n\nQuelqu'un (sans doute toi) a voulu créer un compte SagaStory avec cette adresse, mais tu as déjà un compte.\n\nTe connecter : {login}\nMot de passe oublié : {reset}\n\nSi ce n'est pas toi, ignore ce message.", login=login_link, reset=reset_link)
    send_email(db, to, translate(lang, "Tu as déjà un compte SagaStory"), body + _sign(lang))


def send_delete_link(db: Session, to: str, lang: str, link: str) -> None:
    body = translate(lang, "Bonjour,\n\nTu as demandé la suppression de ton compte SagaStory. Pour confirmer, ouvre ce lien :\n{link}\n\nIl est valable 24 heures. La suppression efface tout de suite tes histoires et tes vidéos, et arrête ton abonnement. Si tu n'as rien demandé, ignore ce message : ton compte reste en place.", link=link)
    send_email(db, to, translate(lang, "Confirme la suppression de ton compte"), body + _sign(lang))
