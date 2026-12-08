"""Ma voix : enregistrement guidé avec accord, lien temporaire, utilisation dans les vidéos, effacement."""
import json
import re
import subprocess
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import saga.routes.app_client as app_client
from conftest import PASSWORD, csrf, signup, user_by_email
from saga import settings_store as cfg
from saga.db import new_session
from saga.models import Episode, User, UserSession, UserVoice
from saga.pipeline import cast, clone, job, writer
from saga.plans import TIERS
from saga.services import myvoice

IDEA = "Deux voisins se rencontrent pendant une panne de courant."



@pytest.fixture(autouse=True)
def _restore_settings():
    """La base de test sert à tous les tests : le réglage changé ici est remis comme avant."""
    yield
    s = new_session()
    for key, value in (("own_voice_mode", "admin"),):
        cfg.set_value(s, key, value)
    s.commit()
    s.close()

def _audio(path: Path, seconds: float = 3.0, volume: float = 0.5) -> bytes:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"sine=frequency=220:duration={seconds}", "-af", f"volume={volume}",
                    "-c:a", "aac", str(path)], check=True)
    return path.read_bytes()


def _set(key, value):
    s = new_session()
    cfg.set_value(s, key, value)
    s.commit()
    s.close()


def _make_admin(email):
    s = new_session()
    user = s.scalar(select(User).where(User.email == email))
    user.role = "admin"
    for sess in s.scalars(select(UserSession).where(UserSession.user_id == user.id)).all():
        sess.twofa_ok = True
    s.commit()
    s.close()


def _post_take(c, index, data):
    return c.post(f"/app/ma-voix/prise/{index}", files={"audio": ("prise.m4a", data, "audio/mp4")},
                  headers={"X-CSRF-Token": csrf(c)})


def _record_all(c, tmp_path):
    c.post("/app/ma-voix/commencer", data={"csrf": csrf(c)})
    page = c.get("/app/ma-voix").text
    count = len(re.findall(r'data-take="\d+"', page))
    good = _audio(tmp_path / "ok.m4a")
    for i in range(count):
        r = _post_take(c, i, good)
        assert r.status_code == 200 and r.json()["ok"], r.text
    return count


def test_only_adults_and_by_default_only_the_admin(client, tmp_path):
    email = signup(client)
    assert client.get("/app/ma-voix").status_code == 404  # réglage par défaut : admin seulement
    assert "/app/ma-voix" not in client.get("/app/nouvelle").text
    _set("own_voice_mode", "all")
    assert client.get("/app/ma-voix").status_code == 200
    s = new_session()
    s.scalar(select(User).where(User.email == email)).birth_date = date(date.today().year - 16, 1, 1)
    s.commit()
    s.close()
    assert client.get("/app/ma-voix").status_code == 404  # moins de 18 ans
    _set("own_voice_mode", "off")
    boss = TestClient(client.app)
    boss.get("/fr/connexion")
    _make_admin(signup(boss))
    assert boss.get("/app/ma-voix").status_code == 404  # coupé pour tout le monde


