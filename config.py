"""Configuration centrale, gestion des variables d'environnement et authentification admin."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import quote, urlparse

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
STATIC_DIR = BASE_DIR / "static"
UPLOADS_DIR = STATIC_DIR / "uploads"
TEMPLATES_DIR = BASE_DIR / "templates"


def _load_dotenv(env_path: Path) -> None:
    """Charge un fichier .env local sans dépendance externe."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv(BASE_DIR / ".env")

DATABASE_PATH = Path(os.environ.get("DATABASE_PATH", str(DATA_DIR / "anemrabat.db")))
FINANCE_RECEIPTS_DIR = Path(
    os.environ.get("FINANCE_RECEIPTS_DIR", str(DATA_DIR / "finance_receipts"))
)
_DEFAULT_DEV_SECRET_KEY = "anem-rabat-dev-secret-change-in-production-9f4e2a"
SECRET_KEY = os.environ.get("SECRET_KEY") or _DEFAULT_DEV_SECRET_KEY
IS_DEFAULT_SECRET_KEY = SECRET_KEY == _DEFAULT_DEV_SECRET_KEY
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
SITE_URL = os.environ.get("SITE_URL", "http://localhost:8000").rstrip("/")
HTTPS_ONLY = os.environ.get("HTTPS_ONLY", "false").lower() in ("1", "true", "yes")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


# Expiration automatique des sessions Admin & Trésorerie après inactivité (2 h par défaut)
SESSION_IDLE_TIMEOUT_SECONDS = _env_int("SESSION_IDLE_TIMEOUT_SECONDS", 2 * 60 * 60, minimum=60)

# Passerelle WhatsApp Baileys locale (127.0.0.1 uniquement, desactivee par defaut)
WA_ENABLED = os.environ.get("WA_ENABLED", "false").strip().lower() in ("1", "true", "yes")
WA_GATEWAY_URL = os.environ.get("WA_GATEWAY_URL", "http://127.0.0.1:3015").strip().rstrip("/")
WA_API_KEY = os.environ.get("WA_API_KEY", "").strip()
WA_TIMEOUT_SEC = _env_float("WA_TIMEOUT_SEC", 10.0, minimum=1.0)
WA_MIN_DELAY_SEC = _env_float("WA_MIN_DELAY_SEC", 5.0, minimum=0.0)
WA_MAX_DELAY_SEC = max(WA_MIN_DELAY_SEC, _env_float("WA_MAX_DELAY_SEC", 15.0, minimum=0.0))
WA_RATE_PER_MIN = _env_int("WA_RATE_PER_MIN", 6, minimum=1)
WA_MAX_RETRIES = _env_int("WA_MAX_RETRIES", 5, minimum=1)
WA_TEST_ALLOWLIST = os.environ.get("WA_TEST_ALLOWLIST", "").strip()

# PBKDF2-HMAC-SHA256 — zéro dépendance native, portable Linux/ARM/Windows
_PBKDF2_ITERATIONS = 260_000


def hash_password(password: str, salt: str | None = None) -> str:
    """Retourne un hash au format pbkdf2_sha256$<iterations>$<salt>$<hex>."""
    if salt is None:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        _PBKDF2_ITERATIONS,
    )
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Vérifie un mot de passe en temps constant."""
    try:
        scheme, iter_str, salt, expected_hex = stored_hash.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
    except ValueError:
        return False
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        iterations,
    )
    return hmac.compare_digest(dk.hex(), expected_hex)


# Hash par défaut en développement local pour le mot de passe "anemrabat2026"
# En production, définir ADMIN_PASSWORD_HASH dans .env ou systemd !
_DEFAULT_DEV_HASH = hash_password("anemrabat2026", salt="anemrabat_dev_default_salt_2026")
ADMIN_PASSWORD_HASH = os.environ.get("ADMIN_PASSWORD_HASH") or _DEFAULT_DEV_HASH
IS_DEFAULT_ADMIN_PASSWORD = ADMIN_PASSWORD_HASH == _DEFAULT_DEV_HASH


def sanitize_external_url(raw: str) -> str:
    """N'autorise que les URL http:// ou https:// valides (bloque javascript:, data:, etc.)."""
    val = (raw or "").strip()
    if not val or any(ch in val for ch in ("\r", "\n", "\x00")):
        return ""
    try:
        parsed = urlparse(val)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return val[:500]


