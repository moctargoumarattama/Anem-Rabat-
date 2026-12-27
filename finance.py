"""Couche métier Trésorerie & Cotisations (append-only, chaînage SHA-256, justificatifs privés)."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import threading
import time
import uuid
import zipfile
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from PIL import Image, ImageOps, UnidentifiedImageError

import config
from config import build_whatsapp_url, format_whatsapp_display, hash_password
from database import finance_immediate_tx
from models import MEMBER_PROFILE_STATUSES, build_pagination, invalidate_settings_cache

# ---------------------------------------------------------------------------
# Constantes métier
# ---------------------------------------------------------------------------

FINANCE_ROLES = ("admin", "tresoriere", "lecture")
FINANCE_ASSIGNABLE_ROLES = ("tresoriere", "lecture")
ROLE_LABELS = {
    "admin": "Administrateur",
    "tresoriere": "Trésorière",
    "lecture": "Lecture seule",
}

PAYMENT_METHODS: tuple[tuple[str, str], ...] = (
    ("especes", "Espèces"),
    ("virement", "Virement bancaire"),
    ("cheque", "Chèque"),
    ("carte", "Carte bancaire"),
    ("mobile", "Paiement mobile"),
    ("autre", "Autre"),
)
PAYMENT_METHOD_MAP = dict(PAYMENT_METHODS)

ENTRY_TYPE_LABELS = {
    "income": "Entrée",
    "expense": "Sortie",
    "reversal": "Annulation",
}

AUDIT_ACTION_LABELS = {
    "login_success": "Connexion réussie",
    "login_failed": "Échec de connexion",
    "logout": "Déconnexion",
    "user_created": "Création d'un accès",
    "user_password_reset": "Changement de mot de passe",
    "user_activated": "Réactivation d'un accès",
    "user_deactivated": "Désactivation d'un accès",
    "year_created": "Création d'une année",
    "year_updated": "Modification de l'année",
    "year_set_current": "Changement d'année active",
    "year_closed": "Clôture de l'année",
    "category_created": "Nouvelle catégorie",
    "category_renamed": "Catégorie renommée",
    "category_toggled": "Catégorie masquée / affichée",
    "budget_updated": "Modification du budget prévu",
    "tariffs_updated": "Modification des tarifs de cotisation",
    "ledger_entry_created": "Nouvelle opération",
    "ledger_entry_corrected": "Correction d'opération",
    "ledger_entry_reversed": "Annulation d'opération",
    "dues_payment_recorded": "Encaissement cotisation",
    "dues_exemption_recorded": "Dispense de cotisation",
    "dues_event_reversed": "Annulation cotisation",
    "dues_reminders_queued": "Rappels de cotisation WhatsApp",
    "export_xlsx": "Téléchargement Excel",
    "export_csv": "Téléchargement CSV",
    "integrity_verified": "Vérification de sécurité",
    "transparency_toggled": "Affichage public modifié",
}

MIN_FINANCE_PASSWORD_LEN = 12
MAX_RECEIPT_BYTES = 10 * 1024 * 1024  # 10 Mo
_USERNAME_RE = re.compile(r"^[a-z0-9._-]{3,40}$")
_SAFE_YEAR_DIR_RE = re.compile(r"[^A-Za-z0-9_-]+")
_REQUIRED_TRIGGERS = (
    "trg_finance_ledger_no_update",
    "trg_finance_ledger_no_delete",
    "trg_finance_dues_events_no_update",
    "trg_finance_dues_events_no_delete",
    "trg_finance_audit_log_no_update",
    "trg_finance_audit_log_no_delete",
)

Image.MAX_IMAGE_PIXELS = 40_000_000


# ---------------------------------------------------------------------------
# Utilitaires temps, montants en centimes, validation & neutralisation tableur
# ---------------------------------------------------------------------------

def utc_now_iso() -> str:
    """Horodatage UTC strict ISO 8601 (YYYY-MM-DDTHH:MM:SSZ)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_iso_date(raw: str, field_label: str = "Date") -> str:
    clean = (raw or "").strip()
    try:
        parsed = date.fromisoformat(clean)
    except ValueError as exc:
        raise ValueError(f"{field_label} invalide (format attendu : AAAA-MM-JJ).") from exc
    return parsed.isoformat()


def normalize_finance_username(raw: str) -> str:
    clean = (raw or "").strip().lower()
    if not _USERNAME_RE.fullmatch(clean):
        raise ValueError(
            "Identifiant invalide : 3 à 40 caractères (lettres minuscules, chiffres, point, tiret ou underscore)."
        )
    return clean


