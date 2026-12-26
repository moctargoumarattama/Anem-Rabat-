"""File d'attente WhatsApp decouplee (SQLite WAL) et worker asynchrone pour ANEM Rabat.

- Aucun appel HTTP synchrone dans /recensement : seule une insertion dans whatsapp_outbox est effectuee.
- Worker leger compatible --workers 1 (lance dans lifespan FastAPI quand WA_ENABLED=true,
  ou en autonome via `python -m whatsapp_outbox run`).
- Suivi CLI disponible : `python -m whatsapp_outbox status` / `retry <id>`.
"""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import date
import logging
import random
import sqlite3
import sys
import time
from typing import Any

import httpx

import config
from config import normalize_whatsapp
from database import db_session, init_db

logger = logging.getLogger("anemrabat.whatsapp")


def parse_allowlist(raw: str | None = None) -> set[str]:
    """Retourne l'ensemble des numeros normalises autorises par WA_TEST_ALLOWLIST (vide = tous autorises)."""
    source = config.WA_TEST_ALLOWLIST if raw is None else raw
    if not source or not source.strip():
        return set()
    allowed: set[str] = set()
    for part in source.split(","):
        digits = normalize_whatsapp(part)
        if len(digits) >= 8:
            allowed.add(digits)
    return allowed


def build_recensement_confirmation_message(full_name: str, member_code: str) -> str:
    """Construit un message naturel et concis de confirmation de recensement ANEM Rabat."""
    clean_name = (full_name or "").strip() or "membre"
    clean_code = (member_code or "").strip()
    return (
        f"Salam {clean_name} !\n\n"
        f"Votre recensement auprès de l'ANEM Rabat est bien confirmé.\n"
        f"Votre identifiant membre : {clean_code}\n\n"
        f"Conservez ce numéro pour vos cotisations, reçus et activités.\n"
        f"— Bureau Exécutif ANEM Rabat"
    )


