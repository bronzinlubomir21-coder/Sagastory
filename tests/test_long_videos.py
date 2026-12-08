"""Vidéos longues : Élite (3 min en 2K), Prestige (6 min en 4K) et Diamant (6 min en 4K, 60 images/s)."""
import json
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image
from sqlalchemy import select

import saga.routes.admin as admin_routes
import saga.routes.app_client as app_client
from saga import scheduler
from saga.db import new_session, utcnow
from saga.models import Episode, PackPurchase, User
from saga.pipeline import images, render, writer
from saga.pipeline.queue import queue_name
from saga.plans import (DEFAULT_CREDIT_PRICES, FORMULES, LONG_FORMULES, TIERS, formule_name, quality_label,
                        scene_count, short_duration)
from saga.services import account, billing, stories
from saga.web import require_admin

from conftest import csrf, signup, user_by_email

IDEA = "Un phare s'allume tout seul chaque nuit sur une île déserte."


def _give(uid, tier, n):
    s = new_session()
    try:
        s.add(PackPurchase(user_id=uid, kind="achat", tier=tier, credits_total=n, credits_used=0,
                           amount_cents=n * DEFAULT_CREDIT_PRICES[tier], expires_at=account.NEVER))
        s.commit()
    finally:
        s.close()


def test_long_formulas_catalogue():
    assert FORMULES[-3:] == LONG_FORMULES == ("elite", "prestige", "diamant")
    assert [DEFAULT_CREDIT_PRICES[t] for t in LONG_FORMULES] == [2000, 3500, 4500]
    assert [formule_name(t) for t in LONG_FORMULES] == ["Élite", "Prestige", "Diamant"]
    assert formule_name("diamant", "en") == "Diamond"
    elite, prestige, diamant = (TIERS[t] for t in LONG_FORMULES)
    assert (elite.max_seconds, prestige.max_seconds, diamant.max_seconds) == (180, 360, 360)
    # 2K et 4K : images et plans animés en 1080p, vidéo finale agrandie au montage
    assert (elite.width, elite.height, elite.frame, elite.fps) == (1440, 2560, (1080, 1920), 30)
    assert (prestige.width, prestige.height, prestige.frame, prestige.fps) == (2160, 3840, (1080, 1920), 30)
    assert (diamant.width, diamant.height, diamant.frame, diamant.fps) == (2160, 3840, (1080, 1920), 60)
    # Vidéos courtes : Standard en 720p, HD et Pro en 2K
    assert [(TIERS[t].width, TIERS[t].height, TIERS[t].fps) for t in ("standard", "hd", "premium")] == [
        (720, 1280, 30), (1440, 2560, 30), (1440, 2560, 30)]
    # La qualité ne baisse jamais quand le prix monte ; jamais de 8K
    pixels = [TIERS[t].width * TIERS[t].height * TIERS[t].fps for t in FORMULES]
    assert pixels == sorted(pixels) and [DEFAULT_CREDIT_PRICES[t] for t in FORMULES] == sorted(DEFAULT_CREDIT_PRICES.values())
    assert max(t.height for t in TIERS.values()) == 3840
    assert all(t.is_long and t.image_quality == "premium" and t.voice_style == "expressive"
               for t in (elite, prestige, diamant))
    assert not any(TIERS[t].is_long for t in ("standard", "hd", "premium"))
    assert (scene_count(elite), scene_count(prestige), scene_count(diamant)) == (45, 90, 90)
    assert [quality_label(t) for t in FORMULES] == ["720p", "2K", "2K premium", "2K", "4K UHD", "4K UHD 60 fps"]
    assert (short_duration(90), short_duration(360)) == ("90 s", "6 min")
    assert all(t in billing.CREDIT_PRODUCT_NAMES for t in FORMULES)