def parse_dh_to_cents(
    raw: str | int | float | Decimal | None,
    *,
    allow_zero: bool = False,
    allow_negative: bool = False,
    field_label: str = "Montant",
) -> int:
    """Convertit un montant saisi en dirhams (ex: '150,50') en centimes entiers sans erreur flottante."""
    if raw is None:
        if allow_zero:
            return 0
        raise ValueError(f"{field_label} requis.")
    text = str(raw).strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
    if not text:
        if allow_zero:
            return 0
        raise ValueError(f"{field_label} requis.")
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"{field_label} invalide : saisissez un nombre (ex. 150 ou 150,50).") from exc
    if not dec.is_finite():
        raise ValueError(f"{field_label} invalide.")
    cents_dec = (dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    cents = int(cents_dec)
    if not allow_negative and cents < 0:
        raise ValueError(f"{field_label} ne peut pas être négatif.")
    if not allow_zero and cents == 0:
        raise ValueError(f"{field_label} doit être strictement supérieur à 0 DH.")
    if abs(cents) > 10_000_000_000:  # 100 millions DH garde-fou
        raise ValueError(f"{field_label} hors limite autorisée.")
    return cents


def format_dh(cents: int | None, *, with_unit: bool = True, signed: bool = False) -> str:
    """Formate des centimes entiers en dirhams lisibles (ex: 15000 -> '150,00 DH')."""
    val = int(cents or 0)
    sign = ""
    if val < 0:
        sign = "-"
        val = -val
    elif signed and val > 0:
        sign = "+"
    units, rem = divmod(val, 100)
    units_str = f"{units:,}".replace(",", "\u00a0")
    base = f"{sign}{units_str},{rem:02d}"
    return f"{base}\u00a0DH" if with_unit else base


def cents_to_input(cents: int | None) -> str:
    """Convertit des centimes en chaîne décimale avec point pour <input type='number'>."""
    val = int(cents or 0)
    sign = "-" if val < 0 else ""
    units, rem = divmod(abs(val), 100)
    return f"{sign}{units}.{rem:02d}"


def year_short_code(label: str) -> str:
    """Extrait un code compact pour numérotation (ex: '2026-2027' -> '2627')."""
    years = re.findall(r"\d{4}", label or "")
    if len(years) >= 2:
        return f"{years[0][2:]}{years[1][2:]}"
    if len(years) == 1:
        return years[0]
    cleaned = re.sub(r"[^A-Za-z0-9]+", "", (label or "").upper())
    return (cleaned[:6] or "EXER")


def safe_spreadsheet_cell(val: Any) -> Any:
    """Neutralise l'injection de formules tableur (=, +, -, @, tabulation, CR en début de texte)."""
    if not isinstance(val, str) or not val:
        return val
    stripped_lead = val.lstrip(" ")
    if val[0] in ("=", "+", "-", "@", "\t", "\r") or (
        stripped_lead and stripped_lead[0] in ("=", "+", "-", "@")
    ):
        return f"'{val}"
    return val


def make_actor(user_id: int, username: str, full_name: str, role: str) -> dict[str, Any]:
    return {
        "user_id": int(user_id),
        "username": str(username),
        "full_name": str(full_name),
        "role": str(role),
    }


# ---------------------------------------------------------------------------
# Chaînage cryptographique SHA-256 (JSON canonique trié + prev_hash)
# ---------------------------------------------------------------------------

def _canonical_sha256(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_ledger_hash(row: dict[str, Any]) -> str:
    payload = {
        "entry_uid": str(row["entry_uid"]),
        "year_id": int(row["year_id"]),
        "entry_date": str(row["entry_date"]),
        "entry_type": str(row["entry_type"]),
        "direction": str(row["direction"]),
        "amount_cents": int(row["amount_cents"]),
        "category_id": int(row["category_id"]),
        "payment_method": str(row["payment_method"]),
        "label": str(row["label"]),
        "counterparty": str(row.get("counterparty") or ""),
        "reference_code": str(row.get("reference_code") or ""),
        "notes": str(row.get("notes") or ""),
        "reversal_of_id": int(row["reversal_of_id"]) if row.get("reversal_of_id") is not None else None,
        "reversal_reason": str(row.get("reversal_reason") or ""),
        "member_id": int(row["member_id"]) if row.get("member_id") is not None else None,
        "receipt_filename": str(row.get("receipt_filename") or ""),
        "receipt_sha256": str(row.get("receipt_sha256") or ""),
        "receipt_mime": str(row.get("receipt_mime") or ""),
        "created_by_user_id": int(row["created_by_user_id"]),
        "created_by_username": str(row["created_by_username"]),
        "created_by_name": str(row["created_by_name"]),
        "created_at": str(row["created_at"]),
        "prev_hash": str(row["prev_hash"]),
    }
    return _canonical_sha256(payload)


def compute_dues_hash(row: dict[str, Any]) -> str:
    payload = {
        "year_id": int(row["year_id"]),
        "member_id": int(row["member_id"]),
        "member_name_snapshot": str(row["member_name_snapshot"]),
        "member_status_snapshot": str(row["member_status_snapshot"]),
        "event_type": str(row["event_type"]),
        "amount_cents": int(row["amount_cents"]),
        "expected_cents_snapshot": int(row["expected_cents_snapshot"]),
        "receipt_number": str(row["receipt_number"]) if row.get("receipt_number") is not None else None,
        "ledger_entry_id": int(row["ledger_entry_id"]) if row.get("ledger_entry_id") is not None else None,
        "reversal_of_event_id": (
            int(row["reversal_of_event_id"]) if row.get("reversal_of_event_id") is not None else None
        ),
        "reason": str(row.get("reason") or ""),
        "created_by_user_id": int(row["created_by_user_id"]),
        "created_by_username": str(row["created_by_username"]),
        "created_by_name": str(row["created_by_name"]),
        "created_at": str(row["created_at"]),
        "prev_hash": str(row["prev_hash"]),
    }
    return _canonical_sha256(payload)


def compute_audit_hash(row: dict[str, Any]) -> str:
    payload = {
        "actor_user_id": int(row["actor_user_id"]),
        "actor_username": str(row["actor_username"]),
        "actor_name": str(row["actor_name"]),
        "action": str(row["action"]),
        "target_type": str(row.get("target_type") or ""),
        "target_id": str(row.get("target_id") or ""),
        "details_json": str(row.get("details_json") or "{}"),
        "ip_address": str(row.get("ip_address") or ""),
        "created_at": str(row["created_at"]),
        "prev_hash": str(row["prev_hash"]),
    }
    return _canonical_sha256(payload)


def _get_last_hash(conn: sqlite3.Connection, table: str, hash_col: str) -> str:
    row = conn.execute(f"SELECT {hash_col} FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
    return str(row[0]) if row else "GENESIS"


def _append_audit_in_tx(
    conn: sqlite3.Connection,
    *,
    actor: dict[str, Any],
    action: str,
    target_type: str = "",
    target_id: str | int = "",
    details: dict[str, Any] | None = None,
    ip_address: str = "",
    created_at: str | None = None,
) -> int:
    ts = created_at or utc_now_iso()
    details_json = json.dumps(details or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    prev_hash = _get_last_hash(conn, "finance_audit_log", "log_hash")
    row_data = {
        "actor_user_id": int(actor.get("user_id", 0)),
        "actor_username": str(actor.get("username", "system")),
        "actor_name": str(actor.get("full_name", "Système")),
        "action": str(action),
        "target_type": str(target_type or ""),
        "target_id": str(target_id) if target_id not in (None, "") else "",
        "details_json": details_json,
        "ip_address": str(ip_address or "")[:64],
        "created_at": ts,
        "prev_hash": prev_hash,
    }
    log_hash = compute_audit_hash(row_data)
    cur = conn.execute(
        """
        INSERT INTO finance_audit_log (
            actor_user_id, actor_username, actor_name, action,
            target_type, target_id, details_json, ip_address,
            created_at, prev_hash, log_hash
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row_data["actor_user_id"],
            row_data["actor_username"],
            row_data["actor_name"],
            row_data["action"],
            row_data["target_type"],
            row_data["target_id"],
            row_data["details_json"],
            row_data["ip_address"],
            row_data["created_at"],
            row_data["prev_hash"],
            log_hash,
        ),
    )
    return int(cur.lastrowid)


def log_finance_audit(
    conn: sqlite3.Connection,
    *,
    actor: dict[str, Any],
    action: str,
    target_type: str = "",
    target_id: str | int = "",
    details: dict[str, Any] | None = None,
    ip_address: str = "",
) -> int:
    with finance_immediate_tx(conn):
        return _append_audit_in_tx(
            conn,
            actor=actor,
            action=action,
            target_type=target_type,
            target_id=target_id,
            details=details,
            ip_address=ip_address,
        )


# ---------------------------------------------------------------------------
# Stockage privé des justificatifs (data/finance_receipts/<year_label>/<uuid>.<ext>)
# ---------------------------------------------------------------------------

def get_receipts_root() -> Path:
    root = Path(config.FINANCE_RECEIPTS_DIR)
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def sanitize_year_dir(year_label: str) -> str:
    clean = _SAFE_YEAR_DIR_RE.sub("-", (year_label or "").strip()).strip("-")
    if not clean or clean in (".", "..") or ".." in clean:
        return "exercice"
    return clean[:40]


def save_finance_receipt_bytes(
    raw_bytes: bytes,
    original_filename: str,
    year_label: str,
) -> tuple[str, str, str, Path]:
    """Valide, nettoie (EXIF/Pillow ou %PDF-) et sauvegarde un justificatif hors static/uploads/."""
    if not raw_bytes:
        raise ValueError("Le justificatif envoyé est vide.")
    if len(raw_bytes) > MAX_RECEIPT_BYTES:
        raise ValueError("Justificatif trop lourd (maximum 10 Mo).")

    ext = Path(original_filename or "").suffix.lower()
    is_pdf = ext == ".pdf" or raw_bytes[:5] == b"%PDF-"

    if is_pdf:
        if raw_bytes[:5] != b"%PDF-":
            raise ValueError("Fichier PDF invalide (en-tête %PDF- absent).")
        final_bytes = raw_bytes
        final_ext = ".pdf"
        final_mime = "application/pdf"
    else:
        if ext not in (".jpg", ".jpeg", ".png", ".webp", ""):
            raise ValueError("Format de justificatif refusé (JPEG, PNG, WebP ou PDF uniquement).")
        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                fmt = (img.format or "").upper()
                if fmt not in ("JPEG", "PNG", "WEBP"):
                    raise ValueError("Format image non autorisé (JPEG, PNG ou WebP uniquement).")
                img = ImageOps.exif_transpose(img)
                if img.width > 2000:
                    ratio = 2000.0 / float(img.width)
                    new_h = max(1, int(round(img.height * ratio)))
                    img = img.resize((2000, new_h), Image.Resampling.LANCZOS)

                out = io.BytesIO()
                if fmt == "JPEG":
                    clean_img = img.convert("RGB")
                    clean_img.save(out, format="JPEG", quality=85, optimize=True)
                    final_ext = ".jpg"
                    final_mime = "image/jpeg"
                elif fmt == "PNG":
                    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                        clean_img = img.convert("RGBA")
                    else:
                        clean_img = img.convert("RGB")
                    clean_img.save(out, format="PNG", optimize=True)
                    final_ext = ".png"
                    final_mime = "image/png"
                else:
                    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                        clean_img = img.convert("RGBA")
                    else:
                        clean_img = img.convert("RGB")
                    clean_img.save(out, format="WEBP", quality=82, method=6)
                    final_ext = ".webp"
                    final_mime = "image/webp"
                final_bytes = out.getvalue()
        except ValueError:
            raise
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
            raise ValueError("Justificatif image invalide ou corrompu (JPEG, PNG, WebP ou PDF requis).") from exc

    year_dir_name = sanitize_year_dir(year_label)
    root = get_receipts_root()
    year_dir = root / year_dir_name
    year_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(year_dir, 0o700)
    except OSError:
        pass

    file_name = f"{uuid.uuid4().hex}{final_ext}"
    abs_path = year_dir / file_name
    abs_path.write_bytes(final_bytes)
    try:
        os.chmod(abs_path, 0o600)
    except OSError:
        pass

    sha256_hex = hashlib.sha256(final_bytes).hexdigest()
    rel_posix = f"{year_dir_name}/{file_name}"
    return rel_posix, sha256_hex, final_mime, abs_path


def resolve_receipt_path(receipt_filename: str) -> Path | None:
    """Résout un chemin relatif de justificatif en bloquant toute traversée de répertoire."""
    if not receipt_filename or "\x00" in receipt_filename:
        return None
    clean = receipt_filename.strip()
    if clean.startswith(("/", "\\")) or "\\" in clean or ".." in Path(clean).parts:
        return None
    root = Path(config.FINANCE_RECEIPTS_DIR).resolve()
    try:
        candidate = (root / clean).resolve()
    except (OSError, ValueError):
        return None
    if not candidate.is_relative_to(root) or candidate == root:
        return None
    if not candidate.is_file():
        return None
    return candidate


# ---------------------------------------------------------------------------
# Comptes trésorerie (finance_users) & transparence publique
# ---------------------------------------------------------------------------

def get_finance_user_by_id(conn: sqlite3.Connection, user_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, username, full_name, role, is_active, session_version, created_at, created_by, last_login_at "
        "FROM finance_users WHERE id = ?",
        (int(user_id),),
    ).fetchone()
    return dict(row) if row else None


def get_finance_user_by_username(conn: sqlite3.Connection, username: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, username, full_name, role, password_hash, is_active, session_version, created_at, created_by, last_login_at "
        "FROM finance_users WHERE username = ?",
        (username.strip().lower(),),
    ).fetchone()
    return dict(row) if row else None


def list_finance_users(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, username, full_name, role, is_active, created_at, created_by, last_login_at
        FROM finance_users
        ORDER BY is_active DESC, role ASC, username ASC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def create_finance_user(
    conn: sqlite3.Connection,
    *,
    username: str,
    full_name: str,
    role: str,
    password: str,
    actor: dict[str, Any],
    ip_address: str = "",
) -> int:
    clean_user = normalize_finance_username(username)
    clean_name = (full_name or "").strip()[:120]
    if len(clean_name) < 2:
        raise ValueError("Veuillez indiquer le nom complet du titulaire.")
    if role not in FINANCE_ROLES:
        raise ValueError("Rôle invalide.")
    if len(password or "") < MIN_FINANCE_PASSWORD_LEN:
        raise ValueError(f"Le mot de passe doit contenir au moins {MIN_FINANCE_PASSWORD_LEN} caractères.")

    pw_hash = hash_password(password)
    ts = utc_now_iso()
    with finance_immediate_tx(conn):
        existing = conn.execute(
            "SELECT id FROM finance_users WHERE username = ?", (clean_user,)
        ).fetchone()
        if existing:
            raise ValueError(f"L'identifiant « {clean_user} » existe déjà.")
        cur = conn.execute(
            """
            INSERT INTO finance_users (username, full_name, role, password_hash, is_active, created_at, created_by)
            VALUES (?, ?, ?, ?, 1, ?, ?)
            """,
            (clean_user, clean_name, role, pw_hash, ts, str(actor.get("username", "admin"))),
        )
        new_id = int(cur.lastrowid)
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="user_created",
            target_type="finance_user",
            target_id=new_id,
            details={"username": clean_user, "full_name": clean_name, "role": role},
            ip_address=ip_address,
            created_at=ts,
        )
    return new_id


def reset_finance_user_password(
    conn: sqlite3.Connection,
    *,
    user_id: int,
    new_password: str,
    actor: dict[str, Any],
    ip_address: str = "",
) -> dict[str, Any]:
    if len(new_password or "") < MIN_FINANCE_PASSWORD_LEN:
        raise ValueError(f"Le mot de passe doit contenir au moins {MIN_FINANCE_PASSWORD_LEN} caractères.")
    pw_hash = hash_password(new_password)
    with finance_immediate_tx(conn):
        row = conn.execute(
            "SELECT id, username, full_name, role FROM finance_users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
        if not row:
            raise ValueError("Compte introuvable.")
        conn.execute(
            "UPDATE finance_users SET password_hash = ?, session_version = session_version + 1 WHERE id = ?",
            (pw_hash, int(user_id)),
        )
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="user_password_reset",
            target_type="finance_user",
            target_id=int(user_id),
            details={"username": row["username"]},
            ip_address=ip_address,
        )
    return dict(row)


def set_finance_user_active(
    conn: sqlite3.Connection,
    *,
    user_id: int,
    is_active: bool,
    actor: dict[str, Any],
    ip_address: str = "",
) -> dict[str, Any]:
    flag = 1 if is_active else 0
    with finance_immediate_tx(conn):
        row = conn.execute(
            "SELECT id, username, full_name, role, is_active FROM finance_users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
        if not row:
            raise ValueError("Compte introuvable.")
        conn.execute(
            "UPDATE finance_users SET is_active = ?, session_version = session_version + ? WHERE id = ?",
            (flag, 0 if is_active else 1, int(user_id)),
        )
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="user_activated" if is_active else "user_deactivated",
            target_type="finance_user",
            target_id=int(user_id),
            details={"username": row["username"], "is_active": flag},
            ip_address=ip_address,
        )
    return dict(row)


def touch_finance_user_login(conn: sqlite3.Connection, user_id: int) -> None:
    conn.execute(
        "UPDATE finance_users SET last_login_at = ? WHERE id = ?",
        (utc_now_iso(), int(user_id)),
    )


def is_public_transparency_enabled(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'finance_public_summary_enabled'"
    ).fetchone()
    return bool(row and str(row["value"]).strip() == "1")


def set_public_transparency_enabled(
    conn: sqlite3.Connection,
    *,
    enabled: bool,
    actor: dict[str, Any],
    ip_address: str = "",
) -> None:
    val = "1" if enabled else "0"
    with finance_immediate_tx(conn):
        conn.execute(
            """
            INSERT INTO settings (key, value, label, category, updated_at)
            VALUES (
                'finance_public_summary_enabled', ?,
                'Activer la page publique /transparence (totaux financiers sans données personnelles)',
                'finance', datetime('now')
            )
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')
            """,
            (val,),
        )
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="transparency_toggled",
            target_type="settings",
            target_id="finance_public_summary_enabled",
            details={"enabled": enabled},
            ip_address=ip_address,
        )
    invalidate_settings_cache()


# ---------------------------------------------------------------------------
# Exercices / Mandats (finance_years), Catégories & Budgets
# ---------------------------------------------------------------------------

def list_finance_years(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT *
        FROM finance_years
        ORDER BY is_current DESC, start_date DESC, id DESC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def get_finance_year(conn: sqlite3.Connection, year_id: int | None = None) -> dict[str, Any] | None:
    if year_id:
        row = conn.execute("SELECT * FROM finance_years WHERE id = ?", (int(year_id),)).fetchone()
        if row:
            return dict(row)
    row = conn.execute(
        "SELECT * FROM finance_years ORDER BY is_current DESC, start_date DESC, id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def list_finance_categories(
    conn: sqlite3.Connection,
    kind: str | None = None,
    *,
    include_inactive: bool = False,
) -> list[dict[str, Any]]:
    active_sql = "" if include_inactive else "AND is_active = 1"
    if kind in ("income", "expense"):
        rows = conn.execute(
            f"SELECT * FROM finance_categories WHERE kind = ? {active_sql} ORDER BY is_active DESC, sort_order ASC, id ASC",
            (kind,),
        ).fetchall()
    else:
        where_sql = "" if include_inactive else "WHERE is_active = 1"
        rows = conn.execute(
            f"SELECT * FROM finance_categories {where_sql} ORDER BY kind ASC, is_active DESC, sort_order ASC, id ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def create_finance_category(
    conn: sqlite3.Connection,
    *,
    name: str,
    kind: str,
    actor: dict[str, Any],
    ip_address: str = "",
) -> int:
    clean_name = (name or "").strip()[:60]
    if len(clean_name) < 2:
        raise ValueError("Nom de catégorie trop court (minimum 2 caractères).")
    if kind not in ("income", "expense"):
        raise ValueError("Type de catégorie invalide (entrée ou sortie).")

    with finance_immediate_tx(conn):
        existing = conn.execute(
            "SELECT id, is_active FROM finance_categories WHERE LOWER(name) = LOWER(?) AND kind = ?",
            (clean_name, kind),
        ).fetchone()
        if existing:
            if int(existing["is_active"]) == 0:
                conn.execute(
                    "UPDATE finance_categories SET is_active = 1, name = ? WHERE id = ?",
                    (clean_name, int(existing["id"])),
                )
                _append_audit_in_tx(
                    conn,
                    actor=actor,
                    action="category_toggled",
                    target_type="finance_category",
                    target_id=int(existing["id"]),
                    details={"name": clean_name, "kind": kind, "is_active": 1},
                    ip_address=ip_address,
                )
                return int(existing["id"])
            raise ValueError(f"La catégorie « {clean_name} » existe déjà.")

        max_order = conn.execute(
            "SELECT COALESCE(MAX(sort_order), 0) FROM finance_categories WHERE kind = ?",
            (kind,),
        ).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO finance_categories (name, kind, sort_order, is_active) VALUES (?, ?, ?, 1)",
            (clean_name, kind, int(max_order) + 10),
        )
        cat_id = int(cur.lastrowid)
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="category_created",
            target_type="finance_category",
            target_id=cat_id,
            details={"name": clean_name, "kind": kind},
            ip_address=ip_address,
        )
    return cat_id


def rename_finance_category(
    conn: sqlite3.Connection,
    *,
    category_id: int,
    new_name: str,
    actor: dict[str, Any],
    ip_address: str = "",
) -> dict[str, Any]:
    clean_name = (new_name or "").strip()[:60]
    if len(clean_name) < 2:
        raise ValueError("Nom de catégorie trop court (minimum 2 caractères).")
    with finance_immediate_tx(conn):
        row = conn.execute(
            "SELECT * FROM finance_categories WHERE id = ?", (int(category_id),)
        ).fetchone()
        if not row:
            raise ValueError("Catégorie introuvable.")
        if row["kind"] == "income" and row["name"] == "Cotisations":
            raise ValueError("La catégorie « Cotisations » sert aux paiements des membres et ne peut pas être renommée.")
        conflict = conn.execute(
            "SELECT id FROM finance_categories WHERE LOWER(name) = LOWER(?) AND kind = ? AND id != ?",
            (clean_name, row["kind"], int(category_id)),
        ).fetchone()
        if conflict:
            raise ValueError(f"Une catégorie « {clean_name} » existe déjà.")
        conn.execute(
            "UPDATE finance_categories SET name = ? WHERE id = ?",
            (clean_name, int(category_id)),
        )
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="category_renamed",
            target_type="finance_category",
            target_id=int(category_id),
            details={"old_name": row["name"], "new_name": clean_name, "kind": row["kind"]},
            ip_address=ip_address,
        )
    return {"id": int(category_id), "name": clean_name, "kind": row["kind"]}


def toggle_finance_category_active(
    conn: sqlite3.Connection,
    *,
    category_id: int,
    is_active: bool,
    actor: dict[str, Any],
    ip_address: str = "",
) -> dict[str, Any]:
    flag = 1 if is_active else 0
    with finance_immediate_tx(conn):
        row = conn.execute(
            "SELECT * FROM finance_categories WHERE id = ?", (int(category_id),)
        ).fetchone()
        if not row:
            raise ValueError("Catégorie introuvable.")
        if not is_active and row["kind"] == "income" and row["name"] == "Cotisations":
            raise ValueError("La catégorie « Cotisations » reste toujours active pour les paiements des membres.")
        if not is_active:
            other_active = conn.execute(
                "SELECT COUNT(*) FROM finance_categories WHERE kind = ? AND is_active = 1 AND id != ?",
                (row["kind"], int(category_id)),
            ).fetchone()[0]
            if int(other_active) == 0:
                raise ValueError("Gardez au moins une catégorie active pour ce type d'opération.")
        conn.execute(
            "UPDATE finance_categories SET is_active = ? WHERE id = ?",
            (flag, int(category_id)),
        )
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="category_toggled",
            target_type="finance_category",
            target_id=int(category_id),
            details={"name": row["name"], "kind": row["kind"], "is_active": flag},
            ip_address=ip_address,
        )
    return dict(row)


def compute_year_totals(conn: sqlite3.Connection, year_row: dict[str, Any]) -> dict[str, Any]:
    """Calcule les totaux nets exacts d'un exercice en centimes (tenant compte des contre-passations)."""
    year_id = int(year_row["id"])
    row = conn.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN c.kind = 'income' THEN
                CASE WHEN l.direction = 'in' THEN l.amount_cents ELSE -l.amount_cents END
            ELSE 0 END), 0) AS total_income_cents,
            COALESCE(SUM(CASE WHEN c.kind = 'expense' THEN
                CASE WHEN l.direction = 'out' THEN l.amount_cents ELSE -l.amount_cents END
            ELSE 0 END), 0) AS total_expense_cents,
            COUNT(*) AS entries_count,
            COALESCE(SUM(CASE WHEN l.entry_type = 'reversal' THEN 1 ELSE 0 END), 0) AS reversals_count,
            COALESCE(SUM(CASE
                WHEN l.entry_type = 'expense'
                 AND COALESCE(l.receipt_filename, '') = ''
                 AND NOT EXISTS (SELECT 1 FROM finance_ledger r WHERE r.reversal_of_id = l.id)
                THEN 1 ELSE 0 END), 0) AS expenses_without_receipt_count
        FROM finance_ledger l
        JOIN finance_categories c ON c.id = l.category_id
        WHERE l.year_id = ?
        """,
        (year_id,),
    ).fetchone()
    opening = int(year_row["opening_balance_cents"] or 0)
    total_income = int(row["total_income_cents"] or 0)
    total_expense = int(row["total_expense_cents"] or 0)
    net_change = total_income - total_expense
    closing = opening + net_change
    return {
        "opening_balance_cents": opening,
        "total_income_cents": total_income,
        "total_expense_cents": total_expense,
        "net_change_cents": net_change,
        "closing_balance_cents": closing,
        "entries_count": int(row["entries_count"] or 0),
        "reversals_count": int(row["reversals_count"] or 0),
        "expenses_without_receipt_count": int(row["expenses_without_receipt_count"] or 0),
    }


def get_suggested_opening_balance(conn: sqlite3.Connection) -> tuple[int, str]:
    """Propose le solde final calculé de l'exercice précédent comme solde d'ouverture."""
    prev_year = conn.execute(
        "SELECT * FROM finance_years ORDER BY end_date DESC, id DESC LIMIT 1"
    ).fetchone()
    if not prev_year:
        return 0, ""
    totals = compute_year_totals(conn, dict(prev_year))
    return int(totals["closing_balance_cents"]), str(prev_year["label"])


def create_finance_year(
    conn: sqlite3.Connection,
    *,
    label: str,
    start_date: str,
    end_date: str,
    opening_balance_cents: int,
    default_dues_etudiant_cents: int = 0,
    default_dues_stagiaire_cents: int = 0,
    default_dues_travailleur_cents: int = 0,
    default_dues_autre_cents: int = 0,
    set_current: bool = True,
    actor: dict[str, Any],
    ip_address: str = "",
) -> int:
    clean_label = (label or "").strip()[:40]
    if len(clean_label) < 4:
        raise ValueError("Libellé d'exercice trop court (ex. 2026-2027).")
    s_date = validate_iso_date(start_date, "Date de début")
    e_date = validate_iso_date(end_date, "Date de fin")
    if e_date <= s_date:
        raise ValueError("La date de fin doit être postérieure à la date de début.")
    for val in (
        default_dues_etudiant_cents,
        default_dues_stagiaire_cents,
        default_dues_travailleur_cents,
        default_dues_autre_cents,
    ):
        if int(val) < 0:
            raise ValueError("Les montants de cotisation ne peuvent pas être négatifs.")

    ts = utc_now_iso()
    with finance_immediate_tx(conn):
        if conn.execute("SELECT id FROM finance_years WHERE label = ?", (clean_label,)).fetchone():
            raise ValueError(f"Un exercice nommé « {clean_label} » existe déjà.")
        suggested_cents, prev_label = get_suggested_opening_balance(conn)
        has_any = conn.execute("SELECT COUNT(*) FROM finance_years").fetchone()[0] > 0
        make_current = 1 if (set_current or not has_any) else 0
        if make_current:
            conn.execute("UPDATE finance_years SET is_current = 0 WHERE is_current = 1")
        cur = conn.execute(
            """
            INSERT INTO finance_years (
                label, start_date, end_date, opening_balance_cents, status, is_current,
                default_dues_etudiant_cents, default_dues_stagiaire_cents,
                default_dues_travailleur_cents, default_dues_autre_cents,
                created_at, created_by_user_id, created_by_name
            )
            VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean_label,
                s_date,
                e_date,
                int(opening_balance_cents),
                make_current,
                int(default_dues_etudiant_cents),
                int(default_dues_stagiaire_cents),
                int(default_dues_travailleur_cents),
                int(default_dues_autre_cents),
                ts,
                int(actor["user_id"]),
                str(actor["full_name"]),
            ),
        )
        year_id = int(cur.lastrowid)
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="year_created",
            target_type="finance_year",
            target_id=year_id,
            details={
                "label": clean_label,
                "start_date": s_date,
                "end_date": e_date,
                "opening_balance_cents": int(opening_balance_cents),
                "carry_over_from_year": prev_label,
                "suggested_opening_cents": suggested_cents,
                "is_current": make_current,
            },
            ip_address=ip_address,
            created_at=ts,
        )
    return year_id


