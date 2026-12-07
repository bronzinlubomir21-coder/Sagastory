"""Choix de la voix : homme ou femme affiché, et extrait à écouter."""
from conftest import signup
from saga import settings_store as cfg
from saga.db import new_session
from saga.pipeline import voice as tts
from saga.pipeline import providers as prov_mod


def _set(**values):
    s = new_session()
    for k, v in values.items():
        cfg.set_value(s, k, v)
    s.commit()
    s.close()


def test_voice_choice_shows_gender_and_listen_button(client):
    from sqlalchemy import select
    from saga.models import User
    from saga.web import require_admin
    signup(client)
    s = new_session()
    boss = s.scalar(select(User))
    s.close()
    client.app.dependency_overrides[require_admin] = lambda: boss
    try:
        page = client.get("/admin/videos").text
    finally:
        client.app.dependency_overrides.pop(require_admin, None)
    assert "Onyx · Homme · grave et profonde" in page and "Nova · Femme" in page and "Alloy · Voix neutre" in page
    assert "data-voice-play" in page and "Écouter un extrait" in page
    assert "data-voice-defaults=" in page and "&#34;mystere&#34;: &#34;onyx&#34;" in page


def test_voice_sample_is_made_once_then_kept(client, monkeypatch):
    signup(client)
    calls = []

    def fake(text, voice, genre, tier, out, key):
        calls.append((text, voice))
        out.write_bytes(b"ID3" + b"0" * 500)
        return 0.001

    monkeypatch.setattr(tts, "openai_voice", fake)
    monkeypatch.setattr(prov_mod, "providers", lambda db=None: {"text": "anthropic", "image": "openai", "voice": "openai"})
    _set(openai_api_key="cle-openai-de-test")
    try:
        r = client.get("/app/voix/nova/fr.mp3")
        assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg"
        assert calls and "Nova" in calls[0][0] and calls[0][1] == "nova"
        assert client.get("/app/voix/nova/fr.mp3").status_code == 200
        assert len(calls) == 1  # gardé sur le serveur, pas refabriqué
        client.get("/app/voix/nova/ro.mp3")  # langue sans phrase d'essai : anglais
        assert "Hello" in calls[-1][0]
        assert client.get("/app/voix/inconnue/fr.mp3").status_code == 404
        assert client.get("/app/voix/nova/xx.mp3").status_code == 404
    finally:
        _set(openai_api_key="")


def test_voice_sample_needs_login_and_openai(client, monkeypatch):
    assert client.get("/app/voix/onyx/fr.mp3", follow_redirects=False).status_code in (303, 401)
    signup(client)
    monkeypatch.setattr(prov_mod, "providers", lambda db=None: {"text": "demo", "image": "demo", "voice": "demo"})
    assert client.get("/app/voix/shimmer/de.mp3").status_code == 404