def test_guided_recording_with_consent(client, tmp_path):
    email = signup(client)
    _make_admin(email)
    r = client.get("/app/ma-voix")
    assert r.status_code == 200 and "Commencer l&#39;enregistrement" in r.text
    assert "microphone=(self)" in r.headers["permissions-policy"]
    assert "microphone=()" in client.get("/app/compte").headers["permissions-policy"]

    client.post("/app/ma-voix/commencer", data={"csrf": csrf(client)})
    page = client.get("/app/ma-voix").text
    assert "Je m&#39;appelle Léa" in page and "plus de dix-huit ans" in page
    assert len(re.findall(r'data-take="\d+"', page)) == 1 + myvoice.SENTENCES

    # Les prises inutilisables sont refusées avec une explication
    assert "presque pas" in _post_take(client, 0, _audio(tmp_path / "q.m4a", volume=0.001)).json()["error"]
    assert "Trop court" in _post_take(client, 0, _audio(tmp_path / "s.m4a", seconds=0.6)).json()["error"]
    assert _post_take(client, 0, b"pas du son").status_code == 400
    assert _post_take(client, 99, _audio(tmp_path / "x.m4a")).status_code == 400

    good = _audio(tmp_path / "ok.m4a")
    for i in range(1 + myvoice.SENTENCES - 1):
        assert _post_take(client, i, good).json()["ok"]
    # Il manque une phrase : impossible de terminer
    r = client.post("/app/ma-voix/terminer", data={"csrf": csrf(client), "accord": "1"}, follow_redirects=False)
    assert r.status_code == 303
    assert _post_take(client, myvoice.SENTENCES, good).json()["done"] == 1 + myvoice.SENTENCES
    # Sans la case d'accord : refusé
    client.post("/app/ma-voix/terminer", data={"csrf": csrf(client)})
    user = user_by_email(email)
    assert not myvoice.reference_path(user.id).exists()

    r = client.post("/app/ma-voix/terminer", data={"csrf": csrf(client), "accord": "1"}, follow_redirects=False)
    assert r.status_code == 303
    assert "Ta voix est prête" in client.get("/app/ma-voix").text
    folder = myvoice.folder(user.id)
    assert (folder / "reference.mp3").exists() and (folder / "consent.mp3").exists()
    assert not list(folder.glob("take_*"))  # les autres prises ne sont pas gardées
    assert client.get("/app/ma-voix/ecouter.mp3").status_code == 200
    s = new_session()
    row = s.scalar(select(UserVoice).where(UserVoice.user_id == user.id))
    assert row.status == "ready" and "j'accepte que SagaStory" in row.consent_text and row.consent_at
    s.close()
    export = json.loads(client.get("/app/compte/export").text)
    assert export["ma_voix"]["etat"] == "prête"

    # Supprimer : tout est effacé
    r = client.post("/app/ma-voix/supprimer", data={"csrf": csrf(client)}, follow_redirects=False)
    assert r.status_code == 303 and not folder.exists()
    assert client.get("/app/ma-voix/ecouter.mp3").status_code == 404


def test_temporary_link_for_the_voice_service(client, tmp_path):
    email = signup(client)
    _make_admin(email)
    _record_all(client, tmp_path)
    client.post("/app/ma-voix/terminer", data={"csrf": csrf(client), "accord": "1"})
    user = user_by_email(email)
    stranger = TestClient(client.app)
    token = myvoice.link_token(user.id)
    assert stranger.get(f"/voix-ref/{token}.mp3").status_code == 200  # sans compte : le lien suffit
    uid, expires, sig = token.split(".")
    assert stranger.get(f"/voix-ref/{uid}.{expires}.{'0' * len(sig)}.mp3").status_code == 404
    assert stranger.get(f"/voix-ref/{int(uid) + 1}.{expires}.{sig}.mp3").status_code == 404
    old = myvoice.link_token(user.id, now=1_000_000)
    assert stranger.get(f"/voix-ref/{old}.mp3").status_code == 404  # expiré
    assert myvoice.reference_url(user.id).startswith("http://localhost:8000/voix-ref/")


def test_text_is_cut_for_the_voice_model(monkeypatch, tmp_path):
    text = "Une phrase courte. " * 40 + "Un mot " * 80
    parts = clone.chunks(text)
    assert all(len(p) <= clone.MAX_CHARS for p in parts) and " ".join(parts).split() == text.split()
    own = clone.Own(url="https://sagastory.fr/voix-ref/x.mp3", language="en", recorded="fr")
    p = clone.payload("Hello", own)
    assert p["voice"] == own.url and p["custom_audio_language"] == "french" and p["cfg_scale"] == 0.0
    assert clone.payload("Salut", clone.Own(own.url, "fr", "fr"))["cfg_scale"] == 0.5
    assert clone.supports("fr") and not clone.supports("xx")

    sent = []
    wav = tmp_path / "w.wav"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=1", str(wav)],
                   check=True)
    monkeypatch.setattr(clone, "run", lambda model, payload, key, max_wait=180: sent.append(payload) or
                        {"audio": {"url": "https://v3.fal.media/files/a.wav"}})
    monkeypatch.setattr(clone, "download", lambda url: wav.read_bytes())
    monkeypatch.setattr(clone.cfg, "get", lambda k, db=None: {"fal_api_key": "k"}.get(k, "fal-ai/x"))
    monkeypatch.setattr(clone.cfg, "get_float", lambda k, db=None: 0.025)
    out = tmp_path / "out.mp3"
    usd = clone.generate(text, own, out)
    assert len(sent) == len(parts) and out.exists() and usd == pytest.approx(sum(map(len, parts)) / 1000 * 0.025)


