"""Vidéo seule ou série, et option « fin » dans les propositions de suite."""
import pytest
from sqlalchemy import func, select

import saga.routes.app_client as app_client
from conftest import csrf, signup
from saga.db import new_session
from saga.models import Episode, Story, User
from saga.pipeline import render, writer
from saga.plans import TIERS
from saga.services import stories

IDEA = "Une horloge de gare se met à reculer chaque soir à minuit."


@pytest.fixture()
def open_service(monkeypatch):
    monkeypatch.setattr(app_client, "pipeline_ready", lambda db=None: True)


@pytest.fixture()
def seen(monkeypatch):
    """Garde ce que le montage reçoit (carton de fin, numéro d'épisode)."""
    calls = []
    original = render.render

    def spy(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(render, "render", spy)
    return calls


def _paid(email):
    s = new_session()
    user = s.scalar(select(User).where(User.email == email))
    user.comp_plan = "essentiel"  # 5 vidéos par mois, 3 gardées
    s.commit()
    s.close()


def _create(client, kind):
    r = client.post("/app/nouvelle", data={"csrf": csrf(client), "idea": IDEA, "genre": "", "language": "fr",
                                           "kind": kind}, follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    return int(r.headers["location"].rsplit("/", 1)[1])


def _episode(ep_id):
    s = new_session()
    ep = s.get(Episode, ep_id)
    s.expunge(ep)
    s.close()
    return ep


def _count(story_id):
    s = new_session()
    n = s.scalar(select(func.count(Episode.id)).where(Episode.story_id == story_id))
    s.close()
    return n


def test_request_for_single_video_and_final_episode():
    tier = TIERS["standard"]
    single = writer.build_request(idea="Un phare", genre="mystere", language="fr", ui_language="fr", tier=tier,
                                  episode_no=1, ending="single")
    assert "single standalone video" in single and "<idea>Un phare</idea>" in single
    final = writer.build_request(idea="une fin heureuse", genre="mystere", language="fr", ui_language="fr",
                                 tier=tier, episode_no=3, summary="Résumé", characters="Léa", previous_title="Avant",
                                 story_title="Le phare", ending="finale")
    assert "Final episode 3" in final and "ends the story" in final
    assert "Author's wish for the ending: <continuation>une fin heureuse</continuation>" in final
    assert "Continuation chosen" not in final
    plain = writer.build_request(idea="", genre="mystere", language="fr", ui_language="fr", tier=tier,
                                 episode_no=2, story_title="T", ending="finale")
    assert "wish" not in plain
    assert "## Endings" in writer.SYSTEM and "the_end" in writer.SCHEMA["properties"]["labels"]["required"]


def test_demo_final_script_has_no_sequels():
    script = writer.write_demo(idea="", language="fr", tier=TIERS["standard"], episode_no=2, genre="mystere",
                               final=True)
    assert script.sequels == [] and script.labels["the_end"] == "Fin"
    assert script.scenes[-1].narration == "Et enfin, tout s'éclaire."
    assert not script.scenes[0].narration.startswith(".")


def test_single_video_is_complete_with_an_ending(client, open_service, seen):
    email = signup(client)
    _paid(email)
    page = client.get("/app/nouvelle").text
    assert "Une vidéo seule" in page and "Une série" in page and "Fabriquer la vidéo" in page
    ep_id = _create(client, "single")
    ep = _episode(ep_id)
    assert ep.status == "done" and ep.final and ep.sequels_json == "[]"
    # Montage : carton « Fin », pas de numéro d'épisode
    assert seen[-1]["labels"]["to_be_continued"] == "Fin" and seen[-1]["episode_no"] == 0
    page = client.get(f"/app/episode/{ep_id}").text
    assert "Fin de l&#39;histoire" in page and "Vidéo seule" in page
    assert "Choisis la suite" not in page and "Écrire la fin" not in page
    # Pas de suite pour une vidéo seule
    client.post(f"/app/episode/{ep_id}/suite", data={"csrf": csrf(client), "choice": "-1", "end": "1"})
    assert _count(ep.story_id) == 1
    assert "Vidéo seule" in client.get("/app").text


def test_series_offers_an_ending_in_every_proposal(client, open_service, seen):
    email = signup(client)
    _paid(email)
    ep_id = _create(client, "series")
    first = _episode(ep_id)
    assert first.status == "done" and not first.final
    assert seen[-1]["labels"]["to_be_continued"] == "À suivre…" and seen[-1]["episode_no"] == 1
    page = client.get(f"/app/episode/{ep_id}").text
    assert "Choisis la suite" in page
    assert page.count("En faire la fin") == 3 and "Écrire la fin" in page and "Une envie pour la fin" in page

    # « Écrire la fin », avec une envie
    r = client.post(f"/app/episode/{ep_id}/suite", data={"csrf": csrf(client), "choice": "-1", "end": "1",
                                                          "wish": "  une   fin heureuse "}, follow_redirects=False)
    assert r.status_code == 303
    last = _episode(int(r.headers["location"].rsplit("/", 1)[1]))
    assert last.final and last.number == 2 and last.prompt == "une fin heureuse" and last.status == "done"
    assert last.sequels_json == "[]" and seen[-1]["labels"]["to_be_continued"] == "Fin"
    page = client.get(f"/app/episode/{last.id}").text
    assert "Fin de l&#39;histoire" in page and "épisode final" in page and "Choisis la suite" not in page
    # Histoire terminée : plus de suite, même depuis l'épisode 1
    client.post(f"/app/episode/{ep_id}/suite", data={"csrf": csrf(client), "choice": "0"})
    assert _count(first.story_id) == 2
    s = new_session()
    assert stories.finished(s.get(Story, first.story_id))
    s.close()
    assert "terminée" in client.get("/app").text


def test_a_proposal_can_become_the_ending(client, open_service):
    email = signup(client)
    _paid(email)
    ep_id = _create(client, "series")
    proposals = stories.sequels(_episode(ep_id))
    r = client.post(f"/app/episode/{ep_id}/suite", data={"csrf": csrf(client), "choice": "1", "end": "1"},
                    follow_redirects=False)
    last = _episode(int(r.headers["location"].rsplit("/", 1)[1]))
    assert last.final and last.prompt == f"{proposals[1]['title']} — {proposals[1]['pitch']}"
    # Une fin sans proposition ni envie reste possible ; un mauvais numéro est refusé
    other = _create(client, "series")
    client.post(f"/app/episode/{other}/suite", data={"csrf": csrf(client), "choice": "7", "end": "1"})
    assert _count(_episode(other).story_id) == 1


def test_title_card_without_episode_number():
    from saga.pipeline.render import build_ass, plan_timing
    timing = plan_timing([2.0, 2.0], 30)
    scenes = [render.RenderScene(None, None, "Une phrase.", None), render.RenderScene(None, None, "Une autre.", None)]
    ass = build_ass(scenes=scenes, timing=timing, tier=TIERS["standard"], genre="mystere", language="fr",
                    labels={"to_be_continued": "Fin"}, watermark=False, story_title="Le phare",
                    episode_title="", episode_no=0)
    assert "#0" not in ass and "Le phare" in ass and "Fin" in ass