def enqueue_recensement_confirmation(
    conn: sqlite3.Connection,
    *,
    member_id: int,
    full_name: str,
    member_code: str,
    whatsapp: str,
) -> bool:
    """Insere une confirmation en file d'attente (dedup_key unique recensement:{member_id})."""
    phone = normalize_whatsapp(whatsapp)
    if len(phone) < 8:
        return False
    dedup_key = f"recensement:{int(member_id)}"
    message = build_recensement_confirmation_message(full_name, member_code)
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO whatsapp_outbox (
            member_id, dedup_key, phone, message, status
        )
        VALUES (?, ?, ?, ?, 'pending')
        """,
        (int(member_id), dedup_key, phone, message),
    )
    return cur.rowcount > 0


def _format_dh_text(cents: int) -> str:
    """Formate des centimes en dirhams lisibles (ex: 15000 -> '150 DH', 15050 -> '150,50 DH')."""
    val = max(0, int(cents or 0))
    if val % 100 == 0:
        return f"{val // 100:,}".replace(",", " ") + " DH"
    whole = f"{val // 100:,}".replace(",", " ")
    return f"{whole},{val % 100:02d} DH"


def build_dues_reminder_message(
    *,
    full_name: str,
    member_code: str,
    year_label: str,
    dues_status: str,
    remaining_cents: int,
    expected_cents: int,
    paid_cents: int = 0,
    custom_note: str = "",
    treasurer_phone: str = "",
) -> str:
    """Construit un message WhatsApp poli et personnalisé de rappel de cotisation ANEM Rabat."""
    clean_name = (full_name or "").strip() or "membre"
    clean_code = (member_code or "").strip()
    clean_year = (year_label or "").strip()
    clean_note = " ".join((custom_note or "").split())[:180]
    clean_tg = (treasurer_phone or "").strip()

    lines = [f"Salam {clean_name} !", ""]
    if dues_status == "Partiel" and int(remaining_cents or 0) > 0:
        rem_txt = _format_dh_text(remaining_cents)
        paid_txt = _format_dh_text(paid_cents)
        exp_txt = _format_dh_text(expected_cents)
        lines.append(
            f"Petit rappel de la trésorerie ANEM Rabat ({clean_year}) : il reste {rem_txt} "
            f"à régler pour compléter votre cotisation ({paid_txt} déjà versés sur {exp_txt})."
        )
    elif int(expected_cents or 0) > 0:
        exp_txt = _format_dh_text(expected_cents)
        lines.append(
            f"Nous vous rappelons aimablement le règlement de votre cotisation annuelle "
            f"ANEM Rabat {clean_year} d'un montant de {exp_txt}."
        )
    else:
        lines.append(
            f"Nous vous rappelons aimablement le règlement de votre cotisation annuelle "
            f"ANEM Rabat {clean_year} auprès de la trésorerie."
        )

    if clean_code:
        lines.append(f"Identifiant membre : {clean_code}")
    if clean_note:
        lines.append(f"Note : {clean_note}")
    if clean_tg:
        lines.append(f"Pour régler ou recevoir votre reçu, contactez la Trésorière Générale : {clean_tg}")

    lines.append("")
    lines.append("Merci pour votre contribution à la vie de la communauté.")
    lines.append("— Trésorerie ANEM Rabat")
    return "\n".join(lines)


def enqueue_dues_reminder(
    conn: sqlite3.Connection,
    *,
    year_id: int,
    year_label: str,
    member_id: int,
    full_name: str,
    member_code: str,
    whatsapp: str,
    dues_status: str,
    remaining_cents: int,
    expected_cents: int,
    paid_cents: int = 0,
    custom_note: str = "",
    treasurer_phone: str = "",
    reminder_date: str | None = None,
) -> tuple[bool, str]:
    """Ajoute un rappel de cotisation dans whatsapp_outbox (max 1/jour/membre/année).

    Retourne (queued, reason) où reason vaut 'queued', 'ineligible', 'invalid_phone' ou 'duplicate_today'.
    """
    if dues_status not in ("Non payé", "Partiel"):
        return False, "ineligible"
    phone = normalize_whatsapp(whatsapp)
    if len(phone) < 8:
        return False, "invalid_phone"

    day_iso = (reminder_date or "").strip() or date.today().isoformat()
    dedup_key = f"dues_reminder:{int(year_id)}:{int(member_id)}:{day_iso}"
    message = build_dues_reminder_message(
        full_name=full_name,
        member_code=member_code,
        year_label=year_label,
        dues_status=dues_status,
        remaining_cents=remaining_cents,
        expected_cents=expected_cents,
        paid_cents=paid_cents,
        custom_note=custom_note,
        treasurer_phone=treasurer_phone,
    )
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO whatsapp_outbox (
            member_id, dedup_key, phone, message, status
        )
        VALUES (?, ?, ?, ?, 'pending')
        """,
        (int(member_id), dedup_key, phone, message),
    )
    if cur.rowcount > 0:
        return True, "queued"

    # Si une tentative précédente du même jour a échoué, on permet de la relancer proprement
    existing = conn.execute(
        "SELECT id, status FROM whatsapp_outbox WHERE dedup_key = ?",
        (dedup_key,),
    ).fetchone()
    if existing and existing["status"] == "failed":
        conn.execute(
            """
            UPDATE whatsapp_outbox
            SET phone = ?,
                message = ?,
                status = 'pending',
                attempts = 0,
                next_retry_at = NULL,
                last_error = ''
            WHERE id = ? AND status = 'failed'
            """,
            (phone, message, int(existing["id"])),
        )
        return True, "queued"
    return False, "duplicate_today"


