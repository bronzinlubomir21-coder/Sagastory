"""Réglages communs des tests : base SQLite temporaire, fabrication immédiate, e-mails notés en base."""
import os
import re
import tempfile

_TMP = tempfile.mkdtemp(prefix="saga-tests-")
os.environ.update({
    "DATABASE_URL": f"sqlite:///{_TMP}/test.db",
    "DATA_DIR": f"{_TMP}/data",
    "JOBS_MODE": "inline",
    "TESTING": "1",
    "SETUP_TOKEN": "setup-token-pour-les-tests-0123456789",
    "SECRET_KEY": "cle-de-test-uniquement-0123456789abcdef",
    "BASE_URL": "http://localhost:8000",
})

import itertools  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from saga import ratelimit  # noqa: E402
from saga.db import new_session  # noqa: E402
from saga.main import create_app  # noqa: E402
from saga.models import OutboxEmail, User  # noqa: E402

PASSWORD = "Un-mot-de-passe-solide-42"
_counter = itertools.count(1)


@pytest.fixture(scope="session")
def app():
    application = create_app()
    from saga import settings_store as cfg
    from saga.db import create_all
    create_all()
    s = new_session()
    cfg.set_value(s, "max_signups_per_ip", "1000")  # tous les tests viennent de la même adresse
    cfg.set_value(s, "site_public", "1")  # les tests visent le site ouvert
    s.commit()
    s.close()
    return application


@pytest.fixture()
def client(app):
    ratelimit.clear_all()
    with TestClient(app) as c:
        c.get("/fr/connexion")  # dépose le cookie anti-CSRF
        yield c


@pytest.fixture()
def db():
    s = new_session()
    yield s
    s.close()


def csrf(c) -> str:
    return next(v for k, v in c.cookies.items() if "csrf" in k)


def last_link(to: str, pattern: str) -> str:
    s = new_session()
    try:
        for row in s.scalars(select(OutboxEmail).where(OutboxEmail.to == to).order_by(OutboxEmail.id.desc())).all():
            m = re.search(pattern, row.body)
            if m:
                return m.group(0).replace("http://localhost:8000", "")
    finally:
        s.close()
    raise AssertionError(f"aucun lien {pattern} pour {to}")


def new_email() -> str:
    return f"client{next(_counter)}@test.dev"


def signup(c, email: str | None = None, verify: bool = True) -> str:
    email = email or new_email()
    r = c.post("/fr/inscription", data={"csrf": csrf(c), "email": email, "password": PASSWORD,
                                        "last_name": "Dupont", "first_name": "Léa", "phone": "06 12 34 56 78",
                                        "birth_date": "1995-04-12", "terms_ok": "1"})
    assert r.status_code == 200
    if verify:
        r = c.get(last_link(email, r"http://localhost:8000/verifier/\S+"), follow_redirects=False)
        assert r.status_code == 303
    return email


def user_by_email(email: str) -> User | None:
    s = new_session()
    try:
        return s.scalar(select(User).where(User.email == email))
    finally:
        s.close()
