"""Pro sans limite : l'admin lève les limites de vidéos et de stockage d'un client Pro."""
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import select

from saga.db import new_session, utcnow
from saga.models import User
from saga.routes import admin as admin_routes
from saga.services import account

from conftest import signup


def _user(s, email):
    return s.scalar(select(User).where(User.email == email))


def _make_pro(s, user):
    user.stripe_subscription_id, user.sub_status, user.sub_plan = "sub_illimite", "active", "pro"
    user.sub_period_start, user.sub_period_end = utcnow() - timedelta(days=1), utcnow() + timedelta(days=29)
    s.commit()


def test_admin_lifts_limits_only_for_pro(client):
    email = signup(client)
    boss = SimpleNamespace(email="admin@test.dev")
    s = new_session()
    try:
        user = _user(s, email)
        # Client gratuit : refusé.
        r = admin_routes.set_unlimited(None, user.id, "on", s, boss)
        assert r.status_code == 303
        s.refresh(user)
        assert not user.unlimited

        _make_pro(s, user)
        assert account.plan_allowance(user) == 30 and account.storage_limit(user) == 50
        r = admin_routes.set_unlimited(None, user.id, "on", s, boss)
        assert r.status_code == 303
        s.refresh(user)
        assert account.is_unlimited(user)
        assert account.plan_allowance(user) is None
        assert account.remaining_plan_videos(s, user) is None
        assert account.storage_limit(user) is None and not account.storage_full(s, user)
        res = account.reserve(s, user)
        assert res is not None and res.source == "plan" and res.tier == "premium"

        # Le client le voit sur sa page Abonnement.
        assert "sans limite" in client.get("/app/abonnement").text

        # Fin du Pro : les limites normales reviennent d'elles-mêmes.
        user.sub_status = "canceled"
        s.commit()
        assert not account.is_unlimited(user)
        assert account.storage_limit(user) == 1

        # L'admin peut retirer l'avantage.
        admin_routes.set_unlimited(None, user.id, "off", s, boss)
        s.refresh(user)
        assert user.unlimited is False
    finally:
        s.close()
