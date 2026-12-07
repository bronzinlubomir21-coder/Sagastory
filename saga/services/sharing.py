"""Partage d'un projet (une histoire et ses vidéos) entre l'admin et ses partenaires.

Dans les deux sens : l'admin partage avec un ou plusieurs partenaires, un partenaire
partage avec l'admin. Rien n'est copié : les vidéos restent chez celui qui les a créées
et ne comptent qu'une seule fois, dans son espace à lui (l'espace de l'admin n'a pas de
limite). Celui qui reçoit le partage les regarde et les télécharge sans que cela prenne
de place chez lui. Si le créateur supprime une vidéo, ou si elle arrive à sa date
d'effacement, elle disparaît aussi pour les autres.

Le partage n'est valable que tant que le partenariat est actif : il est vérifié à
chaque affichage, et il revient si le partenariat est prolongé.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Partner, Story, StoryShare, User


def is_partner(db: Session, user: User | None) -> bool:
    if user is None or user.is_admin or user.status != "active":
        return False
    return db.scalar(select(Partner.id).where(Partner.user_id == user.id, Partner.active.is_(True))) is not None


def allowed(db: Session, owner: User | None, recipient: User | None) -> bool:
    """Seulement entre l'admin et un partenaire actif, dans un sens ou dans l'autre."""
    if owner is None or recipient is None or owner.id == recipient.id:
        return False
    if owner.status != "active" or recipient.status != "active":
        return False
    if owner.is_admin:
        return is_partner(db, recipient)
    if recipient.is_admin:
        return is_partner(db, owner)
    return False


def can_share(db: Session, user: User) -> bool:
    return user.is_admin or is_partner(db, user)


def targets(db: Session, owner: User) -> list[User]:
    """Avec qui ce compte peut partager : les partenaires actifs pour l'admin, l'admin pour un partenaire."""
    if owner.is_admin:
        rows = db.scalars(select(User).join(Partner, Partner.user_id == User.id)
                          .where(Partner.active.is_(True), User.status == "active", User.role != "admin")
                          .order_by(User.last_name, User.first_name, User.id)).all()
        return list(rows)
    if is_partner(db, owner):
        return list(db.scalars(select(User).where(User.role == "admin", User.status == "active")
                               .order_by(User.id)).all())
    return []


def share(db: Session, story: Story, recipient: User) -> StoryShare | None:
    """Partage le projet. Renvoie le nouveau partage, ou None (déjà partagé ou pas permis)."""
    if not allowed(db, story.user, recipient):
        return None
    if db.scalar(select(StoryShare.id).where(StoryShare.story_id == story.id,
                                             StoryShare.user_id == recipient.id)) is not None:
        return None
    row = StoryShare(story_id=story.id, user_id=recipient.id)
    db.add(row)
    db.flush()
    db.refresh(story)
    return row


def shares_of(db: Session, story: Story) -> list[StoryShare]:
    """Partages encore valables d'un projet (pour son créateur)."""
    return [s for s in story.shares if allowed(db, story.user, s.user)]


def _row(db: Session, story_id: int, user: User) -> StoryShare | None:
    return db.scalar(select(StoryShare).where(StoryShare.story_id == story_id, StoryShare.user_id == user.id))


def can_view(db: Session, user: User, story: Story | None) -> bool:
    """Le créateur, ou quelqu'un avec qui le projet est partagé (partage encore valable)."""
    if story is None:
        return False
    if story.user_id == user.id:
        return True
    return _row(db, story.id, user) is not None and allowed(db, story.user, user)


def received(db: Session, user: User) -> list[Story]:
    """Projets partagés avec ce compte, qui ont au moins une vidéo prête."""
    rows = db.scalars(select(StoryShare).where(StoryShare.user_id == user.id)
                      .order_by(StoryShare.created_at.desc(), StoryShare.id.desc())).all()
    return [r.story for r in rows
            if any(e.status == "done" for e in r.story.episodes) and allowed(db, r.story.user, user)]


def hide(db: Session, user: User, story_id: int) -> bool:
    """Celui qui reçoit le partage le retire de sa liste (les vidéos ne sont pas touchées)."""
    row = _row(db, story_id, user)
    if row is None:
        return False
    db.delete(row)
    return True


def stop(db: Session, story: Story, share_id: int) -> bool:
    """Le créateur arrête un partage."""
    row = db.get(StoryShare, share_id)
    if row is None or row.story_id != story.id:
        return False
    db.delete(row)
    return True


def person(user: User) -> str:
    """Nom à afficher pour un partenaire (jamais son adresse e-mail)."""
    name = " ".join(p for p in (user.first_name, user.last_name) if p)
    return f"{name} ({user.customer_no})" if name else user.customer_no
