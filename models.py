"""Modèles métiers et requêtes SQLite structurées (avec pagination LIMIT/OFFSET) pour ANEM Rabat."""

from __future__ import annotations

from urllib.parse import quote_plus
import hashlib
import hmac
import math
import re
import secrets
import sqlite3
import threading
import time
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import quote

from config import build_whatsapp_url, format_whatsapp_display, normalize_whatsapp, sanitize_external_url
import database as _db
from media import delete_upload_file, format_duration

_FTS_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)


def build_fts5_query(text: str, *, max_tokens: int = 6) -> str:
    """Construit une requête FTS5 préfixe sûre (immunisée contre toute erreur de syntaxe FTS5)."""
    tokens = _FTS_WORD_RE.findall(text or "")[:max_tokens]
    if not tokens:
        return ""
    return " ".join(f'"{t}"*' for t in tokens)


def fts5_is_enabled() -> bool:
    return bool(getattr(_db, "FTS5_ENABLED", False))

_SETTINGS_LOCK = threading.Lock()
_SETTINGS_CACHE: dict[str, str] | None = None
_SETTINGS_CACHE_TS: float = 0.0
_SETTINGS_TTL_S: float = 60.0
_SUBMISSION_PRUNE_LOCK = threading.Lock()
_SUBMISSION_LAST_PRUNE_TS: float = 0.0


def invalidate_settings_cache() -> None:
    """Invalide le cache mémoire des paramètres (appelé à chaque sauvegarde admin)."""
    global _SETTINGS_CACHE, _SETTINGS_CACHE_TS
    with _SETTINGS_LOCK:
        _SETTINGS_CACHE = None
        _SETTINGS_CACHE_TS = 0.0


def build_pagination(page: int, per_page: int, total: int) -> dict[str, Any]:
    """Calcule les métadonnées de pagination propres, bornées et adaptées aux gros volumes."""
    total_pages = max(1, math.ceil(total / per_page)) if total > 0 else 1
    current = max(1, min(int(page or 1), total_pages))
    offset = (current - 1) * per_page

    # Fenêtre compacte avec raccourcis 1re et dernière page pour des centaines de pages
    start_p = max(1, current - 2)
    end_p = min(total_pages, current + 2)
    pages = list(range(start_p, end_p + 1))

    return {
        "page": current,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
        "offset": offset,
        "has_prev": current > 1,
        "has_next": current < total_pages,
        "prev_page": current - 1,
        "next_page": current + 1,
        "pages": pages,
        "show_first": start_p > 1,
        "show_first_ellipsis": start_p > 2,
        "show_last": end_p < total_pages,
        "show_last_ellipsis": end_p < total_pages - 1,
    }


# ---------------------------------------------------------------------------
# Settings (Passation facile sans jamais coder les contacts en dur)
# ---------------------------------------------------------------------------

def get_settings_map(conn: sqlite3.Connection) -> dict[str, str]:
    global _SETTINGS_CACHE, _SETTINGS_CACHE_TS
    now = time.monotonic()
    with _SETTINGS_LOCK:
        if _SETTINGS_CACHE is not None and (now - _SETTINGS_CACHE_TS) < _SETTINGS_TTL_S:
            return dict(_SETTINGS_CACHE)
    rows = conn.execute("SELECT key, value FROM settings WHERE category != 'security'").fetchall()
    data = {row["key"]: row["value"] for row in rows}
    with _SETTINGS_LOCK:
        _SETTINGS_CACHE = data
        _SETTINGS_CACHE_TS = now
    return dict(data)


def get_settings_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT key, value, label, category, updated_at FROM settings WHERE category != 'security' ORDER BY category, key"
    ).fetchall()


def get_admin_password_hash(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'admin_password_hash' AND category = 'security'"
    ).fetchone()
    return row["value"] if (row and row["value"]) else None


def get_admin_session_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'admin_session_version' AND category = 'security'"
    ).fetchone()
    try:
        return max(1, int(row["value"])) if row and row["value"] else 1
    except (TypeError, ValueError):
        return 1


def set_admin_password_hash(conn: sqlite3.Connection, password_hash: str) -> int:
    """Met à jour le hash admin et incrémente admin_session_version (révoque les autres sessions)."""
    conn.execute(
        """
        INSERT INTO settings (key, value, label, category, updated_at)
        VALUES ('admin_password_hash', ?, 'Hash mot de passe admin', 'security', datetime('now'))
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')
        """,
        (password_hash,),
    )
    new_version = get_admin_session_version(conn) + 1
    conn.execute(
        """
        INSERT INTO settings (key, value, label, category, updated_at)
        VALUES ('admin_session_version', ?, 'Version de session admin', 'security', datetime('now'))
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')
        """,
        (str(new_version),),
    )
    invalidate_settings_cache()
    return new_version


def update_settings(conn: sqlite3.Connection, updates: dict[str, str]) -> None:
    for key, value in updates.items():
        clean_val = value.strip()
        if key.startswith("whatsapp_") and clean_val:
            clean_val = format_whatsapp_display(clean_val)
        elif (key.startswith("social_") or key.endswith("_url")) and clean_val:
            clean_val = sanitize_external_url(clean_val)
        conn.execute(
            "UPDATE settings SET value = ?, updated_at = datetime('now') WHERE key = ? AND category != 'security'",
            (clean_val, key),
        )
    invalidate_settings_cache()


# ---------------------------------------------------------------------------
# Checklist Carte de Séjour
# ---------------------------------------------------------------------------