def test_long_formulas_on_the_pages(client, monkeypatch):
    monkeypatch.setattr(billing, "configured", lambda db=None: True)
    page = client.get("/fr/tarifs").text
    assert "Vidéos longues" in page and all(name in page for name in ("Élite", "Prestige", "Diamant"))
    assert "20 €" in page and "35 €" in page and "45 €" in page
    assert "6 minutes par vidéo" in page and "Qualité 4K UHD" in page and "Prête en 1 h environ" in page
    assert "Qualité 2K" in page and "Qualité 4K UHD 60 fps" in page and "Prête en 45 min environ" in page
    assert "60 images par seconde : mouvements plus fluides" in page
    assert "1080p" not in page.replace("TikTok affiche les vidéos en 1080p au plus", "")
    assert "La 2K et la 4K se voient sur YouTube" in page
    home = client.get("/fr/").text
    assert "Vidéos longues" in home and "20 €" in home and "2K, jusqu&#39;à 60 secondes" in home
    en = client.get("/en/tarifs").text
    assert "Long videos" in en and "Diamond" in en and "Up to 6 minutes per video" in en
    assert "60 frames per second: smoother motion" in en and "2K quality" in en
    cgv = client.get("/fr/cgv").text
    assert "HD 8 € (2K" in cgv and "Élite 20 € (2K" in cgv and "Prestige 35 € (4K UHD" in cgv
    assert "Diamant 45 € (4K UHD à 60 images par seconde" in cgv and "2K = 1440 × 2560 pixels" in cgv
    assert "Diamond €45 (4K UHD at 60 frames per second" in client.get("/en/cgv").text
    aide = client.get("/fr/aide").text
    assert "Que sont les vidéos longues" in aide and "45 minutes pour Prestige" in aide

    signup(client)
    shop = client.get("/app/boutique").text
    assert "Vidéos courtes, pour TikTok" in shop and "Vidéos longues, de 3 à 6 minutes" in shop
    assert 'value="diamant" data-price="4500"' in shop and "2K · jusqu&#39;à 60 secondes" in shop
    assert "2K premium · jusqu&#39;à 90 secondes" in shop and "4K UHD 60 fps · jusqu&#39;à 6 minutes" in shop
    # Les crédits des formules longues ne s'affichent que s'il en reste
    assert "Diamant 0" not in client.get("/app/compte").text
    recap = client.get("/app/boutique/recap?tier=diamant&qty=2&mode=unique").text
    assert "90 €" in recap and "Qualité 4K UHD 60 fps" in recap and "6 minutes par vidéo" in recap
    assert "prête en 1 h environ" in recap


def test_video_with_a_long_credit_goes_to_its_own_queue(client, monkeypatch):
    monkeypatch.setattr(app_client, "pipeline_ready", lambda db=None: True)
    queued = []
    monkeypatch.setattr(app_client, "enqueue_episode",
                        lambda eid, priority=False, long=False: queued.append((eid, priority, long)))
    email = signup(client)
    uid = user_by_email(email).id
    _give(uid, "diamant", 1)
    assert "Diamant 1" in client.get("/app").text
    form = client.get("/app/nouvelle").text
    assert "Crédit Diamant · 4K UHD 60 fps, 6 min" in form
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "language": "fr", "use": "diamant"},
                    follow_redirects=False)
    assert r.status_code == 303
    ep_id = int(r.headers["location"].rsplit("/", 1)[1])
    assert queued == [(ep_id, False, True)]
    s = new_session()
    try:
        ep = s.get(Episode, ep_id)
        assert (ep.tier, ep.quota_source, ep.watermark, ep.status, ep.ai_video) == ("diamant", "pack", False, "queued",
                                                                                   False)
        assert account.credits_by_tier(s, s.get(User, uid))["diamant"] == 0
    finally:
        s.close()
    assert "Une vidéo longue prend environ 1 h" in client.get(f"/app/episode/{ep_id}").text


def test_queue_names():
    assert queue_name() == "videos" and queue_name(priority=True) == "priority"
    assert queue_name(long=True) == queue_name(priority=True, long=True) == "long"


def test_admin_long_test_video_never_uses_ai_video(client, monkeypatch):
    email = signup(client)
    s = new_session()
    try:
        boss = s.scalar(select(User).where(User.email == email))
        boss.role = "admin"
        s.commit()
        s.refresh(boss)
        s.expunge(boss)
    finally:
        s.close()
    queued = []
    monkeypatch.setattr(admin_routes, "enqueue_episode",
                        lambda eid, priority=False, long=False: queued.append((eid, long)))
    monkeypatch.setattr(admin_routes.aivideo, "available", lambda db=None: True)
    client.app.dependency_overrides[require_admin] = lambda: boss
    try:
        made = {}
        for tier in ("diamant", "premium"):
            r = client.post("/admin/videos", data={"csrf": csrf(client), "idea": IDEA, "genre": "mystere",
                                                   "language": "fr", "voice": "onyx", "tier": tier,
                                                   "ai_video": "1", "kind": "single"}, follow_redirects=False)
            assert r.status_code == 303
            made[tier] = int(r.headers["location"].rsplit("/", 1)[1])
    finally:
        client.app.dependency_overrides.pop(require_admin, None)
    assert queued == [(made["diamant"], True), (made["premium"], False)]
    s = new_session()
    try:
        assert s.get(Episode, made["diamant"]).ai_video is False
        assert s.get(Episode, made["premium"]).ai_video is True
    finally:
        s.close()