def set_current_finance_year(
    conn: sqlite3.Connection,
    *,
    year_id: int,
    actor: dict[str, Any],
    ip_address: str = "",
) -> dict[str, Any]:
    with finance_immediate_tx(conn):
        row = conn.execute("SELECT * FROM finance_years WHERE id = ?", (int(year_id),)).fetchone()
        if not row:
            raise ValueError("Année introuvable.")
        conn.execute("UPDATE finance_years SET is_current = 0 WHERE is_current = 1")
        conn.execute("UPDATE finance_years SET is_current = 1 WHERE id = ?", (int(year_id),))
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="year_set_current",
            target_type="finance_year",
            target_id=int(year_id),
            details={"label": row["label"]},
            ip_address=ip_address,
        )
    return dict(row)


def update_finance_year(
    conn: sqlite3.Connection,
    *,
    year_id: int,
    label: str,
    start_date: str,
    end_date: str,
    opening_balance_cents: int,
    reason: str = "",
    actor: dict[str, Any],
    ip_address: str = "",
) -> dict[str, Any]:
    """Modifie les réglages d'une année ouverte (nom, dates, argent au départ) avec trace dans l'historique."""
    clean_label = (label or "").strip()[:40]
    if len(clean_label) < 4:
        raise ValueError("Nom d'année trop court (ex. 2026-2027).")
    s_date = validate_iso_date(start_date, "Date de début")
    e_date = validate_iso_date(end_date, "Date de fin")
    if e_date <= s_date:
        raise ValueError("La date de fin doit être après la date de début.")

    with finance_immediate_tx(conn):
        row = conn.execute("SELECT * FROM finance_years WHERE id = ?", (int(year_id),)).fetchone()
        if not row:
            raise ValueError("Année introuvable.")
        if row["status"] != "open":
            raise ValueError("Cette année est clôturée et ne peut plus être modifiée.")
        conflict = conn.execute(
            "SELECT id FROM finance_years WHERE label = ? AND id != ?",
            (clean_label, int(year_id)),
        ).fetchone()
        if conflict:
            raise ValueError(f"Une autre année s'appelle déjà « {clean_label} ».")

        old_vals = {
            "label": row["label"],
            "start_date": row["start_date"],
            "end_date": row["end_date"],
            "opening_balance_cents": int(row["opening_balance_cents"]),
        }
        conn.execute(
            """
            UPDATE finance_years
            SET label = ?, start_date = ?, end_date = ?, opening_balance_cents = ?
            WHERE id = ?
            """,
            (clean_label, s_date, e_date, int(opening_balance_cents), int(year_id)),
        )
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="year_updated",
            target_type="finance_year",
            target_id=int(year_id),
            details={
                "year_label": clean_label,
                "old": old_vals,
                "new": {
                    "label": clean_label,
                    "start_date": s_date,
                    "end_date": e_date,
                    "opening_balance_cents": int(opening_balance_cents),
                },
                "reason": (reason or "").strip()[:300],
            },
            ip_address=ip_address,
        )
    return {
        "id": int(year_id),
        "label": clean_label,
        "start_date": s_date,
        "end_date": e_date,
        "opening_balance_cents": int(opening_balance_cents),
    }


def update_year_dues_tariffs(
    conn: sqlite3.Connection,
    *,
    year_id: int,
    etudiant_cents: int,
    stagiaire_cents: int,
    travailleur_cents: int,
    autre_cents: int,
    reason: str = "",
    actor: dict[str, Any],
    ip_address: str = "",
) -> None:
    with finance_immediate_tx(conn):
        row = conn.execute("SELECT * FROM finance_years WHERE id = ?", (int(year_id),)).fetchone()
        if not row:
            raise ValueError("Exercice introuvable.")
        if row["status"] != "open":
            raise ValueError("Cet exercice est clôturé : les tarifs ne peuvent plus être modifiés.")
        old_tariffs = {
            "etudiant_cents": int(row["default_dues_etudiant_cents"]),
            "stagiaire_cents": int(row["default_dues_stagiaire_cents"]),
            "travailleur_cents": int(row["default_dues_travailleur_cents"]),
            "autre_cents": int(row["default_dues_autre_cents"]),
        }
        new_tariffs = {
            "etudiant_cents": int(etudiant_cents),
            "stagiaire_cents": int(stagiaire_cents),
            "travailleur_cents": int(travailleur_cents),
            "autre_cents": int(autre_cents),
        }
        conn.execute(
            """
            UPDATE finance_years
            SET default_dues_etudiant_cents = ?,
                default_dues_stagiaire_cents = ?,
                default_dues_travailleur_cents = ?,
                default_dues_autre_cents = ?
            WHERE id = ?
            """,
            (
                new_tariffs["etudiant_cents"],
                new_tariffs["stagiaire_cents"],
                new_tariffs["travailleur_cents"],
                new_tariffs["autre_cents"],
                int(year_id),
            ),
        )
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="tariffs_updated",
            target_type="finance_year",
            target_id=int(year_id),
            details={
                "year_label": row["label"],
                "old": old_tariffs,
                "new": new_tariffs,
                "reason": (reason or "").strip()[:300],
            },
            ip_address=ip_address,
        )


def get_year_budgets_map(conn: sqlite3.Connection, year_id: int) -> dict[int, int]:
    rows = conn.execute(
        "SELECT category_id, planned_cents FROM finance_budgets WHERE year_id = ?",
        (int(year_id),),
    ).fetchall()
    return {int(r["category_id"]): int(r["planned_cents"]) for r in rows}


def upsert_finance_budget(
    conn: sqlite3.Connection,
    *,
    year_id: int,
    category_id: int,
    planned_cents: int,
    reason: str = "",
    actor: dict[str, Any],
    ip_address: str = "",
) -> None:
    if int(planned_cents) < 0:
        raise ValueError("Le montant prévisionnel doit être positif ou nul.")
    ts = utc_now_iso()
    with finance_immediate_tx(conn):
        year_row = conn.execute("SELECT * FROM finance_years WHERE id = ?", (int(year_id),)).fetchone()
        if not year_row:
            raise ValueError("Exercice introuvable.")
        if year_row["status"] != "open":
            raise ValueError("Cet exercice est clôturé : le budget ne peut plus être modifié.")
        cat = conn.execute(
            "SELECT id, name, kind FROM finance_categories WHERE id = ?", (int(category_id),)
        ).fetchone()
        if not cat:
            raise ValueError("Catégorie budgétaire introuvable.")
        prev = conn.execute(
            "SELECT id, planned_cents FROM finance_budgets WHERE year_id = ? AND category_id = ?",
            (int(year_id), int(category_id)),
        ).fetchone()
        old_cents = int(prev["planned_cents"]) if prev else None
        if prev:
            conn.execute(
                """
                UPDATE finance_budgets
                SET planned_cents = ?, updated_at = ?, updated_by_user_id = ?
                WHERE id = ?
                """,
                (int(planned_cents), ts, int(actor["user_id"]), int(prev["id"])),
            )
        else:
            conn.execute(
                """
                INSERT INTO finance_budgets (year_id, category_id, planned_cents, updated_at, updated_by_user_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                (int(year_id), int(category_id), int(planned_cents), ts, int(actor["user_id"])),
            )
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="budget_updated",
            target_type="finance_budget",
            target_id=f"{year_id}:{category_id}",
            details={
                "year_label": year_row["label"],
                "category_id": int(category_id),
                "category_name": cat["name"],
                "kind": cat["kind"],
                "old_planned_cents": old_cents,
                "new_planned_cents": int(planned_cents),
                "reason": (reason or "").strip()[:300],
            },
            ip_address=ip_address,
            created_at=ts,
        )


def close_finance_year(
    conn: sqlite3.Connection,
    *,
    year_id: int,
    actor: dict[str, Any],
    ip_address: str = "",
) -> dict[str, Any]:
    """Clôture un exercice après vérification obligatoire de l'intégrité cryptographique."""
    integrity = verify_finance_integrity(conn, actor=None, record_audit=False)
    if not integrity["ok"]:
        raise ValueError(
            "Clôture bloquée : une anomalie d'intégrité cryptographique ou de justificatif a été détectée. "
            "Consultez la page Intégrité avant de clôturer."
        )
    ts = utc_now_iso()
    with finance_immediate_tx(conn):
        row = conn.execute("SELECT * FROM finance_years WHERE id = ?", (int(year_id),)).fetchone()
        if not row:
            raise ValueError("Exercice introuvable.")
        if row["status"] == "closed":
            raise ValueError("Cet exercice est déjà clôturé.")
        totals = compute_year_totals(conn, dict(row))
        conn.execute(
            """
            UPDATE finance_years
            SET status = 'closed', closed_at = ?, closed_by_user_id = ?, closed_by_name = ?
            WHERE id = ?
            """,
            (ts, int(actor["user_id"]), str(actor["full_name"]), int(year_id)),
        )
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="year_closed",
            target_type="finance_year",
            target_id=int(year_id),
            details={
                "year_label": row["label"],
                "closing_balance_cents": totals["closing_balance_cents"],
                "total_income_cents": totals["total_income_cents"],
                "total_expense_cents": totals["total_expense_cents"],
                "ledger_head_hash": integrity["ledger"]["head_hash"],
                "dues_head_hash": integrity["dues"]["head_hash"],
            },
            ip_address=ip_address,
            created_at=ts,
        )
    return totals


# ---------------------------------------------------------------------------
# Grand Livre append-only (finance_ledger) & Contre-passation
# ---------------------------------------------------------------------------

def _next_entry_uid_in_tx(conn: sqlite3.Connection, year_id: int, year_label: str) -> str:
    prefix = f"FIN-{year_short_code(year_label)}-"
    rows = conn.execute(
        "SELECT entry_uid FROM finance_ledger WHERE year_id = ? OR entry_uid LIKE ?",
        (int(year_id), f"{prefix}%"),
    ).fetchall()
    max_seq = 0
    for r in rows:
        uid = str(r["entry_uid"] or "")
        if uid.startswith(prefix):
            tail = uid[len(prefix):]
            if tail.isdigit():
                max_seq = max(max_seq, int(tail))
    return f"{prefix}{max_seq + 1:04d}"


def _next_receipt_number_in_tx(conn: sqlite3.Connection, year_id: int, year_label: str) -> str:
    prefix = f"REC-{year_short_code(year_label)}-"
    rows = conn.execute(
        "SELECT receipt_number FROM finance_dues_events WHERE receipt_number LIKE ?",
        (f"{prefix}%",),
    ).fetchall()
    max_seq = 0
    for r in rows:
        num = str(r["receipt_number"] or "")
        if num.startswith(prefix):
            tail = num[len(prefix):]
            if tail.isdigit():
                max_seq = max(max_seq, int(tail))
    return f"{prefix}{max_seq + 1:04d}"