def get_latest_dues_reminders_by_member(
    conn: sqlite3.Connection,
    year_id: int,
    *,
    today_iso: str | None = None,
) -> dict[int, dict[str, Any]]:
    """Retourne le dernier rappel de cotisation par membre pour une année donnée."""
    prefix = f"dues_reminder:{int(year_id)}:%"
    today = (today_iso or "").strip() or date.today().isoformat()
    rows = conn.execute(
        """
        SELECT id, member_id, dedup_key, status, created_at, sent_at, last_error
        FROM whatsapp_outbox
        WHERE member_id IS NOT NULL
          AND dedup_key LIKE ?
        ORDER BY id DESC
        """,
        (prefix,),
    ).fetchall()

    result: dict[int, dict[str, Any]] = {}
    for r in rows:
        mid = int(r["member_id"])
        if mid in result:
            continue
        ts_raw = (r["sent_at"] or r["created_at"] or "").strip()
        day_part = ts_raw[:10]
        if len(day_part) == 10 and day_part[4] == "-" and day_part[7] == "-":
            date_short = f"{day_part[8:10]}/{day_part[5:7]}"
        else:
            date_short = ""
        dedup_day = str(r["dedup_key"]).rsplit(":", 1)[-1]
        result[mid] = {
            "id": int(r["id"]),
            "status": str(r["status"]),
            "created_at": str(r["created_at"] or ""),
            "sent_at": str(r["sent_at"] or ""),
            "date_short": date_short,
            "is_today": dedup_day == today or day_part == today,
            "last_error": str(r["last_error"] or ""),
        }
    return result


def build_event_reminder_message(
    *,
    full_name: str,
    member_code: str,
    event_title: str,
    event_date_fr: str,
    start_time: str = "",
    end_time: str = "",
    location: str = "",
    maps_url: str = "",
    custom_note: str = "",
) -> str:
    """Construit un rappel WhatsApp court, clair et naturel pour un inscrit à un événement."""
    clean_name = " ".join((full_name or "").split()).strip()
    first_name = clean_name.split(" ", 1)[0] if clean_name else ""
    greeting = f"Salam {first_name}," if first_name else "Salam,"

    clean_title = " ".join((event_title or "").split()).strip()
    clean_date = " ".join((event_date_fr or "").split()).strip()
    clean_start = (start_time or "").strip()
    clean_end = (end_time or "").strip()
    if clean_start and clean_end:
        time_str = f"{clean_start}–{clean_end}"
    else:
        time_str = clean_start or clean_end

    lines = [
        greeting,
        f"Rappel ANEM Rabat — vous êtes inscrit(e) à : {clean_title}.",
    ]
    if clean_date or time_str:
        date_line = f"{clean_date} ({time_str})" if (clean_date and time_str) else (clean_date or time_str)
        lines.append(f"Date : {date_line}")
    clean_loc = " ".join((location or "").split()).strip()
    if clean_loc:
        lines.append(f"Lieu : {clean_loc}")
    clean_note = " ".join((custom_note or "").split()).strip()[:180]
    if clean_note:
        lines.append(f"Info : {clean_note}")
    clean_maps = (maps_url or "").strip()
    if clean_maps.startswith(("https://", "http://")):
        lines.append(f"Localisation : {clean_maps}")
    clean_code = (member_code or "").strip()
    if clean_code:
        lines.append(f"ID membre : {clean_code}")
    lines.append("À très vite — Bureau ANEM Rabat")
    return "\n".join(lines)