def test_writer_asks_for_a_long_story():
    req = writer.build_request(idea=IDEA, genre="mystere", language="fr", ui_language="fr",
                               tier=TIERS["diamant"], episode_no=1, ending="single")
    assert "Scenes: exactly 90" in req and "Long video (about 6 minutes)" in req and "about 358 seconds" in req
    short = writer.build_request(idea=IDEA, genre="mystere", language="fr", ui_language="fr",
                                 tier=TIERS["premium"], episode_no=1)
    assert "Long video" not in short
    assert writer.token_budget(scene_count(TIERS["premium"])) == 16000
    assert writer.token_budget(scene_count(TIERS["diamant"])) == 31000


def test_writer_streams_with_the_token_budget(app, monkeypatch):
    seen = {}
    data = {"decision": "accept", "refusal_reason": "", "story_title": "Le phare", "episode_title": "La nuit",
            "characters": "", "cast": [],
            "scenes": [{"lines": [{"speaker": "narrator", "text": "Une nuit."}], "image_prompt": "a lighthouse",
                        "sound": ""}],
            "summary": "", "sequels": [], "labels": {}}
    usage = SimpleNamespace(input_tokens=1000, output_tokens=2000, cache_creation_input_tokens=0,
                            cache_read_input_tokens=0)
    resp = SimpleNamespace(usage=usage, stop_reason="end_turn", model="modele-test",
                           content=[SimpleNamespace(type="text", text=json.dumps(data))])

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get_final_message(self):
            return resp

    class Client:
        def __init__(self, **kwargs):
            self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self.stream))

        def stream(self, **kwargs):
            seen.update(kwargs)
            return Stream()

    monkeypatch.setattr(writer.anthropic, "Anthropic", Client)
    script = writer.write_with_claude("demande", "cle-factice", "refus", max_tokens=31000)
    assert seen["max_tokens"] == 31000
    assert script.accepted and script.episode_title == "La nuit" and len(script.scenes) == 1

    class CutOff(Client):
        def stream(self, **kwargs):
            raise httpx.ReadTimeout("coupure")

    monkeypatch.setattr(writer.anthropic, "Anthropic", CutOff)
    with pytest.raises(writer.WriterError):
        writer.write_with_claude("demande", "cle-factice", "refus")


def test_4k_uses_1080p_images_and_clips_then_sharp_4k_subtitles_at_60_fps(app, tmp_path, monkeypatch):
    diamant = TIERS["diamant"]
    out = tmp_path / "img.jpg"
    images.demo_image("mystere", 0, "Une nuit", diamant, out)
    with Image.open(out) as img:
        assert img.size == (1080, 1920)
    sent = {}

    def offline(url, json=None, timeout=None, headers=None):
        sent.update(json)
        raise httpx.ConnectError("hors ligne")

    monkeypatch.setattr(images.httpx, "post", offline)
    with pytest.raises(images.ImageError):
        images.fal_image("a lighthouse", diamant, out, "cle-factice")
    assert sent["image_size"] == {"width": 1088, "height": 1920}  # jamais une image 4K, bien plus chère

    cmds = []
    monkeypatch.setattr(render, "run", lambda cmd, cwd=None: cmds.append(cmd))
    render.render_clip(0, out, 60, diamant, tmp_path)
    vf = cmds[-1][cmds[-1].index("-vf") + 1]
    assert vf.startswith("scale=2160:3840:flags=lanczos,zoompan=") and "s=1080x1920" in vf
    assert ":fps=60," in vf and cmds[-1][cmds[-1].index("-r") + 1] == "60"  # Diamant : 60 images par seconde
    render.render_clip(1, out, 60, TIERS["prestige"], tmp_path)
    assert ":fps=30," in cmds[-1][cmds[-1].index("-vf") + 1] and cmds[-1][cmds[-1].index("-r") + 1] == "30"
    files = (tmp_path / "video.mp4", tmp_path / "voix.wav", tmp_path / "musique.wav", tmp_path / "out.mp4")
    render.final_mux(*files, 10.0, {}, tmp_path, size=(2160, 3840), fps=60)
    graph = cmds[-1][cmds[-1].index("-filter_complex") + 1]
    assert graph.startswith("[0:v]scale=2160:3840:flags=lanczos,ass=subs.ass,")
    assert cmds[-1][cmds[-1].index("-r") + 1] == "60"
    render.final_mux(*files, 10.0, {}, tmp_path)
    assert cmds[-1][cmds[-1].index("-filter_complex") + 1].startswith("[0:v]ass=subs.ass,")
    assert cmds[-1][cmds[-1].index("-r") + 1] == "30"
    # Le minutage se compte en images : deux fois plus à 60 images par seconde, pour la même durée
    timing = render.plan_timing([3.0, 3.0], diamant.max_seconds, diamant.fps)
    slow = render.plan_timing([3.0, 3.0], diamant.max_seconds)
    assert (timing.fps, slow.fps) == (60, 30) and abs(timing.total - slow.total) < 0.05
    assert all(abs(a - 2 * b) <= 1 for a, b in zip(timing.frames, slow.frames))
    assert abs(timing.starts[1] - slow.starts[1]) < 0.05
    scenes = [render.RenderScene(image=out, audio=tmp_path / "a.wav", text="Une phrase.")] * 2
    ass = render.build_ass(scenes=scenes, timing=timing, tier=diamant, genre="mystere", language="fr", labels={},
                           watermark=False, story_title="Le phare", episode_title="", episode_no=0)
    assert "PlayResX: 2160" in ass and "PlayResY: 3840" in ass


