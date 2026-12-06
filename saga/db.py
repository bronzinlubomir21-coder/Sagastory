"""Connexion à la base (PostgreSQL en production, SQLite en local et en test)."""
from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


def utcnow() -> datetime:
    """Heure UTC sans fuseau : toute la base est en UTC naïf."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


_engine = None
_Session: sessionmaker | None = None


def init_engine(url: str | None = None):
    global _engine, _Session
    url = url or get_settings().database_url
    kwargs: dict = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        path = url.split("///", 1)[-1]
        if path and path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    _engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):
        @event.listens_for(_engine, "connect")
        def _pragmas(dbapi_conn, _rec):  # pragma: no cover - simple réglage
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.close()
    _Session = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def engine():
    if _engine is None:
        init_engine()
    return _engine


def new_session() -> Session:
    if _Session is None:
        init_engine()
    return _Session()


def get_db():
    db = new_session()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope():
    db = new_session()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def create_all():
    from . import models  # noqa: F401  (enregistre les tables)
    Base.metadata.create_all(engine())
    add_missing_columns()


def add_missing_columns() -> list[str]:
    """Ajoute aux tables existantes les nouvelles colonnes (toutes facultatives).

    create_all crée les tables manquantes mais ne modifie pas celles qui existent déjà :
    sans cela, une nouvelle colonne casserait le site en production.
    """
    from sqlalchemy import inspect, text
    eng = engine()
    added = []
    insp = inspect(eng)
    existing_tables = set(insp.get_table_names())
    # Le site, le worker et le scheduler démarrent ensemble : « IF NOT EXISTS » (PostgreSQL)
    # et l'erreur ignorée évitent qu'un processus plante si un autre a déjà ajouté la colonne.
    if_not_exists = "IF NOT EXISTS " if eng.dialect.name == "postgresql" else ""
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in have or not col.nullable:
                continue
            kind = col.type.compile(dialect=eng.dialect)
            try:
                with eng.begin() as conn:
                    conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN {if_not_exists}"{col.name}" {kind}'))
                added.append(f"{table.name}.{col.name}")
            except Exception:  # noqa: BLE001 - déjà ajoutée par un autre processus
                pass
    return added