def _insert_ledger_row_in_tx(
    conn: sqlite3.Connection,
    *,
    year_row: dict[str, Any],
    entry_date: str,
    entry_type: str,
    direction: str,
    amount_cents: int,
    category_id: int,
    payment_method: str,
    label: str,
    counterparty: str = "",
    reference_code: str = "",
    notes: str = "",
    reversal_of_id: int | None = None,
    reversal_reason: str = "",
    member_id: int | None = None,
    receipt_filename: str = "",
    receipt_sha256: str = "",
    receipt_mime: str = "",
    actor: dict[str, Any],
    created_at: str | None = None,
) -> dict[str, Any]:
    ts = created_at or utc_now_iso()
    entry_uid = _next_entry_uid_in_tx(conn, int(year_row["id"]), str(year_row["label"]))
    prev_hash = _get_last_hash(conn, "finance_ledger", "entry_hash")
    row_data = {
        "entry_uid": entry_uid,
        "year_id": int(year_row["id"]),
        "entry_date": entry_date,
        "entry_type": entry_type,
        "direction": direction,
        "amount_cents": int(amount_cents),
        "category_id": int(category_id),
        "payment_method": payment_method,
        "label": label,
        "counterparty": counterparty,
        "reference_code": reference_code,
        "notes": notes,
        "reversal_of_id": reversal_of_id,
        "reversal_reason": reversal_reason,
        "member_id": member_id,
        "receipt_filename": receipt_filename,
        "receipt_sha256": receipt_sha256,
        "receipt_mime": receipt_mime,
        "created_by_user_id": int(actor["user_id"]),
        "created_by_username": str(actor["username"]),
        "created_by_name": str(actor["full_name"]),
        "created_at": ts,
        "prev_hash": prev_hash,
    }
    entry_hash = compute_ledger_hash(row_data)
    cur = conn.execute(
        """
        INSERT INTO finance_ledger (
            entry_uid, year_id, entry_date, entry_type, direction, amount_cents,
            category_id, payment_method, label, counterparty, reference_code, notes,
            reversal_of_id, reversal_reason, member_id,
            receipt_filename, receipt_sha256, receipt_mime,
            created_by_user_id, created_by_username, created_by_name, created_at,
            prev_hash, entry_hash
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row_data["entry_uid"],
            row_data["year_id"],
            row_data["entry_date"],
            row_data["entry_type"],
            row_data["direction"],
            row_data["amount_cents"],
            row_data["category_id"],
            row_data["payment_method"],
            row_data["label"],
            row_data["counterparty"],
            row_data["reference_code"],
            row_data["notes"],
            row_data["reversal_of_id"],
            row_data["reversal_reason"],
            row_data["member_id"],
            row_data["receipt_filename"],
            row_data["receipt_sha256"],
            row_data["receipt_mime"],
            row_data["created_by_user_id"],
            row_data["created_by_username"],
            row_data["created_by_name"],
            row_data["created_at"],
            row_data["prev_hash"],
            entry_hash,
        ),
    )
    row_data["id"] = int(cur.lastrowid)
    row_data["entry_hash"] = entry_hash
    return row_data


def _insert_dues_event_in_tx(
    conn: sqlite3.Connection,
    *,
    year_id: int,
    member_id: int,
    member_name_snapshot: str,
    member_status_snapshot: str,
    event_type: str,
    amount_cents: int,
    expected_cents_snapshot: int,
    receipt_number: str | None,
    ledger_entry_id: int | None,
    reversal_of_event_id: int | None,
    reason: str,
    actor: dict[str, Any],
    created_at: str | None = None,
) -> dict[str, Any]:
    ts = created_at or utc_now_iso()
    prev_hash = _get_last_hash(conn, "finance_dues_events", "event_hash")
    row_data = {
        "year_id": int(year_id),
        "member_id": int(member_id),
        "member_name_snapshot": str(member_name_snapshot),
        "member_status_snapshot": str(member_status_snapshot),
        "event_type": str(event_type),
        "amount_cents": int(amount_cents),
        "expected_cents_snapshot": int(expected_cents_snapshot),
        "receipt_number": receipt_number,
        "ledger_entry_id": ledger_entry_id,
        "reversal_of_event_id": reversal_of_event_id,
        "reason": str(reason or ""),
        "created_by_user_id": int(actor["user_id"]),
        "created_by_username": str(actor["username"]),
        "created_by_name": str(actor["full_name"]),
        "created_at": ts,
        "prev_hash": prev_hash,
    }
    event_hash = compute_dues_hash(row_data)
    cur = conn.execute(
        """
        INSERT INTO finance_dues_events (
            year_id, member_id, member_name_snapshot, member_status_snapshot,
            event_type, amount_cents, expected_cents_snapshot, receipt_number,
            ledger_entry_id, reversal_of_event_id, reason,
            created_by_user_id, created_by_username, created_by_name, created_at,
            prev_hash, event_hash
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row_data["year_id"],
            row_data["member_id"],
            row_data["member_name_snapshot"],
            row_data["member_status_snapshot"],
            row_data["event_type"],
            row_data["amount_cents"],
            row_data["expected_cents_snapshot"],
            row_data["receipt_number"],
            row_data["ledger_entry_id"],
            row_data["reversal_of_event_id"],
            row_data["reason"],
            row_data["created_by_user_id"],
            row_data["created_by_username"],
            row_data["created_by_name"],
            row_data["created_at"],
            row_data["prev_hash"],
            event_hash,
        ),
    )
    row_data["id"] = int(cur.lastrowid)
    row_data["event_hash"] = event_hash
    return row_data


def add_ledger_entry(
    conn: sqlite3.Connection,
    *,
    year_id: int,
    entry_date: str,
    entry_type: str,
    amount_cents: int,
    category_id: int,
    payment_method: str,
    label: str,
    counterparty: str = "",
    reference_code: str = "",
    notes: str = "",
    member_id: int | None = None,
    receipt_filename: str = "",
    receipt_sha256: str = "",
    receipt_mime: str = "",
    actor: dict[str, Any],
    ip_address: str = "",
) -> dict[str, Any]:
    if entry_type not in ("income", "expense"):
        raise ValueError("Type d'écriture invalide (recette ou dépense uniquement).")
    clean_date = validate_iso_date(entry_date, "Date de l'opération")
    if int(amount_cents) <= 0:
        raise ValueError("Le montant doit être strictement positif.")
    if payment_method not in PAYMENT_METHOD_MAP:
        raise ValueError("Mode de paiement invalide.")
    clean_label = (label or "").strip()[:180]
    if len(clean_label) < 2:
        raise ValueError("Veuillez saisir un libellé clair (au moins 2 caractères).")

    direction = "in" if entry_type == "income" else "out"
    ts = utc_now_iso()
    with finance_immediate_tx(conn):
        year_row = conn.execute("SELECT * FROM finance_years WHERE id = ?", (int(year_id),)).fetchone()
        if not year_row:
            raise ValueError("Exercice introuvable.")
        if year_row["status"] != "open":
            raise ValueError("Cet exercice est clôturé : aucune nouvelle écriture n'est autorisée.")
        cat = conn.execute(
            "SELECT id, name, kind FROM finance_categories WHERE id = ?", (int(category_id),)
        ).fetchone()
        if not cat or cat["kind"] != entry_type:
            raise ValueError("La catégorie sélectionnée ne correspond pas au type d'opération.")

        entry = _insert_ledger_row_in_tx(
            conn,
            year_row=dict(year_row),
            entry_date=clean_date,
            entry_type=entry_type,
            direction=direction,
            amount_cents=int(amount_cents),
            category_id=int(category_id),
            payment_method=payment_method,
            label=clean_label,
            counterparty=(counterparty or "").strip()[:140],
            reference_code=(reference_code or "").strip()[:80],
            notes=(notes or "").strip()[:800],
            member_id=int(member_id) if member_id else None,
            receipt_filename=receipt_filename,
            receipt_sha256=receipt_sha256,
            receipt_mime=receipt_mime,
            actor=actor,
            created_at=ts,
        )
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="ledger_entry_created",
            target_type="finance_ledger",
            target_id=entry["id"],
            details={
                "entry_uid": entry["entry_uid"],
                "year_label": year_row["label"],
                "entry_type": entry_type,
                "amount_cents": int(amount_cents),
                "category": cat["name"],
                "has_receipt": bool(receipt_filename),
            },
            ip_address=ip_address,
            created_at=ts,
        )
    return entry


def reverse_ledger_entry(
    conn: sqlite3.Connection,
    *,
    entry_id: int,
    reason: str,
    actor: dict[str, Any],
    ip_address: str = "",
) -> dict[str, Any]:
    clean_reason = (reason or "").strip()[:400]
    if len(clean_reason) < 3:
        raise ValueError("Un motif de contre-passation est obligatoire (au moins 3 caractères).")
    ts = utc_now_iso()
    today_iso = date.today().isoformat()

    with finance_immediate_tx(conn):
        orig = conn.execute("SELECT * FROM finance_ledger WHERE id = ?", (int(entry_id),)).fetchone()
        if not orig:
            raise ValueError("Écriture introuvable.")
        year_row = conn.execute(
            "SELECT * FROM finance_years WHERE id = ?", (int(orig["year_id"]),)
        ).fetchone()
        if not year_row or year_row["status"] != "open":
            raise ValueError("Impossible de contre-passer une écriture d'un exercice clôturé.")
        if orig["entry_type"] == "reversal":
            raise ValueError("Une contre-passation ne peut pas être annulée à son tour.")
        already = conn.execute(
            "SELECT entry_uid FROM finance_ledger WHERE reversal_of_id = ?", (int(entry_id),)
        ).fetchone()
        if already:
            raise ValueError(f"Cette écriture a déjà été contre-passée ({already['entry_uid']}).")

        opp_dir = "out" if orig["direction"] == "in" else "in"
        rev_label = f"Contre-passation de {orig['entry_uid']} — {orig['label']}"[:180]
        rev = _insert_ledger_row_in_tx(
            conn,
            year_row=dict(year_row),
            entry_date=today_iso,
            entry_type="reversal",
            direction=opp_dir,
            amount_cents=int(orig["amount_cents"]),
            category_id=int(orig["category_id"]),
            payment_method=str(orig["payment_method"]),
            label=rev_label,
            counterparty=str(orig["counterparty"] or ""),
            reference_code=str(orig["entry_uid"]),
            notes=f"Annulation de l'écriture {orig['entry_uid']}",
            reversal_of_id=int(orig["id"]),
            reversal_reason=clean_reason,
            member_id=int(orig["member_id"]) if orig["member_id"] is not None else None,
            actor=actor,
            created_at=ts,
        )

        # Si l'écriture annulée provient d'un encaissement de cotisation, annule aussi l'événement cotisation
        dues_orig = conn.execute(
            """
            SELECT * FROM finance_dues_events
            WHERE ledger_entry_id = ? AND event_type = 'payment'
            """,
            (int(orig["id"]),),
        ).fetchone()
        if dues_orig:
            dues_already = conn.execute(
                "SELECT id FROM finance_dues_events WHERE reversal_of_event_id = ?",
                (int(dues_orig["id"]),),
            ).fetchone()
            if not dues_already:
                _insert_dues_event_in_tx(
                    conn,
                    year_id=int(dues_orig["year_id"]),
                    member_id=int(dues_orig["member_id"]),
                    member_name_snapshot=str(dues_orig["member_name_snapshot"]),
                    member_status_snapshot=str(dues_orig["member_status_snapshot"]),
                    event_type="reversal",
                    amount_cents=int(dues_orig["amount_cents"]),
                    expected_cents_snapshot=int(dues_orig["expected_cents_snapshot"]),
                    receipt_number=None,
                    ledger_entry_id=int(rev["id"]),
                    reversal_of_event_id=int(dues_orig["id"]),
                    reason=clean_reason,
                    actor=actor,
                    created_at=ts,
                )

        _append_audit_in_tx(
            conn,
            actor=actor,
            action="ledger_entry_reversed",
            target_type="finance_ledger",
            target_id=rev["id"],
            details={
                "reversal_uid": rev["entry_uid"],
                "original_id": int(orig["id"]),
                "original_uid": orig["entry_uid"],
                "amount_cents": int(orig["amount_cents"]),
                "reason": clean_reason,
            },
            ip_address=ip_address,
            created_at=ts,
        )
    return rev


def correct_ledger_entry(
    conn: sqlite3.Connection,
    *,
    entry_id: int,
    entry_date: str | None = None,
    amount_cents: int | None = None,
    category_id: int | None = None,
    payment_method: str | None = None,
    label: str | None = None,
    counterparty: str | None = None,
    reference_code: str | None = None,
    notes: str | None = None,
    receipt_filename: str | None = None,
    receipt_sha256: str | None = None,
    receipt_mime: str | None = None,
    reason: str = "",
    actor: dict[str, Any],
    ip_address: str = "",
) -> dict[str, Any]:
    """Corrige une opération en 1 clic tout en préservant l'immutabilité (annulation + nouvelle ligne scellée)."""
    clean_reason = (reason or "").strip()[:400] or "Correction d'opération"
    ts = utc_now_iso()
    today_iso = date.today().isoformat()

    with finance_immediate_tx(conn):
        orig = conn.execute("SELECT * FROM finance_ledger WHERE id = ?", (int(entry_id),)).fetchone()
        if not orig:
            raise ValueError("Opération introuvable.")
        year_row = conn.execute(
            "SELECT * FROM finance_years WHERE id = ?", (int(orig["year_id"]),)
        ).fetchone()
        if not year_row or year_row["status"] != "open":
            raise ValueError("Impossible de modifier une opération d'une année clôturée.")
        if orig["entry_type"] not in ("income", "expense"):
            raise ValueError("Une annulation ne peut pas être modifiée.")
        if conn.execute(
            "SELECT id FROM finance_ledger WHERE reversal_of_id = ?", (int(entry_id),)
        ).fetchone():
            raise ValueError("Cette opération a déjà été annulée ou corrigée.")
        if orig["member_id"] is not None:
            dues_linked = conn.execute(
                "SELECT id FROM finance_dues_events WHERE ledger_entry_id = ?", (int(entry_id),)
            ).fetchone()
            if dues_linked:
                raise ValueError(
                    "Cette opération provient d'une cotisation membre : corrigez-la depuis l'onglet Cotisations."
                )

        new_date = validate_iso_date(entry_date, "Date") if entry_date is not None else str(orig["entry_date"])
        new_amount = int(amount_cents) if amount_cents is not None else int(orig["amount_cents"])
        if new_amount <= 0:
            raise ValueError("Le montant doit être supérieur à 0 DH.")
        new_cat_id = int(category_id) if category_id is not None else int(orig["category_id"])
        cat = conn.execute(
            "SELECT id, name, kind FROM finance_categories WHERE id = ?", (new_cat_id,)
        ).fetchone()
        if not cat or cat["kind"] != orig["entry_type"]:
            raise ValueError("La catégorie choisie ne correspond pas à ce type d'opération.")
        new_pm = payment_method if payment_method is not None else str(orig["payment_method"])
        if new_pm not in PAYMENT_METHOD_MAP:
            raise ValueError("Moyen de paiement invalide.")
        new_label = (label if label is not None else str(orig["label"])).strip()[:180]
        if len(new_label) < 2:
            raise ValueError("Veuillez indiquer une description claire.")
        new_cp = (counterparty if counterparty is not None else str(orig["counterparty"] or "")).strip()[:140]
        new_ref = (reference_code if reference_code is not None else str(orig["reference_code"] or "")).strip()[:80]
        new_notes = (notes if notes is not None else str(orig["notes"] or "")).strip()[:800]

        if receipt_filename:
            final_rec_file = receipt_filename
            final_rec_sha = receipt_sha256 or ""
            final_rec_mime = receipt_mime or ""
        else:
            final_rec_file = str(orig["receipt_filename"] or "")
            final_rec_sha = str(orig["receipt_sha256"] or "")
            final_rec_mime = str(orig["receipt_mime"] or "")

        opp_dir = "out" if orig["direction"] == "in" else "in"
        rev = _insert_ledger_row_in_tx(
            conn,
            year_row=dict(year_row),
            entry_date=today_iso,
            entry_type="reversal",
            direction=opp_dir,
            amount_cents=int(orig["amount_cents"]),
            category_id=int(orig["category_id"]),
            payment_method=str(orig["payment_method"]),
            label=f"Correction de {orig['entry_uid']} — {orig['label']}"[:180],
            counterparty=str(orig["counterparty"] or ""),
            reference_code=str(orig["entry_uid"]),
            notes=f"Remplacée par une version corrigée ({clean_reason})",
            reversal_of_id=int(orig["id"]),
            reversal_reason=clean_reason,
            member_id=None,
            actor=actor,
            created_at=ts,
        )

        new_entry = _insert_ledger_row_in_tx(
            conn,
            year_row=dict(year_row),
            entry_date=new_date,
            entry_type=str(orig["entry_type"]),
            direction=str(orig["direction"]),
            amount_cents=new_amount,
            category_id=new_cat_id,
            payment_method=new_pm,
            label=new_label,
            counterparty=new_cp,
            reference_code=new_ref,
            notes=new_notes,
            member_id=None,
            receipt_filename=final_rec_file,
            receipt_sha256=final_rec_sha,
            receipt_mime=final_rec_mime,
            actor=actor,
            created_at=ts,
        )

        _append_audit_in_tx(
            conn,
            actor=actor,
            action="ledger_entry_corrected",
            target_type="finance_ledger",
            target_id=new_entry["id"],
            details={
                "old_uid": orig["entry_uid"],
                "reversal_uid": rev["entry_uid"],
                "entry_uid": new_entry["entry_uid"],
                "old_amount_cents": int(orig["amount_cents"]),
                "amount_cents": new_amount,
                "reason": clean_reason,
                "has_receipt": bool(final_rec_file),
            },
            ip_address=ip_address,
            created_at=ts,
        )
    return new_entry