def test_long_videos_get_more_time_before_being_stopped(client):
    email = signup(client)
    s = new_session()
    try:
        user = s.get(User, user_by_email(email).id)
        story = stories.new_story(s, user, "mystere", "fr", "onyx", single=True)
        now = utcnow()
        cases = {  # (formule, étape, depuis) : arrêtée par le ménage ?
            ("diamant", "rendering", timedelta(minutes=90)): False,
            ("diamant", "rendering", timedelta(hours=4)): True,
            ("premium", "rendering", timedelta(minutes=90)): True,
            ("prestige", "queued", timedelta(hours=5)): False,
            ("hd", "queued", timedelta(hours=5)): True,
        }
        eps = {}
        for key in cases:
            tier, status, ago = key
            ep = stories.create_episode(s, user, story, IDEA, account.Reservation("pack", tier, False))
            ep.status, ep.created_at = status, now - ago
            ep.started_at = None if status == "queued" else now - ago
            eps[key] = ep
        s.commit()
        scheduler.unstick_jobs(s)
        for key, stopped in cases.items():
            s.refresh(eps[key])
            assert (eps[key].status == "failed") == stopped, key
    finally:
        s.close()


def test_stripe_setup_renames_the_products_whose_quality_changed(app, monkeypatch):
    from saga import settings_store as cfg
    from saga.config import get_settings
    s = new_session()
    try:
        for t in FORMULES:
            cfg.set_value(s, f"stripe_product_{t}", f"prod_{t}")
        cfg.set_value(s, "stripe_webhook_secret", "whsec_factice")
        cfg.set_value(s, "stripe_portal_config", "bpc_factice")
        s.commit()
        cfg.clear_cache()
        names = {f"prod_{t}": billing.CREDIT_PRODUCT_NAMES[t] for t in FORMULES}
        names["prod_hd"] = "SagaStory : vidéo HD (1080p, 60 s)"  # nom d'avant le passage en 2K
        updated = []

        def no_create(params):
            raise AssertionError("aucun produit à créer")

        products = SimpleNamespace(retrieve=lambda pid: SimpleNamespace(id=pid, active=True, name=names[pid]),
                                   update=lambda pid, params: updated.append((pid, params)), create=no_create)
        hook = SimpleNamespace(id="we_1", url=get_settings().base_url.rstrip("/") + "/stripe/webhook")
        fake = SimpleNamespace(v1=SimpleNamespace(
            products=products, webhook_endpoints=SimpleNamespace(list=lambda params: SimpleNamespace(data=[hook]))))
        monkeypatch.setattr(billing, "client", lambda db=None: fake)
        assert billing.setup_stripe(s) == ["nom du produit HD"]
        assert updated == [("prod_hd", {"name": "SagaStory : vidéo HD (2K, 60 s)"})]
        assert billing.CREDIT_PRODUCT_NAMES["diamant"] == "SagaStory : vidéo Diamant (4K UHD 60 fps, 6 min)"
    finally:
        for t in FORMULES:
            cfg.set_value(s, f"stripe_product_{t}", "")
        cfg.set_value(s, "stripe_webhook_secret", "")
        cfg.set_value(s, "stripe_portal_config", "")
        s.commit()
        cfg.clear_cache()
        s.close()