def enqueue_event_reminder(
    conn: sqlite3.Connection,
    *,
    event_id: int,
    event_title: str,
    event_date_fr: str,
    start_time: str = "",
    end_time: str = "",
    location: str = "",
    maps_url: str = "",
    member_id: int,
    full_name: str,
    member_code: str,
    whatsapp: str,
    custom_note: str = "",
    reminder_date: str | None = None,
) -> tuple[bool, str]:
    """Ajoute un rappel d'événement dans whatsapp_outbox (max 1/jour/membre/événement).

    Retourne (queued, reason) où reason vaut 'queued', 'invalid_phone' ou 'duplicate_today'.
    """
    phone = normalize_whatsapp(whatsapp)
    if len(phone) < 8:
        return False, "invalid_phone"

    day_iso = (reminder_date or "").strip() or date.today().isoformat()
    dedup_key = f"event_reminder:{int(event_id)}:{int(member_id)}:{day_iso}"
    message = build_event_reminder_message(
        full_name=full_name,
        member_code=member_code,
        event_title=event_title,
        event_date_fr=event_date_fr,
        start_time=start_time,
        end_time=end_time,
        location=location,
        maps_url=maps_url,
        custom_note=custom_note,
    )
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO whatsapp_outbox (
            member_id, dedup_key, phone, message, status
        )
        VALUES (?, ?, ?, ?, 'pending')
        """,
        (int(member_id), dedup_key, phone, message),
    )
    if cur.rowcount > 0:
        return True, "queued"

    existing = conn.execute(
        "SELECT id, status FROM whatsapp_outbox WHERE dedup_key = ?",
        (dedup_key,),
    ).fetchone()
    if existing and existing["status"] == "failed":
        conn.execute(
            """
            UPDATE whatsapp_outbox
            SET phone = ?,
                message = ?,
                status = 'pending',
                attempts = 0,
                next_retry_at = NULL,
                last_error = ''
            WHERE id = ? AND status = 'failed'
            """,
            (phone, message, int(existing["id"])),
        )
        return True, "queued"
    return False, "duplicate_today"


def get_latest_event_reminders_by_event(
    conn: sqlite3.Connection,
    event_ids: list[int],
    *,
    today_iso: str | None = None,
) -> dict[int, dict[int, dict[str, Any]]]:
    """Retourne le dernier rappel WhatsApp par (event_id -> member_id) pour une liste d'événements."""
    clean_ids = {int(eid) for eid in event_ids if int(eid) > 0}
    if not clean_ids:
        return {}
    today = (today_iso or "").strip() or date.today().isoformat()
    rows = conn.execute(
        """
        SELECT id, member_id, dedup_key, status, created_at, sent_at, last_error
        FROM whatsapp_outbox
        WHERE member_id IS NOT NULL
          AND dedup_key LIKE 'event_reminder:%'
        ORDER BY id DESC
        """
    ).fetchall()

    result: dict[int, dict[int, dict[str, Any]]] = {}
    for r in rows:
        parts = str(r["dedup_key"]).split(":")
        if len(parts) < 4 or not parts[1].isdigit():
            continue
        eid = int(parts[1])
        if eid not in clean_ids:
            continue
        mid = int(r["member_id"])
        ev_map = result.setdefault(eid, {})
        if mid in ev_map:
            continue
        ts_raw = (r["sent_at"] or r["created_at"] or "").strip()
        day_part = ts_raw[:10]
        if len(day_part) == 10 and day_part[4] == "-" and day_part[7] == "-":
            date_short = f"{day_part[8:10]}/{day_part[5:7]}"
        else:
            date_short = ""
        dedup_day = parts[-1]
        ev_map[mid] = {
            "id": int(r["id"]),
            "status": str(r["status"]),
            "created_at": str(r["created_at"] or ""),
            "sent_at": str(r["sent_at"] or ""),
            "date_short": date_short,
            "is_today": dedup_day == today or day_part == today,
            "last_error": str(r["last_error"] or ""),
        }
    return result


def reset_stuck_sending(conn: sqlite3.Connection) -> int:
    """Remet en pending les messages bloques en sending apres un arret brutal."""
    cur = conn.execute(
        """
        UPDATE whatsapp_outbox
        SET status = 'pending',
            next_retry_at = NULL
        WHERE status = 'sending'
        """
    )
    return int(cur.rowcount or 0)


def retry_outbox_item(conn: sqlite3.Connection, item_id: int) -> bool:
    """Relance manuellement un message en echec (remet en pending avec attempts=0)."""
    cur = conn.execute(
        """
        UPDATE whatsapp_outbox
        SET status = 'pending',
            attempts = 0,
            next_retry_at = NULL,
            last_error = ''
        WHERE id = ? AND status = 'failed'
        """,
        (int(item_id),),
    )
    return cur.rowcount > 0


