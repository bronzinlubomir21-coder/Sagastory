"""Illustrations des scènes : OpenAI, fal.ai (FLUX) ou démonstration locale."""
from __future__ import annotations

import base64
import io
import textwrap
from pathlib import Path
from urllib.parse import urlparse

import httpx
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .. import settings_store as cfg
from ..plans import Tier

STYLE = {
    "mystere": "cinematic illustrated film still, moody noir lighting, deep shadows, rich teal and amber tones, subtle film grain",
    "horreur": "dark atmospheric cinematic illustration, eerie fog, cold desaturated palette, suspenseful framing, no blood, no gore",
    "romance": "warm cinematic illustration, golden hour light, soft glow, gentle pastel palette, intimate framing",
}
SAFE_SUFFIX = ("vertical 9:16 composition, highly detailed, no text, no letters, no captions, "
               "no logo, no watermark, all characters are adults, no nudity")
DEMO_COLORS = {"mystere": ((18, 32, 47), (176, 120, 52)), "horreur": ((10, 10, 14), (90, 20, 30)),
               "romance": ((60, 22, 52), (240, 150, 120))}
ALLOWED_FAL_HOSTS = (".fal.media", ".fal.run", ".fal.ai")


class ImageError(Exception):
    """Échec d'une image. retryable : panne passagère qui mérite un second essai."""

    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def full_prompt(genre: str, scene_prompt: str, characters: str) -> str:
    parts = [STYLE.get(genre, STYLE["mystere"]), scene_prompt]
    if characters:
        parts.append(f"Characters: {characters}")
    parts.append(SAFE_SUFFIX)
    return ". ".join(p.strip().rstrip(".") for p in parts if p)


def fit_cover(img: Image.Image, width: int, height: int) -> Image.Image:
    """Recadre au centre puis redimensionne au format vertical exact."""
    img = img.convert("RGB")
    src_ratio = img.width / img.height
    dst_ratio = width / height
    if src_ratio > dst_ratio:
        new_w = int(img.height * dst_ratio)
        left = (img.width - new_w) // 2
        img = img.crop((left, 0, left + new_w, img.height))
    else:
        new_h = int(img.width / dst_ratio)
        top = (img.height - new_h) // 2
        img = img.crop((0, top, img.width, top + new_h))
    return img.resize((width, height), Image.LANCZOS)


