"""Back-office d'administration (/admin) protégé par SessionMiddleware, CSRF et pagination."""

from __future__ import annotations

import asyncio
import csv
import hmac
import io
import json
import re
import secrets
import sqlite3
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import List
from urllib.parse import urlencode

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response

from ai_search import get_genai_client, invalidate_search_cache
from config import (
    ADMIN_PASSWORD_HASH,
    ADMIN_USERNAME,
    GEMINI_MODEL,
    SITE_URL,
    build_whatsapp_url,
    check_session_idle,
    ensure_csrf_token,
    format_whatsapp_display,
    hash_password,
    mark_session_active,
    normalize_whatsapp,
    sanitize_external_url,
    verify_csrf_token,
    verify_password,
)
from database import db_session
from finance import (
    FINANCE_ASSIGNABLE_ROLES,
    MIN_FINANCE_PASSWORD_LEN,
    ROLE_LABELS,
    create_finance_user,
    is_public_transparency_enabled,
    list_finance_users,
    make_actor,
    reset_finance_user_password,
    set_finance_user_active,
    set_public_transparency_enabled,
)
from media import (
    delete_upload_file,
    is_video_upload,
    save_uploaded_image,
    save_uploaded_video,
)
from posters import generate_qr_png_bytes
from models import (
    ADMIN_LOGIN_MAX_FAILS,
    ADMIN_LOGIN_WINDOW_MINUTES,
    MEMBER_HOUSING_TYPES,
    MEMBER_PROFILE_STATUSES,
    SERVICE_CATEGORIES,
    TRAVEL_AD_TYPES,
    add_housing_media,
    attach_housing_media,
    build_fts5_query,
    build_pagination,
    check_and_record_submission,
    clear_admin_login_failures,
    clear_security_failures,
    count_reported_targets,
    create_community_service,
    create_housing_listing,
    create_travel_ad,
    format_date_fr,
    fts5_is_enabled,
    get_admin_login_lock_minutes,
    get_admin_password_hash,
    get_admin_session_version,
    get_event_by_id,
    get_lock_remaining_seconds,
    get_member_code,
    get_member_stats,
    get_reported_counts,
    get_settings_rows,
    list_all_checklist_items,
    list_events_paginated,
    list_gallery_albums_paginated,
    list_login_bg_photos,
    list_mandates_with_members,
    moderate_reported_target,
    record_admin_login_failure,
    record_security_failure,
    resolve_reported_targets_batch,
    set_active_mandate,
    set_admin_password_hash,
    update_settings,
    upsert_member,
)
from routers import flash, get_client_ip, parse_page, render_page
from whatsapp_outbox import (
    check_gateway_status,
    disconnect_gateway,
    enqueue_event_reminder,
    fetch_gateway_qr,
    get_latest_event_reminders_by_event,
    get_outbox_summary,
    retry_outbox_item,
)

router = APIRouter(prefix="/admin")


def _page_url(base_path: str, page: int, **extra_params) -> str:
    params = {k: v for k, v in extra_params.items() if v is not None and v != ""}
    params["page"] = page
    return f"{base_path}?{urlencode(params)}"


def _is_authenticated(request: Request) -> bool:
    if not request.session.get("admin_user"):
        return False
    if not check_session_idle(request.session):
        request.state.session_expired = True
        return False
    try:
        sess_sv = int(request.session.get("admin_sv") or 0)
    except (TypeError, ValueError):
        sess_sv = 0
    with db_session() as conn:
        current_sv = get_admin_session_version(conn)
    if sess_sv != current_sv:
        request.session.pop("admin_user", None)
        request.session.pop("admin_sv", None)
        request.session.pop("last_activity_ts", None)
        request.state.session_revoked = True
        return False
    return True


def _require_admin_redirect(request: Request) -> RedirectResponse | None:
    if not _is_authenticated(request):
        if request.session.get("finance_user_id"):
            request.session.clear()
            flash(
                request,
                "Session Trésorerie déconnectée. Connectez-vous avec le compte administrateur pour accéder à cet espace.",
                "info",
            )
            return RedirectResponse("/admin/login", status_code=303)
        if getattr(request.state, "session_revoked", False):
            flash(
                request,
                "Votre session a été fermée suite à un changement de mot de passe. Veuillez vous reconnecter.",
                "warning",
            )
        elif getattr(request.state, "session_expired", False):
            flash(
                request,
                "Votre session a expiré après 2 heures d'inactivité. Veuillez vous reconnecter.",
                "warning",
            )
        else:
            flash(request, "Veuillez vous connecter pour accéder à l'espace bureau.", "info")
        return RedirectResponse("/admin/login", status_code=303)
    return None


def _check_csrf(request: Request, csrf_token: str) -> None:
    if not verify_csrf_token(request.session, csrf_token):
        raise HTTPException(status_code=403, detail="Session expirée. Rechargez la page et réessayez.")


def _enrich_feedback_contacts(messages: list[dict]) -> None:
    """Rend le champ contact de la boîte à idées cliquable (WhatsApp ou email) si reconnaissable."""
    for m in messages:
        raw = (m.get("contact") or "").strip()
        href = ""
        kind = ""
        if raw:
            if "@" in raw and "." in raw and " " not in raw:
                href = f"mailto:{raw}"
                kind = "email"
            else:
                wa_digits = normalize_whatsapp(raw)
                if len(wa_digits) >= 8 and not re.search(r"[a-zA-Z]{3,}", raw):
                    href = build_whatsapp_url(
                        wa_digits,
                        "Bonjour, le bureau ANEM Rabat fait suite à votre message envoyé sur le site.",
                    )
                    kind = "whatsapp"
        m["contact_href"] = href
        m["contact_kind"] = kind


def _count_expired_90d(conn) -> int:
    row = conn.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM housing_listings
             WHERE (status = 'rejected' OR datetime(COALESCE(approved_at, created_at)) < datetime('now', '-90 days'))
               AND datetime(created_at) < datetime('now', '-90 days'))
          + (SELECT COUNT(*) FROM travel_ads
             WHERE travel_date < date('now', 'localtime', '-90 days'))
          + (SELECT COUNT(*) FROM community_services
             WHERE datetime(expires_at) < datetime('now', '-90 days')) AS total_old
        """
    ).fetchone()
    return int(row["total_old"] or 0)


def _admin_counts(conn) -> dict[str, int]:
    """Calcule les 10 compteurs admin en 1 seule requête SQL (au lieu de 10 allers-retours)."""
    row = conn.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM housing_listings WHERE status = 'pending') AS pending_housing,
            (SELECT COUNT(*) FROM housing_listings
             WHERE status = 'approved' AND COALESCE(approved_at, created_at) >= datetime('now', '-30 days')) AS active_housing,
            (SELECT COUNT(*) FROM travel_ads WHERE status = 'pending') AS pending_colis,
            (SELECT COUNT(*) FROM travel_ads
             WHERE status = 'approved' AND travel_date >= date('now', 'localtime')) AS active_colis,
            (SELECT COUNT(*) FROM community_services WHERE status = 'pending') AS pending_services,
            (SELECT COUNT(*) FROM community_services
             WHERE status = 'approved' AND expires_at >= datetime('now')) AS active_services,
            (SELECT COUNT(*) FROM feedback WHERE is_read = 0) AS unread_feedback,
            (SELECT COUNT(*) FROM feedback WHERE is_read = 0 AND category = 'signalement') AS unread_reports,
            (SELECT COUNT(*) FROM members) AS members_total,
            (SELECT COUNT(*) FROM events WHERE event_date >= date('now', 'localtime')) AS events_upcoming
        """
    ).fetchone()
    return {k: int(row[k] or 0) for k in row.keys()}


# ---------------------------------------------------------------------------
# Authentification
# ---------------------------------------------------------------------------

@router.get("/login")
def admin_login_page(request: Request):
    if _is_authenticated(request):
        return RedirectResponse("/admin", status_code=303)
    with db_session() as conn:
        bg_photos = list_login_bg_photos(conn, limit=5)
    return render_page(
        request,
        "admin/login.html",
        {"login_bg_photos": bg_photos},
        active_nav="login",
        page_title="Connexion Administration — ANEM Rabat",
    )


@router.post("/login")
async def admin_login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(...),
):
    _check_csrf(request, csrf_token)
    wants_fx = (request.headers.get("x-requested-with") or "").strip() == "ANEM-Login-FX"
    client_ip = get_client_ip(request)
    with db_session() as conn:
        lock_min = get_admin_login_lock_minutes(conn, client_ip)
        if lock_min > 0:
            await asyncio.sleep(0.4 + secrets.randbelow(120) / 1000.0)
            msg = f"Trop de tentatives incorrectes. Réessayez dans {lock_min} minute{'s' if lock_min > 1 else ''}."
            if wants_fx:
                return JSONResponse(
                    {"ok": False, "error": msg},
                    status_code=429,
                    headers={"Cache-Control": "no-store"},
                )
            flash(request, msg, "error")
            return RedirectResponse("/admin/login", status_code=303)
        active_hash = get_admin_password_hash(conn) or ADMIN_PASSWORD_HASH

    valid_user = hmac.compare_digest(username.strip(), ADMIN_USERNAME)
    valid_pass = verify_password(password, active_hash)
    if valid_user and valid_pass:
        with db_session() as conn:
            clear_admin_login_failures(conn, client_ip)
            admin_sv = get_admin_session_version(conn)
        request.session.clear()
        request.session["admin_user"] = ADMIN_USERNAME
        request.session["admin_sv"] = admin_sv
        mark_session_active(request.session)
        ensure_csrf_token(request.session)
        if wants_fx:
            return JSONResponse(
                {
                    "ok": True,
                    "redirect": "/admin",
                    "greeting": "Bienvenue dans l'espace Bureau ANEM Rabat…",
                },
                headers={"Cache-Control": "no-store"},
            )
        flash(request, "Bienvenue dans l'espace bureau ANEM Rabat.", "success")
        return RedirectResponse("/admin", status_code=303)

    with db_session() as conn:
        fails = record_admin_login_failure(conn, client_ip)
    # Délai progressif anti-brute-force / anti-timing (0,35s -> 1,75s + jitter aléatoire)
    await asyncio.sleep(min(1.8, 0.35 * fails) + secrets.randbelow(120) / 1000.0)
    remaining = max(0, ADMIN_LOGIN_MAX_FAILS - fails)
    if remaining == 0:
        err_msg = f"Trop de tentatives incorrectes. Connexion bloquée pendant {ADMIN_LOGIN_WINDOW_MINUTES} minutes."
    else:
        err_msg = f"Identifiant ou mot de passe incorrect ({remaining} essai{'s' if remaining > 1 else ''} restant{'s' if remaining > 1 else ''})."
    if wants_fx:
        return JSONResponse(
            {"ok": False, "error": err_msg},
            status_code=429 if remaining == 0 else 401,
            headers={"Cache-Control": "no-store"},
        )
    flash(request, err_msg, "error")
    return RedirectResponse("/admin/login", status_code=303)


@router.post("/logout")
def admin_logout(request: Request, csrf_token: str = Form(...)):
    _check_csrf(request, csrf_token)
    request.session.clear()
    flash(request, "Vous avez été déconnecté(e).", "info")
    return RedirectResponse("/admin/login", status_code=303)


# ---------------------------------------------------------------------------
# Tableau de bord principal & Statistiques Membres
# ---------------------------------------------------------------------------

def _recensement_share_links(request: Request) -> dict[str, str]:
    host = (request.url.hostname or "").lower()
    if SITE_URL and host not in ("127.0.0.1", "localhost", "::1"):
        base = SITE_URL.rstrip("/")
    else:
        base = str(request.base_url).rstrip("/")
    rec_url = f"{base}/recensement"
    share_msg = (
        "Salam ! Le Bureau ANEM Rabat recense les étudiants, stagiaires et travailleurs nigériens "
        f"à Rabat, Salé et Témara. Inscris-toi en 30 secondes ici : {rec_url}"
    )
    return {
        "recensement_url": rec_url,
        "recensement_wa_url": f"https://wa.me/?text={urlencode({'t': share_msg})[2:]}",
    }


@router.get("")
@router.get("/")
def admin_dashboard(request: Request):
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    with db_session() as conn:
        counts = _admin_counts(conn)
        member_stats = get_member_stats(conn)

    return render_page(
        request,
        "admin/dashboard.html",
        {
            "counts": counts,
            "member_stats": member_stats,
            **_recensement_share_links(request),
        },
        active_nav="dashboard",
        page_title="Tableau de bord — Admin ANEM Rabat",
    )


# ---------------------------------------------------------------------------
# Membres recensés (pagination 20/page + recherche + filtre statut + export Excel)
# ---------------------------------------------------------------------------