def get_outbox_summary(conn: sqlite3.Connection, recent_limit: int = 10) -> dict[str, Any]:
    """Retourne les compteurs par statut et les derniers messages en echec ou en attente."""
    rows = conn.execute(
        "SELECT status, COUNT(*) AS cnt FROM whatsapp_outbox GROUP BY status"
    ).fetchall()
    counts = {"pending": 0, "sending": 0, "sent": 0, "failed": 0}
    for r in rows:
        if r["status"] in counts:
            counts[r["status"]] = int(r["cnt"])
    counts["total"] = sum(counts.values())

    failed_rows = conn.execute(
        """
        SELECT o.id, o.member_id, o.dedup_key, o.phone, o.status, o.attempts,
               o.last_error, o.created_at, o.sent_at,
               COALESCE(m.full_name, '') AS member_name,
               COALESCE(m.member_code, '') AS member_code
        FROM whatsapp_outbox o
        LEFT JOIN members m ON m.id = o.member_id
        WHERE o.status = 'failed'
        ORDER BY o.id DESC
        LIMIT ?
        """,
        (int(recent_limit),),
    ).fetchall()

    return {
        "counts": counts,
        "failed_items": [dict(r) for r in failed_rows],
    }


def _gateway_headers() -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if config.WA_API_KEY:
        headers["X-API-Key"] = config.WA_API_KEY
    return headers


def check_gateway_status(
    client: httpx.Client | None = None,
    *,
    timeout_sec: float | None = None,
) -> dict[str, Any]:
    """Interroge GET /status de la passerelle locale sans jamais exposer de secret."""
    if not config.WA_GATEWAY_URL:
        return {"reachable": False, "connected": False, "status": "unconfigured", "error": "WA_GATEWAY_URL vide"}
    if not config.WA_API_KEY:
        return {"reachable": False, "connected": False, "status": "unconfigured", "error": "WA_API_KEY non configuree"}

    url = f"{config.WA_GATEWAY_URL.rstrip('/')}/status"
    timeout = float(timeout_sec) if timeout_sec is not None else min(float(config.WA_TIMEOUT_SEC), 5.0)
    own_client = client is None
    http = client or httpx.Client(timeout=timeout)
    try:
        resp = http.get(url, headers=_gateway_headers(), timeout=timeout)
        if resp.status_code != 200:
            return {
                "reachable": True,
                "connected": False,
                "status": f"http_{resp.status_code}",
                "error": f"Passerelle HTTP {resp.status_code}",
            }
        data = resp.json()
        st = str(data.get("status") or "unknown")
        return {
            "reachable": True,
            "connected": bool(data.get("connected")) or st == "connected",
            "status": st,
            "qr_ready": bool(data.get("qr_ready")),
            "error": "",
        }
    except httpx.TimeoutException:
        return {"reachable": False, "connected": False, "status": "timeout", "error": "Timeout passerelle"}
    except httpx.HTTPError as exc:
        return {"reachable": False, "connected": False, "status": "unreachable", "error": str(exc)[:180]}
    except Exception as exc:
        return {"reachable": False, "connected": False, "status": "error", "error": str(exc)[:180]}
    finally:
        if own_client:
            http.close()


def fetch_gateway_qr(
    client: httpx.Client | None = None,
    *,
    timeout_sec: float | None = None,
) -> dict[str, Any]:
    """Recupere le QR code actuel depuis GET /qr (127.0.0.1 uniquement) pour l'interface Admin."""
    if not config.WA_GATEWAY_URL or not config.WA_API_KEY:
        return {
            "ok": False,
            "status": "unconfigured",
            "connected": False,
            "qr_ready": False,
            "qr_data_url": "",
            "message": "Configurez WA_API_KEY dans .env et démarrez la passerelle whatsapp-gateway.",
        }

    url = f"{config.WA_GATEWAY_URL.rstrip('/')}/qr"
    timeout = float(timeout_sec) if timeout_sec is not None else min(float(config.WA_TIMEOUT_SEC), 5.0)
    own_client = client is None
    http = client or httpx.Client(timeout=timeout)
    try:
        resp = http.get(url, headers=_gateway_headers(), timeout=timeout)
        try:
            data = resp.json()
        except Exception:
            data = {}
        st = str(data.get("status") or ("connected" if resp.status_code == 200 else f"http_{resp.status_code}"))
        if resp.status_code == 200:
            if st == "connected":
                return {
                    "ok": True,
                    "status": "connected",
                    "connected": True,
                    "qr_ready": False,
                    "qr_data_url": "",
                    "message": "WhatsApp est déjà connecté.",
                }
            qr_img = str(data.get("qr_data_url") or "")
            return {
                "ok": bool(qr_img),
                "status": "qr_ready",
                "connected": False,
                "qr_ready": bool(qr_img),
                "qr_data_url": qr_img,
                "message": "Scannez ce QR avec WhatsApp > Appareils connectés.",
            }
        if resp.status_code == 409:
            return {
                "ok": False,
                "status": st,
                "connected": False,
                "qr_ready": False,
                "qr_data_url": "",
                "message": str(data.get("message") or "QR code en cours de génération, patientez quelques secondes…"),
            }
        if resp.status_code == 401:
            return {
                "ok": False,
                "status": "unauthorized",
                "connected": False,
                "qr_ready": False,
                "qr_data_url": "",
                "message": "WA_API_KEY différente entre FastAPI et whatsapp-gateway.",
            }
        return {
            "ok": False,
            "status": st,
            "connected": False,
            "qr_ready": False,
            "qr_data_url": "",
            "message": f"Passerelle HTTP {resp.status_code}.",
        }
    except httpx.TimeoutException:
        return {
            "ok": False,
            "status": "timeout",
            "connected": False,
            "qr_ready": False,
            "qr_data_url": "",
            "message": "La passerelle WhatsApp ne répond pas (timeout).",
        }
    except httpx.HTTPError:
        return {
            "ok": False,
            "status": "unreachable",
            "connected": False,
            "qr_ready": False,
            "qr_data_url": "",
            "message": "Passerelle non démarrée sur 127.0.0.1:3015.",
        }
    finally:
        if own_client:
            http.close()