def get_checklist_data(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    rows = conn.execute(
        """
        SELECT id, profile, title, details, first_request_note, renewal_note,
               is_fee, replaceable_by_cite, sort_order
        FROM checklist_items
        WHERE active = 1
        ORDER BY profile, sort_order, id
        """
    ).fetchall()
    grouped: dict[str, list[dict[str, Any]]] = {"prive": [], "public": []}
    for r in rows:
        grouped.setdefault(r["profile"], []).append(dict(r))
    return grouped


def list_all_checklist_items(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM checklist_items ORDER BY profile, sort_order, id"
    ).fetchall()


# ---------------------------------------------------------------------------
# Logement & Colocation (masquage auto > 30 jours + pagination)
# ---------------------------------------------------------------------------

def _enrich_housing(r: sqlite3.Row) -> dict[str, Any]:
    item = dict(r)
    item.pop("manage_token_hash", None)
    poster = (item.get("contact_name") or "").strip()
    greeting = f"Bonjour {poster}," if poster else "Bonjour,"
    msg = (
        f"{greeting} je vous contacte suite à votre annonce de logement sur ANEM Rabat : "
        f"{item['title']} ({item['district']} — {item['price_dh']} DH/mois). Est-il toujours disponible ?"
    )
    # Le lien WhatsApp pointe TOUJOURS directement vers la personne qui a publié l'hébergement
    item["whatsapp_url"] = build_whatsapp_url(item["whatsapp"], msg)
    item["whatsapp_display"] = format_whatsapp_display(item["whatsapp"])
    item["days_remaining"] = max(0, 30 - int(item["age_days"] or 0))
    item["price_formatted"] = f"{int(item.get('price_dh') or 0):,}".replace(",", " ")
    district_q = (item.get("district") or "Rabat").strip()
    maps_q = (
        district_q
        if any(c in district_q.lower() for c in ("rabat", "salé", "sale", "témara", "temara"))
        else f"{district_q}, Rabat, Maroc"
    )
    item["maps_url"] = f"https://www.google.com/maps/search/?api=1&query={quote_plus(maps_q)}"
    return item


def serialize_housing_for_viewer(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extrait uniquement les champs publics utiles à la visionneuse photos/vidéos (zéro fuite interne)."""
    safe: list[dict[str, Any]] = []
    for it in items:
        media = [
            {
                "file_path": m.get("file_path", ""),
                "media_type": m.get("media_type", "image"),
                "poster_path": m.get("poster_path", ""),
            }
            for m in (it.get("media") or [])
        ]
        safe.append(
            {
                "id": it.get("id"),
                "title": it.get("title", ""),
                "price_dh": it.get("price_dh", 0),
                "district": it.get("district", ""),
                "contact_name": it.get("contact_name", ""),
                "whatsapp_url": it.get("whatsapp_url", ""),
                "media": media,
            }
        )
    return safe


def attach_housing_media(conn: sqlite3.Connection, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attache les photos et vidéos de visite à chaque annonce logement."""
    if not items:
        return items
    ids = [int(it["id"]) for it in items]
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT id, listing_id, media_type, file_path, poster_path, width, height, duration_sec
        FROM housing_media
        WHERE listing_id IN ({placeholders})
        ORDER BY CASE media_type WHEN 'image' THEN 0 ELSE 1 END, id ASC
        """,
        ids,
    ).fetchall()
    by_listing: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        entry = dict(r)
        entry["duration_label"] = format_duration(entry.get("duration_sec", 0))
        by_listing.setdefault(int(r["listing_id"]), []).append(entry)

    for it in items:
        media_list = by_listing.get(int(it["id"]), [])
        images = [m for m in media_list if m["media_type"] == "image"]
        videos = [m for m in media_list if m["media_type"] == "video"]
        it["media"] = media_list
        it["images"] = images
        it["videos"] = videos
        video_poster = videos[0].get("poster_path", "") if videos else ""
        it["cover_image"] = images[0]["file_path"] if images else video_poster
        it["photo_count"] = len(images)
        it["has_video"] = len(videos) > 0
    return items


def add_housing_media(
    conn: sqlite3.Connection,
    *,
    listing_id: int,
    media_type: str,
    file_path: str,
    width: int = 0,
    height: int = 0,
    poster_path: str = "",
    duration_sec: int = 0,
) -> None:
    conn.execute(
        """
        INSERT INTO housing_media (listing_id, media_type, file_path, poster_path, width, height, duration_sec)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (listing_id, media_type, file_path, poster_path, width, height, duration_sec),
    )


def list_active_housing_paginated(
    conn: sqlite3.Connection,
    *,
    q: str = "",
    district: str = "",
    housing_type: str = "",
    max_price: int | None = None,
    public_cible: str = "",
    bail_only: bool = False,
    sort: str = "recent",
    page: int = 1,
    per_page: int = 8,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    where = """
        WHERE status = 'approved'
          AND COALESCE(approved_at, created_at) >= datetime('now', '-30 days')
    """
    params: list[Any] = []
    use_fts = fts5_is_enabled()
    fts_terms: list[str] = []
    for raw_tok in q.strip().split()[:6]:
        tok = raw_tok.strip().lower()
        if not tok:
            continue
        if tok == "bail":
            where += " AND bail_legalisable = 1"
        elif tok in ("charges", "incluses"):
            where += " AND charges_incluses = 1"
        elif tok.isdigit() and int(tok) >= 100:
            if use_fts:
                where += " AND (price_dh <= ? OR id IN (SELECT rowid FROM housing_fts WHERE housing_fts MATCH ?))"
                params.extend([int(tok), f'"{tok}"*'])
            else:
                like = f"%{tok}%"
                where += " AND (price_dh <= ? OR LOWER(title) LIKE ? OR LOWER(description) LIKE ?)"
                params.extend([int(tok), like, like])
        elif use_fts:
            fts_terms.append(tok)
        else:
            like = f"%{tok}%"
            where += (
                " AND (LOWER(title) LIKE ? OR LOWER(district) LIKE ? OR LOWER(housing_type) LIKE ? "
                "OR LOWER(public_cible) LIKE ? OR LOWER(description) LIKE ? OR LOWER(contact_name) LIKE ?)"
            )
            params.extend([like, like, like, like, like, like])
    if fts_terms:
        fts_q = build_fts5_query(" ".join(fts_terms))
        if fts_q:
            where += " AND id IN (SELECT rowid FROM housing_fts WHERE housing_fts MATCH ?)"
            params.append(fts_q)
    if district:
        where += " AND LOWER(district) = LOWER(?)"
        params.append(district.strip())
    if housing_type:
        where += " AND LOWER(housing_type) = LOWER(?)"
        params.append(housing_type.strip())
    if max_price is not None and max_price > 0:
        where += " AND price_dh <= ?"
        params.append(int(max_price))
    if public_cible and public_cible.strip() in ("Mixte", "Filles", "Garçons"):
        where += " AND public_cible = ?"
        params.append(public_cible.strip())
    if bail_only:
        where += " AND bail_legalisable = 1"

    order_sql = (
        "ORDER BY price_dh ASC, id DESC"
        if sort == "price_asc"
        else "ORDER BY COALESCE(approved_at, created_at) DESC, id DESC"
    )

    total = conn.execute(f"SELECT COUNT(*) FROM housing_listings {where}", params).fetchone()[0]
    pag = build_pagination(page, per_page, total)

    rows = conn.execute(
        f"""
        SELECT *,
               CAST(julianday('now') - julianday(COALESCE(approved_at, created_at)) AS INTEGER) AS age_days
        FROM housing_listings
        {where}
        {order_sql}
        LIMIT ? OFFSET ?
        """,
        [*params, pag["per_page"], pag["offset"]],
    ).fetchall()
    items = attach_housing_media(conn, [_enrich_housing(r) for r in rows])
    return items, pag


def create_housing_listing(
    conn: sqlite3.Connection,
    *,
    title: str,
    district: str,
    price_dh: int,
    housing_type: str,
    description: str,
    contact_name: str,
    whatsapp: str,
    bail_legalisable: bool = True,
    charges_incluses: bool = False,
    public_cible: str = "Mixte",
    status: str = "pending",
    manage_token_hash: str = "",
) -> int:
    approved_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if status == "approved" else None
    clean_cible = public_cible.strip() if public_cible.strip() in ("Mixte", "Filles", "Garçons") else "Mixte"
    cur = conn.execute(
        """
        INSERT INTO housing_listings
            (title, district, price_dh, housing_type, description, contact_name, whatsapp,
             bail_legalisable, charges_incluses, public_cible, status, manage_token_hash, approved_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            title.strip(),
            district.strip(),
            max(0, int(price_dh)),
            housing_type.strip(),
            description.strip(),
            contact_name.strip(),
            normalize_whatsapp(whatsapp) or whatsapp.strip(),
            1 if bail_legalisable else 0,
            1 if charges_incluses else 0,
            clean_cible,
            status,
            manage_token_hash,
            approved_at,
        ),
    )
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# Événements (séparation auto À venir / Archives + pagination + .ics)
# ---------------------------------------------------------------------------

def format_date_fr(iso_date: str) -> str:
    months = [
        "janvier", "février", "mars", "avril", "mai", "juin",
        "juillet", "août", "septembre", "octobre", "novembre", "décembre",
    ]
    days = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]
    try:
        dt = datetime.strptime(iso_date[:10], "%Y-%m-%d")
        return f"{days[dt.weekday()]} {dt.day} {months[dt.month - 1]} {dt.year}"
    except ValueError:
        return iso_date


def _enrich_event(row: sqlite3.Row) -> dict[str, Any]:
    ev = dict(row)
    date_compact = ev["event_date"].replace("-", "")
    start_hhmm = (ev.get("start_time") or "10:00").replace(":", "") + "00"
    end_hhmm = (ev.get("end_time") or "13:00").replace(":", "") + "00"
    dates_param = f"{date_compact}T{start_hhmm}/{date_compact}T{end_hhmm}"
    ev["google_cal_url"] = (
        "https://calendar.google.com/calendar/render?action=TEMPLATE"
        f"&text={quote(ev['title'])}"
        f"&dates={dates_param}"
        f"&details={quote(ev['description'])}"
        f"&location={quote(ev['location'])}"
        "&ctz=Africa/Casablanca"
    )
    if not ev.get("maps_url"):
        ev["maps_url"] = (
            f"https://www.google.com/maps/search/?api=1&query={quote(ev['location'] + ', Rabat, Maroc')}"
        )
    ev["date_fr"] = format_date_fr(ev["event_date"])
    # Compte à rebours discret pour les événements à venir (Aujourd'hui / Demain / J-12)
    try:
        ev_dt = date.fromisoformat(ev["event_date"][:10])
        delta = (ev_dt - date.today()).days
        if delta == 0:
            ev["countdown_label"] = "Aujourd'hui"
        elif delta == 1:
            ev["countdown_label"] = "Demain"
        elif delta > 1:
            ev["countdown_label"] = f"J-{delta}"
        else:
            ev["countdown_label"] = ""
    except ValueError:
        ev["countdown_label"] = ""
    return ev


def list_events_paginated(
    conn: sqlite3.Connection,
    *,
    tab: str = "upcoming",
    page: int = 1,
    per_page: int = 6,
) -> tuple[list[dict[str, Any]], dict[str, Any], int, int]:
    upcoming_total = conn.execute(
        "SELECT COUNT(*) FROM events WHERE event_date >= date('now', 'localtime')"
    ).fetchone()[0]
    archives_total = conn.execute(
        "SELECT COUNT(*) FROM events WHERE event_date < date('now', 'localtime')"
    ).fetchone()[0]

    is_archive = tab == "archives"
    total = archives_total if is_archive else upcoming_total
    pag = build_pagination(page, per_page, total)

    if is_archive:
        sql = """
            SELECT e.*,
                   (SELECT COUNT(*) FROM event_registrations er WHERE er.event_id = e.id) AS registered_count
            FROM events e
            WHERE e.event_date < date('now', 'localtime')
            ORDER BY e.event_date DESC, e.start_time DESC
            LIMIT ? OFFSET ?
        """
    else:
        sql = """
            SELECT e.*,
                   (SELECT COUNT(*) FROM event_registrations er WHERE er.event_id = e.id) AS registered_count
            FROM events e
            WHERE e.event_date >= date('now', 'localtime')
            ORDER BY e.event_date ASC, e.start_time ASC
            LIMIT ? OFFSET ?
        """
    rows = conn.execute(sql, (pag["per_page"], pag["offset"])).fetchall()
    return [_enrich_event(r) for r in rows], pag, upcoming_total, archives_total


def get_event_by_id(conn: sqlite3.Connection, event_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    return _enrich_event(row) if row else None


def build_ics_payload(ev: dict[str, Any]) -> str:
    """Génère un fichier iCalendar (.ics) compatible Apple Calendar / Outlook."""
    date_compact = ev["event_date"].replace("-", "")
    start_hhmm = (ev.get("start_time") or "10:00").replace(":", "") + "00"
    end_hhmm = (ev.get("end_time") or "13:00").replace(":", "") + "00"
    now_utc = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    def esc(val: str) -> str:
        return (
            val.replace("\\", "\\\\")
            .replace(";", "\\;")
            .replace(",", "\\,")
            .replace("\r\n", "\\n")
            .replace("\n", "\\n")
        )

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//ANEM Rabat//Agenda Associatif//FR",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:anemrabat-event-{ev['id']}@anemrabat.site",
        f"DTSTAMP:{now_utc}",
        f"DTSTART;TZID=Africa/Casablanca:{date_compact}T{start_hhmm}",
        f"DTEND;TZID=Africa/Casablanca:{date_compact}T{end_hhmm}",
        f"SUMMARY:{esc(ev['title'])}",
        f"LOCATION:{esc(ev['location'])}",
        f"DESCRIPTION:{esc(ev['description'])}",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(lines) + "\r\n"


# ---------------------------------------------------------------------------
# Membres & Recensement (déduplication stricte par WhatsApp normalisé)
# ---------------------------------------------------------------------------

MEMBER_PROFILE_STATUSES: tuple[str, ...] = (
    "Étudiant",
    "Stagiaire",
    "Travailleur",
    "Autre",
)

MEMBER_HOUSING_TYPES: tuple[str, ...] = (
    "Appartement",
    "Cité universitaire",
    "Campus",
)


def format_member_code(member_id: int) -> str:
    """Formate l'identifiant unique permanent d'un membre (ex: ANEM-0001)."""
    return f"ANEM-{int(member_id):04d}"


def get_member_code(conn: sqlite3.Connection, member_id: int) -> str:
    """Retourne l'identifiant permanent ANEM-XXXX d'un membre (avec repli sûr)."""
    row = conn.execute("SELECT member_code FROM members WHERE id = ?", (int(member_id),)).fetchone()
    if row and (row["member_code"] or "").strip():
        return str(row["member_code"]).strip()
    return format_member_code(int(member_id))


def upsert_member(
    conn: sqlite3.Connection,
    *,
    full_name: str,
    whatsapp: str,
    school: str = "",
    field_of_study: str = "",
    email: str = "",
    district: str = "",
    profile_status: str = "",
    housing_type: str = "",
) -> tuple[int, bool]:
    normalized = normalize_whatsapp(whatsapp)
    if len(normalized) < 8:
        raise ValueError("Veuillez saisir un numéro WhatsApp valide (ex: +212 6XX XXX XXX ou +227 XX XX XX XX).")
    display = format_whatsapp_display(normalized)

    clean_name = full_name.strip()[:120]
    clean_school = school.strip()[:120]
    clean_field = field_of_study.strip()[:120]
    clean_email = email.strip()[:120]
    clean_district = district.strip()[:80]
    clean_status = profile_status.strip()
    if clean_status and clean_status not in MEMBER_PROFILE_STATUSES:
        clean_status = "Étudiant"
    clean_housing = housing_type.strip()
    if clean_housing and clean_housing not in MEMBER_HOUSING_TYPES:
        clean_housing = ""

    existing = conn.execute(
        "SELECT id, member_code, full_name, school, field_of_study, email, district, profile_status, housing_type FROM members WHERE whatsapp = ?",
        (normalized,),
    ).fetchone()
    if existing:
        code = (existing["member_code"] or "").strip() or format_member_code(int(existing["id"]))
        conn.execute(
            """
            UPDATE members
            SET member_code = ?,
                full_name = ?,
                school = ?,
                field_of_study = ?,
                email = ?,
                district = ?,
                profile_status = ?,
                housing_type = ?,
                whatsapp_display = ?,
                updated_at = datetime('now')
            WHERE id = ?
            """,
            (
                code,
                clean_name or existing["full_name"],
                clean_school or existing["school"],
                clean_field or existing["field_of_study"],
                clean_email or existing["email"],
                clean_district or existing["district"],
                clean_status or existing["profile_status"] or "Étudiant",
                clean_housing or existing["housing_type"] or "",
                display,
                existing["id"],
            ),
        )
        return int(existing["id"]), False

    try:
        cur = conn.execute(
            """
            INSERT INTO members (
                full_name, school, field_of_study, whatsapp, whatsapp_display,
                email, district, profile_status, housing_type
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean_name,
                clean_school,
                clean_field,
                normalized,
                display,
                clean_email,
                clean_district,
                clean_status or "Étudiant",
                clean_housing,
            ),
        )
    except sqlite3.IntegrityError:
        # Concurrence simultanée sur le même numéro WhatsApp : on récupère la fiche déjà créée
        raced = conn.execute(
            "SELECT id, member_code FROM members WHERE whatsapp = ?",
            (normalized,),
        ).fetchone()
        if raced:
            return int(raced["id"]), False
        raise
    new_id = int(cur.lastrowid)
    conn.execute(
        "UPDATE members SET member_code = ? WHERE id = ? AND COALESCE(TRIM(member_code), '') = ''",
        (format_member_code(new_id), new_id),
    )
    return new_id, True


def register_recensement_member(
    conn: sqlite3.Connection,
    *,
    full_name: str,
    whatsapp: str,
    email: str,
    district: str,
    profile_status: str,
    housing_type: str,
    school: str = "",
    field_of_study: str = "",
) -> tuple[int, str, bool]:
    """
    Inscrit une personne au recensement en empêchant les doublons réels (même WhatsApp
    normalisé ou même email), sans jamais bloquer deux homonymes (même nom/prénom).
    Autorise une seule complétion si la personne existait uniquement via un événement.
    Retourne (member_id, member_code, was_completed_from_event).
    """
    normalized = normalize_whatsapp(whatsapp)
    if len(normalized) < 8:
        raise ValueError("Veuillez saisir un numéro WhatsApp valide (ex: +212 6XX XXX XXX ou +227 XX XX XX XX).")

    clean_email = email.strip()[:120]
    email_low = clean_email.lower()

    existing_wa = conn.execute(
        """
        SELECT id, member_code, email, district, housing_type
        FROM members
        WHERE whatsapp = ?
        """,
        (normalized,),
    ).fetchone()

    if existing_wa:
        existing_code = (existing_wa["member_code"] or "").strip() or format_member_code(int(existing_wa["id"]))
        already_completed = bool(
            (existing_wa["email"] or "").strip()
            and (existing_wa["district"] or "").strip()
            and (existing_wa["housing_type"] or "").strip()
        )
        if already_completed:
            raise ValueError(
                "Ce numéro WhatsApp est déjà recensé. "
                "Inutile de remplir le formulaire deux fois — contactez le Bureau si vous avez oublié votre ID ou devez corriger une info."
            )
        # Vérifie que l'email saisi n'appartient pas déjà à un autre membre recensé (utilise idx_members_email_lower)
        conflict_email = conn.execute(
            """
            SELECT id
            FROM members
            WHERE LOWER(email) = ? AND email != '' AND id != ?
            LIMIT 1
            """,
            (email_low, existing_wa["id"]),
        ).fetchone()
        if conflict_email:
            raise ValueError(
                "Cette adresse email est déjà enregistrée au recensement. "
                "Chaque membre doit utiliser sa propre adresse email."
            )
        member_id, _ = upsert_member(
            conn,
            full_name=full_name,
            whatsapp=whatsapp,
            school=school,
            field_of_study=field_of_study,
            email=clean_email,
            district=district,
            profile_status=profile_status,
            housing_type=housing_type,
        )
        return member_id, get_member_code(conn, member_id), True

    existing_email = conn.execute(
        """
        SELECT id
        FROM members
        WHERE LOWER(email) = ? AND email != ''
        LIMIT 1
        """,
        (email_low,),
    ).fetchone()
    if existing_email:
        raise ValueError(
            "Cette adresse email est déjà recensée. "
            "Inutile de remplir le formulaire deux fois — contactez le Bureau si vous avez oublié votre ID ou devez corriger une info."
        )

    member_id, created_new = upsert_member(
        conn,
        full_name=full_name,
        whatsapp=whatsapp,
        school=school,
        field_of_study=field_of_study,
        email=clean_email,
        district=district,
        profile_status=profile_status,
        housing_type=housing_type,
    )
    code = get_member_code(conn, member_id)
    if not created_new:
        raise ValueError(
            "Ce numéro WhatsApp est déjà recensé. "
            "Inutile de remplir le formulaire deux fois — contactez le Bureau si vous avez oublié votre ID ou devez corriger une info."
        )
    return member_id, code, False


def register_member_to_event(
    conn: sqlite3.Connection,
    *,
    event_id: int,
    full_name: str,
    school: str,
    field_of_study: str,
    whatsapp: str,
) -> tuple[bool, bool, str]:
    """Inscrit un membre à un événement sans jamais écraser les données d'une fiche déjà recensée."""
    normalized = normalize_whatsapp(whatsapp)
    if len(normalized) < 8:
        raise ValueError("Veuillez saisir un numéro WhatsApp valide (ex: +212 6XX XXX XXX ou +227 XX XX XX XX).")

    existing = conn.execute(
        "SELECT id, member_code, school, field_of_study FROM members WHERE whatsapp = ?",
        (normalized,),
    ).fetchone()

    if existing:
        member_id = int(existing["id"])
        is_new = False
        member_code = (existing["member_code"] or "").strip() or format_member_code(member_id)
        # Ne complète school/field_of_study que s'ils étaient vides (zéro écrasement de fiche existante)
        new_school = (existing["school"] or "").strip() or school.strip()[:120]
        new_field = (existing["field_of_study"] or "").strip() or field_of_study.strip()[:120]
        if new_school != (existing["school"] or "") or new_field != (existing["field_of_study"] or ""):
            conn.execute(
                "UPDATE members SET school = ?, field_of_study = ?, updated_at = datetime('now') WHERE id = ?",
                (new_school, new_field, member_id),
            )
    else:
        member_id, is_new = upsert_member(
            conn,
            full_name=full_name,
            school=school,
            field_of_study=field_of_study,
            whatsapp=whatsapp,
        )
        member_code = get_member_code(conn, member_id)

    cur = conn.execute(
        "INSERT OR IGNORE INTO event_registrations (event_id, member_id) VALUES (?, ?)",
        (event_id, member_id),
    )
    already_registered = cur.rowcount == 0
    return already_registered, is_new, member_code


def get_member_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    total = conn.execute("SELECT COUNT(*) AS c FROM members").fetchone()["c"]
    by_status = conn.execute(
        """
        SELECT COALESCE(NULLIF(TRIM(profile_status), ''), 'Étudiant') AS status_label, COUNT(*) AS count
        FROM members
        GROUP BY LOWER(COALESCE(NULLIF(TRIM(profile_status), ''), 'Étudiant'))
        ORDER BY count DESC, status_label ASC
        """
    ).fetchall()
    by_district = conn.execute(
        """
        SELECT TRIM(district) AS district, COUNT(*) AS count
        FROM members
        WHERE TRIM(district) != ''
        GROUP BY LOWER(TRIM(district))
        ORDER BY count DESC, district ASC
        LIMIT 12
        """
    ).fetchall()
    by_school = conn.execute(
        """
        SELECT TRIM(school) AS school, COUNT(*) AS count
        FROM members
        WHERE TRIM(school) != ''
        GROUP BY LOWER(TRIM(school))
        ORDER BY count DESC, school ASC
        LIMIT 12
        """
    ).fetchall()
    by_field = conn.execute(
        """
        SELECT TRIM(field_of_study) AS field_of_study, COUNT(*) AS count
        FROM members
        WHERE TRIM(field_of_study) != ''
        GROUP BY LOWER(TRIM(field_of_study))
        ORDER BY count DESC, field_of_study ASC
        LIMIT 12
        """
    ).fetchall()
    return {
        "total": total,
        "by_status": [dict(r) for r in by_status],
        "by_district": [dict(r) for r in by_district],
        "by_school": [dict(r) for r in by_school],
        "by_field": [dict(r) for r in by_field],
    }


# ---------------------------------------------------------------------------
# Galerie classée par année + pagination
# ---------------------------------------------------------------------------

def list_gallery_albums_paginated(
    conn: sqlite3.Connection,
    *,
    page: int = 1,
    per_page: int = 4,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    total = conn.execute("SELECT COUNT(*) FROM gallery_albums").fetchone()[0]
    pag = build_pagination(page, per_page, total)
    albums = conn.execute(
        "SELECT * FROM gallery_albums ORDER BY year DESC, id DESC LIMIT ? OFFSET ?",
        (pag["per_page"], pag["offset"]),
    ).fetchall()
    album_ids = [int(a["id"]) for a in albums]
    media_by_album: dict[int, list[dict[str, Any]]] = {}
    if album_ids:
        placeholders = ",".join("?" for _ in album_ids)
        media_rows = conn.execute(
            f"SELECT * FROM gallery_media WHERE album_id IN ({placeholders}) ORDER BY id ASC",
            album_ids,
        ).fetchall()
        for m in media_rows:
            media_by_album.setdefault(int(m["album_id"]), []).append(dict(m))
    result = []
    for a in albums:
        d = dict(a)
        d["media"] = media_by_album.get(int(a["id"]), [])
        result.append(d)
    return result, pag


def list_gallery_years(conn: sqlite3.Connection) -> list[int]:
    rows = conn.execute(
        "SELECT DISTINCT year FROM gallery_albums ORDER BY year DESC"
    ).fetchall()
    return [int(r["year"]) for r in rows]


def list_gallery_albums_filter(
    conn: sqlite3.Connection,
    *,
    year: int | None = None,
) -> list[dict[str, Any]]:
    where = "WHERE a.year = ?" if year is not None else ""
    params = [int(year)] if year is not None else []
    rows = conn.execute(
        f"""
        SELECT a.id, a.title, a.year,
               COUNT(m.id) AS media_count
        FROM gallery_albums a
        LEFT JOIN gallery_media m ON m.album_id = a.id
        {where}
        GROUP BY a.id
        HAVING media_count > 0
        ORDER BY a.year DESC, a.id DESC
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def list_gallery_media_paginated(
    conn: sqlite3.Connection,
    *,
    year: int | None = None,
    album_id: int | None = None,
    media_type: str = "all",
    page: int = 1,
    per_page: int = 12,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, int]]:
    base_clauses: list[str] = []
    base_params: list[Any] = []
    if year is not None:
        base_clauses.append("a.year = ?")
        base_params.append(int(year))
    if album_id is not None:
        base_clauses.append("a.id = ?")
        base_params.append(int(album_id))

    base_where = ("WHERE " + " AND ".join(base_clauses)) if base_clauses else ""
    counts_row = conn.execute(
        f"""
        SELECT
            COUNT(*) AS total_all,
            COALESCE(SUM(CASE WHEN m.media_type = 'image' THEN 1 ELSE 0 END), 0) AS photos_count,
            COALESCE(SUM(CASE WHEN m.media_type = 'video' THEN 1 ELSE 0 END), 0) AS videos_count
        FROM gallery_media m
        JOIN gallery_albums a ON a.id = m.album_id
        {base_where}
        """,
        base_params,
    ).fetchone()
    media_counts = {
        "total": int(counts_row["total_all"] or 0),
        "photos": int(counts_row["photos_count"] or 0),
        "videos": int(counts_row["videos_count"] or 0),
    }

    where_clauses = list(base_clauses)
    params = list(base_params)
    if media_type in ("image", "video"):
        where_clauses.append("m.media_type = ?")
        params.append(media_type)

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    total = conn.execute(
        f"""
        SELECT COUNT(*)
        FROM gallery_media m
        JOIN gallery_albums a ON a.id = m.album_id
        {where_sql}
        """,
        params,
    ).fetchone()[0]
    pag = build_pagination(page, per_page, total)

    rows = conn.execute(
        f"""
        SELECT m.*, a.title AS album_title, a.year AS album_year
        FROM gallery_media m
        JOIN gallery_albums a ON a.id = m.album_id
        {where_sql}
        ORDER BY a.year DESC, a.id DESC, m.id ASC
        LIMIT ? OFFSET ?
        """,
        [*params, pag["per_page"], pag["offset"]],
    ).fetchall()
    items: list[dict[str, Any]] = []
    for r in rows:
        entry = dict(r)
        entry["duration_label"] = format_duration(entry.get("duration_sec", 0))
        items.append(entry)
    return items, pag, media_counts


# ---------------------------------------------------------------------------
# Mandats & Trombinoscope du Bureau
# ---------------------------------------------------------------------------

def get_active_mandate_summary(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Retourne uniquement les métadonnées légères du mandat actif (pour l'accueil)."""
    row = conn.execute(
        "SELECT id, label, slogan FROM mandates WHERE is_active = 1 ORDER BY sort_order ASC, id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def list_mandates_with_members(conn: sqlite3.Connection) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    mandates = conn.execute(
        "SELECT * FROM mandates ORDER BY is_active DESC, sort_order ASC, id DESC"
    ).fetchall()
    members = conn.execute(
        "SELECT * FROM bureau_members ORDER BY sort_order ASC, id ASC"
    ).fetchall()
    members_by_mandate: dict[int, list[dict[str, Any]]] = {}
    for bm in members:
        item = dict(bm)
        item["whatsapp_url"] = (
            build_whatsapp_url(
                item["whatsapp"],
                f"Bonjour {item['full_name']} ({item['role']} — ANEM Rabat), je vous contacte via le site de l'association.",
            )
            if item["whatsapp"]
            else ""
        )
        item["whatsapp_display"] = format_whatsapp_display(item["whatsapp"]) if item["whatsapp"] else ""
        parts = [p[0].upper() for p in item["full_name"].split() if p]
        item["initials"] = "".join(parts[:2]) or "AN"
        members_by_mandate.setdefault(bm["mandate_id"], []).append(item)

    active_mandate = None
    archives = []
    for m in mandates:
        d = dict(m)
        d["members"] = members_by_mandate.get(m["id"], [])
        if d["is_active"] and active_mandate is None:
            active_mandate = d
        else:
            archives.append(d)
    if active_mandate is None and archives:
        active_mandate = archives.pop(0)
    return active_mandate, archives


def set_active_mandate(conn: sqlite3.Connection, mandate_id: int) -> None:
    conn.execute("UPDATE mandates SET is_active = 0")
    conn.execute("UPDATE mandates SET is_active = 1 WHERE id = ?", (mandate_id,))


# ---------------------------------------------------------------------------
# Publication directe, anti-spam par IP et signalements structurés
# ---------------------------------------------------------------------------

RATE_LIMIT_MAX_PER_HOUR = 3

TRAVEL_AD_TYPES: dict[str, str] = {
    "colis_accepte": "Accepte des colis",
    "kilos_vente": "Kilos disponibles",
    "valise_vente": "Valise disponible",
}

SERVICE_CATEGORIES: list[str] = [
    "Coiffure",
    "Couture",
    "Plats nigériens",
    "Réparation PC / Téléphone",
    "Cours particuliers",
    "Autre",
]


def is_auto_publish_enabled(conn: sqlite3.Connection) -> bool:
    """Indique si les annonces passent directement en ligne (auto_publish_ads = 1)."""
    val = get_settings_map(conn).get("auto_publish_ads", "1").strip().lower()
    return val not in ("0", "false", "non", "off")


def check_and_record_submission(
    conn: sqlite3.Connection,
    ip_address: str,
    module: str,
    max_per_hour: int = RATE_LIMIT_MAX_PER_HOUR,
) -> bool:
    """Limite les publications/heure par IP et par module (nettoyage périodique toutes les 5 min)."""
    global _SUBMISSION_LAST_PRUNE_TS
    now = time.monotonic()
    should_prune = False
    with _SUBMISSION_PRUNE_LOCK:
        if now - _SUBMISSION_LAST_PRUNE_TS >= 300.0:
            _SUBMISSION_LAST_PRUNE_TS = now
            should_prune = True
    if should_prune:
        conn.execute("DELETE FROM submission_logs WHERE created_at < datetime('now', '-24 hours')")
    recent_count = conn.execute(
        """
        SELECT COUNT(*)
        FROM submission_logs
        WHERE ip_address = ?
          AND module = ?
          AND created_at >= datetime('now', '-1 hour')
        """,
        (ip_address, module),
    ).fetchone()[0]
    if recent_count >= max_per_hour:
        return False
    conn.execute(
        "INSERT INTO submission_logs (ip_address, module) VALUES (?, ?)",
        (ip_address, module),
    )
    return True


ADMIN_LOGIN_MAX_FAILS = 5
ADMIN_LOGIN_WINDOW_MINUTES = 5
AD_TOKEN_MAX_FAILS = 8
AD_TOKEN_WINDOW_MINUTES = 5


def get_lock_remaining_seconds(
    conn: sqlite3.Connection,
    ip_address: str,
    module: str,
    *,
    max_fails: int = ADMIN_LOGIN_MAX_FAILS,
    window_minutes: int = ADMIN_LOGIN_WINDOW_MINUTES,
) -> int:
    """Retourne le nombre de secondes restantes de blocage si l'IP a atteint max_fails dans la fenêtre, sinon 0."""
    window_expr = f"-{int(window_minutes)} minutes"
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt,
               MIN(strftime('%s', created_at)) AS oldest_ts
        FROM submission_logs
        WHERE ip_address = ?
          AND module = ?
          AND created_at >= datetime('now', ?)
        """,
        (ip_address, module, window_expr),
    ).fetchone()
    if not row or int(row["cnt"] or 0) < max_fails:
        return 0
    now_ts = int(conn.execute("SELECT strftime('%s', 'now')").fetchone()[0])
    oldest_ts = int(row["oldest_ts"] or now_ts)
    unlock_ts = oldest_ts + int(window_minutes) * 60
    return max(1, unlock_ts - now_ts)


def record_security_failure(
    conn: sqlite3.Connection,
    ip_address: str,
    module: str,
    *,
    window_minutes: int = ADMIN_LOGIN_WINDOW_MINUTES,
) -> int:
    """Enregistre un échec (mot de passe ou jeton) et retourne le total sur la fenêtre active."""
    conn.execute("DELETE FROM submission_logs WHERE created_at < datetime('now', '-24 hours')")
    conn.execute(
        "INSERT INTO submission_logs (ip_address, module) VALUES (?, ?)",
        (ip_address, module),
    )
    window_expr = f"-{int(window_minutes)} minutes"
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM submission_logs
        WHERE ip_address = ?
          AND module = ?
          AND created_at >= datetime('now', ?)
        """,
        (ip_address, module, window_expr),
    ).fetchone()
    return int(row["cnt"] or 0)


def clear_security_failures(conn: sqlite3.Connection, ip_address: str, module: str) -> None:
    """Réinitialise le compteur d'échecs d'une IP après un succès."""
    conn.execute(
        "DELETE FROM submission_logs WHERE ip_address = ? AND module = ?",
        (ip_address, module),
    )


def get_admin_login_lock_minutes(conn: sqlite3.Connection, ip_address: str) -> int:
    """Retourne le nombre de minutes restantes (1..5) si l'IP est bloquée sur /admin/login, sinon 0."""
    rem_sec = get_lock_remaining_seconds(
        conn,
        ip_address,
        "admin_login_fail",
        max_fails=ADMIN_LOGIN_MAX_FAILS,
        window_minutes=ADMIN_LOGIN_WINDOW_MINUTES,
    )
    return 0 if rem_sec <= 0 else max(1, (rem_sec + 59) // 60)


def record_admin_login_failure(conn: sqlite3.Connection, ip_address: str) -> int:
    """Enregistre un échec de connexion admin et retourne le total sur les 5 dernières minutes."""
    return record_security_failure(
        conn, ip_address, "admin_login_fail", window_minutes=ADMIN_LOGIN_WINDOW_MINUTES
    )


def clear_admin_login_failures(conn: sqlite3.Connection, ip_address: str) -> None:
    """Efface les tentatives échouées d'une IP dès qu'une connexion admin réussit."""
    clear_security_failures(conn, ip_address, "admin_login_fail")


def create_ad_report(
    conn: sqlite3.Connection,
    *,
    target_type: str,
    target_id: int,
    summary: str,
    reason: str = "",
) -> None:
    """Crée un signalement structuré dans `feedback` (autorise les signalements répétés)."""
    labels = {"logement": "Logement", "colis": "Colis", "services": "Service"}
    label = labels.get(target_type, target_type.capitalize())
    clean_reason = reason.strip()[:300]
    parts = [f"[{label} #{target_id}] {summary.strip()}"]
    if clean_reason:
        parts.append(f"Motif précisé : {clean_reason}")
    conn.execute(
        """
        INSERT INTO feedback (category, message, author_name, contact, target_type, target_id)
        VALUES ('signalement', ?, ?, '', ?, ?)
        """,
        ("\n".join(parts), f"Signalement ({label})", target_type, int(target_id)),
    )


def get_reported_counts(
    conn: sqlite3.Connection,
    target_type: str,
    target_ids: list[int] | None = None,
) -> dict[int, int]:
    """Retourne {target_id: nombre_de_signalements} pour afficher un badge dans /admin."""
    if target_ids is not None:
        if not target_ids:
            return {}
        placeholders = ",".join("?" for _ in target_ids)
        rows = conn.execute(
            f"""
            SELECT target_id, COUNT(*) AS cnt
            FROM feedback
            WHERE category = 'signalement'
              AND target_type = ?
              AND target_id IN ({placeholders})
            GROUP BY target_id
            """,
            (target_type, *target_ids),
        ).fetchall()
        return {int(r["target_id"]): int(r["cnt"]) for r in rows}

    rows = conn.execute(
        """
        SELECT target_id, COUNT(*) AS cnt
        FROM feedback
        WHERE category = 'signalement'
          AND target_type = ?
          AND target_id > 0
        GROUP BY target_id
        """,
        (target_type,),
    ).fetchall()
    return {int(r["target_id"]): int(r["cnt"]) for r in rows}


def count_reported_targets(conn: sqlite3.Connection, target_type: str) -> int:
    """Compte le nombre d'annonces distinctes ayant reçu au moins un signalement dans un module."""
    table_map = {
        "logement": "housing_listings",
        "colis": "travel_ads",
        "services": "community_services",
    }
    tbl = table_map.get(target_type)
    if not tbl:
        return 0
    row = conn.execute(
        f"""
        SELECT COUNT(DISTINCT f.target_id)
        FROM feedback f
        JOIN {tbl} t ON t.id = f.target_id
        WHERE f.category = 'signalement' AND f.target_type = ?
        """,
        (target_type,),
    ).fetchone()
    return int(row[0]) if row else 0


def resolve_reported_targets_batch(
    conn: sqlite3.Connection,
    messages: list[dict[str, Any]],
) -> None:
    """Résout en lot (zéro N+1) l'état courant de toutes les annonces liées aux signalements."""
    ids_by_type: dict[str, set[int]] = {"logement": set(), "colis": set(), "services": set()}
    for m in messages:
        t_type = m.get("target_type") or ""
        t_id = int(m.get("target_id") or 0)
        if t_type in ids_by_type and t_id > 0:
            ids_by_type[t_type].add(t_id)

    meta = {
        "logement": ("Logement", "/admin/housing"),
        "colis": ("Colis", "/admin/colis"),
        "services": ("Service", "/admin/services"),
    }
    found: dict[tuple[str, int], dict[str, Any]] = {}

    if ids_by_type["logement"]:
        ids = list(ids_by_type["logement"])
        ph = ",".join("?" for _ in ids)
        for r in conn.execute(
            f"SELECT id, title AS label, district AS sub, status FROM housing_listings WHERE id IN ({ph})", ids
        ).fetchall():
            found[("logement", int(r["id"]))] = dict(r)

    if ids_by_type["colis"]:
        ids = list(ids_by_type["colis"])
        ph = ",".join("?" for _ in ids)
        for r in conn.execute(
            f"SELECT id, title AS label, departure_city || ' → ' || arrival_city AS sub, status FROM travel_ads WHERE id IN ({ph})",
            ids,
        ).fetchall():
            found[("colis", int(r["id"]))] = dict(r)

    if ids_by_type["services"]:
        ids = list(ids_by_type["services"])
        ph = ",".join("?" for _ in ids)
        for r in conn.execute(
            f"SELECT id, business_name AS label, category || ' • ' || district AS sub, status FROM community_services WHERE id IN ({ph})",
            ids,
        ).fetchall():
            found[("services", int(r["id"]))] = dict(r)

    for m in messages:
        t_type = m.get("target_type") or ""
        t_id = int(m.get("target_id") or 0)
        if t_type not in meta or t_id <= 0:
            m["target_info"] = None
            continue
        mod_label, admin_url = meta[t_type]
        row = found.get((t_type, t_id))
        if not row:
            m["target_info"] = {
                "exists": False,
                "module_label": mod_label,
                "admin_url": admin_url,
                "label": f"{mod_label} #{t_id}",
                "sub": "",
                "status": "deleted",
            }
        else:
            m["target_info"] = {
                "exists": True,
                "module_label": mod_label,
                "admin_url": admin_url,
                "label": row["label"],
                "sub": row["sub"],
                "status": row["status"],
            }


def moderate_reported_target(
    conn: sqlite3.Connection,
    *,
    target_type: str,
    target_id: int,
    action: str,
) -> bool:
    """Masque (`hide`) ou supprime (`delete`) directement une annonce signalée."""
    if not target_type or not target_id:
        return False
    if target_type == "logement":
        if action == "hide":
            conn.execute("UPDATE housing_listings SET status = 'rejected' WHERE id = ?", (target_id,))
            return True
        if action == "delete":
            media_rows = conn.execute(
                "SELECT file_path, poster_path FROM housing_media WHERE listing_id = ?", (target_id,)
            ).fetchall()
            conn.execute("DELETE FROM housing_listings WHERE id = ?", (target_id,))
            for mr in media_rows:
                delete_upload_file(mr["file_path"])
                if mr["poster_path"]:
                    delete_upload_file(mr["poster_path"])
            return True
    elif target_type == "colis":
        if action == "hide":
            conn.execute("UPDATE travel_ads SET status = 'rejected' WHERE id = ?", (target_id,))
            return True
        if action == "delete":
            conn.execute("DELETE FROM travel_ads WHERE id = ?", (target_id,))
            return True
    elif target_type == "services":
        if action == "hide":
            conn.execute("UPDATE community_services SET status = 'rejected' WHERE id = ?", (target_id,))
            return True
        if action == "delete":
            row = conn.execute("SELECT image_path FROM community_services WHERE id = ?", (target_id,)).fetchone()
            conn.execute("DELETE FROM community_services WHERE id = ?", (target_id,))
            if row and row["image_path"]:
                delete_upload_file(row["image_path"])
            return True
    return False


# ---------------------------------------------------------------------------
# Colis, Kilos & Valises (/colis) — masquage auto quand travel_date < aujourd'hui
# ---------------------------------------------------------------------------

def _enrich_travel_ad(r: sqlite3.Row) -> dict[str, Any]:
    item = dict(r)
    item.pop("manage_token_hash", None)
    item["ad_type_label"] = TRAVEL_AD_TYPES.get(item["ad_type"], item["ad_type"])
    item["travel_date_fr"] = format_date_fr(item["travel_date"])
    poster = (item.get("contact_name") or "").strip()
    greeting = f"Bonjour {poster}," if poster else "Bonjour,"
    msg = (
        f"{greeting} je vous contacte suite à votre annonce sur ANEM Rabat : "
        f"{item['title']} ({item['departure_city']} → {item['arrival_city']} — {item['travel_date_fr']}). "
        f"Est-ce toujours disponible ?"
    )
    item["whatsapp_url"] = build_whatsapp_url(item["whatsapp"], msg)
    item["whatsapp_display"] = format_whatsapp_display(item["whatsapp"])
    try:
        ev_date = date.fromisoformat(item["travel_date"])
        diff = (ev_date - date.today()).days
        item["is_expired"] = diff < 0
        if diff == 0:
            item["countdown_label"] = "Aujourd'hui"
        elif diff == 1:
            item["countdown_label"] = "Demain"
        elif diff > 1:
            item["countdown_label"] = f"Dans {diff} j"
        else:
            item["countdown_label"] = "Passée"
    except ValueError:
        item["is_expired"] = False
        item["countdown_label"] = ""
    return item


def generate_manage_token() -> tuple[str, str]:
    """Génère un jeton secret (URL) et son hash SHA-256 (seul le hash est stocké en SQLite)."""
    raw = secrets.token_urlsafe(24)
    return raw, hash_manage_token(raw)


def hash_manage_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.strip().encode("utf-8")).hexdigest()


def get_ad_for_manage(
    conn: sqlite3.Connection,
    module: str,
    ad_id: int,
    raw_token: str,
) -> dict[str, Any] | None:
    """Vérifie le jeton SHA-256 en temps constant et retourne la fiche complète de l'annonce si valide."""
    if not raw_token or not raw_token.strip():
        return None
    expected_hash = hash_manage_token(raw_token)
    if module == "logement":
        row = conn.execute(
            """
            SELECT id, title, district, price_dh, housing_type, public_cible,
                   bail_legalisable, charges_incluses, description, contact_name,
                   whatsapp, status, manage_token_hash
            FROM housing_listings
            WHERE id = ?
            """,
            (ad_id,),
        ).fetchone()
        if not row or not row["manage_token_hash"] or not hmac.compare_digest(row["manage_token_hash"], expected_hash):
            return None
        media_rows = conn.execute(
            """
            SELECT id, media_type, file_path, poster_path
            FROM housing_media
            WHERE listing_id = ?
            ORDER BY CASE media_type WHEN 'image' THEN 0 ELSE 1 END, id ASC
            """,
            (ad_id,),
        ).fetchall()
        return {
            "module": "logement",
            "module_label": "Logement",
            "id": int(row["id"]),
            "title": row["title"],
            "subtitle": f"{row['housing_type']} • {row['district']} • {row['price_dh']} DH/mois",
            "district": row["district"],
            "price_dh": int(row["price_dh"]),
            "housing_type": row["housing_type"],
            "public_cible": row["public_cible"] or "Mixte",
            "bail_legalisable": bool(row["bail_legalisable"]),
            "charges_incluses": bool(row["charges_incluses"]),
            "contact_name": row["contact_name"] or "",
            "whatsapp_display": format_whatsapp_display(row["whatsapp"]),
            "description": row["description"],
            "status": row["status"],
            "media": [dict(m) for m in media_rows],
            "back_url": "/logement",
        }
    if module == "colis":
        row = conn.execute(
            """
            SELECT id, ad_type, title, departure_city, arrival_city, travel_date,
                   capacity_or_weight, price_text, description, contact_name,
                   whatsapp, status, manage_token_hash
            FROM travel_ads
            WHERE id = ?
            """,
            (ad_id,),
        ).fetchone()
        if not row or not row["manage_token_hash"] or not hmac.compare_digest(row["manage_token_hash"], expected_hash):
            return None
        return {
            "module": "colis",
            "module_label": "Colis & Kilos",
            "id": int(row["id"]),
            "ad_type": row["ad_type"],
            "title": row["title"],
            "subtitle": f"{row['departure_city']} → {row['arrival_city']} • {format_date_fr(row['travel_date'])}",
            "departure_city": row["departure_city"],
            "arrival_city": row["arrival_city"],
            "travel_date": row["travel_date"],
            "capacity_or_weight": row["capacity_or_weight"] or "",
            "price_text": row["price_text"] or "",
            "contact_name": row["contact_name"] or "",
            "whatsapp_display": format_whatsapp_display(row["whatsapp"]),
            "description": row["description"],
            "status": row["status"],
            "back_url": "/colis",
        }
    if module == "services":
        row = conn.execute(
            """
            SELECT id, business_name, category, district, price_hint, description,
                   image_path, whatsapp, status, manage_token_hash
            FROM community_services
            WHERE id = ?
            """,
            (ad_id,),
        ).fetchone()
        if not row or not row["manage_token_hash"] or not hmac.compare_digest(row["manage_token_hash"], expected_hash):
            return None
        price = f" • {row['price_hint']}" if row["price_hint"] else ""
        return {
            "module": "services",
            "module_label": "Service",
            "id": int(row["id"]),
            "title": row["business_name"],
            "business_name": row["business_name"],
            "category": row["category"],
            "district": row["district"],
            "price_hint": row["price_hint"] or "",
            "image_path": row["image_path"] or "",
            "whatsapp_display": format_whatsapp_display(row["whatsapp"]),
            "subtitle": f"{row['category']} • {row['district']}{price}",
            "description": row["description"],
            "status": row["status"],
            "back_url": "/services",
        }
    return None


def delete_ad_with_token(
    conn: sqlite3.Connection,
    module: str,
    ad_id: int,
    raw_token: str,
) -> bool:
    """Supprime définitivement une annonce (et ses médias) si le jeton privé SHA-256 correspond."""
    ad = get_ad_for_manage(conn, module, ad_id, raw_token)
    if not ad:
        return False
    return moderate_reported_target(conn, target_type=module, target_id=ad_id, action="delete")


def create_travel_ad(
    conn: sqlite3.Connection,
    *,
    ad_type: str,
    title: str,
    departure_city: str,
    arrival_city: str,
    travel_date: str,
    capacity_or_weight: str = "",
    price_text: str = "",
    description: str,
    contact_name: str = "",
    whatsapp: str,
    status: str = "approved",
    manage_token_hash: str = "",
) -> int:
    clean_type = ad_type if ad_type in TRAVEL_AD_TYPES else "colis_accepte"
    clean_wa = normalize_whatsapp(whatsapp) or whatsapp.strip()
    cur = conn.execute(
        """
        INSERT INTO travel_ads (
            ad_type, title, departure_city, arrival_city, travel_date,
            capacity_or_weight, price_text, description, contact_name, whatsapp, status, manage_token_hash
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            clean_type,
            title.strip(),
            departure_city.strip(),
            arrival_city.strip(),
            travel_date.strip(),
            capacity_or_weight.strip(),
            price_text.strip(),
            description.strip(),
            contact_name.strip(),
            clean_wa,
            status,
            manage_token_hash,
        ),
    )
    return int(cur.lastrowid)


def list_active_travel_ads_paginated(
    conn: sqlite3.Connection,
    *,
    q: str = "",
    ad_type: str = "",
    arrival_city: str = "",
    direction: str = "",
    sort: str = "soon",
    page: int = 1,
    per_page: int = 6,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    where = "WHERE status = 'approved' AND travel_date >= date('now', 'localtime')"
    params: list[Any] = []
    use_fts = fts5_is_enabled()
    fts_terms: list[str] = []
    for raw_tok in q.strip().split()[:6]:
        tok = raw_tok.strip().lower()
        if not tok:
            continue
        type_match = ""
        if tok.startswith("kilo") or tok == "kg":
            type_match = "ad_type = 'kilos_vente'"
        elif tok.startswith("colis"):
            type_match = "ad_type = 'colis_accepte'"
        elif tok.startswith("valis"):
            type_match = "ad_type = 'valise_vente'"

        if use_fts:
            tok_fts = build_fts5_query(tok, max_tokens=2)
            if type_match and tok_fts:
                where += f" AND ({type_match} OR id IN (SELECT rowid FROM travel_ads_fts WHERE travel_ads_fts MATCH ?))"
                params.append(tok_fts)
            elif type_match:
                where += f" AND {type_match}"
            elif tok_fts:
                fts_terms.append(tok)
        else:
            like = f"%{tok}%"
            tm_sql = f" OR {type_match}" if type_match else ""
            where += (
                f" AND (LOWER(title) LIKE ? OR LOWER(departure_city) LIKE ? OR LOWER(arrival_city) LIKE ? "
                f"OR LOWER(capacity_or_weight) LIKE ? OR LOWER(price_text) LIKE ? "
                f"OR LOWER(description) LIKE ? OR LOWER(contact_name) LIKE ? OR travel_date LIKE ?{tm_sql})"
            )
            params.extend([like, like, like, like, like, like, like, like])
    if fts_terms:
        fts_q = build_fts5_query(" ".join(fts_terms))
        if fts_q:
            where += " AND id IN (SELECT rowid FROM travel_ads_fts WHERE travel_ads_fts MATCH ?)"
            params.append(fts_q)
    if ad_type and ad_type in TRAVEL_AD_TYPES:
        where += " AND ad_type = ?"
        params.append(ad_type)
    if arrival_city:
        where += " AND LOWER(arrival_city) = LOWER(?)"
        params.append(arrival_city.strip())
    if direction == "ma_ne":
        where += (
            " AND (LOWER(arrival_city) LIKE '%niamey%' OR LOWER(arrival_city) LIKE '%niger%' "
            "OR LOWER(arrival_city) LIKE '%maradi%' OR LOWER(arrival_city) LIKE '%zinder%' "
            "OR LOWER(arrival_city) LIKE '%agadez%' OR LOWER(arrival_city) LIKE '%tahoua%')"
        )
    elif direction == "ne_ma":
        where += (
            " AND (LOWER(arrival_city) LIKE '%rabat%' OR LOWER(arrival_city) LIKE '%casa%' "
            "OR LOWER(arrival_city) LIKE '%maroc%' OR LOWER(arrival_city) LIKE '%sal%' "
            "OR LOWER(arrival_city) LIKE '%f%s%' OR LOWER(arrival_city) LIKE '%tanger%' "
            "OR LOWER(arrival_city) LIKE '%marrakech%')"
        )

    order_sql = (
        "ORDER BY created_at DESC, id DESC"
        if sort == "recent"
        else "ORDER BY travel_date ASC, created_at DESC, id DESC"
    )
    total = conn.execute(f"SELECT COUNT(*) FROM travel_ads {where}", params).fetchone()[0]
    pag = build_pagination(page, per_page, total)
    rows = conn.execute(
        f"""
        SELECT *
        FROM travel_ads
        {where}
        {order_sql}
        LIMIT ? OFFSET ?
        """,
        [*params, pag["per_page"], pag["offset"]],
    ).fetchall()
    return [_enrich_travel_ad(r) for r in rows], pag


# ---------------------------------------------------------------------------
# Services & Business de la communauté (/services) — expiration auto +60 j
# ---------------------------------------------------------------------------

def _service_theme_slug(category: str) -> str:
    low = (category or "").lower()
    if "coiff" in low:
        return "coiffure"
    if "plat" in low or "cuis" in low:
        return "plats"
    if "coutur" in low:
        return "couture"
    if "pc" in low or "tél" in low or "tel" in low or "répar" in low:
        return "tech"
    if "cours" in low:
        return "cours"
    return "autre"


def _enrich_service(r: sqlite3.Row) -> dict[str, Any]:
    item = dict(r)
    item.pop("manage_token_hash", None)
    msg = (
        f"Bonjour, je vous contacte via ANEM Rabat au sujet de votre service « {item['business_name']} » "
        f"({item['category']} — {item['district']}). Pouvez-vous me donner plus d'infos ?"
    )
    item["whatsapp_url"] = build_whatsapp_url(item["whatsapp"], msg)
    item["whatsapp_display"] = format_whatsapp_display(item["whatsapp"])
    days_left = int(item.get("days_left") if item.get("days_left") is not None else 60)
    item["days_remaining"] = max(0, days_left)
    item["is_expired"] = days_left < 0
    item["theme_slug"] = _service_theme_slug(item.get("category") or "")
    return item


def create_community_service(
    conn: sqlite3.Connection,
    *,
    business_name: str,
    category: str,
    district: str,
    price_hint: str = "",
    description: str,
    image_path: str = "",
    whatsapp: str,
    status: str = "approved",
    manage_token_hash: str = "",
) -> int:
    clean_cat = category.strip() if category.strip() in SERVICE_CATEGORIES else "Autre"
    clean_wa = normalize_whatsapp(whatsapp) or whatsapp.strip()
    cur = conn.execute(
        """
        INSERT INTO community_services (
            business_name, category, district, price_hint, description, image_path, whatsapp, status, manage_token_hash, expires_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', '+60 days'))
        """,
        (
            business_name.strip(),
            clean_cat,
            district.strip(),
            price_hint.strip(),
            description.strip(),
            image_path.strip(),
            clean_wa,
            status,
            manage_token_hash,
        ),
    )
    return int(cur.lastrowid)


def list_active_services_paginated(
    conn: sqlite3.Connection,
    *,
    q: str = "",
    category: str = "",
    district: str = "",
    page: int = 1,
    per_page: int = 9,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    where = "WHERE status = 'approved' AND expires_at >= datetime('now')"
    params: list[Any] = []
    if q.strip():
        if fts5_is_enabled():
            fts_q = build_fts5_query(q)
            if fts_q:
                where += " AND id IN (SELECT rowid FROM community_services_fts WHERE community_services_fts MATCH ?)"
                params.append(fts_q)
        else:
            for raw_tok in q.strip().split()[:6]:
                tok = raw_tok.strip().lower()
                if not tok:
                    continue
                like = f"%{tok}%"
                where += (
                    " AND (LOWER(business_name) LIKE ? OR LOWER(category) LIKE ? OR LOWER(district) LIKE ? "
                    "OR LOWER(price_hint) LIKE ? OR LOWER(description) LIKE ?)"
                )
                params.extend([like, like, like, like, like])
    if category and category in SERVICE_CATEGORIES:
        where += " AND category = ?"
        params.append(category)
    if district:
        where += " AND LOWER(district) = LOWER(?)"
        params.append(district.strip())

    total = conn.execute(f"SELECT COUNT(*) FROM community_services {where}", params).fetchone()[0]
    pag = build_pagination(page, per_page, total)
    rows = conn.execute(
        f"""
        SELECT *,
               CAST(julianday(expires_at) - julianday('now') AS INTEGER) AS days_left
        FROM community_services
        {where}
        ORDER BY created_at DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, pag["per_page"], pag["offset"]],
    ).fetchall()
    return [_enrich_service(r) for r in rows], pag


def list_login_bg_photos(conn: sqlite3.Connection, limit: int = 5) -> list[str]:
    """Retourne jusqu'à `limit` photos publiques de la galerie pour le fond animé des pages de connexion."""
    rows = conn.execute(
        """
        SELECT m.file_path
        FROM gallery_media m
        JOIN gallery_albums a ON a.id = m.album_id
        WHERE m.media_type = 'image' AND COALESCE(TRIM(m.file_path), '') != ''
        ORDER BY a.year DESC, m.id DESC
        LIMIT ?
        """,
        (max(1, int(limit)),),
    ).fetchall()
    paths: list[str] = []
    seen: set[str] = set()
    for r in rows:
        p = str(r["file_path"]).strip()
        if p and p not in seen:
            seen.add(p)
            paths.append(p)
    default_photo = "/static/uploads/gallery/integration-2025.webp"
    if not paths:
        paths.append(default_photo)
    return paths


def get_active_housing_by_id(conn: sqlite3.Connection, listing_id: int) -> dict[str, Any] | None:
    """Retourne un logement actif (approuvé, < 30 jours) avec ses médias pour lien de partage direct."""
    row = conn.execute(
        """
        SELECT *,
               CAST(julianday('now') - julianday(COALESCE(approved_at, created_at)) AS INTEGER) AS age_days
        FROM housing_listings
        WHERE id = ?
          AND status = 'approved'
          AND COALESCE(approved_at, created_at) >= datetime('now', '-30 days')
        """,
        (int(listing_id),),
    ).fetchone()
    if not row:
        return None
    items = attach_housing_media(conn, [_enrich_housing(row)])
    return items[0] if items else None


def get_active_travel_ad_by_id(conn: sqlite3.Connection, ad_id: int) -> dict[str, Any] | None:
    """Retourne une annonce colis/kilos active pour lien de partage direct."""
    row = conn.execute(
        """
        SELECT *
        FROM travel_ads
        WHERE id = ?
          AND status = 'approved'
          AND travel_date >= date('now', 'localtime')
        """,
        (int(ad_id),),
    ).fetchone()
    return _enrich_travel_ad(row) if row else None


def get_active_service_by_id(conn: sqlite3.Connection, service_id: int) -> dict[str, Any] | None:
    """Retourne un service étudiant actif pour lien de partage direct."""
    row = conn.execute(
        """
        SELECT *,
               CAST(julianday(expires_at) - julianday('now') AS INTEGER) AS days_left
        FROM community_services
        WHERE id = ?
          AND status = 'approved'
          AND expires_at >= datetime('now')
        """,
        (int(service_id),),
    ).fetchone()
    return _enrich_service(row) if row else None