@router.get("/members")
def admin_members(
    request: Request,
    q: str = Query(default=""),
    status: str = Query(default=""),
    page: str = Query(default="1"),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    page_num = parse_page(page)
    clean_q = q.strip()[:120]
    clean_status = status.strip() if status.strip() in MEMBER_PROFILE_STATUSES else ""

    with db_session() as conn:
        counts = _admin_counts(conn)
        member_stats = get_member_stats(conn)
        conds: list[str] = []
        params: list[object] = []
        if clean_status:
            conds.append("COALESCE(NULLIF(TRIM(m.profile_status), ''), 'Étudiant') = ?")
            params.append(clean_status)
        if clean_q:
            like = f"%{clean_q}%"
            conds.append(
                "(m.member_code LIKE ? OR m.full_name LIKE ? OR m.school LIKE ? OR m.field_of_study LIKE ? "
                "OR m.whatsapp LIKE ? OR m.email LIKE ? OR m.district LIKE ? OR m.profile_status LIKE ? OR m.housing_type LIKE ?)"
            )
            params.extend([like, like, like, like, like, like, like, like, like])
        where = f"WHERE {' AND '.join(conds)}" if conds else ""

        total = conn.execute(f"SELECT COUNT(*) FROM members m {where}", params).fetchone()[0]
        pagination = build_pagination(page_num, 20, total)

        rows = conn.execute(
            f"""
            SELECT m.*,
                   COALESCE(NULLIF(TRIM(m.member_code), ''), 'ANEM-' || printf('%04d', m.id)) AS member_code,
                   (SELECT COUNT(*) FROM event_registrations er WHERE er.member_id = m.id) AS events_count
            FROM members m
            {where}
            ORDER BY m.created_at DESC, m.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, pagination["per_page"], pagination["offset"]],
        ).fetchall()

    return render_page(
        request,
        "admin/members.html",
        {
            "counts": counts,
            "member_stats": member_stats,
            "members": [dict(r) for r in rows],
            "statuses": MEMBER_PROFILE_STATUSES,
            "housing_types": MEMBER_HOUSING_TYPES,
            "status_filter": clean_status,
            "search_query": clean_q,
            "pagination": pagination,
            "page_url": lambda p: _page_url("/admin/members", p, q=clean_q, status=clean_status),
            **_recensement_share_links(request),
        },
        active_nav="members",
        page_title="Membres recensés — Admin ANEM Rabat",
    )


def _safe_csv_cell(val: object) -> object:
    """Empêche l'injection de formules Excel (=, @, \\t, \\r ou +/- hors téléphones +212...)."""
    if not isinstance(val, str) or not val:
        return val
    if val[0] in ("=", "@", "\t", "\r") or (
        val[0] in ("+", "-") and not re.fullmatch(r"\+[0-9\s\-]{6,22}", val)
    ):
        return f"'{val}"
    return val


@router.get("/members/export.csv")
def admin_members_export_csv(request: Request):
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(m.member_code), ''), 'ANEM-' || printf('%04d', m.id)) AS member_code,
                   m.full_name, m.profile_status, m.housing_type, m.district, m.school, m.field_of_study,
                   m.email, m.whatsapp_display, m.created_at,
                   (SELECT COUNT(*) FROM event_registrations er WHERE er.member_id = m.id) AS events_count
            FROM members m
            ORDER BY m.created_at DESC, m.full_name ASC
            """
        ).fetchall()

    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf, delimiter=";")
    writer.writerow([
        "ID Membre",
        "Nom complet",
        "Statut",
        "Type de logement",
        "Quartier",
        "École / Entreprise",
        "Filière / Métier",
        "Email",
        "WhatsApp",
        "Participations événements",
        "Date recensement",
    ])
    for r in rows:
        writer.writerow([
            _safe_csv_cell(r["member_code"]),
            _safe_csv_cell(r["full_name"]),
            _safe_csv_cell(r["profile_status"] or "Étudiant"),
            _safe_csv_cell(r["housing_type"] or ""),
            _safe_csv_cell(r["district"] or ""),
            _safe_csv_cell(r["school"] or ""),
            _safe_csv_cell(r["field_of_study"] or ""),
            _safe_csv_cell(r["email"] or ""),
            _safe_csv_cell(r["whatsapp_display"]),
            r["events_count"],
            r["created_at"],
        ])

    filename = f"membres-anem-rabat-{datetime.now().strftime('%Y%m%d')}.csv"
    return Response(
        content=buf.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/members/create")
def admin_member_create(
    request: Request,
    csrf_token: str = Form(...),
    full_name: str = Form(...),
    whatsapp: str = Form(...),
    email: str = Form(""),
    district: str = Form(""),
    profile_status: str = Form("Étudiant"),
    housing_type: str = Form(""),
    school: str = Form(""),
    field_of_study: str = Form(""),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)
    with db_session() as conn:
        try:
            member_id, is_new = upsert_member(
                conn,
                full_name=full_name,
                school=school,
                field_of_study=field_of_study,
                whatsapp=whatsapp,
                email=email,
                district=district,
                profile_status=profile_status,
                housing_type=housing_type,
            )
            member_code = get_member_code(conn, member_id)
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse("/admin/members", status_code=303)
    msg = (
        f"{full_name.strip()} ajouté(e) — ID : {member_code}."
        if is_new
        else f"Fiche existante de {full_name.strip()} ({member_code}) mise à jour."
    )
    flash(request, msg, "success")
    return RedirectResponse("/admin/members", status_code=303)


@router.post("/members/{member_id}/update")
def admin_member_update(
    request: Request,
    member_id: int,
    csrf_token: str = Form(...),
    full_name: str = Form(...),
    whatsapp: str = Form(...),
    email: str = Form(""),
    district: str = Form(""),
    profile_status: str = Form("Étudiant"),
    housing_type: str = Form(""),
    school: str = Form(""),
    field_of_study: str = Form(""),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    clean_name = full_name.strip()[:120]
    clean_school = school.strip()[:120]
    clean_field = field_of_study.strip()[:120]
    clean_email = email.strip()[:120]
    clean_district = district.strip()[:80]
    clean_status = profile_status.strip() if profile_status.strip() in MEMBER_PROFILE_STATUSES else "Étudiant"
    clean_housing = housing_type.strip() if housing_type.strip() in MEMBER_HOUSING_TYPES else ""
    wa_norm = normalize_whatsapp(whatsapp)
    if len(clean_name) < 2:
        flash(request, "Veuillez renseigner le nom complet.", "error")
        return RedirectResponse("/admin/members", status_code=303)
    if len(wa_norm) < 8:
        flash(request, "Numéro WhatsApp invalide.", "error")
        return RedirectResponse("/admin/members", status_code=303)

    wa_disp = format_whatsapp_display(wa_norm)
    with db_session() as conn:
        exists = conn.execute("SELECT id FROM members WHERE id = ?", (member_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404)
        conflict = conn.execute(
            "SELECT id, full_name FROM members WHERE whatsapp = ? AND id != ?",
            (wa_norm, member_id),
        ).fetchone()
        if conflict:
            flash(
                request,
                f"Ce numéro WhatsApp est déjà utilisé par {conflict['full_name']}.",
                "error",
            )
            return RedirectResponse("/admin/members", status_code=303)
        conn.execute(
            """
            UPDATE members
            SET full_name = ?, school = ?, field_of_study = ?,
                email = ?, district = ?, profile_status = ?, housing_type = ?,
                whatsapp = ?, whatsapp_display = ?, updated_at = datetime('now')
            WHERE id = ?
            """,
            (
                clean_name,
                clean_school,
                clean_field,
                clean_email,
                clean_district,
                clean_status,
                clean_housing,
                wa_norm,
                wa_disp,
                member_id,
            ),
        )
    flash(request, f"Fiche de {clean_name} mise à jour.", "success")
    return RedirectResponse("/admin/members", status_code=303)


@router.post("/members/{member_id}/delete")
def admin_member_delete(request: Request, member_id: int, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)
    with db_session() as conn:
        has_dues = conn.execute(
            "SELECT 1 FROM finance_dues_events WHERE member_id = ? LIMIT 1",
            (member_id,),
        ).fetchone()
        has_ledger = conn.execute(
            "SELECT 1 FROM finance_ledger WHERE member_id = ? LIMIT 1",
            (member_id,),
        ).fetchone()
        if has_dues or has_ledger:
            flash(
                request,
                "Impossible de supprimer ce membre : il possède déjà un historique en Trésorerie (cotisation ou reçu). Modifiez sa fiche si besoin sans la supprimer.",
                "warning",
            )
            return RedirectResponse("/admin/members", status_code=303)
        conn.execute("DELETE FROM members WHERE id = ?", (member_id,))
    flash(request, "Fiche membre supprimée.", "info")
    return RedirectResponse("/admin/members", status_code=303)


# ---------------------------------------------------------------------------
# CRUD Événements (onglets À venir / Archives + pagination 8/page)
# ---------------------------------------------------------------------------

@router.get("/events")
def admin_events(
    request: Request,
    tab: str = Query(default="upcoming"),
    q: str = Query(default=""),
    page: str = Query(default="1"),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    page_num = parse_page(page)
    active_tab = "archives" if tab == "archives" else "upcoming"
    clean_q = q.strip()[:120]
    with db_session() as conn:
        counts = _admin_counts(conn)
        if clean_q:
            today_str = date.today().isoformat()
            cmp_op = ">=" if active_tab == "upcoming" else "<"
            order_dir = "ASC" if active_tab == "upcoming" else "DESC"
            like = f"%{clean_q}%"
            upcoming_total = conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_date >= ?", (today_str,)
            ).fetchone()[0]
            archives_total = conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_date < ?", (today_str,)
            ).fetchone()[0]
            total = conn.execute(
                f"""
                SELECT COUNT(*) FROM events
                WHERE event_date {cmp_op} ?
                  AND (title LIKE ? OR location LIKE ? OR description LIKE ?)
                """,
                (today_str, like, like, like),
            ).fetchone()[0]
            pagination = build_pagination(page_num, 12, total)
            rows = conn.execute(
                f"""
                SELECT e.*,
                       (SELECT COUNT(*) FROM event_registrations er WHERE er.event_id = e.id) AS registered_count
                FROM events e
                WHERE e.event_date {cmp_op} ?
                  AND (e.title LIKE ? OR e.location LIKE ? OR e.description LIKE ?)
                ORDER BY e.event_date {order_dir}, e.start_time ASC
                LIMIT ? OFFSET ?
                """,
                (today_str, like, like, like, pagination["per_page"], pagination["offset"]),
            ).fetchall()
            events = []
            for r in rows:
                d = dict(r)
                d["date_fr"] = format_date_fr(d["event_date"])
                events.append(d)
        else:
            events, pagination, upcoming_total, archives_total = list_events_paginated(
                conn, tab=active_tab, page=page_num, per_page=12
            )
        event_ids = [ev["id"] for ev in events]
        regs_by_event: dict[int, list[dict]] = {}
        wa_eligible_counts: dict[int, int] = {}
        if event_ids:
            reminders_by_event = get_latest_event_reminders_by_event(conn, event_ids)
            placeholders = ",".join("?" for _ in event_ids)
            regs_rows = conn.execute(
                f"""
                SELECT er.event_id,
                       m.id AS member_id,
                       COALESCE(NULLIF(TRIM(m.member_code), ''), 'ANEM-' || printf('%04d', m.id)) AS member_code,
                       m.full_name, m.school, m.field_of_study, m.whatsapp, m.whatsapp_display
                FROM event_registrations er
                JOIN members m ON m.id = er.member_id
                WHERE er.event_id IN ({placeholders})
                ORDER BY er.registered_at DESC
                """,
                event_ids,
            ).fetchall()
            for r in regs_rows:
                item = dict(r)
                eid = int(item["event_id"])
                mid = int(item["member_id"])
                has_wa = len(normalize_whatsapp(str(item.get("whatsapp") or ""))) >= 8
                item["has_whatsapp"] = has_wa
                item["reminder"] = reminders_by_event.get(eid, {}).get(mid)
                regs_by_event.setdefault(eid, []).append(item)
                if has_wa:
                    wa_eligible_counts[eid] = wa_eligible_counts.get(eid, 0) + 1

    import config as app_config

    return render_page(
        request,
        "admin/events.html",
        {
            "counts": counts,
            "events": events,
            "active_tab": active_tab,
            "search_query": clean_q,
            "upcoming_total": upcoming_total,
            "archives_total": archives_total,
            "regs_by_event": regs_by_event,
            "wa_eligible_counts": wa_eligible_counts,
            "wa_enabled": app_config.WA_ENABLED,
            "pagination": pagination,
            "page_url": lambda p: _page_url("/admin/events", p, tab=active_tab, q=clean_q),
        },
        active_nav="events",
        page_title="Gestion des Événements — Admin ANEM Rabat",
    )


@router.post("/events/create")
async def admin_event_create(
    request: Request,
    csrf_token: str = Form(...),
    title: str = Form(...),
    event_date: str = Form(...),
    start_time: str = Form("10:00"),
    end_time: str = Form("13:00"),
    location: str = Form(...),
    maps_url: str = Form(""),
    description: str = Form(...),
    image: UploadFile | None = File(None),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    image_path = ""
    if image and image.filename:
        try:
            image_path, _, _ = await save_uploaded_image(image, "events", max_width=1400, quality=80)
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse("/admin/events", status_code=303)

    safe_maps = sanitize_external_url(maps_url)
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO events (title, event_date, start_time, end_time, location, maps_url, description, image_path)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                title.strip(),
                event_date.strip(),
                start_time.strip() or "10:00",
                end_time.strip() or "13:00",
                location.strip(),
                safe_maps,
                description.strip(),
                image_path,
            ),
        )
    invalidate_search_cache()
    flash(request, f"Événement « {title.strip()} » publié.", "success")
    return RedirectResponse("/admin/events", status_code=303)


@router.post("/events/{event_id}/update")
async def admin_event_update(
    request: Request,
    event_id: int,
    csrf_token: str = Form(...),
    title: str = Form(...),
    event_date: str = Form(...),
    start_time: str = Form("10:00"),
    end_time: str = Form("13:00"),
    location: str = Form(...),
    maps_url: str = Form(""),
    description: str = Form(...),
    remove_image: str | None = Form(None),
    image: UploadFile | None = File(None),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        old = conn.execute("SELECT image_path FROM events WHERE id = ?", (event_id,)).fetchone()
        if not old:
            raise HTTPException(status_code=404)
        old_path = old["image_path"] or ""
        image_path = old_path
        if image and image.filename:
            try:
                new_path, _, _ = await save_uploaded_image(image, "events", max_width=1400, quality=80)
                if old_path and old_path != new_path and "/events/" in old_path:
                    delete_upload_file(old_path)
                image_path = new_path
            except ValueError as exc:
                flash(request, str(exc), "error")
                return RedirectResponse("/admin/events", status_code=303)
        elif remove_image:
            if old_path and "/events/" in old_path:
                delete_upload_file(old_path)
            image_path = ""
        safe_maps = sanitize_external_url(maps_url)
        conn.execute(
            """
            UPDATE events
            SET title = ?, event_date = ?, start_time = ?, end_time = ?,
                location = ?, maps_url = ?, description = ?, image_path = ?
            WHERE id = ?
            """,
            (
                title.strip(),
                event_date.strip(),
                start_time.strip() or "10:00",
                end_time.strip() or "13:00",
                location.strip(),
                safe_maps,
                description.strip(),
                image_path,
                event_id,
            ),
        )
    invalidate_search_cache()
    flash(request, "Événement mis à jour.", "success")
    return RedirectResponse("/admin/events", status_code=303)


@router.get("/events/{event_id}/registrations.csv")
def admin_event_registrations_csv(request: Request, event_id: int):
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    with db_session() as conn:
        ev = get_event_by_id(conn, event_id)
        if not ev:
            raise HTTPException(status_code=404)
        rows = conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(m.member_code), ''), 'ANEM-' || printf('%04d', m.id)) AS member_code,
                   m.full_name, m.school, m.field_of_study, m.whatsapp_display, er.registered_at
            FROM event_registrations er
            JOIN members m ON m.id = er.member_id
            WHERE er.event_id = ?
            ORDER BY m.full_name ASC
            """,
            (event_id,),
        ).fetchall()

    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(["Événement", _safe_csv_cell(ev["title"]), "Date", ev["event_date"]])
    writer.writerow([])
    writer.writerow(["ID Membre", "Nom complet", "École / Faculté", "Filière", "WhatsApp", "Date inscription", "Présence (émargement)"])
    for r in rows:
        writer.writerow([
            _safe_csv_cell(r["member_code"]),
            _safe_csv_cell(r["full_name"]),
            _safe_csv_cell(r["school"]),
            _safe_csv_cell(r["field_of_study"]),
            _safe_csv_cell(r["whatsapp_display"]),
            r["registered_at"],
            "",
        ])

    filename = f"inscrits-evenement-{event_id}.csv"
    return Response(
        content=buf.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/events/{event_id}/remind")
def admin_event_remind(
    request: Request,
    event_id: int,
    csrf_token: str = Form(...),
    member_ids: List[str] = Form(default=[]),
    custom_note: str = Form(""),
    return_tab: str = Form("upcoming"),
    return_q: str = Form(""),
    return_page: str = Form("1"),
):
    """Met en file d'attente des rappels WhatsApp personnalisés pour les inscrits sélectionnés d'un événement."""
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    tab_clean = "archives" if return_tab == "archives" else "upcoming"
    redirect_url = _page_url("/admin/events", parse_page(return_page), tab=tab_clean, q=return_q.strip()[:120])

    unique_ids: list[int] = []
    seen: set[int] = set()
    for raw_id in member_ids:
        s = str(raw_id or "").strip()
        if s.isdigit():
            mid = int(s)
            if mid > 0 and mid not in seen:
                seen.add(mid)
                unique_ids.append(mid)
                if len(unique_ids) >= 200:
                    break

    if not unique_ids:
        flash(request, "Sélectionnez au moins un inscrit avec numéro WhatsApp avant d'envoyer le rappel.", "warning")
        return RedirectResponse(redirect_url, status_code=303)

    clean_note = " ".join((custom_note or "").split())[:180]
    queued = 0
    skipped_today = 0
    skipped_no_phone = 0

    with db_session() as conn:
        ev = get_event_by_id(conn, event_id)
        if not ev:
            flash(request, "Événement introuvable.", "error")
            return RedirectResponse(redirect_url, status_code=303)

        reg_rows = conn.execute(
            """
            SELECT m.id AS member_id,
                   COALESCE(NULLIF(TRIM(m.member_code), ''), 'ANEM-' || printf('%04d', m.id)) AS member_code,
                   m.full_name, m.whatsapp
            FROM event_registrations er
            JOIN members m ON m.id = er.member_id
            WHERE er.event_id = ?
            """,
            (event_id,),
        ).fetchall()
        by_id = {int(r["member_id"]): dict(r) for r in reg_rows}

        for mid in unique_ids:
            reg = by_id.get(mid)
            if not reg:
                continue
            ok, reason = enqueue_event_reminder(
                conn,
                event_id=int(ev["id"]),
                event_title=str(ev["title"]),
                event_date_fr=str(ev.get("date_fr") or format_date_fr(ev["event_date"])),
                start_time=str(ev.get("start_time") or ""),
                end_time=str(ev.get("end_time") or ""),
                location=str(ev.get("location") or ""),
                maps_url=str(ev.get("maps_url") or ""),
                member_id=mid,
                full_name=str(reg.get("full_name") or ""),
                member_code=str(reg.get("member_code") or ""),
                whatsapp=str(reg.get("whatsapp") or ""),
                custom_note=clean_note,
            )
            if ok:
                queued += 1
            elif reason == "duplicate_today":
                skipped_today += 1
            else:
                skipped_no_phone += 1

    import config as app_config

    if queued > 0:
        parts = [f"{queued} rappel(s) WhatsApp mis en file pour « {ev['title']} » (envoi progressif)."]
        if skipped_today:
            parts.append(f"{skipped_today} déjà relancé(s) aujourd'hui ignoré(s).")
        if skipped_no_phone:
            parts.append(f"{skipped_no_phone} sans WhatsApp valide ignoré(s).")
        if not app_config.WA_ENABLED:
            parts.append("La passerelle WhatsApp est en pause (WA_ENABLED=false).")
        flash(request, " ".join(parts), "success")
    elif skipped_today > 0:
        flash(
            request,
            "Les inscrits sélectionnés ont déjà reçu un rappel aujourd'hui pour cet événement (1 rappel max/jour).",
            "warning",
        )
    else:
        flash(request, "Aucun numéro WhatsApp valide trouvé parmi les inscrits sélectionnés.", "warning")

    return RedirectResponse(redirect_url, status_code=303)


@router.post("/events/{event_id}/delete")
def admin_event_delete(request: Request, event_id: int, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        row = conn.execute("SELECT image_path FROM events WHERE id = ?", (event_id,)).fetchone()
        if row and row["image_path"] and "/events/" in row["image_path"]:
            delete_upload_file(row["image_path"])
        conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
    invalidate_search_cache()
    flash(request, "Événement supprimé.", "info")
    return RedirectResponse("/admin/events", status_code=303)


# ---------------------------------------------------------------------------
# CRUD & Modération Logement (filtres statut + pagination 10/page)
# ---------------------------------------------------------------------------

@router.get("/housing")
def admin_housing(
    request: Request,
    status_filter: str = Query(default="approved", alias="status"),
    q: str = Query(default=""),
    page: str = Query(default="1"),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    page_num = parse_page(page)
    clean_filter = status_filter if status_filter in ("pending", "approved", "reported", "archived", "all") else "approved"
    clean_q = q.strip()[:120]

    with db_session() as conn:
        counts = _admin_counts(conn)
        reported_total = count_reported_targets(conn, "logement")
        conds: list[str] = []
        params: list[object] = []

        if clean_filter == "pending":
            conds.append("status = 'pending'")
        elif clean_filter == "approved":
            conds.append("status = 'approved' AND datetime(COALESCE(approved_at, created_at)) >= datetime('now', '-30 days')")
        elif clean_filter == "reported":
            conds.append(
                "EXISTS (SELECT 1 FROM feedback f WHERE f.category = 'signalement' AND f.target_type = 'logement' AND f.target_id = housing_listings.id)"
            )
        elif clean_filter == "archived":
            conds.append(
                "(status = 'rejected' OR (status = 'approved' AND datetime(COALESCE(approved_at, created_at)) < datetime('now', '-30 days')))"
            )

        if clean_q:
            fts_q = build_fts5_query(clean_q) if fts5_is_enabled() else ""
            if fts_q:
                clean_id = clean_q.lstrip("#")
                if re.search(r"\d{3,}", clean_q):
                    conds.append(
                        "(id IN (SELECT rowid FROM housing_fts WHERE housing_fts MATCH ?) OR CAST(id AS TEXT) = ? OR whatsapp LIKE ?)"
                    )
                    params.extend([fts_q, clean_id, f"%{re.sub(r'[^0-9]', '', clean_q)}%"])
                else:
                    conds.append("(id IN (SELECT rowid FROM housing_fts WHERE housing_fts MATCH ?) OR CAST(id AS TEXT) = ?)")
                    params.extend([fts_q, clean_id])
            else:
                like = f"%{clean_q}%"
                conds.append(
                    "(title LIKE ? OR district LIKE ? OR housing_type LIKE ? OR contact_name LIKE ? OR whatsapp LIKE ? OR description LIKE ? OR CAST(id AS TEXT) = ?)"
                )
                params.extend([like, like, like, like, like, like, clean_q.lstrip("#")])

        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        total = conn.execute(f"SELECT COUNT(*) FROM housing_listings {where}", params).fetchone()[0]
        pagination = build_pagination(page_num, 20, total)

        rows = conn.execute(
            f"""
            SELECT *,
                   CAST(julianday('now') - julianday(COALESCE(approved_at, created_at)) AS INTEGER) AS age_days
            FROM housing_listings
            {where}
            ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END,
                     created_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, pagination["per_page"], pagination["offset"]],
        ).fetchall()

        page_ids = [int(r["id"]) for r in rows]
        reported_map = get_reported_counts(conn, "logement", page_ids)

        listings = []
        for r in rows:
            d = dict(r)
            d["whatsapp_display"] = format_whatsapp_display(d["whatsapp"])
            d["whatsapp_url"] = build_whatsapp_url(
                d["whatsapp"],
                f"Bonjour {d['contact_name'] or ''}, le bureau ANEM Rabat vous contacte au sujet de votre annonce : {d['title']}.".strip(),
            )
            d["is_expired"] = d["status"] == "approved" and (d["age_days"] or 0) > 30
            d["report_count"] = reported_map.get(int(d["id"]), 0)
            listings.append(d)
        attach_housing_media(conn, listings)

    return render_page(
        request,
        "admin/housing.html",
        {
            "counts": counts,
            "listings": listings,
            "status_filter": clean_filter,
            "search_query": clean_q,
            "reported_total": reported_total,
            "pagination": pagination,
            "page_url": lambda p: _page_url(
                "/admin/housing",
                p,
                status=clean_filter if clean_filter != "approved" else "",
                q=clean_q,
            ),
        },
        active_nav="housing",
        page_title="Annonces Logement — Admin ANEM Rabat",
    )


@router.post("/housing/create")
async def admin_housing_create(
    request: Request,
    csrf_token: str = Form(...),
    title: str = Form(...),
    district: str = Form(...),
    price_dh: int = Form(...),
    housing_type: str = Form(...),
    description: str = Form(...),
    contact_name: str = Form(""),
    whatsapp: str = Form(...),
    public_cible: str = Form("Mixte"),
    bail_legalisable: str | None = Form(None),
    charges_incluses: str | None = Form(None),
    photos: List[UploadFile] = File(default=[]),
    video: UploadFile | None = File(None),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    saved_media: list[tuple[str, str, int, int, str, int]] = []
    for photo in [p for p in photos if p and p.filename][:5]:
        try:
            url, w, h = await save_uploaded_image(photo, "housing", max_width=1400, quality=80)
            saved_media.append(("image", url, w, h, "", 0))
        except ValueError as exc:
            flash(request, f"{photo.filename} : {exc}", "warning")

    if video and video.filename:
        try:
            v_url, vw, vh, vdur, vposter = await save_uploaded_video(video, max_bytes=40 * 1024 * 1024)
            saved_media.append(("video", v_url, vw, vh, vposter, vdur))
        except ValueError as exc:
            flash(request, f"{video.filename} : {exc}", "warning")

    try:
        with db_session() as conn:
            listing_id = create_housing_listing(
                conn,
                title=title,
                district=district,
                price_dh=max(0, min(500_000, int(price_dh))),
                housing_type=housing_type,
                description=description,
                contact_name=contact_name,
                whatsapp=whatsapp,
                bail_legalisable=bool(bail_legalisable),
                charges_incluses=bool(charges_incluses),
                public_cible=public_cible,
                status="approved",
            )
            for mtype, url, w, h, poster_path, dur in saved_media:
                add_housing_media(
                    conn,
                    listing_id=listing_id,
                    media_type=mtype,
                    file_path=url,
                    width=w,
                    height=h,
                    poster_path=poster_path,
                    duration_sec=dur,
                )
    except Exception:
        for _, url, _, _, _, _ in saved_media:
            delete_upload_file(url)
        raise
    invalidate_search_cache()
    flash(request, "Annonce logement publiée (valable 30 jours).", "success")
    return RedirectResponse("/admin/housing", status_code=303)


@router.post("/housing/{listing_id}/status")
def admin_housing_status(
    request: Request,
    listing_id: int,
    csrf_token: str = Form(...),
    action: str = Form(...),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        if action in ("approve", "renew"):
            conn.execute(
                "UPDATE housing_listings SET status = 'approved', approved_at = datetime('now') WHERE id = ?",
                (listing_id,),
            )
            msg = "Annonce validée et publiée pour 30 jours." if action == "approve" else "Annonce prolongée de 30 jours."
            flash(request, msg, "success")
        elif action == "reject":
            conn.execute(
                "UPDATE housing_listings SET status = 'rejected' WHERE id = ?",
                (listing_id,),
            )
            flash(request, "Annonce masquée.", "info")
    invalidate_search_cache()
    return RedirectResponse("/admin/housing", status_code=303)


@router.post("/housing/{listing_id}/update")
async def admin_housing_update(
    request: Request,
    listing_id: int,
    csrf_token: str = Form(...),
    title: str = Form(...),
    district: str = Form(...),
    price_dh: int = Form(...),
    housing_type: str = Form(...),
    description: str = Form(...),
    contact_name: str = Form(""),
    whatsapp: str = Form(...),
    public_cible: str = Form("Mixte"),
    bail_legalisable: str | None = Form(None),
    charges_incluses: str | None = Form(None),
    remove_media_ids: List[int] = Form(default=[]),
    photos: List[UploadFile] = File(default=[]),
    video: UploadFile | None = File(None),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    clean_cible = public_cible.strip() if public_cible.strip() in ("Mixte", "Filles", "Garçons") else "Mixte"
    clean_remove_ids = [int(mid) for mid in remove_media_ids if int(mid) > 0]

    with db_session() as conn:
        exists = conn.execute("SELECT id FROM housing_listings WHERE id = ?", (listing_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404)
        existing_media = conn.execute(
            "SELECT id, media_type, file_path, poster_path FROM housing_media WHERE listing_id = ?",
            (listing_id,),
        ).fetchall()

    remove_set = set(clean_remove_ids)
    remaining_images = sum(
        1 for m in existing_media if m["media_type"] == "image" and int(m["id"]) not in remove_set
    )
    allowed_new_photos = max(0, 5 - remaining_images)

    saved_media: list[tuple[str, str, int, int, str, int]] = []
    valid_photos = [p for p in photos if p and p.filename]
    if len(valid_photos) > allowed_new_photos:
        flash(
            request,
            f"Maximum 5 photos par annonce ({allowed_new_photos} emplacement(s) libre(s)).",
            "warning",
        )
    for photo in valid_photos[:allowed_new_photos]:
        try:
            url, w, h = await save_uploaded_image(photo, "housing", max_width=1400, quality=80)
            saved_media.append(("image", url, w, h, "", 0))
        except ValueError as exc:
            flash(request, f"{photo.filename} : {exc}", "warning")

    if video and video.filename:
        try:
            v_url, vw, vh, vdur, vposter = await save_uploaded_video(video, max_bytes=40 * 1024 * 1024)
            saved_media.append(("video", v_url, vw, vh, vposter, vdur))
        except ValueError as exc:
            flash(request, f"{video.filename} : {exc}", "warning")

    files_to_delete: list[str] = []
    try:
        with db_session() as conn:
            conn.execute(
                """
                UPDATE housing_listings
                SET title = ?, district = ?, price_dh = ?, housing_type = ?, description = ?,
                    contact_name = ?, whatsapp = ?, bail_legalisable = ?, charges_incluses = ?, public_cible = ?
                WHERE id = ?
                """,
                (
                    title.strip(),
                    district.strip(),
                    max(0, min(500_000, int(price_dh))),
                    housing_type.strip(),
                    description.strip(),
                    contact_name.strip(),
                    normalize_whatsapp(whatsapp) or whatsapp.strip(),
                    1 if bail_legalisable else 0,
                    1 if charges_incluses else 0,
                    clean_cible,
                    listing_id,
                ),
            )
            if remove_set:
                for m in existing_media:
                    if int(m["id"]) in remove_set:
                        conn.execute(
                            "DELETE FROM housing_media WHERE id = ? AND listing_id = ?",
                            (int(m["id"]), listing_id),
                        )
                        if m["file_path"]:
                            files_to_delete.append(m["file_path"])
                        if m["poster_path"]:
                            files_to_delete.append(m["poster_path"])
            for mtype, url, w, h, poster_path, dur in saved_media:
                add_housing_media(
                    conn,
                    listing_id=listing_id,
                    media_type=mtype,
                    file_path=url,
                    width=w,
                    height=h,
                    poster_path=poster_path,
                    duration_sec=dur,
                )
    except Exception:
        for _, url, _, _, poster_path, _ in saved_media:
            delete_upload_file(url)
            if poster_path:
                delete_upload_file(poster_path)
        raise

    for fp in files_to_delete:
        delete_upload_file(fp)
    invalidate_search_cache()
    flash(request, "Annonce logement mise à jour.", "success")
    return RedirectResponse("/admin/housing", status_code=303)


@router.post("/housing/{listing_id}/delete")
def admin_housing_delete(request: Request, listing_id: int, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)
    with db_session() as conn:
        media_rows = conn.execute(
            "SELECT file_path, poster_path FROM housing_media WHERE listing_id = ?", (listing_id,)
        ).fetchall()
        for mr in media_rows:
            delete_upload_file(mr["file_path"])
            if mr["poster_path"]:
                delete_upload_file(mr["poster_path"])
        conn.execute("DELETE FROM housing_listings WHERE id = ?", (listing_id,))
    invalidate_search_cache()
    flash(request, "Annonce supprimée.", "info")
    return RedirectResponse("/admin/housing", status_code=303)


@router.post("/housing/bulk")
def admin_housing_bulk(
    request: Request,
    csrf_token: str = Form(...),
    action: str = Form(...),
    ids: List[int] = Form(default=[]),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)
    clean_ids = sorted({int(i) for i in ids if int(i) > 0})[:100]
    if not clean_ids or action not in ("approve", "reject", "renew", "delete"):
        flash(request, "Sélectionnez au moins une annonce.", "warning")
        return RedirectResponse("/admin/housing", status_code=303)

    placeholders = ",".join("?" for _ in clean_ids)
    with db_session() as conn:
        if action == "approve":
            conn.execute(
                f"UPDATE housing_listings SET status = 'approved', approved_at = datetime('now') WHERE id IN ({placeholders})",
                clean_ids,
            )
            msg = f"{len(clean_ids)} annonce(s) réactivée(s)."
        elif action == "renew":
            conn.execute(
                f"UPDATE housing_listings SET status = 'approved', approved_at = datetime('now') WHERE id IN ({placeholders})",
                clean_ids,
            )
            msg = f"{len(clean_ids)} annonce(s) prolongée(s) de 30 jours."
        elif action == "reject":
            conn.execute(
                f"UPDATE housing_listings SET status = 'rejected' WHERE id IN ({placeholders})",
                clean_ids,
            )
            msg = f"{len(clean_ids)} annonce(s) masquée(s)."
        else:
            media_rows = conn.execute(
                f"SELECT file_path, poster_path FROM housing_media WHERE listing_id IN ({placeholders})",
                clean_ids,
            ).fetchall()
            for mr in media_rows:
                delete_upload_file(mr["file_path"])
                if mr["poster_path"]:
                    delete_upload_file(mr["poster_path"])
            conn.execute(f"DELETE FROM housing_listings WHERE id IN ({placeholders})", clean_ids)
            msg = f"{len(clean_ids)} annonce(s) supprimée(s)."
    invalidate_search_cache()
    flash(request, msg, "success" if action != "delete" else "info")
    return RedirectResponse("/admin/housing", status_code=303)


# ---------------------------------------------------------------------------
# CRUD Galerie (Albums + Upload multiple WebP Pillow)
# ---------------------------------------------------------------------------

@router.get("/gallery")
def admin_gallery(request: Request, page: str = Query(default="1")):
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    page_num = parse_page(page)
    with db_session() as conn:
        counts = _admin_counts(conn)
        albums, pagination = list_gallery_albums_paginated(conn, page=page_num, per_page=4)

    return render_page(
        request,
        "admin/gallery.html",
        {
            "counts": counts,
            "albums": albums,
            "pagination": pagination,
            "page_url": lambda p: _page_url("/admin/gallery", p),
        },
        active_nav="gallery",
        page_title="Gestion de la Galerie — Admin ANEM Rabat",
    )


@router.post("/gallery/albums/create")
def admin_album_create(
    request: Request,
    csrf_token: str = Form(...),
    title: str = Form(...),
    year: int = Form(...),
    description: str = Form(""),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    clean_year = max(2010, min(2050, int(year)))
    with db_session() as conn:
        conn.execute(
            "INSERT INTO gallery_albums (title, year, description) VALUES (?, ?, ?)",
            (title.strip(), clean_year, description.strip()),
        )
    flash(request, f"Album « {title.strip()} » ({clean_year}) créé.", "success")
    return RedirectResponse("/admin/gallery", status_code=303)


@router.post("/gallery/albums/{album_id}/upload")
async def admin_album_upload(
    request: Request,
    album_id: int,
    csrf_token: str = Form(...),
    caption: str = Form(""),
    files: List[UploadFile] = File(...),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    uploaded_count = 0
    errors: list[str] = []

    with db_session() as conn:
        exists = conn.execute("SELECT id FROM gallery_albums WHERE id = ?", (album_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404)

        for upload in files:
            if not upload.filename:
                continue
            try:
                if is_video_upload(upload.filename, upload.content_type or ""):
                    url, w, h, dur, poster_path = await save_uploaded_video(upload)
                    mtype = "video"
                else:
                    url, w, h = await save_uploaded_image(upload, "gallery", max_width=1600, quality=80)
                    mtype, dur, poster_path = "image", 0, ""
                conn.execute(
                    """
                    INSERT INTO gallery_media (album_id, media_type, file_path, poster_path, caption, width, height, duration_sec)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        album_id,
                        mtype,
                        url,
                        poster_path,
                        caption.strip() or upload.filename.rsplit(".", 1)[0],
                        w,
                        h,
                        dur,
                    ),
                )
                uploaded_count += 1
            except ValueError as exc:
                errors.append(f"{upload.filename} : {exc}")

    if uploaded_count:
        label = "1 photo/vidéo ajoutée et enregistrée dans l'album." if uploaded_count == 1 else f"{uploaded_count} photos/vidéos ajoutées et enregistrées dans l'album."
        flash(request, label, "success")
    for err in errors:
        flash(request, err, "warning" if uploaded_count else "error")
    return RedirectResponse("/admin/gallery", status_code=303)


@router.post("/gallery/albums/{album_id}/update")
def admin_album_update(
    request: Request,
    album_id: int,
    csrf_token: str = Form(...),
    title: str = Form(...),
    year: int = Form(...),
    description: str = Form(""),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    clean_year = max(2010, min(2050, int(year)))
    with db_session() as conn:
        exists = conn.execute("SELECT id FROM gallery_albums WHERE id = ?", (album_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404)
        conn.execute(
            "UPDATE gallery_albums SET title = ?, year = ?, description = ? WHERE id = ?",
            (title.strip(), clean_year, description.strip(), album_id),
        )
    flash(request, f"Album « {title.strip()} » mis à jour.", "success")
    return RedirectResponse("/admin/gallery", status_code=303)


@router.post("/gallery/media/{media_id}/update")
def admin_media_update(
    request: Request,
    media_id: int,
    csrf_token: str = Form(...),
    caption: str = Form(""),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        exists = conn.execute("SELECT id FROM gallery_media WHERE id = ?", (media_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404)
        conn.execute(
            "UPDATE gallery_media SET caption = ? WHERE id = ?",
            (caption.strip()[:160], media_id),
        )
    flash(request, "Légende mise à jour.", "success")
    return RedirectResponse("/admin/gallery", status_code=303)


@router.post("/gallery/media/{media_id}/delete")
def admin_media_delete(request: Request, media_id: int, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        row = conn.execute("SELECT file_path, poster_path FROM gallery_media WHERE id = ?", (media_id,)).fetchone()
        if row:
            delete_upload_file(row["file_path"])
            if row["poster_path"]:
                delete_upload_file(row["poster_path"])
            conn.execute("DELETE FROM gallery_media WHERE id = ?", (media_id,))
    flash(request, "Photo ou vidéo supprimée de l'album.", "info")
    return RedirectResponse("/admin/gallery", status_code=303)


@router.post("/gallery/albums/{album_id}/delete")
def admin_album_delete(request: Request, album_id: int, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        media_rows = conn.execute(
            "SELECT file_path, poster_path FROM gallery_media WHERE album_id = ?", (album_id,)
        ).fetchall()
        for r in media_rows:
            delete_upload_file(r["file_path"])
            if r["poster_path"]:
                delete_upload_file(r["poster_path"])
        conn.execute("DELETE FROM gallery_albums WHERE id = ?", (album_id,))
    flash(request, "Album supprimé.", "info")
    return RedirectResponse("/admin/gallery", status_code=303)


# ---------------------------------------------------------------------------
# CRUD Mandats & Membres du Bureau
# ---------------------------------------------------------------------------

@router.get("/bureau")
def admin_bureau(request: Request):
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    with db_session() as conn:
        counts = _admin_counts(conn)
        active_mandate, archives = list_mandates_with_members(conn)

    all_mandates = ([active_mandate] if active_mandate else []) + archives
    return render_page(
        request,
        "admin/bureau.html",
        {"counts": counts, "mandates": all_mandates},
        active_nav="bureau",
        page_title="Gestion du Bureau & Mandats — Admin ANEM Rabat",
    )


@router.post("/bureau/mandates/create")
async def admin_mandate_create(
    request: Request,
    csrf_token: str = Form(...),
    label: str = Form(...),
    slogan: str = Form(""),
    is_active: str | None = Form(None),
    poster: UploadFile | None = File(None),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    poster_path = ""
    if poster and poster.filename:
        try:
            poster_path, _, _ = await save_uploaded_image(poster, "bureau", max_width=1400, quality=82)
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse("/admin/bureau", status_code=303)

    with db_session() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO mandates (label, slogan, poster_path, is_active) VALUES (?, ?, ?, 0)",
                (label.strip(), slogan.strip(), poster_path),
            )
            mandate_id = int(cur.lastrowid)
            if is_active:
                set_active_mandate(conn, mandate_id)
        except Exception:
            flash(request, f"Un mandat nommé « {label.strip()} » existe déjà.", "error")
            return RedirectResponse("/admin/bureau", status_code=303)

    flash(request, f"Mandat {label.strip()} ajouté.", "success")
    return RedirectResponse("/admin/bureau", status_code=303)


@router.post("/bureau/mandates/{mandate_id}/update")
async def admin_mandate_update(
    request: Request,
    mandate_id: int,
    csrf_token: str = Form(...),
    label: str = Form(...),
    slogan: str = Form(""),
    remove_poster: str | None = Form(None),
    poster: UploadFile | None = File(None),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    clean_label = label.strip()
    if not clean_label:
        flash(request, "Veuillez indiquer le nom du mandat.", "error")
        return RedirectResponse("/admin/bureau", status_code=303)

    with db_session() as conn:
        old = conn.execute("SELECT poster_path FROM mandates WHERE id = ?", (mandate_id,)).fetchone()
        if not old:
            raise HTTPException(status_code=404)
        old_poster = old["poster_path"] or ""
        poster_path = old_poster
        if poster and poster.filename:
            try:
                new_poster, _, _ = await save_uploaded_image(poster, "bureau", max_width=1400, quality=82)
                if old_poster and old_poster != new_poster:
                    delete_upload_file(old_poster)
                poster_path = new_poster
            except ValueError as exc:
                flash(request, str(exc), "error")
                return RedirectResponse("/admin/bureau", status_code=303)
        elif remove_poster:
            if old_poster:
                delete_upload_file(old_poster)
            poster_path = ""
        try:
            conn.execute(
                "UPDATE mandates SET label = ?, slogan = ?, poster_path = ? WHERE id = ?",
                (clean_label, slogan.strip(), poster_path, mandate_id),
            )
        except Exception:
            flash(request, f"Un mandat nommé « {clean_label} » existe déjà.", "error")
            return RedirectResponse("/admin/bureau", status_code=303)

    flash(request, f"Mandat {clean_label} mis à jour.", "success")
    return RedirectResponse("/admin/bureau", status_code=303)


@router.post("/bureau/mandates/{mandate_id}/activate")
def admin_mandate_activate(request: Request, mandate_id: int, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        set_active_mandate(conn, mandate_id)
    flash(request, "Le mandat actif a été mis à jour.", "success")
    return RedirectResponse("/admin/bureau", status_code=303)


@router.post("/bureau/mandates/{mandate_id}/delete")
def admin_mandate_delete(request: Request, mandate_id: int, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        row = conn.execute("SELECT poster_path FROM mandates WHERE id = ?", (mandate_id,)).fetchone()
        if row and row["poster_path"]:
            delete_upload_file(row["poster_path"])
        members = conn.execute("SELECT photo_path FROM bureau_members WHERE mandate_id = ?", (mandate_id,)).fetchall()
        for m in members:
            if m["photo_path"]:
                delete_upload_file(m["photo_path"])
        conn.execute("DELETE FROM mandates WHERE id = ?", (mandate_id,))
    flash(request, "Mandat supprimé.", "info")
    return RedirectResponse("/admin/bureau", status_code=303)


@router.post("/bureau/members/create")
async def admin_bureau_member_create(
    request: Request,
    csrf_token: str = Form(...),
    mandate_id: int = Form(...),
    full_name: str = Form(...),
    role: str = Form(...),
    bio: str = Form(""),
    whatsapp: str = Form(""),
    sort_order: int = Form(10),
    photo: UploadFile | None = File(None),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    photo_path = ""
    if photo and photo.filename:
        try:
            photo_path, _, _ = await save_uploaded_image(photo, "bureau", max_width=480, quality=84)
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse("/admin/bureau", status_code=303)

    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO bureau_members (mandate_id, full_name, role, bio, whatsapp, photo_path, sort_order)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                mandate_id,
                full_name.strip(),
                role.strip(),
                bio.strip(),
                normalize_whatsapp(whatsapp) if whatsapp.strip() else "",
                photo_path,
                sort_order,
            ),
        )
    flash(request, f"{full_name.strip()} ajouté(e) au bureau.", "success")
    return RedirectResponse("/admin/bureau", status_code=303)


@router.post("/bureau/members/{member_id}/update")
async def admin_bureau_member_update(
    request: Request,
    member_id: int,
    csrf_token: str = Form(...),
    full_name: str = Form(...),
    role: str = Form(...),
    bio: str = Form(""),
    whatsapp: str = Form(""),
    sort_order: int = Form(10),
    remove_photo: str | None = Form(None),
    photo: UploadFile | None = File(None),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        old = conn.execute("SELECT photo_path FROM bureau_members WHERE id = ?", (member_id,)).fetchone()
        if not old:
            raise HTTPException(status_code=404)
        old_path = old["photo_path"] or ""
        photo_path = old_path
        if photo and photo.filename:
            try:
                new_path, _, _ = await save_uploaded_image(photo, "bureau", max_width=480, quality=84)
                if old_path and old_path != new_path:
                    delete_upload_file(old_path)
                photo_path = new_path
            except ValueError as exc:
                flash(request, str(exc), "error")
                return RedirectResponse("/admin/bureau", status_code=303)
        elif remove_photo:
            if old_path:
                delete_upload_file(old_path)
            photo_path = ""

        conn.execute(
            """
            UPDATE bureau_members
            SET full_name = ?, role = ?, bio = ?, whatsapp = ?, photo_path = ?, sort_order = ?
            WHERE id = ?
            """,
            (
                full_name.strip(),
                role.strip(),
                bio.strip(),
                normalize_whatsapp(whatsapp) if whatsapp.strip() else "",
                photo_path,
                sort_order,
                member_id,
            ),
        )
    flash(request, f"Fiche de {full_name.strip()} mise à jour.", "success")
    return RedirectResponse("/admin/bureau", status_code=303)


@router.post("/bureau/members/{member_id}/delete")
def admin_bureau_member_delete(request: Request, member_id: int, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        row = conn.execute("SELECT photo_path FROM bureau_members WHERE id = ?", (member_id,)).fetchone()
        if row and row["photo_path"]:
            delete_upload_file(row["photo_path"])
        conn.execute("DELETE FROM bureau_members WHERE id = ?", (member_id,))
    flash(request, "Membre retiré du bureau.", "info")
    return RedirectResponse("/admin/bureau", status_code=303)


# ---------------------------------------------------------------------------
# Checklist Carte de Séjour
# ---------------------------------------------------------------------------

@router.get("/checklist")
def admin_checklist(request: Request, profile: str = Query(default="prive")):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    active_profile = profile if profile in ("prive", "public", "all") else "prive"
    with db_session() as conn:
        counts = _admin_counts(conn)
        all_items = [dict(r) for r in list_all_checklist_items(conn)]
    prive_count = sum(1 for i in all_items if i["profile"] == "prive")
    public_count = sum(1 for i in all_items if i["profile"] == "public")
    items = all_items if active_profile == "all" else [i for i in all_items if i["profile"] == active_profile]
    return render_page(
        request,
        "admin/checklist.html",
        {
            "counts": counts,
            "items": items,
            "active_profile": active_profile,
            "prive_count": prive_count,
            "public_count": public_count,
        },
        active_nav="checklist",
        page_title="Pièces Carte de Séjour — Admin ANEM Rabat",
    )


@router.post("/checklist/create")
def admin_checklist_create(
    request: Request,
    csrf_token: str = Form(...),
    profile: str = Form(...),
    title: str = Form(...),
    details: str = Form(""),
    first_request_note: str = Form(""),
    renewal_note: str = Form(""),
    is_fee: str | None = Form(None),
    replaceable_by_cite: str | None = Form(None),
    sort_order: int = Form(20),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)
    if profile not in ("prive", "public"):
        profile = "prive"
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO checklist_items
                (profile, title, details, first_request_note, renewal_note, is_fee, replaceable_by_cite, sort_order)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile,
                title.strip(),
                details.strip(),
                first_request_note.strip(),
                renewal_note.strip(),
                1 if is_fee else 0,
                1 if replaceable_by_cite else 0,
                sort_order,
            ),
        )
    flash(request, "Pièce ajoutée à la liste.", "success")
    return RedirectResponse(f"/admin/checklist?profile={profile}", status_code=303)


@router.post("/checklist/{item_id}/update")
def admin_checklist_update(
    request: Request,
    item_id: int,
    csrf_token: str = Form(...),
    profile: str = Form(...),
    title: str = Form(...),
    details: str = Form(""),
    first_request_note: str = Form(""),
    renewal_note: str = Form(""),
    is_fee: str | None = Form(None),
    replaceable_by_cite: str | None = Form(None),
    sort_order: int = Form(10),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)
    if profile not in ("prive", "public"):
        profile = "prive"
    with db_session() as conn:
        conn.execute(
            """
            UPDATE checklist_items
            SET profile = ?, title = ?, details = ?, first_request_note = ?, renewal_note = ?,
                is_fee = ?, replaceable_by_cite = ?, sort_order = ?
            WHERE id = ?
            """,
            (
                profile,
                title.strip(),
                details.strip(),
                first_request_note.strip(),
                renewal_note.strip(),
                1 if is_fee else 0,
                1 if replaceable_by_cite else 0,
                sort_order,
                item_id,
            ),
        )
    flash(request, "Pièce mise à jour.", "success")
    return RedirectResponse(f"/admin/checklist?profile={profile}", status_code=303)


@router.post("/checklist/{item_id}/delete")
def admin_checklist_delete(request: Request, item_id: int, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)
    with db_session() as conn:
        conn.execute("DELETE FROM checklist_items WHERE id = ?", (item_id,))
    flash(request, "Pièce supprimée.", "info")
    return RedirectResponse("/admin/checklist", status_code=303)


# ---------------------------------------------------------------------------
# Modération Colis, Kilos & Valises (/admin/colis)
# ---------------------------------------------------------------------------

@router.get("/colis")
def admin_colis(
    request: Request,
    status_filter: str = Query(default="approved", alias="status"),
    q: str = Query(default=""),
    page: str = Query(default="1"),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    page_num = parse_page(page)
    clean_filter = status_filter if status_filter in ("approved", "reported", "archived", "pending", "all") else "approved"
    clean_q = q.strip()[:120]

    with db_session() as conn:
        counts = _admin_counts(conn)
        reported_total = count_reported_targets(conn, "colis")
        conds: list[str] = []
        params: list[object] = []

        if clean_filter == "pending":
            conds.append("status = 'pending'")
        elif clean_filter == "reported":
            conds.append(
                "EXISTS (SELECT 1 FROM feedback f WHERE f.category = 'signalement' AND f.target_type = 'colis' AND f.target_id = travel_ads.id)"
            )
        elif clean_filter == "archived":
            conds.append("(status = 'rejected' OR (status = 'approved' AND travel_date < date('now', 'localtime')))")
        elif clean_filter == "approved":
            conds.append("status = 'approved' AND travel_date >= date('now', 'localtime')")

        if clean_q:
            fts_q = build_fts5_query(clean_q) if fts5_is_enabled() else ""
            if fts_q:
                clean_id = clean_q.lstrip("#")
                if re.search(r"\d{3,}", clean_q):
                    conds.append(
                        "(id IN (SELECT rowid FROM travel_ads_fts WHERE travel_ads_fts MATCH ?) OR CAST(id AS TEXT) = ? OR whatsapp LIKE ?)"
                    )
                    params.extend([fts_q, clean_id, f"%{re.sub(r'[^0-9]', '', clean_q)}%"])
                else:
                    conds.append("(id IN (SELECT rowid FROM travel_ads_fts WHERE travel_ads_fts MATCH ?) OR CAST(id AS TEXT) = ?)")
                    params.extend([fts_q, clean_id])
            else:
                like = f"%{clean_q}%"
                conds.append(
                    "(title LIKE ? OR departure_city LIKE ? OR arrival_city LIKE ? OR contact_name LIKE ? OR whatsapp LIKE ? OR description LIKE ? OR CAST(id AS TEXT) = ?)"
                )
                params.extend([like, like, like, like, like, like, clean_q.lstrip("#")])

        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        total = conn.execute(f"SELECT COUNT(*) FROM travel_ads {where}", params).fetchone()[0]
        pagination = build_pagination(page_num, 20, total)
        rows = conn.execute(
            f"""
            SELECT *,
                   CASE WHEN travel_date < date('now', 'localtime') THEN 1 ELSE 0 END AS is_expired
            FROM travel_ads
            {where}
            ORDER BY created_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, pagination["per_page"], pagination["offset"]],
        ).fetchall()

        page_ids = [int(r["id"]) for r in rows]
        reported_map = get_reported_counts(conn, "colis", page_ids)

        ads = []
        for r in rows:
            d = dict(r)
            d["ad_type_label"] = TRAVEL_AD_TYPES.get(d["ad_type"], d["ad_type"])
            d["travel_date_fr"] = format_date_fr(d["travel_date"])
            d["whatsapp_display"] = format_whatsapp_display(d["whatsapp"])
            d["whatsapp_url"] = build_whatsapp_url(
                d["whatsapp"],
                f"Bonjour {d['contact_name'] or ''}, le bureau ANEM Rabat vous contacte au sujet de votre annonce : {d['title']}.".strip(),
            )
            d["report_count"] = reported_map.get(int(d["id"]), 0)
            ads.append(d)

    return render_page(
        request,
        "admin/colis.html",
        {
            "counts": counts,
            "ads": ads,
            "ad_types": TRAVEL_AD_TYPES,
            "today_iso": date.today().isoformat(),
            "status_filter": clean_filter,
            "search_query": clean_q,
            "reported_total": reported_total,
            "pagination": pagination,
            "page_url": lambda p: _page_url(
                "/admin/colis",
                p,
                status=clean_filter if clean_filter != "approved" else "",
                q=clean_q,
            ),
        },
        active_nav="colis",
        page_title="Annonces Colis & Kilos — Admin ANEM Rabat",
    )


@router.post("/colis/create")
def admin_colis_create(
    request: Request,
    csrf_token: str = Form(...),
    ad_type: str = Form(...),
    title: str = Form(...),
    departure_city: str = Form(...),
    arrival_city: str = Form(...),
    travel_date: str = Form(...),
    capacity_or_weight: str = Form(""),
    price_text: str = Form(""),
    description: str = Form(...),
    contact_name: str = Form(""),
    whatsapp: str = Form(...),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    try:
        parsed_date = date.fromisoformat(travel_date.strip())
    except ValueError:
        flash(request, "Date de voyage invalide.", "error")
        return RedirectResponse("/admin/colis", status_code=303)

    with db_session() as conn:
        create_travel_ad(
            conn,
            ad_type=ad_type,
            title=title,
            departure_city=departure_city,
            arrival_city=arrival_city,
            travel_date=parsed_date.isoformat(),
            capacity_or_weight=capacity_or_weight,
            price_text=price_text,
            description=description,
            contact_name=contact_name,
            whatsapp=whatsapp,
            status="approved",
        )
    invalidate_search_cache()
    flash(request, "Annonce colis publiée.", "success")
    return RedirectResponse("/admin/colis", status_code=303)


@router.post("/colis/{ad_id}/update")
def admin_colis_update(
    request: Request,
    ad_id: int,
    csrf_token: str = Form(...),
    ad_type: str = Form(...),
    title: str = Form(...),
    departure_city: str = Form(...),
    arrival_city: str = Form(...),
    travel_date: str = Form(...),
    capacity_or_weight: str = Form(""),
    price_text: str = Form(""),
    description: str = Form(...),
    contact_name: str = Form(""),
    whatsapp: str = Form(...),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    try:
        parsed_date = date.fromisoformat(travel_date.strip())
    except ValueError:
        flash(request, "Date de voyage invalide.", "error")
        return RedirectResponse("/admin/colis", status_code=303)

    clean_type = ad_type.strip() if ad_type.strip() in TRAVEL_AD_TYPES else "colis_accepte"
    clean_wa = normalize_whatsapp(whatsapp) or whatsapp.strip()
    with db_session() as conn:
        exists = conn.execute("SELECT id FROM travel_ads WHERE id = ?", (ad_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404)
        conn.execute(
            """
            UPDATE travel_ads
            SET ad_type = ?, title = ?, departure_city = ?, arrival_city = ?, travel_date = ?,
                capacity_or_weight = ?, price_text = ?, description = ?, contact_name = ?, whatsapp = ?
            WHERE id = ?
            """,
            (
                clean_type,
                title.strip(),
                departure_city.strip(),
                arrival_city.strip(),
                parsed_date.isoformat(),
                capacity_or_weight.strip(),
                price_text.strip(),
                description.strip(),
                contact_name.strip(),
                clean_wa,
                ad_id,
            ),
        )
    invalidate_search_cache()
    flash(request, "Annonce colis mise à jour.", "success")
    return RedirectResponse("/admin/colis", status_code=303)


@router.post("/colis/{ad_id}/status")
def admin_colis_status(
    request: Request,
    ad_id: int,
    csrf_token: str = Form(...),
    action: str = Form(...),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        if action == "approve":
            conn.execute("UPDATE travel_ads SET status = 'approved' WHERE id = ?", (ad_id,))
            flash(request, "Annonce colis réactivée et publiée.", "success")
        elif action == "reject":
            conn.execute("UPDATE travel_ads SET status = 'rejected' WHERE id = ?", (ad_id,))
            flash(request, "Annonce colis masquée.", "info")
    invalidate_search_cache()
    return RedirectResponse("/admin/colis", status_code=303)


@router.post("/colis/{ad_id}/delete")
def admin_colis_delete(request: Request, ad_id: int, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        conn.execute("DELETE FROM travel_ads WHERE id = ?", (ad_id,))
    invalidate_search_cache()
    flash(request, "Annonce colis supprimée.", "info")
    return RedirectResponse("/admin/colis", status_code=303)


@router.post("/colis/bulk")
def admin_colis_bulk(
    request: Request,
    csrf_token: str = Form(...),
    action: str = Form(...),
    ids: List[int] = Form(default=[]),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)
    clean_ids = sorted({int(i) for i in ids if int(i) > 0})[:100]
    if not clean_ids or action not in ("approve", "reject", "delete"):
        flash(request, "Sélectionnez au moins une annonce.", "warning")
        return RedirectResponse("/admin/colis", status_code=303)

    placeholders = ",".join("?" for _ in clean_ids)
    with db_session() as conn:
        if action == "approve":
            conn.execute(f"UPDATE travel_ads SET status = 'approved' WHERE id IN ({placeholders})", clean_ids)
            msg = f"{len(clean_ids)} annonce(s) colis réactivée(s)."
        elif action == "reject":
            conn.execute(f"UPDATE travel_ads SET status = 'rejected' WHERE id IN ({placeholders})", clean_ids)
            msg = f"{len(clean_ids)} annonce(s) colis masquée(s)."
        else:
            conn.execute(f"DELETE FROM travel_ads WHERE id IN ({placeholders})", clean_ids)
            msg = f"{len(clean_ids)} annonce(s) colis supprimée(s)."
    invalidate_search_cache()
    flash(request, msg, "success" if action != "delete" else "info")
    return RedirectResponse("/admin/colis", status_code=303)


# ---------------------------------------------------------------------------
# Modération Services & Business (/admin/services)
# ---------------------------------------------------------------------------

@router.get("/services")
def admin_services(
    request: Request,
    status_filter: str = Query(default="approved", alias="status"),
    q: str = Query(default=""),
    page: str = Query(default="1"),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    page_num = parse_page(page)
    clean_filter = status_filter if status_filter in ("approved", "reported", "archived", "pending", "all") else "approved"
    clean_q = q.strip()[:120]

    with db_session() as conn:
        counts = _admin_counts(conn)
        reported_total = count_reported_targets(conn, "services")
        conds: list[str] = []
        params: list[object] = []

        if clean_filter == "pending":
            conds.append("status = 'pending'")
        elif clean_filter == "reported":
            conds.append(
                "EXISTS (SELECT 1 FROM feedback f WHERE f.category = 'signalement' AND f.target_type = 'services' AND f.target_id = community_services.id)"
            )
        elif clean_filter == "archived":
            conds.append("(status = 'rejected' OR (status = 'approved' AND expires_at < datetime('now')))")
        elif clean_filter == "approved":
            conds.append("status = 'approved' AND expires_at >= datetime('now')")

        if clean_q:
            fts_q = build_fts5_query(clean_q) if fts5_is_enabled() else ""
            if fts_q:
                clean_id = clean_q.lstrip("#")
                if re.search(r"\d{3,}", clean_q):
                    conds.append(
                        "(id IN (SELECT rowid FROM community_services_fts WHERE community_services_fts MATCH ?) OR CAST(id AS TEXT) = ? OR whatsapp LIKE ?)"
                    )
                    params.extend([fts_q, clean_id, f"%{re.sub(r'[^0-9]', '', clean_q)}%"])
                else:
                    conds.append("(id IN (SELECT rowid FROM community_services_fts WHERE community_services_fts MATCH ?) OR CAST(id AS TEXT) = ?)")
                    params.extend([fts_q, clean_id])
            else:
                like = f"%{clean_q}%"
                conds.append(
                    "(business_name LIKE ? OR category LIKE ? OR district LIKE ? OR whatsapp LIKE ? OR description LIKE ? OR CAST(id AS TEXT) = ?)"
                )
                params.extend([like, like, like, like, like, clean_q.lstrip("#")])

        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        total = conn.execute(f"SELECT COUNT(*) FROM community_services {where}", params).fetchone()[0]
        pagination = build_pagination(page_num, 20, total)
        rows = conn.execute(
            f"""
            SELECT *,
                   CAST(julianday(expires_at) - julianday('now') AS INTEGER) AS days_left
            FROM community_services
            {where}
            ORDER BY created_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, pagination["per_page"], pagination["offset"]],
        ).fetchall()

        page_ids = [int(r["id"]) for r in rows]
        reported_map = get_reported_counts(conn, "services", page_ids)

        services = []
        for r in rows:
            d = dict(r)
            days_left = int(d.get("days_left") if d.get("days_left") is not None else 0)
            d["days_remaining"] = max(0, days_left)
            d["is_expired"] = d["status"] == "approved" and days_left < 0
            d["whatsapp_display"] = format_whatsapp_display(d["whatsapp"])
            d["whatsapp_url"] = build_whatsapp_url(
                d["whatsapp"],
                f"Bonjour, le bureau ANEM Rabat vous contacte au sujet de votre service « {d['business_name']} ».",
            )
            d["report_count"] = reported_map.get(int(d["id"]), 0)
            services.append(d)

    return render_page(
        request,
        "admin/services.html",
        {
            "counts": counts,
            "services": services,
            "categories": SERVICE_CATEGORIES,
            "status_filter": clean_filter,
            "search_query": clean_q,
            "reported_total": reported_total,
            "pagination": pagination,
            "page_url": lambda p: _page_url(
                "/admin/services",
                p,
                status=clean_filter if clean_filter != "approved" else "",
                q=clean_q,
            ),
        },
        active_nav="services",
        page_title="Annonces Services — Admin ANEM Rabat",
    )


@router.post("/services/create")
async def admin_services_create(
    request: Request,
    csrf_token: str = Form(...),
    business_name: str = Form(...),
    category: str = Form(...),
    district: str = Form(...),
    price_hint: str = Form(""),
    description: str = Form(...),
    whatsapp: str = Form(...),
    photo: UploadFile | None = File(None),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    image_path = ""
    if photo and photo.filename:
        try:
            image_path, _, _ = await save_uploaded_image(photo, "services", max_width=1200, quality=80)
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse("/admin/services", status_code=303)

    try:
        with db_session() as conn:
            create_community_service(
                conn,
                business_name=business_name,
                category=category,
                district=district,
                price_hint=price_hint,
                description=description,
                image_path=image_path,
                whatsapp=whatsapp,
                status="approved",
            )
    except Exception:
        if image_path:
            delete_upload_file(image_path)
        raise

    invalidate_search_cache()
    flash(request, "Service publié (valable 60 jours).", "success")
    return RedirectResponse("/admin/services", status_code=303)


@router.post("/services/{service_id}/update")
async def admin_services_update(
    request: Request,
    service_id: int,
    csrf_token: str = Form(...),
    business_name: str = Form(...),
    category: str = Form(...),
    district: str = Form(...),
    price_hint: str = Form(""),
    description: str = Form(...),
    whatsapp: str = Form(...),
    remove_photo: str | None = Form(None),
    photo: UploadFile | None = File(None),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    clean_cat = category.strip() if category.strip() in SERVICE_CATEGORIES else "Autre"
    clean_wa = normalize_whatsapp(whatsapp) or whatsapp.strip()

    with db_session() as conn:
        old = conn.execute("SELECT image_path FROM community_services WHERE id = ?", (service_id,)).fetchone()
        if not old:
            raise HTTPException(status_code=404)
        old_path = old["image_path"] or ""
        image_path = old_path
        if photo and photo.filename:
            try:
                new_path, _, _ = await save_uploaded_image(photo, "services", max_width=1200, quality=80)
                if old_path and old_path != new_path:
                    delete_upload_file(old_path)
                image_path = new_path
            except ValueError as exc:
                flash(request, str(exc), "error")
                return RedirectResponse("/admin/services", status_code=303)
        elif remove_photo:
            if old_path:
                delete_upload_file(old_path)
            image_path = ""

        conn.execute(
            """
            UPDATE community_services
            SET business_name = ?, category = ?, district = ?, price_hint = ?,
                description = ?, whatsapp = ?, image_path = ?
            WHERE id = ?
            """,
            (
                business_name.strip(),
                clean_cat,
                district.strip(),
                price_hint.strip(),
                description.strip(),
                clean_wa,
                image_path,
                service_id,
            ),
        )
    invalidate_search_cache()
    flash(request, "Service mis à jour.", "success")
    return RedirectResponse("/admin/services", status_code=303)


@router.post("/services/{service_id}/status")
def admin_services_status(
    request: Request,
    service_id: int,
    csrf_token: str = Form(...),
    action: str = Form(...),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        if action == "approve":
            conn.execute(
                "UPDATE community_services SET status = 'approved' WHERE id = ?",
                (service_id,),
            )
            flash(request, "Service réactivé et publié.", "success")
        elif action == "renew":
            conn.execute(
                "UPDATE community_services SET status = 'approved', expires_at = datetime('now', '+60 days') WHERE id = ?",
                (service_id,),
            )
            flash(request, "Service prolongé de 60 jours.", "success")
        elif action == "reject":
            conn.execute(
                "UPDATE community_services SET status = 'rejected' WHERE id = ?",
                (service_id,),
            )
            flash(request, "Service masqué.", "info")
    invalidate_search_cache()
    return RedirectResponse("/admin/services", status_code=303)


@router.post("/services/{service_id}/delete")
def admin_services_delete(request: Request, service_id: int, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        row = conn.execute("SELECT image_path FROM community_services WHERE id = ?", (service_id,)).fetchone()
        conn.execute("DELETE FROM community_services WHERE id = ?", (service_id,))
        if row and row["image_path"]:
            delete_upload_file(row["image_path"])
    invalidate_search_cache()
    flash(request, "Service supprimé définitivement.", "info")
    return RedirectResponse("/admin/services", status_code=303)


@router.post("/services/bulk")
def admin_services_bulk(
    request: Request,
    csrf_token: str = Form(...),
    action: str = Form(...),
    ids: List[int] = Form(default=[]),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)
    clean_ids = sorted({int(i) for i in ids if int(i) > 0})[:100]
    if not clean_ids or action not in ("approve", "reject", "renew", "delete"):
        flash(request, "Sélectionnez au moins un service.", "warning")
        return RedirectResponse("/admin/services", status_code=303)

    placeholders = ",".join("?" for _ in clean_ids)
    with db_session() as conn:
        if action in ("approve", "renew"):
            conn.execute(
                f"UPDATE community_services SET status = 'approved', expires_at = datetime('now', '+60 days') WHERE id IN ({placeholders})",
                clean_ids,
            )
            msg = f"{len(clean_ids)} service(s) prolongé(s) / réactivé(s) (+60 j)."
        elif action == "reject":
            conn.execute(f"UPDATE community_services SET status = 'rejected' WHERE id IN ({placeholders})", clean_ids)
            msg = f"{len(clean_ids)} service(s) masqué(s)."
        else:
            img_rows = conn.execute(
                f"SELECT image_path FROM community_services WHERE id IN ({placeholders})", clean_ids
            ).fetchall()
            for r in img_rows:
                if r["image_path"]:
                    delete_upload_file(r["image_path"])
            conn.execute(f"DELETE FROM community_services WHERE id IN ({placeholders})", clean_ids)
            msg = f"{len(clean_ids)} service(s) supprimé(s)."
    invalidate_search_cache()
    flash(request, msg, "success" if action != "delete" else "info")
    return RedirectResponse("/admin/services", status_code=303)


# ---------------------------------------------------------------------------
# Boîte à idées & Signalements (filtre non lus / signalements + modération 1-clic)
# ---------------------------------------------------------------------------

@router.get("/feedback")
def admin_feedback(
    request: Request,
    only: str = Query(default="all"),
    q: str = Query(default=""),
    page: str = Query(default="1"),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    page_num = parse_page(page)
    clean_only = only if only in ("unread", "reports") else "all"
    clean_q = q.strip()[:120]
    conds: list[str] = []
    params: list[object] = []

    if clean_only == "unread":
        conds.append("is_read = 0")
    elif clean_only == "reports":
        conds.append("category = 'signalement'")
    if clean_q:
        like = f"%{clean_q}%"
        conds.append("(message LIKE ? OR author_name LIKE ? OR contact LIKE ?)")
        params.extend([like, like, like])
    where = f"WHERE {' AND '.join(conds)}" if conds else ""

    with db_session() as conn:
        counts = _admin_counts(conn)
        total = conn.execute(f"SELECT COUNT(*) FROM feedback {where}", params).fetchone()[0]
        pagination = build_pagination(page_num, 15, total)
        rows = conn.execute(
            f"""
            SELECT * FROM feedback
            {where}
            ORDER BY is_read ASC, created_at DESC
            LIMIT ? OFFSET ?
            """,
            [*params, pagination["per_page"], pagination["offset"]],
        ).fetchall()

        messages = [dict(r) for r in rows]
        resolve_reported_targets_batch(conn, messages)
        _enrich_feedback_contacts(messages)

    return render_page(
        request,
        "admin/feedback.html",
        {
            "counts": counts,
            "messages": messages,
            "only_filter": clean_only,
            "search_query": clean_q,
            "pagination": pagination,
            "page_url": lambda p: _page_url(
                "/admin/feedback",
                p,
                only=clean_only if clean_only != "all" else "",
                q=clean_q,
            ),
        },
        active_nav="feedback",
        page_title="Boîte à idées & Signalements — Admin ANEM Rabat",
    )


@router.post("/feedback/mark-all-read")
def admin_feedback_mark_all_read(request: Request, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)
    with db_session() as conn:
        conn.execute("UPDATE feedback SET is_read = 1 WHERE is_read = 0")
    flash(request, "Tous les messages ont été marqués comme lus.", "success")
    return RedirectResponse("/admin/feedback", status_code=303)


@router.post("/feedback/{msg_id}/moderate-target")
def admin_feedback_moderate_target(
    request: Request,
    msg_id: int,
    csrf_token: str = Form(...),
    action: str = Form(...),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    if action not in ("hide", "delete"):
        raise HTTPException(status_code=400, detail="Action invalide.")

    with db_session() as conn:
        row = conn.execute(
            "SELECT id, target_type, target_id FROM feedback WHERE id = ?",
            (msg_id,),
        ).fetchone()
        if not row or not row["target_type"] or not row["target_id"]:
            flash(request, "Aucune annonce associée à ce signalement.", "error")
            return RedirectResponse("/admin/feedback", status_code=303)

        ok = moderate_reported_target(
            conn,
            target_type=row["target_type"],
            target_id=int(row["target_id"]),
            action=action,
        )
        conn.execute("UPDATE feedback SET is_read = 1 WHERE id = ?", (msg_id,))

    if ok:
        invalidate_search_cache()
        flash(
            request,
            "Annonce masquée et signalement marqué comme traité."
            if action == "hide"
            else "Annonce supprimée définitivement et signalement traité.",
            "success",
        )
    else:
        flash(request, "Impossible de traiter cette annonce.", "error")
    return RedirectResponse("/admin/feedback", status_code=303)


@router.post("/feedback/{msg_id}/toggle-read")
def admin_feedback_toggle(request: Request, msg_id: int, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)
    with db_session() as conn:
        conn.execute("UPDATE feedback SET is_read = CASE WHEN is_read = 1 THEN 0 ELSE 1 END WHERE id = ?", (msg_id,))
    return RedirectResponse("/admin/feedback", status_code=303)


@router.post("/feedback/{msg_id}/delete")
def admin_feedback_delete(request: Request, msg_id: int, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)
    with db_session() as conn:
        conn.execute("DELETE FROM feedback WHERE id = ?", (msg_id,))
    flash(request, "Message supprimé.", "info")
    return RedirectResponse("/admin/feedback", status_code=303)


# ---------------------------------------------------------------------------
# Générateur d'affiches ANEM Rabat (/admin/affiches — aperçu direct + téléchargement)
# ---------------------------------------------------------------------------

@router.get("/affiches")
def admin_posters_page(request: Request):
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    with db_session() as conn:
        counts = _admin_counts(conn)
        gallery_photos = conn.execute(
            """
            SELECT id, file_path, caption
            FROM gallery_media
            WHERE media_type = 'image'
            ORDER BY id DESC
            LIMIT 24
            """
        ).fetchall()
        upcoming_events = conn.execute(
            """
            SELECT id, title, event_date, start_time, end_time, location
            FROM events
            WHERE event_date >= date('now', 'localtime')
            ORDER BY event_date ASC
            LIMIT 12
            """
        ).fetchall()

    base_url = SITE_URL if SITE_URL and "localhost" not in SITE_URL else str(request.base_url).rstrip("/")
    return render_page(
        request,
        "admin/posters.html",
        {
            "counts": counts,
            "gallery_photos": [dict(r) for r in gallery_photos],
            "upcoming_events": [
                {**dict(r), "date_fr": format_date_fr(r["event_date"])} for r in upcoming_events
            ],
            "base_url": base_url,
        },
        active_nav="posters",
        page_title="Générateur d'affiches — Admin ANEM Rabat",
    )


@router.get("/affiches/qr.png")
def admin_posters_qr(
    request: Request,
    url: str = Query(default="", max_length=500),
    dark: str = Query(default="#0A291F", max_length=12),
):
    """Génère un QR code PNG net (même origine) pour le studio Canvas HTML5."""
    if not _is_authenticated(request):
        raise HTTPException(status_code=401, detail="Authentification requise.")
    clean_url = url.strip()
    if not clean_url:
        raise HTTPException(status_code=400, detail="URL manquante.")
    png_bytes = generate_qr_png_bytes(clean_url, dark=dark.strip())
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=3600"},
    )


def _fallback_poster_copy(idea: str, title: str, date_text: str, location_text: str) -> dict[str, str]:
    raw = (idea or title or "Rencontre étudiante ANEM Rabat").strip()
    short_title = raw[:86].rstrip(" .,:;")
    if short_title and short_title[0].islower():
        short_title = short_title[0].upper() + short_title[1:]
    low = raw.lower()
    if any(k in low for k in ("foot", "match", "tournoi", "sport", "basket")):
        sub, badge = "Sport & Cohésion • ANEM Rabat", "TOURNOI"
    elif any(k in low for k in ("ramadan", "iftar", "rupture", "fada", "soirée", "culture", "fête")):
        sub, badge = "Vie Communautaire • ANEM Rabat", "ENTRÉE LIBRE"
    elif any(k in low for k in ("urgent", "important", "rappel", "délai", "communiqué")):
        sub, badge = "Communiqué Officiel • ANEM Rabat", "IMPORTANT"
    else:
        sub, badge = "Événement • ANEM Rabat", "OUVERT À TOUS"
    details = " — ".join(p for p in (date_text.strip(), location_text.strip()) if p)
    body = (
        f"L'ANEM Rabat vous invite à participer nombreux. {details + '. ' if details else ''}"
        "Partagez autour de vous et confirmez votre présence."
    )
    return {"subtitle": sub, "badge": badge, "title": short_title, "body": body[:280], "source": "local"}


def _fallback_visual_prompt(topic: str, poster_format: str, palette_label: str) -> str:
    ratio = "9:16 vertical mobile status poster" if poster_format == "story" else "1:1 square social media poster"
    subject = (topic or "Nigerien university students community gathering in Rabat, Morocco").strip()
    return (
        f"Modern editorial poster background for: {subject}. "
        f"Format {ratio}, color mood inspired by {palette_label or 'deep emerald green, warm saffron orange and ivory cream'}. "
        "Clean high-end graphic design aesthetic, soft studio lighting, subtle geometric light accents, "
        "clear calm negative space in the lower half for adding text later, photorealistic or refined contemporary illustration. "
        "STRICT RULES: NO text, NO letters, NO words, NO numbers, NO watermarks, NO logos."
    )


def _run_poster_ai_sync(
    mode: str,
    *,
    idea: str,
    title: str,
    date_text: str,
    location_text: str,
    body_text: str,
    poster_format: str,
    palette_label: str,
) -> dict[str, str]:
    """Assistant texte 100 % gratuit (Gemini texte Flash-Lite uniquement, zéro génération d'image payante)."""
    client = get_genai_client()
    if mode == "prompt":
        topic = (idea or title or "Événement étudiant ANEM Rabat").strip()[:220]
        if client is not None:
            try:
                from google.genai import types

                ratio = "9:16 vertical (statut WhatsApp / story)" if poster_format == "story" else "1:1 carré (post WhatsApp / Instagram)"
                ask = (
                    "Rédige UN seul prompt prêt à copier dans ChatGPT, Gemini, Ideogram ou Canva IA pour générer "
                    "un magnifique FOND VISUEL d'affiche (sans aucun texte ni logo, qui seront ajoutés proprement après).\n"
                    f"Sujet : {topic}\n"
                    f"Format : {ratio}\n"
                    f"Ambiance couleurs : {palette_label or 'vert émeraude profond, orange chaud et crème'}\n"
                    "Contraintes strictes :\n"
                    "- Écris le prompt en français clair (60 à 95 mots maximum), style studio graphique pro moderne.\n"
                    "- Précise une belle zone calme/épurée en bas ou sur un côté pour poser le texte ensuite.\n"
                    "- Termine impérativement par : « Aucun texte, aucune lettre, aucun chiffre, aucun logo. »\n"
                    'Retourne uniquement un JSON valide : {"prompt": "..."}'
                )
                resp = client.models.generate_content(
                    model=GEMINI_MODEL,
                    contents=ask,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.5,
                        max_output_tokens=260,
                    ),
                )
                parsed = json.loads((resp.text or "").strip())
                prompt_text = str(parsed.get("prompt") or "").strip()
                if len(prompt_text) >= 30:
                    return {"prompt": prompt_text[:700], "source": "ai"}
            except Exception:
                pass
        return {"prompt": _fallback_visual_prompt(topic, poster_format, palette_label), "source": "local"}

    # mode == "copy" : rédiger / améliorer les textes d'une affiche
    brief = (idea or title or body_text).strip()[:360]
    if client is not None and brief:
        try:
            from google.genai import types

            ask = (
                "Tu es le chargé de communication de l'ANEM Rabat (association d'étudiants nigériens à Rabat, Maroc).\n"
                "Transforme cette idée brute en textes courts, naturels, chaleureux et percutants pour une affiche WhatsApp.\n"
                f"Idée / brouillon : {brief}\n"
                f"Date connue : {date_text.strip() or 'non précisée'}\n"
                f"Lieu connu : {location_text.strip() or 'non précisé'}\n"
                "Règles :\n"
                "- Français simple et naturel, zéro jargon marketing.\n"
                "- Retourne uniquement un JSON valide avec 4 clés :\n"
                '  "subtitle" (max 38 car, ex: "Atelier • ANEM Rabat"),\n'
                '  "badge" (max 16 car en majuscules, ex: "ENTRÉE LIBRE", "IMPORTANT", "TOURNOI"),\n'
                '  "title" (max 72 car, fort et clair),\n'
                '  "body" (2 phrases courtes max, 180 car max).'
            )
            resp = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=ask,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.4,
                    max_output_tokens=280,
                ),
            )
            parsed = json.loads((resp.text or "").strip())
            out_title = str(parsed.get("title") or "").strip()[:110]
            if out_title:
                return {
                    "subtitle": str(parsed.get("subtitle") or "ANEM Rabat").strip()[:56],
                    "badge": str(parsed.get("badge") or "").strip().upper()[:22],
                    "title": out_title,
                    "body": str(parsed.get("body") or "").strip()[:360],
                    "source": "ai",
                }
        except Exception:
            pass
    return _fallback_poster_copy(brief, title, date_text, location_text)


@router.post("/affiches/ai-assist")
async def admin_posters_ai_assist(
    request: Request,
    csrf_token: str = Form(...),
    mode: str = Form("copy"),
    idea: str = Form(""),
    title: str = Form(""),
    date_text: str = Form(""),
    location_text: str = Form(""),
    body_text: str = Form(""),
    poster_format: str = Form("square"),
    palette_label: str = Form(""),
):
    """Aide IA texte 100 % gratuite : améliore le texte ou génère un prompt visuel (zéro API image payante)."""
    if not _is_authenticated(request):
        raise HTTPException(status_code=401, detail="Authentification requise.")
    _check_csrf(request, csrf_token)
    client_ip = get_client_ip(request)
    with db_session() as conn:
        if not check_and_record_submission(conn, client_ip, "poster_ai", max_per_hour=25):
            return JSONResponse(
                {"detail": "Trop de demandes IA sur cette heure. Patientez quelques minutes."},
                status_code=429,
                headers={"Cache-Control": "no-store", "Retry-After": "300"},
            )
    clean_mode = "prompt" if mode == "prompt" else "copy"
    data = await asyncio.to_thread(
        _run_poster_ai_sync,
        clean_mode,
        idea=idea,
        title=title,
        date_text=date_text,
        location_text=location_text,
        body_text=body_text,
        poster_format=poster_format,
        palette_label=palette_label,
    )
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# Paramètres globaux
# ---------------------------------------------------------------------------

@router.get("/settings")
def admin_settings(request: Request):
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    with db_session() as conn:
        counts = _admin_counts(conn)
        rows = get_settings_rows(conn)
        expired_90d_count = _count_expired_90d(conn)
        wa_outbox = get_outbox_summary(conn, recent_limit=10)

    import config as app_config

    wa_enabled = bool(app_config.WA_ENABLED)
    wa_configured = bool(app_config.WA_API_KEY)
    wa_gateway_status = (
        check_gateway_status(timeout_sec=1.5)
        if wa_configured
        else {"reachable": False, "connected": False, "status": "unconfigured", "error": ""}
    )

    grouped: dict[str, list[dict]] = {}
    for r in rows:
        grouped.setdefault(r["category"], []).append(dict(r))

    return render_page(
        request,
        "admin/settings.html",
        {
            "counts": counts,
            "grouped_settings": grouped,
            "expired_90d_count": expired_90d_count,
            "wa_enabled": wa_enabled,
            "wa_configured": wa_configured,
            "wa_gateway_status": wa_gateway_status,
            "wa_outbox": wa_outbox,
        },
        active_nav="settings",
        page_title="Paramètres & Contacts — Admin ANEM Rabat",
    )


@router.get("/settings/whatsapp-qr.json")
def admin_whatsapp_qr_json(request: Request):
    """Proxy sécurisé (session admin uniquement) vers 127.0.0.1:3015/qr sans exposer WA_API_KEY."""
    if _require_admin_redirect(request):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    payload = fetch_gateway_qr(timeout_sec=4.0)
    return JSONResponse(
        payload,
        headers={
            "Cache-Control": "no-store, private",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


@router.post("/settings/whatsapp-disconnect")
def admin_whatsapp_disconnect(request: Request, csrf_token: str = Form(...)):
    """Déconnecte proprement la session Baileys locale (admin + CSRF requis)."""
    if _require_admin_redirect(request):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    _check_csrf(request, csrf_token)
    result = disconnect_gateway(timeout_sec=8.0)
    if "application/json" in (request.headers.get("accept") or "").lower():
        return JSONResponse(result, headers={"Cache-Control": "no-store, private"})
    flash(request, result.get("message") or "Action effectuée.", "success" if result.get("ok") else "error")
    return RedirectResponse("/admin/settings#whatsapp-bot", status_code=303)


@router.post("/settings/whatsapp-retry/{item_id}")
def admin_whatsapp_retry(request: Request, item_id: int, csrf_token: str = Form(...)):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    with db_session() as conn:
        ok = retry_outbox_item(conn, item_id)
    if ok:
        flash(request, f"Message WhatsApp #{item_id} remis en file d'attente.", "success")
    else:
        flash(request, f"Message #{item_id} introuvable ou déjà en cours de traitement.", "warning")
    return RedirectResponse("/admin/settings#whatsapp-bot", status_code=303)


@router.post("/settings")
async def admin_settings_save(request: Request):
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    form_data = await request.form()
    _check_csrf(request, str(form_data.get("csrf_token", "")))

    updates: dict[str, str] = {}
    for key, val in form_data.items():
        if key == "csrf_token":
            continue
        updates[key] = str(val)

    with db_session() as conn:
        update_settings(conn, updates)

    invalidate_search_cache()
    flash(request, "Paramètres et contacts officiels mis à jour sur tout le site.", "success")
    return RedirectResponse("/admin/settings", status_code=303)


@router.post("/settings/password")
async def admin_password_change(
    request: Request,
    csrf_token: str = Form(...),
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    client_ip = get_client_ip(request)
    with db_session() as conn:
        rem_sec = get_lock_remaining_seconds(
            conn,
            client_ip,
            "admin_pwd_fail",
            max_fails=ADMIN_LOGIN_MAX_FAILS,
            window_minutes=ADMIN_LOGIN_WINDOW_MINUTES,
        )
        if rem_sec > 0:
            lock_min = max(1, (rem_sec + 59) // 60)
            await asyncio.sleep(0.4)
            flash(
                request,
                f"Trop d'erreurs sur le mot de passe actuel. Réessayez dans {lock_min} minute{'s' if lock_min > 1 else ''}.",
                "error",
            )
            return RedirectResponse("/admin/settings#securite", status_code=303)

        active_hash = get_admin_password_hash(conn) or ADMIN_PASSWORD_HASH
        if not verify_password(current_password, active_hash):
            fails = record_security_failure(
                conn, client_ip, "admin_pwd_fail", window_minutes=ADMIN_LOGIN_WINDOW_MINUTES
            )
            await asyncio.sleep(min(1.6, 0.35 * fails) + secrets.randbelow(100) / 1000.0)
            flash(request, "Le mot de passe actuel est incorrect.", "error")
            return RedirectResponse("/admin/settings#securite", status_code=303)
        if len(new_password) < 8:
            flash(request, "Le nouveau mot de passe doit contenir au moins 8 caractères.", "error")
            return RedirectResponse("/admin/settings#securite", status_code=303)
        if not hmac.compare_digest(new_password, confirm_password):
            flash(request, "La confirmation du nouveau mot de passe ne correspond pas.", "error")
            return RedirectResponse("/admin/settings#securite", status_code=303)
        new_sv = set_admin_password_hash(conn, hash_password(new_password))
        clear_security_failures(conn, client_ip, "admin_pwd_fail")

    # Maintient la session active de cet appareil tout en révoquant immédiatement les autres appareils
    request.session["admin_sv"] = new_sv
    mark_session_active(request.session)
    flash(request, "Mot de passe administrateur mis à jour (les autres sessions ont été déconnectées).", "success")
    return RedirectResponse("/admin/settings#securite", status_code=303)


@router.get("/settings/backup.db")
def admin_database_backup(request: Request):
    """Télécharge une copie cohérente (WAL-safe) de la base SQLite pour sauvegarde."""
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    with tempfile.TemporaryDirectory() as tmpdir:
        snap_path = Path(tmpdir) / "anemrabat-backup.db"
        dst = sqlite3.connect(str(snap_path))
        try:
            with db_session() as src:
                src.backup(dst)
        finally:
            dst.close()
        raw = snap_path.read_bytes()

    filename = f"anemrabat-backup-{datetime.now().strftime('%Y%m%d-%H%M')}.db"
    return Response(
        content=raw,
        media_type="application/x-sqlite3",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/settings/purge-expired")
def admin_purge_expired(request: Request, csrf_token: str = Form(...)):
    """Supprime les annonces expirées depuis plus de 90 jours ainsi que leurs médias sur disque."""
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    files_to_delete: list[str] = []
    removed_total = 0

    with db_session() as conn:
        old_housing = conn.execute(
            """
            SELECT id FROM housing_listings
            WHERE (status = 'rejected' OR datetime(COALESCE(approved_at, created_at)) < datetime('now', '-90 days'))
              AND datetime(created_at) < datetime('now', '-90 days')
            """
        ).fetchall()
        if old_housing:
            h_ids = [int(r["id"]) for r in old_housing]
            ph = ",".join("?" for _ in h_ids)
            for mr in conn.execute(
                f"SELECT file_path, poster_path FROM housing_media WHERE listing_id IN ({ph})",
                h_ids,
            ).fetchall():
                if mr["file_path"]:
                    files_to_delete.append(mr["file_path"])
                if mr["poster_path"]:
                    files_to_delete.append(mr["poster_path"])
            conn.execute(f"DELETE FROM housing_listings WHERE id IN ({ph})", h_ids)
            removed_total += len(h_ids)

        cur_colis = conn.execute(
            "DELETE FROM travel_ads WHERE travel_date < date('now', 'localtime', '-90 days')"
        )
        removed_total += max(0, cur_colis.rowcount or 0)

        old_services = conn.execute(
            "SELECT id, image_path FROM community_services WHERE datetime(expires_at) < datetime('now', '-90 days')"
        ).fetchall()
        if old_services:
            s_ids = [int(r["id"]) for r in old_services]
            for sr in old_services:
                if sr["image_path"]:
                    files_to_delete.append(sr["image_path"])
            ph = ",".join("?" for _ in s_ids)
            conn.execute(f"DELETE FROM community_services WHERE id IN ({ph})", s_ids)
            removed_total += len(s_ids)

        conn.execute("DELETE FROM submission_logs WHERE datetime(created_at) < datetime('now', '-24 hours')")

    for fp in files_to_delete:
        delete_upload_file(fp)

    if removed_total:
        invalidate_search_cache()
        flash(
            request,
            f"Nettoyage terminé : {removed_total} ancienne(s) annonce(s) (> 90 j) et leurs médias supprimés.",
            "success",
        )
    else:
        flash(request, "Aucune annonce expirée depuis plus de 90 jours à nettoyer.", "info")
    return RedirectResponse("/admin/settings#maintenance", status_code=303)


# ---------------------------------------------------------------------------
# Comptes Trésorerie & Option /transparence (réservé admin)
# ---------------------------------------------------------------------------

def _admin_finance_actor(request: Request) -> dict:
    return make_actor(
        0,
        str(request.session.get("admin_user") or ADMIN_USERNAME),
        "Administrateur ANEM Rabat",
        "admin",
    )


@router.get("/tresorerie-comptes")
def admin_finance_accounts_page(request: Request):
    redir = _require_admin_redirect(request)
    if redir:
        return redir

    with db_session() as conn:
        counts = _admin_counts(conn)
        users = list_finance_users(conn)
        transparency_enabled = is_public_transparency_enabled(conn)

    host = (request.url.hostname or "").lower()
    if SITE_URL and host not in ("127.0.0.1", "localhost", "::1"):
        base = SITE_URL.rstrip("/")
    else:
        base = str(request.base_url).rstrip("/")
    treasury_login_url = f"{base}/tresorerie/login"
    wa_invite_msg = (
        "Salam, voici le lien dédié pour vous connecter à votre espace Trésorerie ANEM Rabat : "
        f"{treasury_login_url}"
    )

    return render_page(
        request,
        "admin/tresorerie_comptes.html",
        {
            "counts": counts,
            "finance_users": users,
            "role_labels": ROLE_LABELS,
            "assignable_roles": FINANCE_ASSIGNABLE_ROLES,
            "min_password_len": MIN_FINANCE_PASSWORD_LEN,
            "transparency_enabled": transparency_enabled,
            "treasury_login_url": treasury_login_url,
            "treasury_wa_url": f"https://wa.me/?text={urlencode({'t': wa_invite_msg})[2:]}",
        },
        active_nav="tresorerie_comptes",
        page_title="Comptes Trésorerie — Admin ANEM Rabat",
    )


@router.post("/tresorerie-comptes/create")
def admin_finance_account_create(
    request: Request,
    csrf_token: str = Form(...),
    username: str = Form(...),
    full_name: str = Form(...),
    role: str = Form("tresoriere"),
    password: str = Form(...),
    confirm_password: str = Form(...),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    if role not in ("admin", "tresoriere", "lecture"):
        flash(request, "Rôle invalide.", "error")
        return RedirectResponse("/admin/tresorerie-comptes", status_code=303)
    if not hmac.compare_digest(password, confirm_password):
        flash(request, "La confirmation du mot de passe ne correspond pas.", "error")
        return RedirectResponse("/admin/tresorerie-comptes", status_code=303)

    with db_session() as conn:
        try:
            create_finance_user(
                conn,
                username=username,
                full_name=full_name,
                role=role,
                password=password,
                actor=_admin_finance_actor(request),
                ip_address=get_client_ip(request),
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse("/admin/tresorerie-comptes", status_code=303)

    flash(
        request,
        f"Compte Trésorerie « {username.strip().lower()} » créé ({ROLE_LABELS.get(role, role)}).",
        "success",
    )
    return RedirectResponse("/admin/tresorerie-comptes", status_code=303)


@router.post("/tresorerie-comptes/{user_id}/reset-password")
def admin_finance_account_reset_password(
    request: Request,
    user_id: int,
    csrf_token: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    if not hmac.compare_digest(new_password, confirm_password):
        flash(request, "La confirmation du nouveau mot de passe ne correspond pas.", "error")
        return RedirectResponse("/admin/tresorerie-comptes", status_code=303)

    with db_session() as conn:
        try:
            row = reset_finance_user_password(
                conn,
                user_id=user_id,
                new_password=new_password,
                actor=_admin_finance_actor(request),
                ip_address=get_client_ip(request),
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse("/admin/tresorerie-comptes", status_code=303)

    flash(request, f"Mot de passe réinitialisé pour « {row['username']} ».", "success")
    return RedirectResponse("/admin/tresorerie-comptes", status_code=303)


@router.post("/tresorerie-comptes/{user_id}/toggle-active")
def admin_finance_account_toggle_active(
    request: Request,
    user_id: int,
    csrf_token: str = Form(...),
    is_active: str = Form(...),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    enable = is_active.strip() in ("1", "true", "on")
    with db_session() as conn:
        try:
            row = set_finance_user_active(
                conn,
                user_id=user_id,
                is_active=enable,
                actor=_admin_finance_actor(request),
                ip_address=get_client_ip(request),
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse("/admin/tresorerie-comptes", status_code=303)

    state_txt = "réactivé" if enable else "désactivé (historique conservé)"
    flash(request, f"Compte « {row['username']} » {state_txt}.", "success")
    return RedirectResponse("/admin/tresorerie-comptes", status_code=303)


@router.post("/tresorerie-comptes/transparency")
def admin_finance_toggle_transparency(
    request: Request,
    csrf_token: str = Form(...),
    enabled: str = Form("0"),
):
    redir = _require_admin_redirect(request)
    if redir:
        return redir
    _check_csrf(request, csrf_token)

    flag = enabled.strip() in ("1", "true", "on")
    with db_session() as conn:
        set_public_transparency_enabled(
            conn,
            enabled=flag,
            actor=_admin_finance_actor(request),
            ip_address=get_client_ip(request),
        )

    msg = (
        "Page publique /transparence activée (totaux globaux par catégorie uniquement, zéro nom)."
        if flag
        else "Page publique /transparence désactivée (renvoie 404)."
    )
    flash(request, msg, "success")
    return RedirectResponse("/admin/tresorerie-comptes", status_code=303)