def disconnect_gateway(
    client: httpx.Client | None = None,
    *,
    timeout_sec: float | None = None,
) -> dict[str, Any]:
    """Deconnecte proprement la session WhatsApp locale (POST /logout) pour changer de numero."""
    if not config.WA_GATEWAY_URL or not config.WA_API_KEY:
        return {"ok": False, "message": "Passerelle non configurée (WA_API_KEY absente)."}
    url = f"{config.WA_GATEWAY_URL.rstrip('/')}/logout"
    timeout = float(timeout_sec) if timeout_sec is not None else min(float(config.WA_TIMEOUT_SEC), 8.0)
    own_client = client is None
    http = client or httpx.Client(timeout=timeout)
    try:
        resp = http.post(url, headers=_gateway_headers(), timeout=timeout)
        try:
            data = resp.json()
        except Exception:
            data = {}
        if resp.status_code == 200 and data.get("ok"):
            return {
                "ok": True,
                "status": str(data.get("status") or "connecting"),
                "message": str(
                    data.get("message")
                    or "WhatsApp déconnecté. Un nouveau QR code va apparaître dans quelques secondes."
                ),
            }
        return {
            "ok": False,
            "status": f"http_{resp.status_code}",
            "message": str(data.get("message") or f"Passerelle HTTP {resp.status_code}."),
        }
    except httpx.TimeoutException:
        return {"ok": False, "status": "timeout", "message": "La passerelle ne répond pas (timeout)."}
    except httpx.HTTPError:
        return {"ok": False, "status": "unreachable", "message": "Passerelle hors ligne sur 127.0.0.1:3015."}
    finally:
        if own_client:
            http.close()


def _schedule_retry_or_fail(
    conn: sqlite3.Connection,
    *,
    item_id: int,
    attempts: int,
    error_text: str,
) -> str:
    clean_err = (error_text or "Erreur inconnue").strip()[:400]
    if attempts >= int(config.WA_MAX_RETRIES):
        conn.execute(
            """
            UPDATE whatsapp_outbox
            SET status = 'failed',
                next_retry_at = NULL,
                last_error = ?
            WHERE id = ?
            """,
            (clean_err, item_id),
        )
        return "failed"

    backoff_sec = min(3600, 30 * (2 ** max(0, attempts - 1)))
    conn.execute(
        """
        UPDATE whatsapp_outbox
        SET status = 'pending',
            next_retry_at = datetime('now', ?),
            last_error = ?
        WHERE id = ?
        """,
        (f"+{backoff_sec} seconds", clean_err, item_id),
    )
    return "retry"


