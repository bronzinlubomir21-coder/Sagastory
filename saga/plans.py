"""Formules de la boutique, forfait gratuit, forfaits offerts et niveaux de qualité."""
from __future__ import annotations

from dataclasses import dataclass


# Les images et les plans animés sont faits au plus en 1080 × 1920 : les vidéos 2K et 4K
# sont agrandies au montage final (les sous-titres, eux, sont écrits directement à la taille finale).
# La 8K n'est pas proposée : 4,5 Go de mémoire pour la fabriquer, 2 Go par vidéo de 6 minutes,
# et beaucoup de téléphones ne savent pas la lire.
FRAME_MAX = (1080, 1920)
# À partir de cette durée, une vidéo est « longue » : elle passe dans sa propre file.
LONG_SECONDS = 120


@dataclass(frozen=True)
class Tier:
    key: str
    width: int
    height: int
    max_seconds: int
    images_per_minute: int
    image_quality: str  # standard | premium : modèle d'image utilisé
    voice_style: str    # standard | expressive
    fps: int = 30       # images par seconde de la vidéo

    @property
    def is_long(self) -> bool:
        return self.max_seconds >= LONG_SECONDS

    @property
    def frame(self) -> tuple[int, int]:
        """Taille des images et des plans animés (la vidéo finale fait width × height)."""
        return min(self.width, FRAME_MAX[0]), min(self.height, FRAME_MAX[1])


TIERS: dict[str, Tier] = {
    # 720p, 30 s max, 1 image toutes les 5 s
    "standard": Tier("standard", 720, 1280, 30, 12, "standard", "standard"),
    # 2K (1440 × 2560), 60 s max, 10 images par minute
    "hd": Tier("hd", 1440, 2560, 60, 10, "standard", "standard"),
    # 2K premium : images haut de gamme, deux fois plus d'images, voix expressives
    "premium": Tier("premium", 1440, 2560, 90, 20, "premium", "expressive"),
    # Vidéos longues : images haut de gamme (une toutes les 4 s), voix expressives
    "elite": Tier("elite", 1440, 2560, 180, 15, "premium", "expressive"),        # 3 min, 2K
    "prestige": Tier("prestige", 2160, 3840, 360, 15, "premium", "expressive"),  # 6 min, 4K UHD
    "diamant": Tier("diamant", 2160, 3840, 360, 15, "premium", "expressive", 60),  # 6 min, 4K UHD 60 i/s
}
TIER_RANK = {"standard": 0, "hd": 1, "premium": 2, "elite": 3, "prestige": 4, "diamant": 5}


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
FORMULES = ("standard", "hd", "premium", "elite", "prestige", "diamant")
# Vidéos courtes (TikTok) et vidéos longues (3 à 6 minutes)
SHORT_FORMULES = ("standard", "hd", "premium")
LONG_FORMULES = ("elite", "prestige", "diamant")
FORMULE_NAMES = {
    "fr": {"standard": "Standard", "hd": "HD", "premium": "Pro",
           "elite": "Élite", "prestige": "Prestige", "diamant": "Diamant"},
    "en": {"standard": "Standard", "hd": "HD", "premium": "Pro",
           "elite": "Elite", "prestige": "Prestige", "diamant": "Diamond"},
}
# Prix d'une vidéo, en centimes TTC (modifiables dans l'admin, Réglages ▸ Boutique)
DEFAULT_CREDIT_PRICES = {"standard": 600, "hd": 800, "premium": 900,
                         "elite": 2000, "prestige": 3500, "diamant": 4500}
# Qualité d'image affichée pour chaque formule
QUALITY = {"standard": "720p", "hd": "2K", "premium": "2K premium",
           "elite": "2K", "prestige": "4K UHD", "diamant": "4K UHD 60 fps"}
# Temps de fabrication annoncé pour une vidéo longue (le même dans toutes les langues)
READY_TIME = {"elite": "15 min", "prestige": "45 min", "diamant": "1 h"}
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


def quality_label(key: str) -> str:
    return QUALITY.get(key, "1080p")


def ready_time(key: str) -> str:
    return READY_TIME.get(key, "5 min")


def short_duration(seconds: int) -> str:
    """Durée courte, la même dans toutes les langues : « 90 s » ou « 6 min »."""
    if seconds >= LONG_SECONDS and seconds % 60 == 0:
        return f"{seconds // 60} min"
    return f"{seconds} s"


def genre_name(key: str, lang: str) -> str:
    return GENRE_NAMES.get(lang, GENRE_NAMES["en"]).get(key, key)


def best_tier(*tiers: str) -> str:
    return max(tiers, key=lambda t: TIER_RANK[t])


def scene_count(tier: Tier) -> int:
    return max(3, round(tier.max_seconds / 60 * tier.images_per_minute))