def normalize_whatsapp(raw: str) -> str:
    """Normalise un numéro WhatsApp en chiffres internationaux (ex: 212619226207)."""
    if not raw:
        return ""
    cleaned = raw.strip()
    if cleaned.startswith("00"):
        cleaned = cleaned[2:]
    digits = re.sub(r"\D+", "", cleaned)
    # Correction fréquente : +212 06... -> 2126...
    if len(digits) == 13 and digits.startswith("2120"):
        digits = "212" + digits[4:]
    # Numéro marocain local commençant par 06, 07 ou 05 -> 2126... / 2127...
    elif len(digits) == 10 and digits.startswith(("06", "07", "05")):
        digits = "212" + digits[1:]
    # Numéro marocain saisi sans le 0 initial (9 chiffres : 6XXXXXXXX / 7XXXXXXXX) -> 212...
    elif len(digits) == 9 and digits.startswith(("6", "7", "5")):
        digits = "212" + digits
    # Numéro nigérien local 8 chiffres -> 227...
    elif len(digits) == 8 and digits.startswith(("7", "8", "9")):
        digits = "227" + digits
    return digits


def format_whatsapp_display(raw: str) -> str:
    """Formate lisiblement un numéro WhatsApp pour l'affichage."""
    digits = normalize_whatsapp(raw)
    if not digits:
        return raw.strip()
    if digits.startswith("212") and len(digits) == 12:
        return f"+212 {digits[3:6]} {digits[6:9]} {digits[9:]}"
    if digits.startswith("227") and len(digits) == 11:
        return f"+227 {digits[3:5]} {digits[5:7]} {digits[7:9]} {digits[9:]}"
    return f"+{digits}"


def build_whatsapp_url(raw_number: str, message: str = "") -> str:
    """Construit une URL wa.me propre avec message URL-encodé."""
    digits = normalize_whatsapp(raw_number)
    if not digits:
        return "#"
    if message:
        return f"https://wa.me/{digits}?text={quote(message, safe='')}"
    return f"https://wa.me/{digits}"


def ensure_csrf_token(session: dict) -> str:
    """Garantit la présence d'un jeton CSRF dans la session."""
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def verify_csrf_token(session: dict, submitted: str | None) -> bool:
    """Vérifie le jeton CSRF soumis dans un formulaire."""
    expected = session.get("csrf_token")
    if not expected or not submitted:
        return False
    return hmac.compare_digest(str(expected), str(submitted))


def mark_session_active(session: dict, now: float | None = None) -> None:
    """Enregistre l'horodatage de dernière activité dans la session authentifiée."""
    ts = int(time.time() if now is None else now)
    session["last_activity_ts"] = ts


def check_session_idle(session: dict, now: float | None = None) -> bool:
    """Vérifie l'expiration par inactivité (2 h par défaut) avec fenêtre glissante.

    Retourne True si la session est encore valide (et la rafraîchit si besoin),
    ou False si le délai d'inactivité est dépassé (en purgeant les clés d'authentification).
    """
    ts = int(time.time() if now is None else now)
    raw_last = session.get("last_activity_ts")
    if raw_last is None:
        session["last_activity_ts"] = ts
        return True
    try:
        last_ts = int(raw_last)
    except (TypeError, ValueError):
        session.pop("admin_user", None)
        session.pop("finance_user_id", None)
        session.pop("last_activity_ts", None)
        return False
    if ts - last_ts > SESSION_IDLE_TIMEOUT_SECONDS:
        session.pop("admin_user", None)
        session.pop("finance_user_id", None)
        session.pop("last_activity_ts", None)
        return False
    # Fenêtre glissante : on ne réécrit le cookie qu'au-delà de 60 s d'écart
    if ts - last_ts >= 60:
        session["last_activity_ts"] = ts
    return True