def process_one_outbox_message(
    conn: sqlite3.Connection,
    *,
    client: httpx.Client | None = None,
) -> str:
    """Depile et traite un seul message eligible.

    Retourne : 'idle', 'disabled', 'gateway_unavailable', 'sent', 'retry', 'failed', 'blocked_allowlist'.
    """
    if not config.WA_ENABLED:
        return "disabled"

    row = conn.execute(
        """
        SELECT id, dedup_key, phone, message, attempts
        FROM whatsapp_outbox
        WHERE status = 'pending'
          AND (next_retry_at IS NULL OR next_retry_at <= datetime('now'))
        ORDER BY id ASC
        LIMIT 1
        """
    ).fetchone()
    if not row:
        return "idle"

    item_id = int(row["id"])
    phone = normalize_whatsapp(row["phone"])

    # Controle de la liste blanche de test si configuree
    allowlist = parse_allowlist()
    if allowlist and phone not in allowlist:
        conn.execute(
            """
            UPDATE whatsapp_outbox
            SET status = 'failed',
                next_retry_at = NULL,
                last_error = 'Hors WA_TEST_ALLOWLIST (mode test)'
            WHERE id = ?
            """,
            (item_id,),
        )
        conn.commit()
        return "blocked_allowlist"

    own_client = client is None
    http = client or httpx.Client(timeout=float(config.WA_TIMEOUT_SEC))
    try:
        # Verification de /status avant de depiler (si deconnecte, on laisse en pending)
        gw = check_gateway_status(client=http)
        if not gw.get("connected"):
            logger.debug("Passerelle WhatsApp non connectee (%s), file mise en pause.", gw.get("status"))
            return "gateway_unavailable"

        # Passage atomique en 'sending'
        new_attempts = int(row["attempts"]) + 1
        cur = conn.execute(
            """
            UPDATE whatsapp_outbox
            SET status = 'sending',
                attempts = ?
            WHERE id = ? AND status = 'pending'
            """,
            (new_attempts, item_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            return "idle"

        url = f"{config.WA_GATEWAY_URL.rstrip('/')}/send"
        payload = {
            "to": phone,
            "message": row["message"],
            "idempotency_key": row["dedup_key"],
        }
        try:
            resp = http.post(
                url,
                json=payload,
                headers=_gateway_headers(),
                timeout=float(config.WA_TIMEOUT_SEC),
            )
        except httpx.TimeoutException:
            outcome = _schedule_retry_or_fail(
                conn,
                item_id=item_id,
                attempts=new_attempts,
                error_text="Timeout lors de l'appel /send",
            )
            conn.commit()
            return outcome
        except httpx.HTTPError as exc:
            outcome = _schedule_retry_or_fail(
                conn,
                item_id=item_id,
                attempts=new_attempts,
                error_text=f"Erreur reseau passerelle : {exc}",
            )
            conn.commit()
            return outcome

        if resp.status_code == 200:
            try:
                body = resp.json()
            except Exception:
                body = {}
            if body.get("ok"):
                conn.execute(
                    """
                    UPDATE whatsapp_outbox
                    SET status = 'sent',
                        gateway_msg_id = ?,
                        last_error = '',
                        next_retry_at = NULL,
                        sent_at = datetime('now')
                    WHERE id = ?
                    """,
                    (str(body.get("message_id") or "")[:120], item_id),
                )
                conn.commit()
                return "sent"

        if resp.status_code == 400:
            conn.execute(
                """
                UPDATE whatsapp_outbox
                SET status = 'failed',
                    next_retry_at = NULL,
                    last_error = ?
                WHERE id = ?
                """,
                (f"Rejet passerelle 400 : {resp.text[:250]}", item_id),
            )
            conn.commit()
            return "failed"

        outcome = _schedule_retry_or_fail(
            conn,
            item_id=item_id,
            attempts=new_attempts,
            error_text=f"Passerelle HTTP {resp.status_code} : {resp.text[:200]}",
        )
        conn.commit()
        return outcome
    finally:
        if own_client:
            http.close()


class WhatsAppOutboxWorker:
    """Worker asynchrone leger (1 tache, compatible --workers 1, anti-spam integre)."""

    def __init__(self, poll_interval_sec: float = 5.0) -> None:
        self.poll_interval_sec = max(1.0, float(poll_interval_sec))
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._sent_timestamps: deque[float] = deque()

    def start(self) -> None:
        if not config.WA_ENABLED or self._task is not None:
            return
        with db_session() as conn:
            recovered = reset_stuck_sending(conn)
            if recovered:
                logger.info("WhatsApp outbox : %d message(s) 'sending' remis en 'pending'.", recovered)
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="anemrabat-wa-worker")
        logger.info("Worker WhatsApp outbox demarre (rate=%d/min).", config.WA_RATE_PER_MIN)

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def _rate_limit_wait_seconds(self) -> float:
        now = time.monotonic()
        while self._sent_timestamps and (now - self._sent_timestamps[0]) >= 60.0:
            self._sent_timestamps.popleft()
        if len(self._sent_timestamps) >= int(config.WA_RATE_PER_MIN):
            return max(1.0, 60.0 - (now - self._sent_timestamps[0]))
        return 0.0

    async def _sleep_interruptible(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=max(0.1, seconds))
        except asyncio.TimeoutError:
            pass

    def _step_sync(self) -> str:
        with db_session() as conn:
            return process_one_outbox_message(conn)

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            if not config.WA_ENABLED:
                await self._sleep_interruptible(self.poll_interval_sec)
                continue

            wait_rl = self._rate_limit_wait_seconds()
            if wait_rl > 0:
                await self._sleep_interruptible(wait_rl)
                continue

            try:
                outcome = await asyncio.to_thread(self._step_sync)
            except Exception as exc:
                logger.exception("Erreur inattendue dans le worker WhatsApp : %s", exc)
                await self._sleep_interruptible(10.0)
                continue

            if outcome == "sent":
                self._sent_timestamps.append(time.monotonic())
                jitter = random.uniform(float(config.WA_MIN_DELAY_SEC), float(config.WA_MAX_DELAY_SEC))
                await self._sleep_interruptible(jitter)
            elif outcome in ("retry", "failed", "blocked_allowlist"):
                await self._sleep_interruptible(2.0)
            elif outcome == "gateway_unavailable":
                await self._sleep_interruptible(15.0)
            else:
                await self._sleep_interruptible(self.poll_interval_sec)


def _cli_main(argv: list[str]) -> int:
    init_db()
    cmd = argv[1] if len(argv) > 1 else "status"

    if cmd == "status":
        gw = check_gateway_status()
        with db_session() as conn:
            summary = get_outbox_summary(conn, recent_limit=10)
        print(f"WA_ENABLED={config.WA_ENABLED} | GATEWAY={config.WA_GATEWAY_URL}")
        print(f"Passerelle : status={gw.get('status')} connected={gw.get('connected')} error={gw.get('error') or '-'}")
        c = summary["counts"]
        print(f"Outbox     : pending={c['pending']} sending={c['sending']} sent={c['sent']} failed={c['failed']} total={c['total']}")
        for item in summary["failed_items"]:
            print(f"  [FAILED #{item['id']}] {item['member_code']} {item['phone']} (tentatives={item['attempts']}): {item['last_error']}")
        return 0

    if cmd == "retry" and len(argv) > 2:
        item_id = int(argv[2])
        with db_session() as conn:
            ok = retry_outbox_item(conn, item_id)
        print(f"Message #{item_id} remis en file." if ok else f"Message #{item_id} introuvable ou non 'failed'.")
        return 0 if ok else 1

    if cmd == "run":
        if not config.WA_ENABLED:
            print("WA_ENABLED=false : activez WA_ENABLED=true dans .env pour lancer le worker.")
            return 1
        worker = WhatsAppOutboxWorker()

        async def _runner() -> None:
            worker.start()
            try:
                while True:
                    await asyncio.sleep(3600)
            except (KeyboardInterrupt, asyncio.CancelledError):
                await worker.stop()

        asyncio.run(_runner())
        return 0

    print("Usage: python -m whatsapp_outbox [status | run | retry <id>]")
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main(sys.argv))
