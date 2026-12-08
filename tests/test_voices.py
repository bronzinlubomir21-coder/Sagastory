"""Plusieurs voix dans une vidéo : le narrateur et une voix propre à chaque personnage qui parle."""
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import select

import saga.routes.app_client as app_client
from conftest import csrf, signup
from saga import settings_store as cfg
from saga.db import new_session
from saga.models import Episode, User
from saga.pipeline import cast, job, render, voice, writer
from saga.plans import TIERS, VOICE_INFO

IDEA = "Deux voisins se rencontrent pendant une panne de courant."



@pytest.fixture(autouse=True)
def _restore_settings():
    """La base de test sert à tous les tests : le réglage changé ici est remis comme avant."""
    yield
    s = new_session()
    for key, value in (("dialogue_voices", "on"),):
        cfg.set_value(s, key, value)
    s.commit()
    s.close()

def _tone(out: Path, seconds: float = 1.0, freq: int = 330) -> None:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"sine=frequency={freq}:duration={seconds}", "-c:a", "libmp3lame", str(out)], check=True)


def test_each_speaker_gets_a_voice_of_their_own():
    script = [{"name": "Léa", "gender": "f", "voice": "warm woman in her thirties"},
              {"name": "Marc", "gender": "m", "voice": "shy young man"},
              {"name": "Paul", "gender": "m", "voice": "old man"}]
    roles = cast.assign({}, "onyx", script, ["narrator", "Léa", "marc"])
    assert set(roles) == {"léa", "marc"}  # Paul ne parle pas : pas de voix réservée
    assert VOICE_INFO[roles["léa"].voice][0] == "f" and VOICE_INFO[roles["marc"].voice][0] == "m"
    assert roles["léa"].voice != roles["marc"].voice and "onyx" not in {r.voice for r in roles.values()}
    assert roles["léa"].hint == "warm woman in her thirties"

    # Gardées d'un épisode à l'autre ; un nouveau venu ne prend la voix de personne
    again = cast.assign(cast.load(cast.dump(roles)), "onyx", script, ["Paul", "Léa"])
    assert again["léa"] == roles["léa"] and again["marc"] == roles["marc"]
    assert again["paul"].voice not in {"onyx", roles["marc"].voice}


def test_never_the_same_voice_twice_even_with_many_characters():
    women = [{"name": f"Femme {i}", "gender": "f", "voice": ""} for i in range(6)]
    roles = cast.assign({}, "nova", women, [w["name"] for w in women])
    used = [(r.voice, r.pitch) for r in roles.values()]
    assert len(set(used)) == len(used) == 6
    assert ("nova", 0) not in used  # jamais exactement la voix du narrateur
    assert all(VOICE_INFO[v][0] == "f" for v, _ in used)
    assert sum(1 for _, p in used if p) == 3  # 3 voix libres, puis des variantes


def test_lines_are_grouped_by_voice():
    roles = cast.assign({}, "onyx", [{"name": "Léa", "gender": "f", "voice": ""}], ["Léa"])
    lines = [writer.Line("narrator", "La porte s'ouvre."), writer.Line("narrator", "Elle entre."),
             writer.Line("Léa", "Il y a quelqu'un ?"), writer.Line("Inconnu", "Chut.")]
    parts = cast.segments(lines, roles)
    assert parts == [(None, "La porte s'ouvre. Elle entre."), (roles["léa"], "Il y a quelqu'un ?"), (None, "Chut.")]


def test_script_with_dialogue_and_the_old_format():
    script = writer.parse_script({"decision": "accept", "cast": [
        {"name": "Léa", "gender": "f", "voice": "warm"}, {"name": "narrator", "gender": "m", "voice": ""}],
        "scenes": [{"lines": [{"speaker": "Narrator", "text": "Elle se retourne."},
                              {"speaker": "Léa", "text": "  Tu es là ?  "}], "image_prompt": "a door", "sound": ""},
                   {"narration": "Ancien format.", "image_prompt": "x"}]})
    assert script.cast == [{"name": "Léa", "gender": "f", "voice": "warm"}]
    assert script.scenes[0].narration == "Elle se retourne. Tu es là ?"
    assert [(line.speaker, line.text) for line in script.scenes[0].lines] == [
        ("narrator", "Elle se retourne."), ("Léa", "Tu es là ?")]
    assert script.scenes[1].spoken() == [writer.Line("narrator", "Ancien format.")]
    assert "lines" in writer.SCHEMA["properties"]["scenes"]["items"]["required"] and "cast" in writer.SCHEMA["required"]
    assert "in a short line of dialogue in his own voice" in writer.SYSTEM


