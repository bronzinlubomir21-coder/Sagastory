"""Limites de fréquence (connexion, inscription, contact).

Avec Redis, la limite vaut pour tous les processus ; sans Redis (développement),
elle vaut pour le processus courant.
"""
from __future__ import annotations

import threading
import time

from .config import get_settings

_lock = threading.Lock()
_memory: dict[str, list[float]] = {}
_redis = None


def _client():
    global _redis
    url = get_settings().redis_url
    if not url:
        return None
    if _redis is None:
        import redis
        _redis = redis.Redis.from_url(url)
    return _redis


def hit(key: str, limit: int, window_s: int) -> bool:
    """Compte une tentative ; renvoie False si la limite est dépassée."""
    r = _client()
    if r is not None:
        try:
            k = f"rl:{key}"
            n = r.incr(k)
            if n == 1:
                r.expire(k, window_s)
            return n <= limit
        except Exception:
            pass  # Redis indisponible : on passe à la mémoire
    now = time.time()
    with _lock:
        stamps = [t for t in _memory.get(key, []) if now - t < window_s]
        stamps.append(now)
        _memory[key] = stamps
        return len(stamps) <= limit


def reset(key: str) -> None:
    r = _client()
    if r is not None:
        try:
            r.delete(f"rl:{key}")
        except Exception:
            pass
    with _lock:
        _memory.pop(key, None)


def clear_all() -> None:
    with _lock:
        _memory.clear()