def _font(size: int):
    for name in ("DejaVuSans-Bold.ttf", "NotoSans-Bold.ttf", "LiberationSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def demo_image(genre: str, index: int, caption: str, tier: Tier, out: Path) -> float:
    w, h = tier.frame
    top, bottom = DEMO_COLORS.get(genre, DEMO_COLORS["mystere"])
    img = Image.new("RGB", (w, h), top)
    draw = ImageDraw.Draw(img)
    for y in range(h):
        t = y / h
        draw.line([(0, y), (w, y)], fill=tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)))
    # quelques formes douces pour donner du relief au mouvement de caméra
    for k in range(5):
        r = int(w * (0.12 + 0.05 * ((index + k) % 4)))
        cx = int(w * ((k * 0.23 + index * 0.17) % 1))
        cy = int(h * ((k * 0.31 + index * 0.11) % 1))
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=tuple(min(255, c + 40) for c in bottom))
    img = img.filter(ImageFilter.GaussianBlur(radius=w // 40))
    draw = ImageDraw.Draw(img)
    big = _font(int(w * 0.16))
    draw.text((w * 0.08, h * 0.12), f"{index + 1:02d}", font=big, fill=(255, 255, 255))
    small = _font(int(w * 0.045))
    text = "\n".join(textwrap.wrap(caption, width=26)[:6])
    draw.multiline_text((w * 0.08, h * 0.32), text, font=small, fill=(240, 236, 226), spacing=8)
    draw.text((w * 0.08, h * 0.9), "DEMO", font=small, fill=(255, 255, 255))
    img.save(out, "JPEG", quality=90)
    return 0.0


def openai_image(prompt: str, tier: Tier, out: Path, api_key: str) -> float:
    premium = tier.image_quality == "premium"
    model = cfg.get("image_model_premium" if premium else "image_model_standard")
    quality = cfg.get("image_quality_premium" if premium else "image_quality_standard")
    payload = {"model": model, "prompt": prompt[:3900], "size": "1024x1536", "quality": quality,
               "n": 1, "output_format": "jpeg"}
    try:
        r = httpx.post("https://api.openai.com/v1/images/generations", json=payload, timeout=180,
                       headers={"Authorization": f"Bearer {api_key}"})
    except httpx.HTTPError as exc:
        raise ImageError("OpenAI images injoignable", retryable=True) from exc
    if r.status_code == 401:
        raise ImageError("Clé OpenAI invalide : vérifie-la dans Réglages.")
    if r.status_code == 400 and "safety" in r.text.lower():
        raise ImageError("safety")
    if r.status_code >= 400:
        raise ImageError(f"Erreur OpenAI images ({r.status_code}) : {r.text[:200]}",
                         retryable=r.status_code == 429 or r.status_code >= 500)
    data = r.json()["data"][0]
    raw = base64.b64decode(data["b64_json"])
    fit_cover(Image.open(io.BytesIO(raw)), *tier.frame).save(out, "JPEG", quality=92)
    return cfg.get_float("price_image_premium" if premium else "price_image_standard")


def fal_image(prompt: str, tier: Tier, out: Path, api_key: str) -> float:
    premium = tier.image_quality == "premium"
    model = cfg.get("fal_model_premium" if premium else "fal_model_standard")
    # Au plus 1080 × 1920 : la 4K est agrandie au montage (une image plus grande coûterait bien plus cher)
    width = (tier.frame[0] + 15) // 16 * 16
    height = (tier.frame[1] + 15) // 16 * 16
    payload = {"prompt": prompt[:3900], "image_size": {"width": width, "height": height},
               "num_images": 1, "enable_safety_checker": True, "output_format": "jpeg"}
    try:
        r = httpx.post(f"https://fal.run/{model}", json=payload, timeout=180,
                       headers={"Authorization": f"Key {api_key}"})
    except httpx.HTTPError as exc:
        raise ImageError("fal.ai injoignable", retryable=True) from exc
    if r.status_code in (401, 403):
        raise ImageError("Clé fal.ai invalide : vérifie-la dans Réglages.")
    if r.status_code >= 400:
        raise ImageError(f"Erreur fal.ai ({r.status_code}) : {r.text[:200]}",
                         retryable=r.status_code == 429 or r.status_code >= 500)
    data = r.json()
    if any(data.get("has_nsfw_concepts") or []):
        raise ImageError("safety")
    url = data["images"][0]["url"]
    host = urlparse(url).hostname or ""
    if urlparse(url).scheme != "https" or not host.endswith(ALLOWED_FAL_HOSTS):
        raise ImageError("Adresse d'image inattendue")
    try:
        img = httpx.get(url, timeout=60)
        img.raise_for_status()
    except httpx.HTTPError as exc:
        raise ImageError("Téléchargement de l'image fal.ai impossible", retryable=True) from exc
    fit_cover(Image.open(io.BytesIO(img.content)), *tier.frame).save(out, "JPEG", quality=92)
    return cfg.get_float("price_image_premium" if premium else "price_image_standard")


def generate(provider: str, *, genre: str, index: int, scene_prompt: str, characters: str,
             tier: Tier, out: Path) -> float:
    """Fabrique une image et renvoie son coût estimé en dollars."""
    if provider == "demo":
        return demo_image(genre, index, scene_prompt.split(":", 1)[-1].strip(), tier, out)
    prompt = full_prompt(genre, scene_prompt, characters)
    if provider == "fal":
        key = cfg.get("fal_api_key")
        if not key:
            raise ImageError("Clé fal.ai manquante : ajoute-la dans Réglages.")
        return fal_image(prompt, tier, out, key)
    key = cfg.get("openai_api_key")
    if not key:
        raise ImageError("Clé OpenAI manquante : ajoute-la dans Réglages.")
    return openai_image(prompt, tier, out, key)
