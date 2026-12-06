from datetime import timedelta

from saga import scheduler
from saga.db import new_session, utcnow
from saga.models import User


def test_inactive_account_warned_then_deleted():
    s = new_session()
    old = utcnow() - timedelta(days=800)
    u = User(customer_no="SG-999101", email="dormeur@test.dev", password_hash="x", created_at=old, last_login_at=old)
    s.add(u)
    s.commit()
    uid = u.id
    scheduler.inactive_accounts(s)
    s.expire_all()
    assert s.get(User, uid).inactivity_warned_at is not None
    scheduler.inactive_accounts(s)  # moins de 30 jours après : rien
    assert s.get(User, uid) is not None
    s.get(User, uid).inactivity_warned_at = utcnow() - timedelta(days=31)
    s.commit()
    scheduler.inactive_accounts(s)
    s.expire_all()
    assert s.get(User, uid) is None
    s.close()


def test_ip_fingerprint_forgotten_after_a_year():
    s = new_session()
    u = User(customer_no="SG-999102", email="ancien@test.dev", password_hash="x",
             created_at=utcnow() - timedelta(days=400), last_login_at=utcnow(), signup_ip_hash="abc")
    s.add(u)
    s.commit()
    scheduler.forget_ips(s)
    s.expire_all()
    assert s.get(User, u.id).signup_ip_hash is None
    s.close()


def test_run_once_does_not_crash():
    report = scheduler.run_once()
    assert isinstance(report, dict)
