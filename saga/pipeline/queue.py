"""Mise en file des fabrications.

En production, une file Redis (RQ) et un « worker » séparé ; les clients Pro
passent dans la file prioritaire.
"""
from __future__ import annotations

import logging
import threading

from ..config import get_settings

log = logging.getLogger("saga.queue")
JOB_TIMEOUT = 45 * 60


def enqueue_episode(episode_id: int, priority: bool = False) -> None:
    mode = get_settings().jobs_mode
    if mode == "inline":
        from .job import run_episode
        run_episode(episode_id)
        return
    if mode == "thread":
        from .job import run_episode
        threading.Thread(target=run_episode, args=(episode_id,), daemon=True,
                         name=f"episode-{episode_id}").start()
        return
    import redis
    from rq import Queue
    conn = redis.Redis.from_url(get_settings().redis_url)
    q = Queue("priority" if priority else "videos", connection=conn)
    q.enqueue("saga.pipeline.job.run_episode", episode_id, job_timeout=JOB_TIMEOUT,
              result_ttl=3600, failure_ttl=7 * 24 * 3600)