def test_variant_and_joined_lines_keep_their_length(tmp_path):
    a, b, shifted, joined = (tmp_path / n for n in ("a.mp3", "b.mp3", "c.mp3", "d.mp3"))
    _tone(a, 1.0)
    _tone(b, 1.5, 440)
    voice.shift_pitch(a, shifted, 2)
    assert abs(render.probe_duration(shifted) - 1.0) < 0.1
    voice.join([a, b], joined)
    assert abs(render.probe_duration(joined) - 2.75) < 0.15  # 1 s + 0,25 s de silence + 1,5 s


def _dialogue(monkeypatch, seen):
    """Écriture simulée : le narrateur, puis Léa et Marc qui se répondent."""
    monkeypatch.setattr(job, "providers", lambda db=None: {"text": "anthropic", "image": "demo", "voice": "demo"})

    def fake_claude(request_text, api_key, ui_refusal, max_tokens=16000):
        seen.append(request_text)
        script = writer.write_demo(idea="", language="fr", tier=TIERS["standard"], episode_no=1, genre="romance")
        script.cast = [{"name": "Léa", "gender": "f", "voice": "warm woman"},
                       {"name": "Marc", "gender": "m", "voice": "playful man"}]
        script.scenes[1].lines = [writer.Line("narrator", "Plus tard, Marc sort de la chambre."),
                                  writer.Line("Marc", "Alors, c'était bien ?"),
                                  writer.Line("Léa", "Pas mal du tout.")]
        script.scenes[1].narration = " ".join(line.text for line in script.scenes[1].lines)
        return script

    monkeypatch.setattr(writer, "write_with_claude", fake_claude)


def test_episode_uses_one_voice_per_character(client, monkeypatch):
    monkeypatch.setattr(app_client, "pipeline_ready", lambda db=None: True)
    seen: list[str] = []
    _dialogue(monkeypatch, seen)
    spoken: list[tuple[str, str, str]] = []

    def fake_voice(provider, *, text, voice, genre, tier, out, character="", own=None):
        spoken.append((voice, character, text))
        _tone(out, 1.0)
        return 0.0

    monkeypatch.setattr(job.voice, "generate", fake_voice)
    email = signup(client)
    s = new_session()
    s.scalar(select(User).where(User.email == email)).comp_plan = "essentiel"  # assez de vidéos pour une suite
    s.commit()
    s.close()
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "genre": "romance",
                                           "language": "fr", "kind": "series"}, follow_redirects=False)
    ep_id = int(r.headers["location"].rsplit("/", 1)[1])
    s = new_session()
    try:
        ep = s.get(Episode, ep_id)
        assert ep.status == "done", ep.error
        roles = cast.load(ep.story.voice_cast)
        narrator = ep.story.voice
    finally:
        s.close()
    by_text = {text: (v, character) for v, character, text in spoken}
    assert by_text["Alors, c'était bien ?"] == (roles["marc"].voice, "playful man")
    assert by_text["Pas mal du tout."] == (roles["léa"].voice, "warm woman")
    assert by_text["Plus tard, Marc sort de la chambre."] == (narrator, "")
    assert len({narrator, roles["marc"].voice, roles["léa"].voice}) == 3
    page = client.get(f"/app/episode/{ep_id}").text
    assert "Voix : narrateur" in page and "Léa · " in page and "Marc · " in page

    # La suite rappelle les noms déjà distribués, pour garder les mêmes voix
    client.post(f"/app/episode/{ep_id}/suite", data={"csrf": csrf(client), "choice": "0"})
    cast_line = next(line for line in seen[-1].splitlines() if "Speaking characters already cast" in line)
    assert "Léa (f)" in cast_line and "Marc (m)" in cast_line


def test_one_voice_only_when_switched_off(client, monkeypatch):
    monkeypatch.setattr(app_client, "pipeline_ready", lambda db=None: True)
    _dialogue(monkeypatch, [])
    s = new_session()
    cfg.set_value(s, "dialogue_voices", "off")
    s.commit()
    s.close()
    used: set[str] = set()

    def fake_voice(provider, *, text, voice, genre, tier, out, character="", own=None):
        used.add(voice)
        _tone(out, 1.0)
        return 0.0

    monkeypatch.setattr(job.voice, "generate", fake_voice)
    signup(client)
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "genre": "romance",
                                           "language": "fr"}, follow_redirects=False)
    ep_id = int(r.headers["location"].rsplit("/", 1)[1])
    s = new_session()
    try:
        ep = s.get(Episode, ep_id)
        assert ep.status == "done" and used == {ep.story.voice}
        assert s.scalar(select(Episode.id).where(Episode.id == ep_id))
    finally:
        s.close()
