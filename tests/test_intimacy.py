"""Scène intime suggérée (porte fermée, sons discrets, serviette) pour les auteurs majeurs, et bruitages."""
import subprocess
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

import saga.routes.app_client as app_client
from conftest import csrf, signup
from saga.db import new_session
from saga.models import CostEntry, Episode, User
from saga.pipeline import falqueue, job, render, sfx, writer
from saga.plans import TIERS
from saga.services import profile

IDEA = "Deux voisins se rencontrent pendant une panne de courant et passent la nuit ensemble."


def _tone(out: Path, seconds: float = 3.0) -> None:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"sine=frequency=330:duration={seconds}", str(out)], check=True)


def test_rules_for_adult_and_young_authors():
    tier = TIERS["standard"]
    adult = writer.build_request(idea="x", genre="romance", language="fr", ui_language="fr", tier=tier,
                                 episode_no=1, adult=True)
    young = writer.build_request(idea="x", genre="romance", language="fr", ui_language="fr", tier=tier,
                                 episode_no=1)
    assert "Author: an adult (18 or older)" in adult
    assert "may be under 18: no sexual or sexually suggestive content at all" in young
    assert "## Intimacy" in writer.SYSTEM and "towel around his waist" in writer.SYSTEM
    assert "closed door" in writer.SYSTEM and "never show nudity" in writer.SYSTEM
    assert "non-consent" in writer.SYSTEM and "family members" in writer.SYSTEM
    assert "sound" in writer.SCHEMA["properties"]["scenes"]["items"]["required"]
    assert "never sexual" not in writer.GENRE_EN["romance"]


def test_who_is_adult():
    today = date.today()
    assert profile.is_adult(SimpleNamespace(is_admin=True, birth_date=None))
    assert profile.is_adult(SimpleNamespace(is_admin=False, birth_date=date(today.year - 30, 1, 1)))
    assert not profile.is_adult(SimpleNamespace(is_admin=False, birth_date=date(today.year - 16, 1, 1)))
    assert not profile.is_adult(SimpleNamespace(is_admin=False, birth_date=None))


def test_parse_keeps_a_short_sound():
    script = writer.parse_script({"decision": "accept", "scenes": [
        {"narration": "Derrière la porte, on les entend.", "image_prompt": "a closed door",
         "sound": "  soft muffled moans   behind a closed door " + "x" * 400}]})
    assert script.scenes[0].sound.startswith("soft muffled moans behind a closed door")
    assert len(script.scenes[0].sound) <= 200


def test_sound_models_and_backup(monkeypatch, tmp_path):
    assert sfx.payload("fal-ai/elevenlabs/sound-effects/v3", "rain", 40)["duration_seconds"] == 30
    assert sfx.payload("fal-ai/mmaudio-v2/text-to-audio", "rain", 6)["prompt"] == "rain"
    tried = []

    def refused_then_ok(model, text, seconds, out, setting):
        tried.append(model)
        if "elevenlabs" in model:
            raise falqueue.FalError("refusé", retryable=False, status=422)
        out.write_bytes(b"son")

    monkeypatch.setattr(sfx, "_once", refused_then_ok)
    setting = sfx.Sfx(api_key="k", model="fal-ai/elevenlabs/sound-effects/v3", price_per_second=0.002)
    usd = sfx.generate("soft muffled moans behind a closed door", 6, tmp_path / "a.mp3", setting)
    assert tried == ["fal-ai/elevenlabs/sound-effects/v3", sfx.BACKUP_MODEL] and usd == pytest.approx(0.012)

    tried.clear()

    def bad_key(model, text, seconds, out, setting):
        tried.append(model)
        raise falqueue.FalError("clé", retryable=False, status=401)

    monkeypatch.setattr(sfx, "_once", bad_key)
    with pytest.raises(falqueue.FalError):
        sfx.generate("rain", 6, tmp_path / "b.mp3", setting)
    assert len(tried) == 1  # clé refusée : pas de second essai


def test_unexpected_host_is_refused():
    with pytest.raises(falqueue.FalError):
        falqueue.fal_url("https://exemple.com/son.mp3")


