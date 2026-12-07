"""Appel d'un modèle fal.ai par sa file d'attente : envoi, attente du résultat, téléchargement.

Utilisé pour les bruitages (et la voix du client). Les adresses renvoyées par fal sont
vérifiées : seuls les domaines de fal sont suivis.
"""
from __future__ import annotations

import time
from urllib.parse import urlparse

import httpx

from .images import ALLOWED_FAL_HOSTS

QUEUE = "https://queue.fal.run"
POLL_EVERY = 2.0


class FalError(Exception):
    """Échec d'un appel fal. retryable : panne passagère ; status : code HTTP s'il y en a un."""

    def __init__(self, message: str, retryable: bool = True, status: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status


def fal_url(url: str) -> str:
    parsed = urlparse(url or "")
    if parsed.scheme != "https" or not (parsed.hostname or "").endswith(ALLOWED_FAL_HOSTS):
        raise FalError("Adresse inattendue renvoyée par fal.ai", retryable=False)
    return url


def run(model: str, payload: dict, api_key: str, max_wait: float = 180) -> dict:
    """Envoie la demande, attend la fin, renvoie le résultat (JSON)."""
    headers = {"Authorization": f"Key {api_key}"}
    try:
        r = httpx.post(f"{QUEUE}/{model.strip().strip('/')}", json=payload, headers=headers, timeout=60)
    except httpx.HTTPError as exc:
        raise FalError("fal.ai injoignable") from exc
    if r.status_code in (401, 403):
        raise FalError("Clé fal.ai refusée (ou crédit fal épuisé).", retryable=False, status=r.status_code)
    if r.status_code >= 400:
        raise FalError(f"fal.ai a refusé la demande ({r.status_code}) : {r.text[:200]}",
                       retryable=r.status_code == 429 or r.status_code >= 500, status=r.status_code)
    job = r.json()
    status_url = fal_url(job.get("status_url", ""))
    response_url = fal_url(job.get("response_url", ""))
    waited = 0.0
    while True:
        time.sleep(POLL_EVERY)
        waited += POLL_EVERY
        try:
            s = httpx.get(status_url, headers=headers, timeout=30)
        except httpx.HTTPError:
            s = None
        if s is not None and s.status_code < 400 and s.json().get("status") == "COMPLETED":
            break
        if waited > max_wait:
            raise FalError("fal.ai n'a pas répondu à temps")
    try:
        res = httpx.get(response_url, headers=headers, timeout=60)
    except httpx.HTTPError as exc:
        raise FalError("Résultat fal.ai illisible") from exc
    if res.status_code >= 400:
        # Refus du filtre de sécurité ou entrée invalide : inutile de réessayer
        raise FalError(f"Demande refusée par fal.ai ({res.status_code}) : {res.text[:200]}",
                       retryable=res.status_code >= 500, status=res.status_code)
    return res.json() or {}


def download(url: str, min_bytes: int = 500) -> bytes:
    try:
        r = httpx.get(fal_url(url), timeout=120)
        r.raise_for_status()
    except httpx.HTTPError as exc:
        raise FalError("Téléchargement du fichier fal.ai impossible") from exc
    if len(r.content) < min_bytes:
        raise FalError("Fichier vide renvoyé par fal.ai", retryable=False)
    return r.content
