"""Vraie vidéo IA : chaque scène est filmée à partir du texte, sans aucune image."""
import subprocess
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

import saga.routes.app_client as app_client
from conftest import csrf, signup, user_by_email
from saga import settings_store as cfg
from saga.db import new_session
from saga.models import CostEntry, Episode
from saga.pipeline import aivideo, images
from saga.plans import TIERS

IDEA = "Deux amis cherchent un trésor caché dans une forêt enchantée."


def _set(**values):
    s = new_session()
    try:
        for key, value in values.items():
            cfg.set_value(s, key, value)
        s.commit()
    finally:
        s.close()


@pytest.fixture()
def ai_on(monkeypatch):
    monkeypatch.setattr(app_client, "pipeline_ready", lambda db=None: True)
    _set(fal_api_key="cle-fal-de-test", ai_video_mode="all")
    yield
    _set(fal_api_key="", ai_video_mode="admin")


def _fake_clip(prompt, out: Path, shot):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"testsrc=size=576x1024:rate=25:duration={shot.seconds}", "-pix_fmt", "yuv420p", str(out)],
                   check=True)
    return shot.seconds * shot.price_per_second


def _no_image(*args, **kwargs):
    raise AssertionError("aucune image ne doit être fabriquée en vidéo IA")


def test_prompt_is_cartoon_with_moving_characters():
    p = aivideo.build_prompt("Two friends dig under an old oak", "Lea, red scarf; Tom, green cap", "cartoon3d")
    assert "3D animated cartoon" in p and "Two friends dig" in p and "Lea, red scarf" in p
    assert "walk" in p and "gesture" in p and "never a still image" in p
    assert "2D cartoon" in aivideo.build_prompt("x", "", "cartoon2d")
    assert len(aivideo.build_prompt("a" * 9000, "b" * 9000, "cartoon3d")) <= 5000


def test_scene_count_and_estimate(app):
    assert aivideo.scene_count(TIERS["standard"]) == 5
    assert aivideo.estimate_usd(TIERS["standard"]) == pytest.approx(5 * 6 * 0.06)


class _Resp:
    def __init__(self, status, data=None, content=b""):
        self.status_code, self._data, self.content, self.text = status, data or {}, content, "x"

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=None, response=None)


def test_generate_sends_text_only_and_retries_once(monkeypatch, tmp_path):
    monkeypatch.setattr(aivideo, "POLL_EVERY", 0)
    monkeypatch.setattr(aivideo.time, "sleep", lambda s: None)
    posts = []

    def fake_post(url, json, headers, timeout):
        posts.append((url, json, headers))
        if len(posts) == 1:
            return _Resp(500)  # panne passagère : un second essai
        return _Resp(200, {"status_url": "https://queue.fal.run/s", "response_url": "https://queue.fal.run/r"})

    def fake_get(url, headers=None, timeout=None):
        if url.endswith("/s"):
            return _Resp(200, {"status": "COMPLETED"})
        if url.endswith("/r"):
            return _Resp(200, {"video": {"url": "https://v3b.fal.media/files/clip.mp4"}})
        return _Resp(200, content=b"0" * 5000)

    monkeypatch.setattr(aivideo.httpx, "post", fake_post)
    monkeypatch.setattr(aivideo.httpx, "get", fake_get)
    shot = aivideo.Shot(api_key="k", model="fal-ai/ltx-2.3/text-to-video/fast", seconds=6, price_per_second=0.05)
    usd = aivideo.generate("un plan", tmp_path / "a.mp4", shot)
    assert usd == pytest.approx(0.3) and (tmp_path / "a.mp4").stat().st_size == 5000
    assert len(posts) == 2
    url, payload, headers = posts[-1]
    assert url == "https://queue.fal.run/fal-ai/ltx-2.3/text-to-video/fast"
    assert "image_url" not in payload and payload["aspect_ratio"] == "9:16" and payload["duration"] == 6
    assert payload["generate_audio"] is False and headers["Authorization"] == "Key k"


def test_refused_key_is_not_retried(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(aivideo.httpx, "post", lambda *a, **k: calls.append(1) or _Resp(401))
    shot = aivideo.Shot(api_key="k", model="m", seconds=6, price_per_second=0.05)
    with pytest.raises(aivideo.VideoError, match="Clé fal.ai refusée"):
        aivideo.generate("un plan", tmp_path / "a.mp4", shot)
    assert len(calls) == 1


def test_unexpected_host_is_refused():
    with pytest.raises(aivideo.VideoError):
        aivideo._fal_url("https://exemple.com/video.mp4")


def test_ai_episode_is_filmed_without_any_image(client, ai_on, monkeypatch):
    monkeypatch.setattr(aivideo, "generate", _fake_clip)
    monkeypatch.setattr(images, "generate", _no_image)
    email = signup(client)
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "genre": "", "language": "fr"},
                    follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    ep_id = int(r.headers["location"].rsplit("/", 1)[1])
    s = new_session()
    try:
        ep = s.get(Episode, ep_id)
        assert ep.ai_video and ep.status == "done", ep.error
        assert ep.thumb_path and ep.duration_s > 5
        kinds = {c.kind for c in s.scalars(select(CostEntry).where(CostEntry.episode_id == ep_id))}
        assert "video" in kinds and "image" not in kinds
    finally:
        s.close()
    v = client.get(f"/app/video/{ep_id}.mp4", headers={"Range": "bytes=0-99"})
    assert v.status_code == 206
    assert user_by_email(email).id


def test_failed_shot_fails_the_episode_and_refunds(client, ai_on, monkeypatch):
    def broken(prompt, out, shot):
        raise aivideo.VideoError("Clé fal.ai refusée (ou crédit fal épuisé) : vérifie ton compte fal.", retryable=False)

    monkeypatch.setattr(aivideo, "generate", broken)
    monkeypatch.setattr(images, "generate", _no_image)
    signup(client)
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "genre": "", "language": "fr"},
                    follow_redirects=False)
    ep_id = int(r.headers["location"].rsplit("/", 1)[1])
    s = new_session()
    try:
        ep = s.get(Episode, ep_id)
        assert ep.status == "failed" and "fal" in ep.error
        assert not ep.counted  # rendue au quota
    finally:
        s.close()
    state = client.get(f"/app/episode/{ep_id}/etat").json()
    assert state["status"] == "failed"


def test_filming_label(client):
    ep = Episode(status="images", ai_video=True)
    assert app_client._stage(ep) == "filming"
    assert app_client._stage(Episode(status="images", ai_video=None)) == "images"
