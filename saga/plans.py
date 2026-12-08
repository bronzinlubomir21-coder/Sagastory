"""Formules de la boutique, forfait gratuit, forfaits offerts et niveaux de qualité."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Tier:
    key: str
    width: int
    height: int
    max_seconds: int
    images_per_minute: int
    image_quality: str  # standard | premium : modèle d'image utilisé
    voice_style: str    # standard | expressive


TIERS: dict[str, Tier] = {
    # 720p, 30 s max, 1 image toutes les 5 s
    "standard": Tier("standard", 720, 1280, 30, 12, "standard", "standard"),
    # 1080p, 60 s max, 10 images par minute
    "hd": Tier("hd", 1080, 1920, 60, 10, "standard", "standard"),
    # 1080p premium : images haut de gamme, deux fois plus d'images, voix expressives
    "premium": Tier("premium", 1080, 1920, 90, 20, "premium", "expressive"),
}
TIER_RANK = {"standard": 0, "hd": 1, "premium": 2}


@dataclass(frozen=True)
class Plan:
    key: str
    price_cents: int
    monthly_videos: int | None  # None = sans limite (admin)
    stored_videos: int | None   # None = sans limite (admin)
    tier: str
    watermark: bool
    voice_choice: bool
    priority: bool
    rank: int


PLANS: dict[str, Plan] = {
    "free": Plan("free", 0, 1, 1, "standard", True, False, False, 0),
    "essentiel": Plan("essentiel", 499, 5, 3, "standard", True, False, False, 1),
    "createur": Plan("createur", 4499, 15, 10, "hd", False, True, False, 2),
    "pro": Plan("pro", 4999, 30, 50, "premium", False, True, True, 3),
    "admin": Plan("admin", 0, None, None, "premium", False, True, True, 9),
}
PAID_PLANS = ("essentiel", "createur", "pro")

PLAN_NAMES = {
    "fr": {"free": "Gratuit", "essentiel": "Essentiel", "createur": "Créateur", "pro": "Pro", "admin": "Admin"},
    "en": {"free": "Free", "essentiel": "Essential", "createur": "Creator", "pro": "Pro", "admin": "Admin"},
}


@dataclass(frozen=True)
class Pack:
    key: str
    price_cents: int
    credits: int
    tier: str
    valid_months: int


# Anciens packs (plus vendus) : ceux déjà achetés restent utilisables jusqu'à leur date.
PACKS: dict[str, Pack] = {
    "pack_hd": Pack("pack_hd", 999, 5, "hd", 12),
    "pack_premium": Pack("pack_premium", 1499, 5, "premium", 12),
}

# --- Boutique : crédits vidéo --------------------------------------------------------
# Le client choisit une formule, un nombre de vidéos, puis un achat unique ou un
# abonnement (chaque jour, semaine ou mois). Chaque crédit fabrique une vidéo de
# sa formule, sans filigrane ; les crédits n'expirent pas, même après l'arrêt de
# l'abonnement. Les clés des formules sont celles des niveaux de qualité (TIERS).
FORMULES = ("standard", "hd", "premium")
FORMULE_NAMES = {
    "fr": {"standard": "Standard", "hd": "HD", "premium": "Pro"},
    "en": {"standard": "Standard", "hd": "HD", "premium": "Pro"},
}
# Prix d'une vidéo, en centimes TTC (modifiables dans l'admin, Réglages ▸ Boutique)
DEFAULT_CREDIT_PRICES = {"standard": 600, "hd": 800, "premium": 900}
INTERVALS = ("day", "week", "month")
MAX_CREDITS_PER_ORDER = 100
# Vidéos gardées dans l'espace d'un client qui a déjà payé des vidéos
PAID_STORAGE = 50
# Ancien nom de forfait -> formule équivalente (codes promo créés avant la boutique)
PLAN_TO_FORMULE = {"essentiel": "standard", "createur": "hd", "pro": "premium"}

# Après l'arrêt d'un abonnement (ou d'une gratuité partenaire), les vidéos en
# trop restent ce nombre de jours avant d'être effacées.
GRACE_DAYS = 30
# En Gratuit, chaque vidéo est effacée après ce nombre de jours.
FREE_RETENTION_DAYS = 7

GENRES = ("mystere", "horreur", "romance")
GENRE_NAMES = {
    "fr": {"mystere": "Mystère", "horreur": "Horreur", "romance": "Romance"},
    "en": {"mystere": "Mystery", "horreur": "Horror", "romance": "Romance"},
}

# Langues proposées pour les histoires (l'IA écrit et la voix parle dans ces langues).
STORY_LANGUAGES = {
    "fr": "Français", "en": "English", "es": "Español", "de": "Deutsch", "it": "Italiano",
    "pt": "Português", "nl": "Nederlands", "pl": "Polski", "ro": "Română", "sv": "Svenska",
    "da": "Dansk", "no": "Norsk", "fi": "Suomi", "cs": "Čeština", "sk": "Slovenčina",
    "hu": "Magyar", "el": "Ελληνικά", "tr": "Türkçe", "ru": "Русский", "uk": "Українська",
    "ar": "العربية", "he": "עברית", "fa": "فارسی", "hi": "हिन्दी", "bn": "বাংলা",
    "ur": "اردو", "id": "Bahasa Indonesia", "ms": "Bahasa Melayu", "vi": "Tiếng Việt",
    "th": "ไทย", "tl": "Filipino", "sw": "Kiswahili", "ja": "日本語", "ko": "한국어",
    "zh": "中文", "ca": "Català", "hr": "Hrvatski", "sr": "Српски", "bg": "Български",
    "lt": "Lietuvių", "lv": "Latviešu", "et": "Eesti", "sl": "Slovenščina", "is": "Íslenska",
    "ta": "தமிழ்", "te": "తెలుగు", "mr": "मराठी", "af": "Afrikaans",
}

# Voix proposées (fournisseur OpenAI). Le choix est ouvert à partir du Créateur.
VOICES = ("alloy", "ash", "ballad", "coral", "echo", "fable", "nova", "onyx", "sage", "shimmer", "verse")
DEFAULT_VOICE = {"mystere": "onyx", "horreur": "ash", "romance": "coral"}
# Voix : f = femme, m = homme, x = neutre ; avec un mot sur le timbre (affichés dans le choix de la voix)
VOICE_INFO = {
    "alloy": ("x", "posée"), "ash": ("m", "claire et assurée"), "ballad": ("m", "douce"),
    "coral": ("f", "chaleureuse"), "echo": ("m", "calme"), "fable": ("m", "conteur expressif"),
    "nova": ("f", "jeune et dynamique"), "onyx": ("m", "grave et profonde"), "sage": ("f", "calme et posée"),
    "shimmer": ("f", "douce et lumineuse"), "verse": ("m", "expressive"),
}
VOICE_GENDER = {"f": "Femme", "m": "Homme", "x": "Voix neutre"}
# Phrase d'essai des extraits de voix, dans la langue de l'histoire (anglais pour les autres langues)
VOICE_SAMPLE = {
    "fr": "Bonjour, je suis {name}. Écoute bien… Cette nuit-là, le phare s'est allumé tout seul, et personne n'a jamais su pourquoi.",
    "en": "Hello, I'm {name}. Listen closely… That night, the lighthouse lit up on its own, and no one ever found out why.",
    "es": "Hola, soy {name}. Escucha bien… Esa noche, el faro se encendió solo, y nadie supo nunca por qué.",
    "de": "Hallo, ich bin {name}. Hör gut zu… In jener Nacht ging der Leuchtturm von selbst an, und niemand hat je erfahren, warum.",
    "it": "Ciao, sono {name}. Ascolta bene… Quella notte il faro si accese da solo, e nessuno seppe mai perché.",
    "pt": "Olá, eu sou {name}. Escuta bem… Naquela noite, o farol acendeu-se sozinho, e ninguém soube porquê.",
}


def plan_name(key: str, lang: str) -> str:
    return PLAN_NAMES.get(lang, PLAN_NAMES["en"]).get(key, key)


def formule_name(key: str, lang: str = "fr") -> str:
    return FORMULE_NAMES.get(lang, FORMULE_NAMES["en"]).get(key, key)


def genre_name(key: str, lang: str) -> str:
    return GENRE_NAMES.get(lang, GENRE_NAMES["en"]).get(key, key)


def best_tier(*tiers: str) -> str:
    return max(tiers, key=lambda t: TIER_RANK[t])


def scene_count(tier: Tier) -> int:
    return max(3, round(tier.max_seconds / 60 * tier.images_per_minute))