def test_effects_track_lasts_the_whole_video(tmp_path):
    voice_a, voice_b, door = tmp_path / "a.wav", tmp_path / "b.wav", tmp_path / "door.mp3"
    _tone(voice_a, 2.0)
    _tone(voice_b, 2.0)
    _tone(door, 1.0)
    scenes = [render.RenderScene(None, voice_a, "Une phrase.", sound=door),
              render.RenderScene(None, voice_b, "Une autre.")]
    timing = render.plan_timing([2.0, 2.0], 30)
    track = render.build_effects(scenes, timing, tmp_path)
    assert track is not None and abs(render.probe_duration(track) - timing.total) < 0.15
    assert render.build_effects([render.RenderScene(None, voice_a, "x")], timing, tmp_path) is None


def _scripted(monkeypatch, seen):
    """Écriture « Claude » simulée : une scène derrière la porte, avec son bruitage."""
    monkeypatch.setattr(job, "providers", lambda db=None: {"text": "anthropic", "image": "demo", "voice": "demo"})

    def fake_claude(request_text, api_key, ui_refusal, max_tokens=16000):
        seen.append(request_text)
        script = writer.write_demo(idea="", language="fr", tier=TIERS["standard"], episode_no=1,
                                   genre="romance")
        script.scenes[1].sound = "brief soft muffled moans and a bed creaking behind a closed door"
        return script

    monkeypatch.setattr(writer, "write_with_claude", fake_claude)


def _set_birth(email, born):
    s = new_session()
    user = s.scalar(select(User).where(User.email == email))
    user.birth_date = born
    s.commit()
    s.close()


def test_adult_author_gets_the_scene_with_its_sound(client, monkeypatch):
    monkeypatch.setattr(app_client, "pipeline_ready", lambda db=None: True)
    seen: list[str] = []
    _scripted(monkeypatch, seen)
    made = []

    def fake_sound(text, seconds, out, setting):
        made.append(text)
        _tone(out, 2.0)
        return 0.01

    monkeypatch.setattr(sfx, "available", lambda db=None: True)
    monkeypatch.setattr(sfx, "settings", lambda db: sfx.Sfx("k", "m", 0.002))
    monkeypatch.setattr(sfx, "generate", fake_sound)

    email = signup(client)  # née en 1995 : majeure
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "genre": "", "language": "fr"},
                    follow_redirects=False)
    ep_id = int(r.headers["location"].rsplit("/", 1)[1])
    assert "Author: an adult (18 or older)" in seen[-1]
    assert made == ["brief soft muffled moans and a bed creaking behind a closed door"]
    s = new_session()
    try:
        ep = s.get(Episode, ep_id)
        assert ep.status == "done", ep.error
        kinds = {c.kind for c in s.scalars(select(CostEntry).where(CostEntry.episode_id == ep_id))}
        assert "sound" in kinds
    finally:
        s.close()

    # Une autrice de 16 ans : la règle « pas de contenu sexuel » est rappelée à l'écriture
    young = signup(client)
    _set_birth(young, date(date.today().year - 16, 1, 1))
    client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "genre": "", "language": "fr"})
    assert "may be under 18: no sexual or sexually suggestive content at all" in seen[-1]
    assert email


def test_failed_sound_never_blocks_the_episode(client, monkeypatch):
    monkeypatch.setattr(app_client, "pipeline_ready", lambda db=None: True)
    _scripted(monkeypatch, [])

    def broken(text, seconds, out, setting):
        raise falqueue.FalError("refusé", retryable=False, status=422)

    monkeypatch.setattr(sfx, "available", lambda db=None: True)
    monkeypatch.setattr(sfx, "settings", lambda db: sfx.Sfx("k", "m", 0.002))
    monkeypatch.setattr(sfx, "generate", broken)
    signup(client)
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "genre": "", "language": "fr"},
                    follow_redirects=False)
    ep_id = int(r.headers["location"].rsplit("/", 1)[1])
    s = new_session()
    try:
        assert s.get(Episode, ep_id).status == "done"
    finally:
        s.close()