def list_ledger_paginated(
    conn: sqlite3.Connection,
    *,
    year_id: int,
    entry_type: str = "",
    category_id: int = 0,
    payment_method: str = "",
    has_receipt: str = "",
    date_from: str = "",
    date_to: str = "",
    q: str = "",
    include_cancelled: bool = True,
    exclude_dues: bool = False,
    page: int = 1,
    per_page: int = 20,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    conds = ["l.year_id = ?"]
    params: list[Any] = [int(year_id)]

    if entry_type in ("income", "expense", "reversal"):
        conds.append("l.entry_type = ?")
        params.append(entry_type)
    if not include_cancelled and entry_type != "reversal":
        conds.append("l.entry_type != 'reversal'")
        conds.append("NOT EXISTS (SELECT 1 FROM finance_ledger r WHERE r.reversal_of_id = l.id)")
    if exclude_dues:
        conds.append("NOT EXISTS (SELECT 1 FROM finance_dues_events de WHERE de.ledger_entry_id = l.id)")
    if category_id and int(category_id) > 0:
        conds.append("l.category_id = ?")
        params.append(int(category_id))
    if payment_method in PAYMENT_METHOD_MAP:
        conds.append("l.payment_method = ?")
        params.append(payment_method)
    if has_receipt == "yes":
        conds.append("COALESCE(l.receipt_filename, '') != ''")
    elif has_receipt == "no":
        conds.append("COALESCE(l.receipt_filename, '') = ''")
    if date_from:
        try:
            d_from = validate_iso_date(date_from)
            conds.append("l.entry_date >= ?")
            params.append(d_from)
        except ValueError:
            pass
    if date_to:
        try:
            d_to = validate_iso_date(date_to)
            conds.append("l.entry_date <= ?")
            params.append(d_to)
        except ValueError:
            pass
    clean_q = (q or "").strip()[:120]
    if clean_q:
        like = f"%{clean_q}%"
        conds.append(
            "(l.entry_uid LIKE ? OR l.label LIKE ? OR l.counterparty LIKE ? "
            "OR l.reference_code LIKE ? OR l.notes LIKE ? OR c.name LIKE ? "
            "OR l.created_by_name LIKE ? OR COALESCE(m.member_code, '') LIKE ?)"
        )
        params.extend([like, like, like, like, like, like, like, like])

    where_sql = " AND ".join(conds)
    total = conn.execute(
        f"""
        SELECT COUNT(*)
        FROM finance_ledger l
        JOIN finance_categories c ON c.id = l.category_id
        LEFT JOIN members m ON m.id = l.member_id
        WHERE {where_sql}
        """,
        params,
    ).fetchone()[0]
    pag = build_pagination(page, per_page, int(total))

    rows = conn.execute(
        f"""
        SELECT
            l.*,
            c.name AS category_name,
            c.kind AS category_kind,
            rev.entry_uid AS reversed_by_uid,
            rev.reversal_reason AS reversed_by_reason,
            rev.created_at AS reversed_by_at,
            orig.entry_uid AS reversal_of_uid,
            d.receipt_number AS dues_receipt_number,
            CASE
                WHEN l.member_id IS NOT NULL
                THEN COALESCE(NULLIF(TRIM(m.member_code), ''), 'ANEM-' || printf('%04d', l.member_id))
                ELSE ''
            END AS member_code
        FROM finance_ledger l
        JOIN finance_categories c ON c.id = l.category_id
        LEFT JOIN finance_ledger rev ON rev.reversal_of_id = l.id
        LEFT JOIN finance_ledger orig ON orig.id = l.reversal_of_id
        LEFT JOIN finance_dues_events d ON d.ledger_entry_id = l.id AND d.event_type = 'payment'
        LEFT JOIN members m ON m.id = l.member_id
        WHERE {where_sql}
        ORDER BY l.entry_date DESC, l.id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, pag["per_page"], pag["offset"]],
    ).fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["entry_type_label"] = ENTRY_TYPE_LABELS.get(item["entry_type"], item["entry_type"])
        item["payment_method_label"] = PAYMENT_METHOD_MAP.get(item["payment_method"], item["payment_method"])
        item["is_reversed"] = bool(item.get("reversed_by_uid"))
        item["can_reverse"] = (item["entry_type"] != "reversal") and not item["is_reversed"]
        item["can_correct"] = (
            item["entry_type"] in ("income", "expense")
            and not item["is_reversed"]
            and not item.get("dues_receipt_number")
            and item.get("member_id") is None
        )
        items.append(item)
    return items, pag


# ---------------------------------------------------------------------------
# Cotisations reliées à la table `members` (finance_dues_events)
# ---------------------------------------------------------------------------

def expected_dues_for_status(year_row: dict[str, Any], profile_status: str) -> int:
    st = (profile_status or "").strip()
    if st == "Stagiaire":
        return int(year_row.get("default_dues_stagiaire_cents") or 0)
    if st == "Travailleur":
        return int(year_row.get("default_dues_travailleur_cents") or 0)
    if st == "Autre":
        return int(year_row.get("default_dues_autre_cents") or 0)
    return int(year_row.get("default_dues_etudiant_cents") or 0)


def compute_dues_summary_only(conn: sqlite3.Connection, year_row: dict[str, Any]) -> dict[str, Any]:
    """Calcule rapidement la synthèse cotisations sans charger tous les champs texte des membres."""
    year_id = int(year_row["id"])
    members = conn.execute("SELECT id, profile_status FROM members").fetchall()
    events = conn.execute(
        """
        SELECT id, member_id, event_type, amount_cents, reversal_of_event_id
        FROM finance_dues_events
        WHERE year_id = ?
        ORDER BY id ASC
        """,
        (year_id,),
    ).fetchall()

    events_by_member: dict[int, list[sqlite3.Row]] = {}
    for ev in events:
        events_by_member.setdefault(int(ev["member_id"]), []).append(ev)

    summary = {
        "total_members": 0,
        "paid_count": 0,
        "partial_count": 0,
        "exempt_count": 0,
        "unpaid_count": 0,
        "total_collected_cents": 0,
        "total_expected_cents": 0,
        "archived_collected_cents": 0,
        "archived_paid_count": 0,
        "recovery_rate_pct": 0.0,
        "by_profile": {
            st: {
                "profile": st,
                "total": 0,
                "paid": 0,
                "partial": 0,
                "exempt": 0,
                "unpaid": 0,
                "collected_cents": 0,
                "expected_cents": 0,
            }
            for st in MEMBER_PROFILE_STATUSES
        },
    }

    for m in members:
        prof = (m["profile_status"] or "").strip()
        if prof not in MEMBER_PROFILE_STATUSES:
            prof = "Étudiant"
        expected_cents = expected_dues_for_status(year_row, prof)
        m_events = events_by_member.get(int(m["id"]), [])
        reversed_ids = {
            int(e["reversal_of_event_id"])
            for e in m_events
            if e["event_type"] == "reversal" and e["reversal_of_event_id"] is not None
        }
        has_exemption = False
        paid_total = 0
        rev_total = 0
        for e in m_events:
            et = e["event_type"]
            if et == "payment":
                paid_total += int(e["amount_cents"])
            elif et == "reversal":
                rev_total += int(e["amount_cents"])
            elif et == "exemption" and int(e["id"]) not in reversed_ids:
                has_exemption = True

        net_paid = max(0, paid_total - rev_total)
        summary["total_members"] += 1
        summary["total_collected_cents"] += net_paid
        pstat = summary["by_profile"][prof]
        pstat["total"] += 1
        pstat["collected_cents"] += net_paid
        if has_exemption:
            summary["exempt_count"] += 1
            pstat["exempt"] += 1
        else:
            summary["total_expected_cents"] += expected_cents
            pstat["expected_cents"] += expected_cents
            if (expected_cents > 0 and net_paid >= expected_cents) or (expected_cents == 0 and net_paid > 0):
                summary["paid_count"] += 1
                pstat["paid"] += 1
            elif net_paid > 0:
                summary["partial_count"] += 1
                pstat["partial"] += 1
            else:
                summary["unpaid_count"] += 1
                pstat["unpaid"] += 1

    # Garde les totaux encaissés cohérents avec la caisse même si un membre ayant déjà payé a été supprimé ensuite
    current_member_ids = {int(m["id"]) for m in members}
    for mid, orphan_events in events_by_member.items():
        if mid in current_member_ids:
            continue
        paid_total = sum(int(e["amount_cents"]) for e in orphan_events if e["event_type"] == "payment")
        rev_total = sum(int(e["amount_cents"]) for e in orphan_events if e["event_type"] == "reversal")
        net_orphan = max(0, paid_total - rev_total)
        if net_orphan > 0:
            summary["total_collected_cents"] += net_orphan
            summary["archived_collected_cents"] += net_orphan
            summary["archived_paid_count"] += 1

    if summary["total_expected_cents"] > 0:
        summary["recovery_rate_pct"] = round(
            min(100.0, (summary["total_collected_cents"] * 100.0) / summary["total_expected_cents"]), 1
        )
    else:
        non_exempt = summary["total_members"] - summary["exempt_count"]
        summary["recovery_rate_pct"] = (
            round((summary["paid_count"] * 100.0) / non_exempt, 1) if non_exempt > 0 else 0.0
        )
    return summary


def compute_dues_overview(
    conn: sqlite3.Connection,
    year_row: dict[str, Any],
    *,
    status_filter: str = "",
    profile_filter: str = "",
    q: str = "",
    page: int = 1,
    per_page: int = 25,
) -> dict[str, Any]:
    """Calcule l'état temps réel des cotisations pour tous les membres recensés."""
    year_id = int(year_row["id"])
    members = conn.execute(
        """
        SELECT id,
               COALESCE(NULLIF(TRIM(member_code), ''), 'ANEM-' || printf('%04d', id)) AS member_code,
               full_name, school, field_of_study, whatsapp, whatsapp_display,
               email, district, profile_status, created_at
        FROM members
        ORDER BY LOWER(full_name) ASC, id ASC
        """
    ).fetchall()

    events = conn.execute(
        """
        SELECT *
        FROM finance_dues_events
        WHERE year_id = ?
        ORDER BY id ASC
        """,
        (year_id,),
    ).fetchall()

    events_by_member: dict[int, list[dict[str, Any]]] = {}
    for ev in events:
        events_by_member.setdefault(int(ev["member_id"]), []).append(dict(ev))

    all_rows: list[dict[str, Any]] = []
    summary = {
        "total_members": 0,
        "paid_count": 0,
        "partial_count": 0,
        "exempt_count": 0,
        "unpaid_count": 0,
        "total_collected_cents": 0,
        "total_expected_cents": 0,
        "archived_collected_cents": 0,
        "archived_paid_count": 0,
        "recovery_rate_pct": 0.0,
        "by_profile": {
            st: {
                "profile": st,
                "total": 0,
                "paid": 0,
                "partial": 0,
                "exempt": 0,
                "unpaid": 0,
                "collected_cents": 0,
                "expected_cents": 0,
            }
            for st in MEMBER_PROFILE_STATUSES
        },
    }

    for m in members:
        m_dict = dict(m)
        prof = (m_dict.get("profile_status") or "").strip()
        if prof not in MEMBER_PROFILE_STATUSES:
            prof = "Étudiant"
        m_dict["profile_status"] = prof
        expected_cents = expected_dues_for_status(year_row, prof)

        m_events = events_by_member.get(int(m_dict["id"]), [])
        reversed_ids = {
            int(e["reversal_of_event_id"])
            for e in m_events
            if e["event_type"] == "reversal" and e.get("reversal_of_event_id") is not None
        }

        active_payments: list[dict[str, Any]] = []
        active_exemption: dict[str, Any] | None = None
        paid_total = 0
        rev_total = 0

        for e in m_events:
            eid = int(e["id"])
            if e["event_type"] == "payment":
                paid_total += int(e["amount_cents"])
                if eid not in reversed_ids:
                    active_payments.append(e)
            elif e["event_type"] == "reversal":
                rev_total += int(e["amount_cents"])
            elif e["event_type"] == "exemption":
                if eid not in reversed_ids:
                    active_exemption = e

        net_paid = max(0, paid_total - rev_total)
        if active_exemption is not None:
            dues_status = "Exonéré"
            remaining_cents = 0
        elif (expected_cents > 0 and net_paid >= expected_cents) or (expected_cents == 0 and net_paid > 0):
            dues_status = "Payé"
            remaining_cents = 0
        elif net_paid > 0:
            dues_status = "Partiel"
            remaining_cents = max(0, expected_cents - net_paid)
        else:
            dues_status = "Non payé"
            remaining_cents = expected_cents

        m_dict["expected_cents"] = expected_cents
        m_dict["paid_cents"] = net_paid
        m_dict["remaining_cents"] = remaining_cents
        m_dict["dues_status"] = dues_status
        m_dict["active_payments"] = active_payments
        m_dict["active_exemption"] = active_exemption
        m_dict["latest_receipt"] = active_payments[-1]["receipt_number"] if active_payments else ""
        all_rows.append(m_dict)

        summary["total_members"] += 1
        summary["total_collected_cents"] += net_paid
        pstat = summary["by_profile"][prof]
        pstat["total"] += 1
        pstat["collected_cents"] += net_paid
        if dues_status == "Exonéré":
            summary["exempt_count"] += 1
            pstat["exempt"] += 1
        else:
            summary["total_expected_cents"] += expected_cents
            pstat["expected_cents"] += expected_cents
            if dues_status == "Payé":
                summary["paid_count"] += 1
                pstat["paid"] += 1
            elif dues_status == "Partiel":
                summary["partial_count"] += 1
                pstat["partial"] += 1
            else:
                summary["unpaid_count"] += 1
                pstat["unpaid"] += 1

    # Garde les totaux encaissés cohérents avec la caisse même si un membre ayant déjà payé a été supprimé ensuite
    current_member_ids = {int(m["id"]) for m in members}
    for mid, orphan_events in events_by_member.items():
        if mid in current_member_ids:
            continue
        paid_total = sum(int(e["amount_cents"]) for e in orphan_events if e["event_type"] == "payment")
        rev_total = sum(int(e["amount_cents"]) for e in orphan_events if e["event_type"] == "reversal")
        net_orphan = max(0, paid_total - rev_total)
        if net_orphan > 0:
            summary["total_collected_cents"] += net_orphan
            summary["archived_collected_cents"] += net_orphan
            summary["archived_paid_count"] += 1

    if summary["total_expected_cents"] > 0:
        summary["recovery_rate_pct"] = round(
            min(100.0, (summary["total_collected_cents"] * 100.0) / summary["total_expected_cents"]), 1
        )
    else:
        non_exempt = summary["total_members"] - summary["exempt_count"]
        summary["recovery_rate_pct"] = (
            round((summary["paid_count"] * 100.0) / non_exempt, 1) if non_exempt > 0 else 0.0
        )

    # Filtres d'affichage
    clean_q = (q or "").strip().lower()
    filtered: list[dict[str, Any]] = []
    for r in all_rows:
        if status_filter in ("Payé", "Partiel", "Exonéré", "Non payé") and r["dues_status"] != status_filter:
            continue
        if profile_filter in MEMBER_PROFILE_STATUSES and r["profile_status"] != profile_filter:
            continue
        if clean_q:
            hay = " ".join(
                [
                    r.get("member_code") or "",
                    r.get("full_name") or "",
                    r.get("school") or "",
                    r.get("field_of_study") or "",
                    r.get("district") or "",
                    r.get("whatsapp") or "",
                    r.get("whatsapp_display") or "",
                    r.get("latest_receipt") or "",
                ]
            ).lower()
            if clean_q not in hay:
                continue
        filtered.append(r)

    pag = build_pagination(page, per_page, len(filtered))
    page_items = filtered[pag["offset"] : pag["offset"] + pag["per_page"]]

    return {
        "summary": summary,
        "all_rows": all_rows,
        "rows": page_items,
        "pagination": pag,
    }


def record_dues_payment(
    conn: sqlite3.Connection,
    *,
    year_id: int,
    member_id: int,
    amount_cents: int,
    payment_method: str,
    entry_date: str,
    notes: str = "",
    receipt_filename: str = "",
    receipt_sha256: str = "",
    receipt_mime: str = "",
    actor: dict[str, Any],
    ip_address: str = "",
) -> dict[str, Any]:
    """Encaisse une cotisation en créant simultanément finance_ledger + finance_dues_events (BEGIN IMMEDIATE)."""
    if int(amount_cents) <= 0:
        raise ValueError("Le montant de la cotisation doit être strictement supérieur à 0 DH.")
    if payment_method not in PAYMENT_METHOD_MAP:
        raise ValueError("Mode de paiement invalide.")
    clean_date = validate_iso_date(entry_date, "Date d'encaissement")
    ts = utc_now_iso()

    with finance_immediate_tx(conn):
        year_row = conn.execute("SELECT * FROM finance_years WHERE id = ?", (int(year_id),)).fetchone()
        if not year_row:
            raise ValueError("Exercice introuvable.")
        if year_row["status"] != "open":
            raise ValueError("Cet exercice est clôturé : impossible d'encaisser une cotisation.")
        member = conn.execute("SELECT * FROM members WHERE id = ?", (int(member_id),)).fetchone()
        if not member:
            raise ValueError("Membre introuvable dans le recensement.")

        cat = conn.execute(
            "SELECT id FROM finance_categories WHERE kind = 'income' AND name = 'Cotisations' LIMIT 1"
        ).fetchone()
        if not cat:
            cat = conn.execute(
                "SELECT id FROM finance_categories WHERE kind = 'income' ORDER BY sort_order ASC, id ASC LIMIT 1"
            ).fetchone()
        if not cat:
            raise ValueError("Catégorie « Cotisations » introuvable.")

        prof = (member["profile_status"] or "Étudiant").strip() or "Étudiant"
        expected_cents = expected_dues_for_status(dict(year_row), prof)
        receipt_num = _next_receipt_number_in_tx(conn, int(year_id), str(year_row["label"]))

        ledger = _insert_ledger_row_in_tx(
            conn,
            year_row=dict(year_row),
            entry_date=clean_date,
            entry_type="income",
            direction="in",
            amount_cents=int(amount_cents),
            category_id=int(cat["id"]),
            payment_method=payment_method,
            label=f"Cotisation {year_row['label']} — {member['full_name']}"[:180],
            counterparty=str(member["full_name"])[:140],
            reference_code=receipt_num,
            notes=(notes or "").strip()[:500],
            member_id=int(member["id"]),
            receipt_filename=receipt_filename,
            receipt_sha256=receipt_sha256,
            receipt_mime=receipt_mime,
            actor=actor,
            created_at=ts,
        )

        dues_ev = _insert_dues_event_in_tx(
            conn,
            year_id=int(year_id),
            member_id=int(member["id"]),
            member_name_snapshot=str(member["full_name"]),
            member_status_snapshot=prof,
            event_type="payment",
            amount_cents=int(amount_cents),
            expected_cents_snapshot=expected_cents,
            receipt_number=receipt_num,
            ledger_entry_id=int(ledger["id"]),
            reversal_of_event_id=None,
            reason=(notes or "").strip()[:300],
            actor=actor,
            created_at=ts,
        )

        _append_audit_in_tx(
            conn,
            actor=actor,
            action="dues_payment_recorded",
            target_type="finance_dues_event",
            target_id=dues_ev["id"],
            details={
                "receipt_number": receipt_num,
                "entry_uid": ledger["entry_uid"],
                "year_label": year_row["label"],
                "member_id": int(member["id"]),
                "member_name": member["full_name"],
                "amount_cents": int(amount_cents),
                "payment_method": payment_method,
            },
            ip_address=ip_address,
            created_at=ts,
        )
    return {"dues_event": dues_ev, "ledger_entry": ledger, "receipt_number": receipt_num}


def record_dues_exemption(
    conn: sqlite3.Connection,
    *,
    year_id: int,
    member_id: int,
    reason: str,
    actor: dict[str, Any],
    ip_address: str = "",
) -> dict[str, Any]:
    clean_reason = (reason or "").strip()[:400]
    if len(clean_reason) < 3:
        raise ValueError("Un motif d'exonération est obligatoire (au moins 3 caractères).")
    ts = utc_now_iso()

    with finance_immediate_tx(conn):
        year_row = conn.execute("SELECT * FROM finance_years WHERE id = ?", (int(year_id),)).fetchone()
        if not year_row:
            raise ValueError("Exercice introuvable.")
        if year_row["status"] != "open":
            raise ValueError("Cet exercice est clôturé.")
        member = conn.execute("SELECT * FROM members WHERE id = ?", (int(member_id),)).fetchone()
        if not member:
            raise ValueError("Membre introuvable.")

        # Empêche une double exonération active
        active_ex = conn.execute(
            """
            SELECT e.id FROM finance_dues_events e
            WHERE e.year_id = ? AND e.member_id = ? AND e.event_type = 'exemption'
              AND NOT EXISTS (
                  SELECT 1 FROM finance_dues_events r WHERE r.reversal_of_event_id = e.id
              )
            """,
            (int(year_id), int(member_id)),
        ).fetchone()
        if active_ex:
            raise ValueError("Ce membre bénéficie déjà d'une exonération active sur cet exercice.")

        prof = (member["profile_status"] or "Étudiant").strip() or "Étudiant"
        expected_cents = expected_dues_for_status(dict(year_row), prof)
        dues_ev = _insert_dues_event_in_tx(
            conn,
            year_id=int(year_id),
            member_id=int(member["id"]),
            member_name_snapshot=str(member["full_name"]),
            member_status_snapshot=prof,
            event_type="exemption",
            amount_cents=0,
            expected_cents_snapshot=expected_cents,
            receipt_number=None,
            ledger_entry_id=None,
            reversal_of_event_id=None,
            reason=clean_reason,
            actor=actor,
            created_at=ts,
        )
        _append_audit_in_tx(
            conn,
            actor=actor,
            action="dues_exemption_recorded",
            target_type="finance_dues_event",
            target_id=dues_ev["id"],
            details={
                "year_label": year_row["label"],
                "member_id": int(member["id"]),
                "member_name": member["full_name"],
                "reason": clean_reason,
            },
            ip_address=ip_address,
            created_at=ts,
        )
    return dues_ev


def reverse_dues_event(
    conn: sqlite3.Connection,
    *,
    event_id: int,
    reason: str,
    actor: dict[str, Any],
    ip_address: str = "",
) -> dict[str, Any]:
    """Annule un paiement (avec contre-passation simultanée dans finance_ledger) ou une exonération."""
    clean_reason = (reason or "").strip()[:400]
    if len(clean_reason) < 3:
        raise ValueError("Un motif d'annulation est obligatoire (au moins 3 caractères).")
    ts = utc_now_iso()
    today_iso = date.today().isoformat()

    with finance_immediate_tx(conn):
        orig = conn.execute(
            "SELECT * FROM finance_dues_events WHERE id = ?", (int(event_id),)
        ).fetchone()
        if not orig:
            raise ValueError("Événement de cotisation introuvable.")
        year_row = conn.execute(
            "SELECT * FROM finance_years WHERE id = ?", (int(orig["year_id"]),)
        ).fetchone()
        if not year_row or year_row["status"] != "open":
            raise ValueError("Impossible d'annuler une cotisation sur un exercice clôturé.")
        if orig["event_type"] == "reversal":
            raise ValueError("Une annulation ne peut pas être annulée à son tour.")
        if conn.execute(
            "SELECT id FROM finance_dues_events WHERE reversal_of_event_id = ?", (int(event_id),)
        ).fetchone():
            raise ValueError("Cet événement de cotisation a déjà été annulé.")

        rev_ledger_id: int | None = None
        rev_ledger_uid = ""
        if orig["event_type"] == "payment" and orig["ledger_entry_id"]:
            orig_ledger = conn.execute(
                "SELECT * FROM finance_ledger WHERE id = ?", (int(orig["ledger_entry_id"]),)
            ).fetchone()
            if orig_ledger:
                existing_rev = conn.execute(
                    "SELECT id, entry_uid FROM finance_ledger WHERE reversal_of_id = ?",
                    (int(orig_ledger["id"]),),
                ).fetchone()
                if existing_rev:
                    rev_ledger_id = int(existing_rev["id"])
                    rev_ledger_uid = str(existing_rev["entry_uid"])
                else:
                    opp_dir = "out" if orig_ledger["direction"] == "in" else "in"
                    rev_ledger = _insert_ledger_row_in_tx(
                        conn,
                        year_row=dict(year_row),
                        entry_date=today_iso,
                        entry_type="reversal",
                        direction=opp_dir,
                        amount_cents=int(orig_ledger["amount_cents"]),
                        category_id=int(orig_ledger["category_id"]),
                        payment_method=str(orig_ledger["payment_method"]),
                        label=f"Annulation cotisation {orig['receipt_number'] or orig_ledger['entry_uid']} — {orig['member_name_snapshot']}"[:180],
                        counterparty=str(orig["member_name_snapshot"])[:140],
                        reference_code=str(orig["receipt_number"] or orig_ledger["entry_uid"]),
                        notes=f"Contre-passation de {orig_ledger['entry_uid']}",
                        reversal_of_id=int(orig_ledger["id"]),
                        reversal_reason=clean_reason,
                        member_id=int(orig["member_id"]),
                        actor=actor,
                        created_at=ts,
                    )
                    rev_ledger_id = int(rev_ledger["id"])
                    rev_ledger_uid = str(rev_ledger["entry_uid"])

        rev_ev = _insert_dues_event_in_tx(
            conn,
            year_id=int(orig["year_id"]),
            member_id=int(orig["member_id"]),
            member_name_snapshot=str(orig["member_name_snapshot"]),
            member_status_snapshot=str(orig["member_status_snapshot"]),
            event_type="reversal",
            amount_cents=int(orig["amount_cents"]),
            expected_cents_snapshot=int(orig["expected_cents_snapshot"]),
            receipt_number=None,
            ledger_entry_id=rev_ledger_id,
            reversal_of_event_id=int(orig["id"]),
            reason=clean_reason,
            actor=actor,
            created_at=ts,
        )

        _append_audit_in_tx(
            conn,
            actor=actor,
            action="dues_event_reversed",
            target_type="finance_dues_event",
            target_id=rev_ev["id"],
            details={
                "original_event_id": int(orig["id"]),
                "original_type": orig["event_type"],
                "original_receipt": orig["receipt_number"] or "",
                "reversal_ledger_uid": rev_ledger_uid,
                "amount_cents": int(orig["amount_cents"]),
                "reason": clean_reason,
            },
            ip_address=ip_address,
            created_at=ts,
        )
    return rev_ev


def get_dues_receipt_details(conn: sqlite3.Connection, receipt_number: str) -> dict[str, Any] | None:
    """Charge un reçu de cotisation imprimable avec statut à jour et lien WhatsApp 1 clic."""
    clean_num = (receipt_number or "").strip().upper()
    row = conn.execute(
        """
        SELECT
            e.*,
            y.label AS year_label,
            y.start_date AS year_start_date,
            y.end_date AS year_end_date,
            y.default_dues_etudiant_cents,
            y.default_dues_stagiaire_cents,
            y.default_dues_travailleur_cents,
            y.default_dues_autre_cents,
            l.entry_uid,
            l.entry_date,
            l.payment_method,
            l.notes AS ledger_notes,
            m.whatsapp,
            m.whatsapp_display,
            m.school,
            m.district,
            COALESCE(NULLIF(TRIM(m.member_code), ''), 'ANEM-' || printf('%04d', e.member_id)) AS member_code,
            rev.id AS reversal_event_id,
            rev.reason AS reversal_reason,
            rev.created_at AS reversed_at
        FROM finance_dues_events e
        JOIN finance_years y ON y.id = e.year_id
        LEFT JOIN finance_ledger l ON l.id = e.ledger_entry_id
        LEFT JOIN members m ON m.id = e.member_id
        LEFT JOIN finance_dues_events rev ON rev.reversal_of_event_id = e.id
        WHERE UPPER(e.receipt_number) = ? AND e.event_type = 'payment'
        """,
        (clean_num,),
    ).fetchone()
    if not row:
        return None
    data = dict(row)

    # Calcule le cumul payé et le reste à payer du membre sur cet exercice
    m_events = conn.execute(
        "SELECT event_type, amount_cents FROM finance_dues_events WHERE year_id = ? AND member_id = ?",
        (int(data["year_id"]), int(data["member_id"])),
    ).fetchall()
    net_paid = sum(int(r["amount_cents"]) for r in m_events if r["event_type"] == "payment") - sum(
        int(r["amount_cents"]) for r in m_events if r["event_type"] == "reversal"
    )
    net_paid = max(0, net_paid)
    expected = int(data["expected_cents_snapshot"] or 0)
    remaining = max(0, expected - net_paid)

    data["net_paid_year_cents"] = net_paid
    data["remaining_cents"] = remaining
    data["is_reversed"] = bool(data.get("reversal_event_id"))
    data["payment_method_label"] = PAYMENT_METHOD_MAP.get(
        data.get("payment_method") or "", data.get("payment_method") or ""
    )

    wa_raw = data.get("whatsapp") or ""
    if wa_raw:
        if remaining > 0 and not data["is_reversed"]:
            status_txt = f"Reste à payer : {format_dh(remaining)} (paiement partiel)."
        elif data["is_reversed"]:
            status_txt = "Attention : ce reçu a été annulé (contre-passé)."
        else:
            status_txt = "Cotisation entièrement soldée. Merci pour votre contribution !"
        wa_msg = (
            f"Salam {data['member_name_snapshot']},\n"
            f"Voici le récapitulatif de votre cotisation ANEM Rabat ({data['year_label']}) :\n"
            f"• ID Membre : {data['member_code']}\n"
            f"• Reçu n° : {data['receipt_number']}\n"
            f"• Montant versé : {format_dh(data['amount_cents'])}\n"
            f"• Mode : {data['payment_method_label']}\n"
            f"• Date : {data.get('entry_date') or data['created_at'][:10]}\n"
            f"{status_txt}"
        )
        data["whatsapp_url"] = build_whatsapp_url(wa_raw, wa_msg)
        data["whatsapp_display"] = data.get("whatsapp_display") or format_whatsapp_display(wa_raw)
    else:
        data["whatsapp_url"] = ""
        data["whatsapp_display"] = ""
    return data


# ---------------------------------------------------------------------------
# Vérification d'intégrité SHA-256 (chaînes + fichiers + triggers)
# ---------------------------------------------------------------------------

def verify_finance_integrity(
    conn: sqlite3.Connection,
    *,
    actor: dict[str, Any] | None = None,
    ip_address: str = "",
    record_audit: bool = False,
) -> dict[str, Any]:
    checked_at = utc_now_iso()

    def _verify_chain(table: str, hash_col: str, fn) -> dict[str, Any]:
        rows = conn.execute(f"SELECT * FROM {table} ORDER BY id ASC").fetchall()
        expected_prev = "GENESIS"
        errors: list[dict[str, Any]] = []
        head_hash = "GENESIS"
        for r in rows:
            d = dict(r)
            if str(d["prev_hash"]) != expected_prev:
                errors.append(
                    {
                        "id": int(d["id"]),
                        "reason": f"Chaînage rompu (prev_hash différent du hash précédent sur {table} #{d['id']}).",
                    }
                )
            recomputed = fn(d)
            if str(d[hash_col]) != recomputed:
                errors.append(
                    {
                        "id": int(d["id"]),
                        "reason": f"Empreinte SHA-256 modifiée sur {table} #{d['id']}.",
                    }
                )
            expected_prev = str(d[hash_col])
            head_hash = expected_prev
        return {
            "ok": len(errors) == 0,
            "count": len(rows),
            "head_hash": head_hash,
            "errors": errors,
        }

    ledger_res = _verify_chain("finance_ledger", "entry_hash", compute_ledger_hash)
    dues_res = _verify_chain("finance_dues_events", "event_hash", compute_dues_hash)
    audit_res = _verify_chain("finance_audit_log", "log_hash", compute_audit_hash)

    # Vérification SHA-256 des justificatifs privés sur disque
    receipt_rows = conn.execute(
        """
        SELECT id, entry_uid, receipt_filename, receipt_sha256
        FROM finance_ledger
        WHERE COALESCE(receipt_filename, '') != ''
        ORDER BY id ASC
        """
    ).fetchall()
    receipt_errors: list[dict[str, Any]] = []
    for r in receipt_rows:
        abs_path = resolve_receipt_path(str(r["receipt_filename"]))
        if abs_path is None:
            receipt_errors.append(
                {
                    "id": int(r["id"]),
                    "entry_uid": r["entry_uid"],
                    "reason": f"Justificatif introuvable ou chemin invalide ({r['receipt_filename']}).",
                }
            )
            continue
        actual_sha = hashlib.sha256(abs_path.read_bytes()).hexdigest()
        if actual_sha != str(r["receipt_sha256"] or ""):
            receipt_errors.append(
                {
                    "id": int(r["id"]),
                    "entry_uid": r["entry_uid"],
                    "reason": f"Empreinte SHA-256 du fichier justificatif modifiée ({r['entry_uid']}).",
                }
            )

    # Vérification de la présence des 6 triggers d'immutabilité SQLite
    existing_triggers = {
        r["name"]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall()
    }
    missing_triggers = [t for t in _REQUIRED_TRIGGERS if t not in existing_triggers]

    overall_ok = (
        ledger_res["ok"]
        and dues_res["ok"]
        and audit_res["ok"]
        and len(receipt_errors) == 0
        and len(missing_triggers) == 0
    )

    result = {
        "ok": overall_ok,
        "checked_at": checked_at,
        "ledger": ledger_res,
        "dues": dues_res,
        "audit": audit_res,
        "receipts": {
            "ok": len(receipt_errors) == 0,
            "count": len(receipt_rows),
            "errors": receipt_errors,
        },
        "triggers": {
            "ok": len(missing_triggers) == 0,
            "missing": missing_triggers,
        },
    }

    if record_audit and actor is not None:
        log_finance_audit(
            conn,
            actor=actor,
            action="integrity_verified",
            target_type="finance_integrity",
            target_id="all",
            details={
                "ok": overall_ok,
                "ledger_count": ledger_res["count"],
                "ledger_head": ledger_res["head_hash"][:16],
                "dues_count": dues_res["count"],
                "audit_count": audit_res["count"],
                "receipts_count": len(receipt_rows),
                "errors_total": (
                    len(ledger_res["errors"])
                    + len(dues_res["errors"])
                    + len(audit_res["errors"])
                    + len(receipt_errors)
                    + len(missing_triggers)
                ),
            },
            ip_address=ip_address,
        )
    return result


_INTEGRITY_CACHE_LOCK = threading.Lock()
_INTEGRITY_CACHE_KEY: tuple[str, int, int, int] | None = None
_INTEGRITY_CACHE_VAL: dict[str, Any] | None = None
_INTEGRITY_CACHE_TS: float = 0.0
_INTEGRITY_CACHE_TTL_S: float = 60.0


def invalidate_integrity_cache() -> None:
    global _INTEGRITY_CACHE_KEY, _INTEGRITY_CACHE_VAL, _INTEGRITY_CACHE_TS
    with _INTEGRITY_CACHE_LOCK:
        _INTEGRITY_CACHE_KEY = None
        _INTEGRITY_CACHE_VAL = None
        _INTEGRITY_CACHE_TS = 0.0


def get_cached_integrity(conn: sqlite3.Connection) -> dict[str, Any]:
    """Évite de relire tous les reçus sur disque à chaque ouverture/pagination de /tresorerie/integrite."""
    global _INTEGRITY_CACHE_KEY, _INTEGRITY_CACHE_VAL, _INTEGRITY_CACHE_TS
    sig = conn.execute(
        """
        SELECT
            COALESCE((SELECT MAX(id) FROM finance_ledger), 0) AS l_max,
            COALESCE((SELECT MAX(id) FROM finance_dues_events), 0) AS d_max,
            COALESCE((SELECT MAX(id) FROM finance_audit_log), 0) AS a_max
        """
    ).fetchone()
    key = (str(config.DATABASE_PATH), int(sig["l_max"]), int(sig["d_max"]), int(sig["a_max"]))
    now = time.monotonic()
    with _INTEGRITY_CACHE_LOCK:
        if (
            _INTEGRITY_CACHE_VAL is not None
            and _INTEGRITY_CACHE_KEY == key
            and (now - _INTEGRITY_CACHE_TS) < _INTEGRITY_CACHE_TTL_S
        ):
            return _INTEGRITY_CACHE_VAL

    res = verify_finance_integrity(conn, actor=None, record_audit=False)
    with _INTEGRITY_CACHE_LOCK:
        _INTEGRITY_CACHE_KEY = key
        _INTEGRITY_CACHE_VAL = res
        _INTEGRITY_CACHE_TS = time.monotonic()
    return res


def get_last_integrity_check(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT actor_name, details_json, created_at
        FROM finance_audit_log
        WHERE action = 'integrity_verified'
        ORDER BY id DESC
        LIMIT 1
        """
    ).fetchone()
    if not row:
        return None
    try:
        details = json.loads(row["details_json"] or "{}")
    except json.JSONDecodeError:
        details = {}
    return {
        "ok": bool(details.get("ok", False)),
        "checked_at": row["created_at"],
        "actor_name": row["actor_name"],
        "details": details,
    }


IMPORTANT_AUDIT_ACTIONS: tuple[str, ...] = (
    "ledger_entry_created",
    "ledger_entry_corrected",
    "ledger_entry_reversed",
    "dues_payment_recorded",
    "dues_exemption_recorded",
    "dues_event_reversed",
    "year_created",
    "year_updated",
    "year_closed",
    "tariffs_updated",
)


def list_audit_log_paginated(
    conn: sqlite3.Connection,
    *,
    action: str = "",
    actions: tuple[str, ...] | None = None,
    q: str = "",
    only_important: bool = True,
    page: int = 1,
    per_page: int = 25,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    conds: list[str] = []
    params: list[Any] = []
    if action:
        conds.append("action = ?")
        params.append(action)
    elif actions:
        placeholders = ",".join("?" for _ in actions)
        conds.append(f"action IN ({placeholders})")
        params.extend(actions)
    elif only_important:
        placeholders = ",".join("?" for _ in IMPORTANT_AUDIT_ACTIONS)
        conds.append(f"action IN ({placeholders})")
        params.extend(IMPORTANT_AUDIT_ACTIONS)
    clean_q = (q or "").strip()[:120]
    if clean_q:
        like = f"%{clean_q}%"
        conds.append(
            "(actor_name LIKE ? OR actor_username LIKE ? OR action LIKE ? "
            "OR target_type LIKE ? OR target_id LIKE ? OR details_json LIKE ? OR ip_address LIKE ?)"
        )
        params.extend([like, like, like, like, like, like, like])
    where = f"WHERE {' AND '.join(conds)}" if conds else ""
    total = conn.execute(f"SELECT COUNT(*) FROM finance_audit_log {where}", params).fetchone()[0]
    pag = build_pagination(page, per_page, int(total))
    rows = conn.execute(
        f"""
        SELECT * FROM finance_audit_log
        {where}
        ORDER BY id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, pag["per_page"], pag["offset"]],
    ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["action_label"] = AUDIT_ACTION_LABELS.get(d["action"], d["action"])
        try:
            d["details"] = json.loads(d["details_json"] or "{}")
        except json.JSONDecodeError:
            d["details"] = {}
        items.append(d)
    return items, pag


# ---------------------------------------------------------------------------
# Synthèse annuelle, Tableau de bord & Bilan
# ---------------------------------------------------------------------------

def build_annual_report(
    conn: sqlite3.Connection,
    year_row: dict[str, Any],
    *,
    include_details: bool = True,
) -> dict[str, Any]:
    """Construit le bilan annuel (Prévu vs Réel, cotisations, et détails complets si demandés)."""
    year_id = int(year_row["id"])
    totals = compute_year_totals(conn, year_row)
    categories = list_finance_categories(conn, include_inactive=True)
    budgets_map = get_year_budgets_map(conn, year_id)

    actual_rows = conn.execute(
        """
        SELECT
            l.category_id,
            c.kind,
            COALESCE(SUM(CASE
                WHEN c.kind = 'income' THEN CASE WHEN l.direction = 'in' THEN l.amount_cents ELSE -l.amount_cents END
                ELSE CASE WHEN l.direction = 'out' THEN l.amount_cents ELSE -l.amount_cents END
            END), 0) AS actual_cents,
            COUNT(*) AS ops_count
        FROM finance_ledger l
        JOIN finance_categories c ON c.id = l.category_id
        WHERE l.year_id = ?
        GROUP BY l.category_id, c.kind
        """,
        (year_id,),
    ).fetchall()
    actual_map = {int(r["category_id"]): (int(r["actual_cents"]), int(r["ops_count"])) for r in actual_rows}

    income_lines: list[dict[str, Any]] = []
    expense_lines: list[dict[str, Any]] = []
    planned_income_total = 0
    planned_expense_total = 0

    for cat in categories:
        cid = int(cat["id"])
        planned = int(budgets_map.get(cid, 0))
        actual, ops_count = actual_map.get(cid, (0, 0))
        if int(cat["is_active"]) == 0 and actual == 0 and planned == 0:
            continue
        variance = actual - planned
        if planned > 0:
            pct = round((actual * 100.0) / planned, 1)
            variance_pct = round((variance * 100.0) / planned, 1)
        else:
            pct = 100.0 if actual > 0 else 0.0
            variance_pct = 0.0
        total_for_kind = totals["total_income_cents"] if cat["kind"] == "income" else totals["total_expense_cents"]
        share_pct = round((actual * 100.0) / total_for_kind, 1) if (total_for_kind > 0 and actual > 0) else 0.0
        line = {
            "category_id": cid,
            "name": cat["name"],
            "kind": cat["kind"],
            "is_active": int(cat["is_active"]),
            "planned_cents": planned,
            "actual_cents": actual,
            "variance_cents": variance,
            "exec_pct": pct,
            "variance_pct": variance_pct,
            "bar_pct": min(100.0, max(0.0, pct)),
            "share_pct": min(100.0, max(0.0, share_pct)),
            "ops_count": ops_count,
        }
        if cat["kind"] == "income":
            planned_income_total += planned
            income_lines.append(line)
        else:
            planned_expense_total += planned
            expense_lines.append(line)

    active_income_lines = sorted(
        [ln for ln in income_lines if ln["actual_cents"] > 0],
        key=lambda x: x["actual_cents"],
        reverse=True,
    )
    active_expense_lines = sorted(
        [ln for ln in expense_lines if ln["actual_cents"] > 0],
        key=lambda x: x["actual_cents"],
        reverse=True,
    )

    payment_breakdown: list[dict[str, Any]] = []
    rev_rows: list[Any] = []
    year_head = None
    global_head = None

    if include_details:
        # Ventilation par mode de paiement
        pm_rows = conn.execute(
            """
            SELECT
                payment_method,
                COALESCE(SUM(CASE WHEN direction = 'in' THEN amount_cents ELSE 0 END), 0) AS in_cents,
                COALESCE(SUM(CASE WHEN direction = 'out' THEN amount_cents ELSE 0 END), 0) AS out_cents,
                COUNT(*) AS ops_count
            FROM finance_ledger
            WHERE year_id = ?
            GROUP BY payment_method
            """,
            (year_id,),
        ).fetchall()
        pm_map = {r["payment_method"]: dict(r) for r in pm_rows}
        for code, lbl in PAYMENT_METHODS:
            pr = pm_map.get(code)
            in_c = int(pr["in_cents"]) if pr else 0
            out_c = int(pr["out_cents"]) if pr else 0
            ops = int(pr["ops_count"]) if pr else 0
            if ops > 0 or in_c != 0 or out_c != 0:
                payment_breakdown.append(
                    {
                        "code": code,
                        "label": lbl,
                        "in_cents": in_c,
                        "out_cents": out_c,
                        "net_cents": in_c - out_c,
                        "ops_count": ops,
                    }
                )

        # Liste des contre-passations de l'exercice
        rev_rows = conn.execute(
            """
            SELECT
                r.entry_uid, r.entry_date, r.amount_cents, r.reversal_reason,
                r.created_by_name, r.created_at,
                o.entry_uid AS original_uid, o.label AS original_label,
                c.name AS category_name
            FROM finance_ledger r
            LEFT JOIN finance_ledger o ON o.id = r.reversal_of_id
            JOIN finance_categories c ON c.id = r.category_id
            WHERE r.year_id = ? AND r.entry_type = 'reversal'
            ORDER BY r.id DESC
            """,
            (year_id,),
        ).fetchall()

        # Empreinte finale du grand livre sur cet exercice (et globale)
        year_head = conn.execute(
            "SELECT entry_uid, entry_hash FROM finance_ledger WHERE year_id = ? ORDER BY id DESC LIMIT 1",
            (year_id,),
        ).fetchone()
        global_head = conn.execute(
            "SELECT entry_uid, entry_hash FROM finance_ledger ORDER BY id DESC LIMIT 1"
        ).fetchone()

    # Cotisations (synthèse légère sur Caisse, annexe complète uniquement sur Bilan)
    if include_details:
        dues = compute_dues_overview(conn, year_row, per_page=10_000)
        dues_summary = dues["summary"]
        dues_members = dues["all_rows"]
    else:
        dues_summary = compute_dues_summary_only(conn, year_row)
        dues_members = []

    return {
        "year": year_row,
        "totals": totals,
        "planned_income_total": planned_income_total,
        "planned_expense_total": planned_expense_total,
        "income_variance_total": totals["total_income_cents"] - planned_income_total,
        "expense_variance_total": totals["total_expense_cents"] - planned_expense_total,
        "income_lines": income_lines,
        "expense_lines": expense_lines,
        "active_income_lines": active_income_lines,
        "active_expense_lines": active_expense_lines,
        "has_any_budget": (planned_income_total > 0 or planned_expense_total > 0),
        "payment_breakdown": payment_breakdown,
        "reversals": [dict(r) for r in rev_rows],
        "dues_summary": dues_summary,
        "dues_members": dues_members,
        "year_head_uid": year_head["entry_uid"] if year_head else "—",
        "year_head_hash": year_head["entry_hash"] if year_head else "GENESIS",
        "global_head_hash": global_head["entry_hash"] if global_head else "GENESIS",
        "generated_at": utc_now_iso(),
    }


def list_year_ledger_all(conn: sqlite3.Connection, year_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT
            l.*,
            c.name AS category_name,
            c.kind AS category_kind,
            orig.entry_uid AS reversal_of_uid,
            rev.entry_uid AS reversed_by_uid,
            CASE
                WHEN l.member_id IS NOT NULL
                THEN COALESCE(NULLIF(TRIM(m.member_code), ''), 'ANEM-' || printf('%04d', l.member_id))
                ELSE ''
            END AS member_code
        FROM finance_ledger l
        JOIN finance_categories c ON c.id = l.category_id
        LEFT JOIN finance_ledger orig ON orig.id = l.reversal_of_id
        LEFT JOIN finance_ledger rev ON rev.reversal_of_id = l.id
        LEFT JOIN members m ON m.id = l.member_id
        WHERE l.year_id = ?
        ORDER BY l.entry_date ASC, l.id ASC
        """,
        (int(year_id),),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Exports CSV & Excel (.xlsx OOXML stdlib pur — zéro dépendance externe)
# ---------------------------------------------------------------------------

def export_bilan_csv(report: dict[str, Any], ledger_rows: list[dict[str, Any]]) -> bytes:
    """Exporte le bilan annuel + grand livre en CSV UTF-8 BOM protégé contre l'injection de formules."""
    buf = io.StringIO()
    buf.write("\ufeff")
    w = csv.writer(buf, delimiter=";")
    y = report["year"]
    t = report["totals"]

    w.writerow(["ANEM RABAT — BILAN FINANCIER ANNUEL"])
    w.writerow(["Exercice", safe_spreadsheet_cell(y["label"])])
    w.writerow(["Période", f"{y['start_date']} au {y['end_date']}"])
    w.writerow(["Édité le (UTC)", report["generated_at"]])
    w.writerow(["Empreinte SHA-256 finale", report["year_head_hash"]])
    w.writerow([])

    w.writerow(["SYNTHÈSE GLOBALE", "Montant (DH)"])
    w.writerow(["Solde d'ouverture reporté", format_dh(t["opening_balance_cents"], with_unit=False)])
    w.writerow(["Total recettes nettes", format_dh(t["total_income_cents"], with_unit=False)])
    w.writerow(["Total dépenses nettes", format_dh(t["total_expense_cents"], with_unit=False)])
    w.writerow(["Solde de clôture / actuel", format_dh(t["closing_balance_cents"], with_unit=False)])
    w.writerow([])

    w.writerow(["RECETTES & DÉPENSES PAR CATÉGORIE", "Nature", "Prévu (DH)", "Réel (DH)", "Écart (DH)"])
    for line in report["income_lines"]:
        w.writerow([
            safe_spreadsheet_cell(line["name"]),
            "Recette",
            format_dh(line["planned_cents"], with_unit=False),
            format_dh(line["actual_cents"], with_unit=False),
            format_dh(line["variance_cents"], with_unit=False),
        ])
    for line in report["expense_lines"]:
        w.writerow([
            safe_spreadsheet_cell(line["name"]),
            "Dépense",
            format_dh(line["planned_cents"], with_unit=False),
            format_dh(line["actual_cents"], with_unit=False),
            format_dh(line["variance_cents"], with_unit=False),
        ])
    w.writerow([])

    w.writerow(["GRAND LIVRE DES ÉCRITURES"])
    w.writerow([
        "Référence",
        "Date",
        "Type",
        "Sens",
        "Catégorie",
        "Libellé",
        "Tiers",
        "ID Membre",
        "Mode",
        "Montant (DH)",
        "Justificatif",
        "Auteur",
        "Motif contre-passation",
        "Empreinte SHA-256",
    ])
    for row in ledger_rows:
        w.writerow([
            safe_spreadsheet_cell(row["entry_uid"]),
            row["entry_date"],
            ENTRY_TYPE_LABELS.get(row["entry_type"], row["entry_type"]),
            "Entrée" if row["direction"] == "in" else "Sortie",
            safe_spreadsheet_cell(row["category_name"]),
            safe_spreadsheet_cell(row["label"]),
            safe_spreadsheet_cell(row.get("counterparty") or ""),
            safe_spreadsheet_cell(row.get("member_code") or ""),
            PAYMENT_METHOD_MAP.get(row["payment_method"], row["payment_method"]),
            format_dh(row["amount_cents"], with_unit=False),
            "Oui" if row.get("receipt_filename") else "Non",
            safe_spreadsheet_cell(row["created_by_name"]),
            safe_spreadsheet_cell(row.get("reversal_reason") or ""),
            row["entry_hash"],
        ])

    return buf.getvalue().encode("utf-8")


def _col_letter(idx_1based: int) -> str:
    res = ""
    n = idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res = chr(65 + rem) + res
    return res


def _build_worksheet_xml(rows: list[list[Any]], *, header_rows: set[int] | None = None, currency_cols: set[int] | None = None) -> str:
    header_rows = header_rows or {1}
    currency_cols = currency_cols or set()

    # Largeurs de colonnes estimées
    col_widths: dict[int, int] = {}
    for row in rows:
        for ci, cell in enumerate(row, start=1):
            text_len = len(str(cell or ""))
            col_widths[ci] = min(48, max(col_widths.get(ci, 10), text_len + 3))

    cols_xml = ""
    if col_widths:
        cols_parts = [
            f'<col min="{ci}" max="{ci}" width="{w}" customWidth="1"/>'
            for ci, w in sorted(col_widths.items())
        ]
        cols_xml = f"<cols>{''.join(cols_parts)}</cols>"

    sheet_rows_xml: list[str] = []
    for ri, row in enumerate(rows, start=1):
        is_hdr = ri in header_rows
        cells_xml: list[str] = []
        for ci, raw_val in enumerate(row, start=1):
            ref = f"{_col_letter(ci)}{ri}"
            if raw_val is None or raw_val == "":
                continue
            if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                style = ' s="1"' if is_hdr else (' s="2"' if ci in currency_cols else "")
                cells_xml.append(f'<c r="{ref}"{style}><v>{raw_val}</v></c>')
            else:
                safe_str = str(safe_spreadsheet_cell(str(raw_val)))
                # Nettoie les caractères de contrôle XML invalides
                safe_str = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", safe_str)
                style = ' s="1"' if is_hdr else ""
                cells_xml.append(
                    f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{xml_escape(safe_str)}</t></is></c>'
                )
        sheet_rows_xml.append(f'<row r="{ri}">{"".join(cells_xml)}</row>')

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"{cols_xml}"
        f"<sheetData>{''.join(sheet_rows_xml)}</sheetData>"
        "</worksheet>"
    )


def export_bilan_xlsx(report: dict[str, Any], ledger_rows: list[dict[str, Any]]) -> bytes:
    """Génère un classeur Excel .xlsx multi-onglets conforme OOXML (zéro dépendance externe)."""
    y = report["year"]
    t = report["totals"]

    # Feuille 1 : Synthèse
    s1_rows: list[list[Any]] = [
        ["ANEM Rabat — Bilan financier annuel", y["label"]],
        ["Période", f"{y['start_date']} au {y['end_date']}"],
        ["Statut exercice", "Clôturé" if y["status"] == "closed" else "Ouvert"],
        ["Date d'édition (UTC)", report["generated_at"]],
        ["Empreinte SHA-256 finale", report["year_head_hash"]],
        [],
        ["Indicateur", "Montant (DH)"],
        ["Solde d'ouverture reporté", round(t["opening_balance_cents"] / 100.0, 2)],
        ["Total recettes nettes", round(t["total_income_cents"] / 100.0, 2)],
        ["Total dépenses nettes", round(t["total_expense_cents"] / 100.0, 2)],
        ["Variation nette", round(t["net_change_cents"] / 100.0, 2)],
        ["Solde de clôture / actuel", round(t["closing_balance_cents"] / 100.0, 2)],
        [],
        ["Mode de paiement", "Entrées (DH)", "Sorties (DH)", "Solde net (DH)", "Opérations"],
    ]
    pm_header_row = len(s1_rows)
    for pm in report["payment_breakdown"]:
        s1_rows.append([
            pm["label"],
            round(pm["in_cents"] / 100.0, 2),
            round(pm["out_cents"] / 100.0, 2),
            round(pm["net_cents"] / 100.0, 2),
            pm["ops_count"],
        ])

    # Feuille 2 : Budget vs Réel
    s2_rows: list[list[Any]] = [
        ["Nature", "Catégorie", "Prévu (DH)", "Réel (DH)", "Écart (DH)", "Réalisation (%)"],
    ]
    for line in report["income_lines"]:
        s2_rows.append([
            "Recette",
            line["name"],
            round(line["planned_cents"] / 100.0, 2),
            round(line["actual_cents"] / 100.0, 2),
            round(line["variance_cents"] / 100.0, 2),
            line["exec_pct"],
        ])
    for line in report["expense_lines"]:
        s2_rows.append([
            "Dépense",
            line["name"],
            round(line["planned_cents"] / 100.0, 2),
            round(line["actual_cents"] / 100.0, 2),
            round(line["variance_cents"] / 100.0, 2),
            line["exec_pct"],
        ])

    # Feuille 3 : Grand Livre
    s3_rows: list[list[Any]] = [[
        "Référence",
        "Date",
        "Type",
        "Sens",
        "Catégorie",
        "Libellé",
        "Tiers",
        "ID Membre",
        "Mode",
        "Montant (DH)",
        "Justificatif",
        "Saisi par",
        "Motif contre-passation",
        "SHA-256",
    ]]
    for r in ledger_rows:
        s3_rows.append([
            r["entry_uid"],
            r["entry_date"],
            ENTRY_TYPE_LABELS.get(r["entry_type"], r["entry_type"]),
            "Entrée" if r["direction"] == "in" else "Sortie",
            r["category_name"],
            r["label"],
            r.get("counterparty") or "",
            r.get("member_code") or "",
            PAYMENT_METHOD_MAP.get(r["payment_method"], r["payment_method"]),
            round(int(r["amount_cents"]) / 100.0, 2),
            "Oui" if r.get("receipt_filename") else "Non",
            r["created_by_name"],
            r.get("reversal_reason") or "",
            r["entry_hash"],
        ])

    # Feuille 4 : Cotisations (synthèse + nominatif bureau)
    s4_rows: list[list[Any]] = [
        ["ID Membre", "Nom complet", "Profil", "Quartier", "École / Entreprise", "Statut", "Attendu (DH)", "Versé (DH)", "Reste (DH)", "Dernier reçu"],
    ]
    for m in report["dues_members"]:
        s4_rows.append([
            m.get("member_code") or "",
            m["full_name"],
            m["profile_status"],
            m.get("district") or "",
            m.get("school") or "",
            m["dues_status"],
            round(int(m["expected_cents"]) / 100.0, 2),
            round(int(m["paid_cents"]) / 100.0, 2),
            round(int(m["remaining_cents"]) / 100.0, 2),
            m.get("latest_receipt") or "",
        ])

    sheets = [
        ("Synthese", _build_worksheet_xml(s1_rows, header_rows={1, 7, pm_header_row}, currency_cols={2, 3, 4})),
        ("Budget_vs_Reel", _build_worksheet_xml(s2_rows, header_rows={1}, currency_cols={3, 4, 5})),
        ("Grand_Livre", _build_worksheet_xml(s3_rows, header_rows={1}, currency_cols={10})),
        ("Cotisations", _build_worksheet_xml(s4_rows, header_rows={1}, currency_cols={7, 8, 9})),
    ]

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        + "".join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for i in range(1, len(sheets) + 1)
        )
        + "</Types>"
    )

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<sheets>"
        + "".join(
            f'<sheet name="{xml_escape(name)}" sheetId="{i}" r:id="rId{i}"/>'
            for i, (name, _) in enumerate(sheets, start=1)
        )
        + "</sheets></workbook>"
    )

    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(
            f'<Relationship Id="rId{i}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(sheets) + 1)
        )
        + f'<Relationship Id="rId{len(sheets) + 1}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        "</Relationships>"
    )

    # Style 0 = normal, Style 1 = en-tête vert ANEM blanc gras, Style 2 = monétaire DH (#,##0.00)
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<numFmts count="1">'
        '<numFmt numFmtId="164" formatCode="#,##0.00&quot; DH&quot;"/>'
        "</numFmts>"
        '<fonts count="2">'
        '<font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
        "</fonts>"
        '<fills count="3">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FF0F4C3A"/><bgColor indexed="64"/></patternFill></fill>'
        "</fills>"
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="3">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
        '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
        "</cellXfs>"
        "</styleSheet>"
    )

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types.encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels.encode("utf-8"))
        zf.writestr("xl/styles.xml", styles_xml.encode("utf-8"))
        for i, (_, xml_content) in enumerate(sheets, start=1):
            zf.writestr(f"xl/worksheets/sheet{i}.xml", xml_content.encode("utf-8"))
    return out.getvalue()