def _scripted(monkeypatch):
    monkeypatch.setattr(job, "providers", lambda db=None: {"text": "anthropic", "image": "demo", "voice": "openai"})

    def fake_claude(request_text, api_key, ui_refusal, max_tokens=16000):
        script = writer.write_demo(idea="", language="fr", tier=TIERS["standard"], episode_no=1, genre="romance")
        script.cast = [{"name": "Léa", "gender": "f", "voice": ""}, {"name": "Marc", "gender": "m", "voice": ""}]
        script.scenes[1].lines = [writer.Line("narrator", "Plus tard."), writer.Line("Marc", "C'était bien ?"),
                                  writer.Line("Léa", "Très.")]
        script.scenes[1].narration = "Plus tard. C'était bien ? Très."
        return script

    monkeypatch.setattr(writer, "write_with_claude", fake_claude)


def test_my_voice_for_everyone_in_a_video(client, monkeypatch, tmp_path):
    monkeypatch.setattr(app_client, "pipeline_ready", lambda db=None: True)
    _scripted(monkeypatch)
    calls = []

    def fake_voice(provider, *, text, voice, genre, tier, out, character="", own=None):
        calls.append((text, voice, own))
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=1",
                        "-c:a", "libmp3lame", str(out)], check=True)
        return 0.001

    monkeypatch.setattr(job.voice, "generate", fake_voice)
    email = signup(client)
    _make_admin(email)
    assert "/app/ma-voix" in client.get("/app/nouvelle").text  # invitation à enregistrer sa voix
    _record_all(client, tmp_path)
    client.post("/app/ma-voix/terminer", data={"csrf": csrf(client), "accord": "1"})
    assert "Ma voix pour tout le monde" in client.get("/app/nouvelle").text

    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "genre": "romance",
                                           "language": "fr", "own_voice": "me_all"}, follow_redirects=False)
    ep_id = int(r.headers["location"].rsplit("/", 1)[1])
    s = new_session()
    try:
        ep = s.get(Episode, ep_id)
        assert ep.status == "done", ep.error
        assert ep.story.voice == "me_all"
        roles = cast.load(ep.story.voice_cast)
    finally:
        s.close()
    assert {v for _, v, _ in calls} == {"me"}  # tout le monde parle avec ma voix
    assert all(own and "/voix-ref/" in own.url and own.recorded == "fr" for _, _, own in calls)
    assert roles["léa"].pitch > 0 > roles["marc"].pitch  # transformée : plus aiguë, plus grave
    assert "ma voix" in client.get(f"/app/episode/{ep_id}").text

    # Langue que la voix ne sait pas parler : refus clair
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "genre": "romance",
                                           "language": "ca", "own_voice": "me"})
    assert r.status_code == 400 and "ne sait pas encore parler cette langue" in r.text

    # Voix supprimée : la suite de l'histoire repart avec une voix normale
    client.post("/app/ma-voix/supprimer", data={"csrf": csrf(client)})
    calls.clear()
    client.post(f"/app/episode/{ep_id}/suite", data={"csrf": csrf(client), "choice": "0"})
    assert calls and "me" not in {v for _, v, _ in calls}


def test_voice_is_erased_with_the_account(client, tmp_path):
    _set("own_voice_mode", "all")
    email = signup(client)
    _record_all(client, tmp_path)
    user = user_by_email(email)
    assert myvoice.folder(user.id).exists()
    r = client.post("/app/compte/supprimer", data={"csrf": csrf(client), "password": PASSWORD,
                                                   "confirm": "1"}, follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    assert not myvoice.folder(user.id).exists()


def test_abandoned_recording_is_erased_after_a_week(client, tmp_path):
    from datetime import timedelta

    from saga import scheduler
    from saga.db import utcnow
    email = signup(client)
    _make_admin(email)
    client.post("/app/ma-voix/commencer", data={"csrf": csrf(client)})
    assert _post_take(client, 0, _audio(tmp_path / "ok.m4a")).json()["ok"]
    user = user_by_email(email)
    s = new_session()
    s.scalar(select(UserVoice).where(UserVoice.user_id == user.id)).updated_at = utcnow() - timedelta(days=8)
    s.commit()
    assert scheduler.abandoned_voices(s) >= 1
    s.close()
    assert not myvoice.folder(user.id).exists()
    assert "Commencer l&#39;enregistrement" in client.get("/app/ma-voix").text
