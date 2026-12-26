"""Routes Trésorerie & Cotisations (/tresorerie*) — rôles séparés, CSRF, append-only, justificatifs privés."""

from __future__ import annotations

import asyncio
import secrets
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response

import config
from config import (
    check_session_idle,
    ensure_csrf_token,
    mark_session_active,
    verify_csrf_token,
    verify_password,
)
from database import db_session
from finance import (
    AUDIT_ACTION_LABELS,
    IMPORTANT_AUDIT_ACTIONS,
    MAX_RECEIPT_BYTES,
    PAYMENT_METHODS,
    ROLE_LABELS,
    add_ledger_entry,
    build_annual_report,
    close_finance_year,
    compute_dues_overview,
    compute_year_totals,
    correct_ledger_entry,
    create_finance_category,
    create_finance_year,
    export_bilan_csv,
    export_bilan_xlsx,
    format_dh,
    get_cached_integrity,
    get_dues_receipt_details,
    get_finance_user_by_id,
    get_finance_user_by_username,
    get_finance_year,
    get_last_integrity_check,
    get_suggested_opening_balance,
    get_year_budgets_map,
    invalidate_integrity_cache,
    list_audit_log_paginated,
    list_finance_categories,
    list_finance_years,
    list_ledger_paginated,
    list_year_ledger_all,
    log_finance_audit,
    make_actor,
    parse_dh_to_cents,
    record_dues_exemption,
    record_dues_payment,
    rename_finance_category,
    resolve_receipt_path,
    reverse_dues_event,
    reverse_ledger_entry,
    save_finance_receipt_bytes,
    set_current_finance_year,
    toggle_finance_category_active,
    touch_finance_user_login,
    update_finance_year,
    update_year_dues_tariffs,
    upsert_finance_budget,
    verify_finance_integrity,
)
from media import read_upload_limited
from models import (
    ADMIN_LOGIN_MAX_FAILS,
    ADMIN_LOGIN_WINDOW_MINUTES,
    MEMBER_PROFILE_STATUSES,
    clear_security_failures,
    get_admin_session_version,
    get_lock_remaining_seconds,
    get_settings_map,
    record_security_failure,
)
from routers import flash, get_client_ip, parse_page, render_page
from whatsapp_outbox import (
    enqueue_dues_reminder,
    get_latest_dues_reminders_by_member,
)

router = APIRouter(prefix="/tresorerie")


def _page_url(base_path: str, page: int, **extra_params: Any) -> str:
    params = {k: v for k, v in extra_params.items() if v is not None and v != ""}
    params["page"] = page
    return f"{base_path}?{urlencode(params)}"


def _check_csrf(request: Request, csrf_token: str) -> None:
    if not verify_csrf_token(request.session, csrf_token):
        raise HTTPException(
            status_code=403,
            detail="Jeton de sécurité invalide ou session expirée. Rechargez la page et réessayez.",
        )


def _resolve_finance_actor(request: Request, conn) -> dict[str, Any] | None:
    """Résout l'utilisateur finance courant en vérifiant l'inactivité (2 h), la révocation et l'état actif en base."""
    admin_user = request.session.get("admin_user")
    if admin_user:
        if not check_session_idle(request.session):
            request.state.session_expired = True
            return None
        try:
            sess_sv = int(request.session.get("admin_sv") or 0)
        except (TypeError, ValueError):
            sess_sv = 0
        if sess_sv != get_admin_session_version(conn):
            request.session.clear()
            request.state.session_revoked = True
            return None
        # L'administrateur consulte la trésorerie en lecture seule ; la saisie est réservée au compte trésorière dédié
        return make_actor(0, str(admin_user), "Administrateur (Lecture seule)", "lecture")

    fin_uid = request.session.get("finance_user_id")
    if not fin_uid:
        return None
    if not check_session_idle(request.session):
        request.state.session_expired = True
        return None
    try:
        uid_int = int(fin_uid)
    except (TypeError, ValueError):
        request.session.clear()
        return None

    user = get_finance_user_by_id(conn, uid_int)
    if not user or int(user["is_active"]) != 1:
        request.session.clear()
        request.state.session_revoked = True
        return None
    try:
        fin_sv = int(request.session.get("finance_sv") or 0)
    except (TypeError, ValueError):
        fin_sv = 0
    if fin_sv != int(user.get("session_version") or 1):
        request.session.clear()
        request.state.session_revoked = True
        return None
    return make_actor(user["id"], user["username"], user["full_name"], user["role"])


def _require_viewer_redirect(request: Request, conn) -> tuple[dict[str, Any] | None, RedirectResponse | None]:
    actor = _resolve_finance_actor(request, conn)
    if actor is None:
        if getattr(request.state, "session_revoked", False):
            flash(
                request,
                "Votre session a été fermée suite à une modification de sécurité. Veuillez vous reconnecter.",
                "warning",
            )
        elif getattr(request.state, "session_expired", False):
            flash(
                request,
                "Votre session a expiré après 2 heures d'inactivité. Veuillez vous reconnecter.",
                "warning",
            )
        else:
            flash(request, "Veuillez vous connecter à l'espace Trésorerie.", "info")
        return None, RedirectResponse("/tresorerie/login", status_code=303)
    return actor, None


def _require_writer(request: Request, conn) -> dict[str, Any]:
    actor = _resolve_finance_actor(request, conn)
    if actor is None:
        raise HTTPException(status_code=403, detail="Connexion requise pour cette action.")
    if actor["role"] != "tresoriere":
        raise HTTPException(
            status_code=403,
            detail="Accès en lecture seule : seule la trésorière connectée sur son espace dédié peut enregistrer des opérations.",
        )
    return actor


def _admin_nav_counts(conn) -> dict[str, int]:
    """Compteurs de la barre Admin (évite Membres 0 quand l'Admin consulte /tresorerie)."""
    row = conn.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM housing_listings WHERE status = 'pending') AS pending_housing,
            (SELECT COUNT(*) FROM travel_ads WHERE status = 'pending') AS pending_colis,
            (SELECT COUNT(*) FROM community_services WHERE status = 'pending') AS pending_services,
            (SELECT COUNT(*) FROM feedback WHERE is_read = 0) AS unread_feedback,
            (SELECT COUNT(*) FROM members) AS members_total
        """
    ).fetchone()
    return {k: int(row[k] or 0) for k in row.keys()}


def _render_finance(
    request: Request,
    template_name: str,
    context: dict[str, Any],
    *,
    actor: dict[str, Any],
    active_nav: str,
    page_title: str,
) -> Any:
    ctx = dict(context)
    ctx["finance_actor"] = actor
    ctx["finance_role_label"] = ROLE_LABELS.get(actor["role"], actor["role"])
    ctx["can_write"] = actor["role"] == "tresoriere"
    is_site_admin = bool(request.session.get("admin_user"))
    ctx["is_site_admin"] = is_site_admin
    ctx["is_finance_page"] = True
    if is_site_admin and "counts" not in ctx:
        with db_session() as conn:
            ctx["counts"] = _admin_nav_counts(conn)
    return render_page(
        request,
        template_name,
        ctx,
        active_nav=active_nav,
        page_title=page_title,
    )


def _select_year(conn, year_id: int | None) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    years = list_finance_years(conn)
    active = get_finance_year(conn, year_id)
    return years, active


def _year_qs(year_id: int | None) -> str:
    return f"?year_id={int(year_id)}" if year_id else ""


# ---------------------------------------------------------------------------
# Connexion & Déconnexion Trésorerie
# ---------------------------------------------------------------------------

@router.get("/login")
def finance_login_page(request: Request):
    # Ne redirige automatiquement que si un compte Trésorerie dédié est déjà actif ;
    # un Admin en lecture seule peut ainsi ouvrir /tresorerie/login pour basculer sur le compte Trésorière.
    if request.session.get("finance_user_id"):
        with db_session() as conn:
            actor = _resolve_finance_actor(request, conn)
        if actor is not None:
            return RedirectResponse("/tresorerie", status_code=303)
    return render_page(
        request,
        "tresorerie/login.html",
        active_nav="login",
        page_title="Connexion Trésorerie — ANEM Rabat",
    )


@router.post("/login")
async def finance_login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(...),
):
    _check_csrf(request, csrf_token)
    client_ip = get_client_ip(request)
    norm_user = (username or "").strip().lower()[:60]
    user_lock_key = f"finuser:{norm_user or 'empty'}"

    with db_session() as conn:
        ip_rem = get_lock_remaining_seconds(
            conn,
            client_ip,
            "finance_login_fail_ip",
            max_fails=ADMIN_LOGIN_MAX_FAILS,
            window_minutes=ADMIN_LOGIN_WINDOW_MINUTES,
        )
        usr_rem = get_lock_remaining_seconds(
            conn,
            user_lock_key,
            "finance_login_fail_user",
            max_fails=ADMIN_LOGIN_MAX_FAILS,
            window_minutes=ADMIN_LOGIN_WINDOW_MINUTES,
        )
        rem_sec = max(ip_rem, usr_rem)
        if rem_sec > 0:
            lock_min = max(1, (rem_sec + 59) // 60)
            await asyncio.sleep(0.4 + secrets.randbelow(120) / 1000.0)
            flash(
                request,
                f"Trop de tentatives incorrectes. Réessayez dans {lock_min} minute{'s' if lock_min > 1 else ''}.",
                "error",
            )
            return RedirectResponse("/tresorerie/login", status_code=303)

        user = get_finance_user_by_username(conn, norm_user) if norm_user else None

    valid = bool(
        user
        and int(user["is_active"]) == 1
        and verify_password(password, str(user["password_hash"]))
    )

    if valid and user is not None:
        with db_session() as conn:
            clear_security_failures(conn, client_ip, "finance_login_fail_ip")
            clear_security_failures(conn, user_lock_key, "finance_login_fail_user")
            touch_finance_user_login(conn, int(user["id"]))
        # Isolation stricte : un login /tresorerie/login n'hérite jamais d'une session /admin
        request.session.clear()
        request.session["finance_user_id"] = int(user["id"])
        request.session["finance_sv"] = int(user.get("session_version") or 1)
        mark_session_active(request.session)
        ensure_csrf_token(request.session)
        flash(request, f"Bienvenue {user['full_name']} dans l'espace Trésorerie.", "success")
        return RedirectResponse("/tresorerie", status_code=303)

    with db_session() as conn:
        fails_ip = record_security_failure(
            conn, client_ip, "finance_login_fail_ip", window_minutes=ADMIN_LOGIN_WINDOW_MINUTES
        )
        fails_usr = record_security_failure(
            conn, user_lock_key, "finance_login_fail_user", window_minutes=ADMIN_LOGIN_WINDOW_MINUTES
        )
        fails = max(fails_ip, fails_usr)

    await asyncio.sleep(min(1.8, 0.35 * fails) + secrets.randbelow(120) / 1000.0)
    remaining = max(0, ADMIN_LOGIN_MAX_FAILS - fails)
    if remaining == 0:
        flash(
            request,
            f"Trop de tentatives incorrectes. Connexion bloquée pendant {ADMIN_LOGIN_WINDOW_MINUTES} minutes.",
            "error",
        )
    else:
        flash(
            request,
            f"Identifiant ou mot de passe incorrect ({remaining} essai{'s' if remaining > 1 else ''} restant{'s' if remaining > 1 else ''}).",
            "error",
        )
    return RedirectResponse("/tresorerie/login", status_code=303)


@router.post("/logout")
def finance_logout(request: Request, csrf_token: str = Form(...)):
    _check_csrf(request, csrf_token)
    request.session.clear()
    flash(request, "Vous avez été déconnecté(e) de l'espace Trésorerie.", "info")
    return RedirectResponse("/tresorerie/login", status_code=303)


# ---------------------------------------------------------------------------
# Tableau de bord Trésorerie (GET /tresorerie)
# ---------------------------------------------------------------------------

def _journal_redirect(return_to: str, year_id: int | None) -> str:
    rt = (return_to or "").strip()
    if rt == "journal":
        return f"/tresorerie/journal{_year_qs(year_id)}"
    params: dict[str, Any] = {}
    if year_id:
        params["year_id"] = int(year_id)
    if rt == "cotisations":
        params["tab"] = "cotisations"
        return "/tresorerie?" + urlencode(params)
    params["tab"] = "operations"
    return "/tresorerie?" + urlencode(params) + "#fin-workspace"


def _render_unified_tresorerie(
    request: Request,
    *,
    year_id: int | None,
    tab: str,
    status: str,
    profile: str,
    entry_type: str,
    has_receipt: str,
    q: str,
    show_cancelled: str,
    hide_dues: str,
    page: str,
    open_modal: str,
    base_path: str = "/tresorerie",
):
    page_num = parse_page(page)
    include_cancelled = show_cancelled in ("1", "true", "oui") or entry_type == "reversal"
    exclude_dues = hide_dues in ("1", "true", "oui")
    if tab in ("cotisations", "operations"):
        active_tab = tab
    elif entry_type or has_receipt or include_cancelled or exclude_dues:
        active_tab = "operations"
    else:
        active_tab = "cotisations"

    with db_session() as conn:
        actor, redir = _require_viewer_redirect(request, conn)
        if redir:
            return redir
        years, active_year = _select_year(conn, year_id)
        settings_map = get_settings_map(conn)
        categories = list_finance_categories(conn)
        income_categories = [c for c in categories if c["kind"] == "income"]
        expense_categories = [c for c in categories if c["kind"] == "expense"]
        report = build_annual_report(conn, active_year, include_details=False) if active_year else None

        overview: dict[str, Any] | None = None
        entries: list[dict[str, Any]] = []
        pagination: dict[str, Any] | None = None
        operations_count = 0

        if active_year:
            yid = int(active_year["id"])
            operations_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM finance_ledger l
                    WHERE l.year_id = ?
                      AND l.entry_type != 'reversal'
                      AND NOT EXISTS (SELECT 1 FROM finance_ledger r WHERE r.reversal_of_id = l.id)
                    """,
                    (yid,),
                ).fetchone()[0]
                or 0
            )
            if active_tab == "cotisations":
                overview = compute_dues_overview(
                    conn,
                    active_year,
                    status_filter=status,
                    profile_filter=profile,
                    q=q,
                    page=page_num,
                    per_page=25,
                )
                if overview and overview.get("rows"):
                    latest_reminders = get_latest_dues_reminders_by_member(conn, yid)
                    for row in overview["rows"]:
                        row["last_reminder"] = latest_reminders.get(int(row["id"]))
            else:
                entries, pagination = list_ledger_paginated(
                    conn,
                    year_id=yid,
                    entry_type=entry_type,
                    has_receipt=has_receipt,
                    q=q,
                    include_cancelled=include_cancelled,
                    exclude_dues=exclude_dues,
                    page=page_num,
                    per_page=20,
                )

    selected_year_id = int(active_year["id"]) if active_year else None
    page_eligible_count = 0
    if overview and overview.get("rows"):
        for row in overview["rows"]:
            if row.get("dues_status") in ("Non payé", "Partiel") and row.get("whatsapp"):
                page_eligible_count += 1

    clean_q = q.strip()
    if active_tab == "cotisations":
        page_url_fn = lambda p: _page_url(
            base_path,
            p,
            year_id=selected_year_id,
            tab="cotisations" if base_path == "/tresorerie" else None,
            status=status,
            profile=profile,
            q=clean_q,
        )
    else:
        page_url_fn = lambda p: _page_url(
            "/tresorerie",
            p,
            year_id=selected_year_id,
            tab="operations",
            entry_type=entry_type,
            has_receipt=has_receipt,
            q=clean_q,
            show_cancelled="1" if include_cancelled else None,
            hide_dues="1" if exclude_dues else None,
        )

    return _render_finance(
        request,
        "tresorerie/dashboard.html",
        {
            "years": years,
            "active_year": active_year,
            "active_tab": active_tab,
            "report": report,
            "overview": overview,
            "operations_count": operations_count,
            "categories": categories,
            "income_categories": income_categories,
            "expense_categories": expense_categories,
            "payment_methods": PAYMENT_METHODS,
            "statuses": ("Payé", "Partiel", "Exonéré", "Non payé"),
            "profiles": MEMBER_PROFILE_STATUSES,
            "entries": entries,
            "pagination": pagination,
            "show_cancelled": include_cancelled,
            "hide_dues": exclude_dues,
            "cancelled_count": report["totals"]["reversals_count"] if report else 0,
            "filters": {
                "status": status,
                "profile": profile,
                "entry_type": entry_type,
                "has_receipt": has_receipt,
                "q": clean_q,
            },
            "open_modal": open_modal if open_modal in ("income", "expense") else "",
            "today_iso": date.today().isoformat(),
            "wa_enabled": bool(config.WA_ENABLED),
            "treasurer_phone": (settings_map.get("whatsapp_tg") or "").strip(),
            "page_eligible_count": page_eligible_count,
            "form_return_to": "dashboard",
            "page_url": page_url_fn,
        },
        actor=actor,
        active_nav="dashboard",
        page_title="Trésorerie — ANEM Rabat",
    )


@router.get("")
@router.get("/")
def finance_dashboard(
    request: Request,
    year_id: int | None = Query(default=None),
    tab: str = Query(default=""),
    status: str = Query(default=""),
    profile: str = Query(default=""),
    entry_type: str = Query(default=""),
    has_receipt: str = Query(default=""),
    q: str = Query(default=""),
    show_cancelled: str = Query(default="0"),
    hide_dues: str = Query(default="0"),
    page: str = Query(default="1"),
    open_modal: str = Query(default=""),
):
    return _render_unified_tresorerie(
        request,
        year_id=year_id,
        tab=tab,
        status=status,
        profile=profile,
        entry_type=entry_type,
        has_receipt=has_receipt,
        q=q,
        show_cancelled=show_cancelled,
        hide_dues=hide_dues,
        page=page,
        open_modal=open_modal,
        base_path="/tresorerie",
    )


# ---------------------------------------------------------------------------
# Opérations (/tresorerie/journal) : ajout, correction en 1 clic, reçu & annulation
# ---------------------------------------------------------------------------

@router.get("/journal")
def finance_journal(
    request: Request,
    year_id: int | None = Query(default=None),
    entry_type: str = Query(default=""),
    category_id: int = Query(default=0),
    payment_method: str = Query(default=""),
    has_receipt: str = Query(default=""),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    q: str = Query(default=""),
    show_cancelled: str = Query(default="0"),
    page: str = Query(default="1"),
    open_modal: str = Query(default=""),
):
    page_num = parse_page(page)
    include_cancelled = show_cancelled in ("1", "true", "oui") or entry_type == "reversal"
    with db_session() as conn:
        actor, redir = _require_viewer_redirect(request, conn)
        if redir:
            return redir
        years, active_year = _select_year(conn, year_id)
        categories = list_finance_categories(conn)
        income_categories = [c for c in categories if c["kind"] == "income"]
        expense_categories = [c for c in categories if c["kind"] == "expense"]

        entries: list[dict[str, Any]] = []
        pagination: dict[str, Any] | None = None
        totals: dict[str, Any] | None = None
        if active_year:
            totals = compute_year_totals(conn, active_year)
            entries, pagination = list_ledger_paginated(
                conn,
                year_id=int(active_year["id"]),
                entry_type=entry_type,
                category_id=category_id,
                payment_method=payment_method,
                has_receipt=has_receipt,
                date_from=date_from,
                date_to=date_to,
                q=q,
                include_cancelled=include_cancelled,
                page=page_num,
                per_page=20,
            )

    selected_year_id = int(active_year["id"]) if active_year else None
    return _render_finance(
        request,
        "tresorerie/journal.html",
        {
            "years": years,
            "active_year": active_year,
            "totals": totals,
            "categories": categories,
            "income_categories": income_categories,
            "expense_categories": expense_categories,
            "payment_methods": PAYMENT_METHODS,
            "entries": entries,
            "pagination": pagination,
            "show_cancelled": include_cancelled,
            "cancelled_count": totals["reversals_count"] if totals else 0,
            "filters": {
                "entry_type": entry_type,
                "category_id": category_id,
                "payment_method": payment_method,
                "has_receipt": has_receipt,
                "date_from": date_from,
                "date_to": date_to,
                "q": q.strip(),
            },
            "open_modal": open_modal if open_modal in ("income", "expense") else "",
            "today_iso": date.today().isoformat(),
            "form_return_to": "journal",
            "page_url": lambda p: _page_url(
                "/tresorerie/journal",
                p,
                year_id=selected_year_id,
                entry_type=entry_type,
                category_id=category_id or None,
                payment_method=payment_method,
                has_receipt=has_receipt,
                date_from=date_from,
                date_to=date_to,
                q=q.strip(),
                show_cancelled="1" if include_cancelled else None,
            ),
        },
        actor=actor,
        active_nav="journal",
        page_title="Opérations — Trésorerie ANEM Rabat",
    )


@router.post("/journal")
async def finance_journal_create(
    request: Request,
    csrf_token: str = Form(...),
    year_id: int = Form(...),
    entry_type: str = Form(...),
    entry_date: str = Form(""),
    amount_dh: str = Form(...),
    category_id: int = Form(...),
    payment_method: str = Form("especes"),
    label: str = Form(...),
    counterparty: str = Form(""),
    reference_code: str = Form(""),
    notes: str = Form(""),
    return_to: str = Form(""),
    receipt: UploadFile | None = File(default=None),
):
    clean_date = entry_date.strip() or date.today().isoformat()
    clean_pm = payment_method.strip() or "especes"
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        year_row = get_finance_year(conn, year_id)
    if not year_row:
        flash(request, "Année introuvable.", "error")
        return RedirectResponse(_journal_redirect(return_to, None), status_code=303)

    receipt_filename = ""
    receipt_sha256 = ""
    receipt_mime = ""
    saved_abs_path: Path | None = None

    try:
        amount_cents = parse_dh_to_cents(amount_dh, allow_zero=False, field_label="Le montant")
        if receipt is not None and (receipt.filename or "").strip():
            raw = await read_upload_limited(
                receipt,
                MAX_RECEIPT_BYTES,
                "Fichier trop lourd (maximum 10 Mo).",
            )
            if raw:
                receipt_filename, receipt_sha256, receipt_mime, saved_abs_path = await asyncio.to_thread(
                    save_finance_receipt_bytes,
                    raw,
                    receipt.filename or "recu",
                    str(year_row["label"]),
                )

        with db_session() as conn:
            entry = add_ledger_entry(
                conn,
                year_id=int(year_row["id"]),
                entry_date=clean_date,
                entry_type=entry_type,
                amount_cents=amount_cents,
                category_id=category_id,
                payment_method=clean_pm,
                label=label,
                counterparty=counterparty,
                reference_code=reference_code,
                notes=notes,
                receipt_filename=receipt_filename,
                receipt_sha256=receipt_sha256,
                receipt_mime=receipt_mime,
                actor=actor,
                ip_address=get_client_ip(request),
            )
    except ValueError as exc:
        if saved_abs_path is not None:
            saved_abs_path.unlink(missing_ok=True)
        flash(request, str(exc), "error")
        return RedirectResponse(_journal_redirect(return_to, year_row["id"]), status_code=303)
    except Exception:
        if saved_abs_path is not None:
            saved_abs_path.unlink(missing_ok=True)
        raise

    if entry_type == "expense" and not receipt_filename:
        flash(
            request,
            f"Sortie enregistrée ({format_dh(amount_cents)}). Vous pourrez ajouter la photo du reçu plus tard.",
            "warning",
        )
    else:
        lbl = "Entrée" if entry_type == "income" else "Sortie"
        flash(
            request,
            f"{lbl} enregistrée ({format_dh(amount_cents)}).",
            "success",
        )
    return RedirectResponse(_journal_redirect(return_to, year_row["id"]), status_code=303)


@router.post("/journal/{entry_id}/reverse")
def finance_journal_reverse(
    request: Request,
    entry_id: int,
    csrf_token: str = Form(...),
    reason: str = Form(...),
    year_id: int | None = Form(default=None),
    return_to: str = Form(""),
):
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        try:
            rev = reverse_ledger_entry(
                conn,
                entry_id=entry_id,
                reason=reason,
                actor=actor,
                ip_address=get_client_ip(request),
            )
            target_year = rev["year_id"]
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse(_journal_redirect(return_to, year_id), status_code=303)

    flash(
        request,
        f"Opération annulée ({format_dh(rev['amount_cents'])}).",
        "success",
    )
    return RedirectResponse(_journal_redirect(return_to, target_year), status_code=303)


@router.post("/journal/{entry_id}/correct")
async def finance_journal_correct(
    request: Request,
    entry_id: int,
    csrf_token: str = Form(...),
    year_id: int = Form(...),
    entry_date: str = Form(...),
    amount_dh: str = Form(...),
    category_id: int = Form(...),
    payment_method: str = Form("especes"),
    label: str = Form(...),
    counterparty: str = Form(""),
    reference_code: str = Form(""),
    notes: str = Form(""),
    reason: str = Form(""),
    return_to: str = Form(""),
    receipt: UploadFile | None = File(default=None),
):
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        year_row = get_finance_year(conn, year_id)
    if not year_row:
        flash(request, "Année introuvable.", "error")
        return RedirectResponse(_journal_redirect(return_to, None), status_code=303)

    receipt_filename = ""
    receipt_sha256 = ""
    receipt_mime = ""
    saved_abs_path: Path | None = None

    try:
        amount_cents = parse_dh_to_cents(amount_dh, allow_zero=False, field_label="Le montant")
        if receipt is not None and (receipt.filename or "").strip():
            raw = await read_upload_limited(
                receipt,
                MAX_RECEIPT_BYTES,
                "Fichier trop lourd (maximum 10 Mo).",
            )
            if raw:
                receipt_filename, receipt_sha256, receipt_mime, saved_abs_path = await asyncio.to_thread(
                    save_finance_receipt_bytes,
                    raw,
                    receipt.filename or "recu",
                    str(year_row["label"]),
                )

        with db_session() as conn:
            new_entry = correct_ledger_entry(
                conn,
                entry_id=entry_id,
                entry_date=entry_date,
                amount_cents=amount_cents,
                category_id=category_id,
                payment_method=payment_method,
                label=label,
                counterparty=counterparty,
                reference_code=reference_code,
                notes=notes,
                receipt_filename=receipt_filename or None,
                receipt_sha256=receipt_sha256 or None,
                receipt_mime=receipt_mime or None,
                reason=reason or "Correction d'opération",
                actor=actor,
                ip_address=get_client_ip(request),
            )
    except ValueError as exc:
        if saved_abs_path is not None:
            saved_abs_path.unlink(missing_ok=True)
        flash(request, str(exc), "error")
        return RedirectResponse(_journal_redirect(return_to, year_row["id"]), status_code=303)
    except Exception:
        if saved_abs_path is not None:
            saved_abs_path.unlink(missing_ok=True)
        raise

    flash(
        request,
        f"Opération corrigée ({format_dh(new_entry['amount_cents'])}).",
        "success",
    )
    return RedirectResponse(_journal_redirect(return_to, year_row["id"]), status_code=303)


@router.post("/journal/{entry_id}/attach-receipt")
async def finance_journal_attach_receipt(
    request: Request,
    entry_id: int,
    csrf_token: str = Form(...),
    year_id: int = Form(...),
    return_to: str = Form(""),
    receipt: UploadFile = File(...),
):
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        year_row = get_finance_year(conn, year_id)
    if not year_row:
        flash(request, "Année introuvable.", "error")
        return RedirectResponse(_journal_redirect(return_to, None), status_code=303)

    saved_abs_path: Path | None = None
    try:
        if not (receipt.filename or "").strip():
            raise ValueError("Choisissez une photo (JPG/PNG/WebP) ou un fichier PDF.")
        raw = await read_upload_limited(
            receipt,
            MAX_RECEIPT_BYTES,
            "Fichier trop lourd (maximum 10 Mo).",
        )
        if not raw:
            raise ValueError("Le fichier envoyé est vide.")
        receipt_filename, receipt_sha256, receipt_mime, saved_abs_path = await asyncio.to_thread(
            save_finance_receipt_bytes,
            raw,
            receipt.filename or "recu",
            str(year_row["label"]),
        )
        with db_session() as conn:
            correct_ledger_entry(
                conn,
                entry_id=entry_id,
                receipt_filename=receipt_filename,
                receipt_sha256=receipt_sha256,
                receipt_mime=receipt_mime,
                reason="Ajout du reçu / facture",
                actor=actor,
                ip_address=get_client_ip(request),
            )
    except ValueError as exc:
        if saved_abs_path is not None:
            saved_abs_path.unlink(missing_ok=True)
        flash(request, str(exc), "error")
        return RedirectResponse(_journal_redirect(return_to, year_row["id"]), status_code=303)
    except Exception:
        if saved_abs_path is not None:
            saved_abs_path.unlink(missing_ok=True)
        raise

    flash(request, "Photo / PDF du reçu ajouté.", "success")
    return RedirectResponse(_journal_redirect(return_to, year_row["id"]), status_code=303)


# ---------------------------------------------------------------------------
# Justificatifs privés (GET /tresorerie/justificatifs/{entry_id})
# ---------------------------------------------------------------------------

@router.get("/justificatifs/{entry_id}")
def finance_receipt_download(request: Request, entry_id: int):
    with db_session() as conn:
        actor = _resolve_finance_actor(request, conn)
        if actor is None:
            raise HTTPException(
                status_code=403,
                detail="Connexion Trésorerie requise pour consulter un justificatif privé.",
            )
        row = conn.execute(
            "SELECT entry_uid, receipt_filename, receipt_mime FROM finance_ledger WHERE id = ?",
            (int(entry_id),),
        ).fetchone()
    if not row or not row["receipt_filename"]:
        raise HTTPException(status_code=404, detail="Justificatif introuvable.")

    safe_path = resolve_receipt_path(str(row["receipt_filename"]))
    if safe_path is None:
        raise HTTPException(status_code=404, detail="Fichier justificatif introuvable ou chemin refusé.")

    ext = safe_path.suffix.lower() or ".bin"
    dl_name = f"justificatif-{row['entry_uid']}{ext}"
    mime = str(row["receipt_mime"] or "application/octet-stream")
    is_pdf = mime == "application/pdf" or ext == ".pdf"
    disposition = f'attachment; filename="{dl_name}"' if is_pdf else f'inline; filename="{dl_name}"'
    csp = (
        "default-src 'none'; sandbox"
        if is_pdf
        else "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox"
    )
    return FileResponse(
        safe_path,
        media_type=mime,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": csp,
            "Content-Disposition": disposition,
        },
    )


# ---------------------------------------------------------------------------
# Cotisations reliées aux membres (/tresorerie/cotisations) & Reçus
# ---------------------------------------------------------------------------

@router.get("/cotisations")
def finance_cotisations(
    request: Request,
    year_id: int | None = Query(default=None),
    status: str = Query(default=""),
    profile: str = Query(default=""),
    q: str = Query(default=""),
    page: str = Query(default="1"),
):
    return _render_unified_tresorerie(
        request,
        year_id=year_id,
        tab="cotisations",
        status=status,
        profile=profile,
        entry_type="",
        has_receipt="",
        q=q,
        show_cancelled="0",
        hide_dues="0",
        page=page,
        open_modal="",
        base_path="/tresorerie/cotisations",
    )


@router.post("/cotisations/remind")
def finance_cotisations_remind(
    request: Request,
    csrf_token: str = Form(...),
    year_id: int = Form(...),
    member_ids: list[str] = Form(default=[]),
    custom_note: str = Form(""),
    return_status: str = Form(""),
    return_q: str = Form(""),
    return_page: str = Form("1"),
):
    redirect_params = {
        "year_id": year_id,
        "tab": "cotisations",
        "status": return_status.strip(),
        "q": return_q.strip(),
        "page": parse_page(return_page),
    }
    redirect_url = "/tresorerie?" + urlencode(
        {k: v for k, v in redirect_params.items() if v not in ("", None)}
    )

    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)

        year_row = get_finance_year(conn, year_id)
        if not year_row:
            flash(request, "Année financière introuvable.", "error")
            return RedirectResponse("/tresorerie/cotisations", status_code=303)
        if year_row["status"] != "open":
            flash(request, "Impossible d'envoyer des rappels sur une année clôturée.", "error")
            return RedirectResponse(redirect_url, status_code=303)

        # Déduplication propre des IDs soumis (plafond 100 par lot)
        unique_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in member_ids:
            s = str(raw_id or "").strip()
            if s.isdigit():
                mid = int(s)
                if mid > 0 and mid not in seen:
                    seen.add(mid)
                    unique_ids.append(mid)
                    if len(unique_ids) >= 100:
                        break

        if not unique_ids:
            flash(request, "Cochez au moins un membre non payé ou partiel avant d'envoyer un rappel.", "warning")
            return RedirectResponse(redirect_url, status_code=303)

        # Recalcul côté serveur de la situation réelle (ne jamais faire confiance au client)
        full_overview = compute_dues_overview(conn, year_row, page=1, per_page=10000)
        by_id = {int(r["id"]): r for r in full_overview["rows"]}
        treasurer_phone = (get_settings_map(conn).get("whatsapp_tg") or "").strip()
        clean_note = " ".join((custom_note or "").split())[:180]

        queued = 0
        skipped_today = 0
        skipped_ineligible = 0
        skipped_no_phone = 0

        for mid in unique_ids:
            m = by_id.get(mid)
            if not m:
                continue
            ok, reason = enqueue_dues_reminder(
                conn,
                year_id=int(year_row["id"]),
                year_label=str(year_row["label"]),
                member_id=mid,
                full_name=str(m.get("full_name") or ""),
                member_code=str(m.get("member_code") or ""),
                whatsapp=str(m.get("whatsapp") or ""),
                dues_status=str(m.get("dues_status") or ""),
                remaining_cents=int(m.get("remaining_cents") or 0),
                expected_cents=int(m.get("expected_cents") or 0),
                paid_cents=int(m.get("paid_cents") or 0),
                custom_note=clean_note,
                treasurer_phone=treasurer_phone,
            )
            if ok:
                queued += 1
            elif reason == "duplicate_today":
                skipped_today += 1
            elif reason == "invalid_phone":
                skipped_no_phone += 1
            else:
                skipped_ineligible += 1

        if queued > 0:
            log_finance_audit(
                conn,
                actor=actor,
                action="dues_reminders_queued",
                target_type="finance_year",
                target_id=int(year_row["id"]),
                details={
                    "queued": queued,
                    "skipped_today": skipped_today,
                    "skipped_ineligible": skipped_ineligible,
                    "custom_note": clean_note,
                },
                ip_address=get_client_ip(request),
            )

    if queued > 0:
        parts = [f"{queued} rappel(s) WhatsApp mis en file d'attente (envoi progressif)."]
        if skipped_today:
            parts.append(f"{skipped_today} déjà relancé(s) aujourd'hui ignoré(s).")
        if skipped_ineligible:
            parts.append(f"{skipped_ineligible} déjà payé(s) ou dispensé(s) ignoré(s).")
        if not config.WA_ENABLED:
            parts.append("La passerelle WhatsApp est actuellement en pause (WA_ENABLED=false).")
        flash(request, " ".join(parts), "success")
    elif skipped_today > 0:
        flash(
            request,
            "Les membres sélectionnés ont déjà reçu un rappel aujourd'hui (1 rappel max par jour).",
            "warning",
        )
    elif skipped_ineligible > 0:
        flash(
            request,
            "Aucun rappel envoyé : les membres cochés sont déjà payés ou dispensés.",
            "warning",
        )
    else:
        flash(request, "Aucun numéro WhatsApp valide trouvé pour les membres cochés.", "warning")

    return RedirectResponse(redirect_url, status_code=303)


@router.post("/cotisations/pay")
async def finance_cotisations_pay(
    request: Request,
    csrf_token: str = Form(...),
    year_id: int = Form(...),
    member_id: int = Form(...),
    amount_dh: str = Form(...),
    payment_method: str = Form("especes"),
    entry_date: str = Form(""),
    notes: str = Form(""),
    receipt: UploadFile | None = File(default=None),
):
    clean_date = entry_date.strip() or date.today().isoformat()
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        year_row = get_finance_year(conn, year_id)
    if not year_row:
        flash(request, "Exercice introuvable.", "error")
        return RedirectResponse("/tresorerie", status_code=303)

    receipt_filename = ""
    receipt_sha256 = ""
    receipt_mime = ""
    saved_abs_path: Path | None = None

    try:
        amount_cents = parse_dh_to_cents(amount_dh, allow_zero=False, field_label="Le montant versé")
        if receipt is not None and (receipt.filename or "").strip():
            raw = await read_upload_limited(
                receipt,
                MAX_RECEIPT_BYTES,
                "Justificatif trop lourd (maximum 10 Mo).",
            )
            if raw:
                receipt_filename, receipt_sha256, receipt_mime, saved_abs_path = await asyncio.to_thread(
                    save_finance_receipt_bytes,
                    raw,
                    receipt.filename or "justificatif",
                    str(year_row["label"]),
                )

        with db_session() as conn:
            res = record_dues_payment(
                conn,
                year_id=int(year_row["id"]),
                member_id=member_id,
                amount_cents=amount_cents,
                payment_method=payment_method,
                entry_date=clean_date,
                notes=notes,
                receipt_filename=receipt_filename,
                receipt_sha256=receipt_sha256,
                receipt_mime=receipt_mime,
                actor=actor,
                ip_address=get_client_ip(request),
            )
    except ValueError as exc:
        if saved_abs_path is not None:
            saved_abs_path.unlink(missing_ok=True)
        flash(request, str(exc), "error")
        return RedirectResponse(f"/tresorerie{_year_qs(year_row['id'])}", status_code=303)
    except Exception:
        if saved_abs_path is not None:
            saved_abs_path.unlink(missing_ok=True)
        raise

    flash(
        request,
        f"Cotisation encaissée ({format_dh(amount_cents)}) — Reçu {res['receipt_number']} généré.",
        "success",
    )
    return RedirectResponse(f"/tresorerie/recus/{res['receipt_number']}", status_code=303)


@router.post("/cotisations/exempt")
def finance_cotisations_exempt(
    request: Request,
    csrf_token: str = Form(...),
    year_id: int = Form(...),
    member_id: int = Form(...),
    reason: str = Form(...),
):
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        try:
            record_dues_exemption(
                conn,
                year_id=year_id,
                member_id=member_id,
                reason=reason,
                actor=actor,
                ip_address=get_client_ip(request),
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse(f"/tresorerie{_year_qs(year_id)}", status_code=303)

    flash(request, "Dispense enregistrée.", "success")
    return RedirectResponse(f"/tresorerie{_year_qs(year_id)}", status_code=303)


@router.post("/cotisations/reverse")
def finance_cotisations_reverse(
    request: Request,
    csrf_token: str = Form(...),
    year_id: int = Form(...),
    event_id: int = Form(...),
    reason: str = Form(...),
):
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        try:
            reverse_dues_event(
                conn,
                event_id=event_id,
                reason=reason,
                actor=actor,
                ip_address=get_client_ip(request),
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse(f"/tresorerie{_year_qs(year_id)}", status_code=303)

    flash(request, "Cotisation annulée.", "success")
    return RedirectResponse(f"/tresorerie{_year_qs(year_id)}", status_code=303)


@router.post("/cotisations/tarifs")
def finance_cotisations_tarifs(
    request: Request,
    csrf_token: str = Form(...),
    year_id: int = Form(...),
    etudiant_dh: str = Form("0"),
    stagiaire_dh: str = Form("0"),
    travailleur_dh: str = Form("0"),
    autre_dh: str = Form("0"),
    reason: str = Form(""),
):
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        try:
            update_year_dues_tariffs(
                conn,
                year_id=year_id,
                etudiant_cents=parse_dh_to_cents(etudiant_dh, allow_zero=True, field_label="Tarif Étudiant"),
                stagiaire_cents=parse_dh_to_cents(stagiaire_dh, allow_zero=True, field_label="Tarif Stagiaire"),
                travailleur_cents=parse_dh_to_cents(travailleur_dh, allow_zero=True, field_label="Tarif Travailleur"),
                autre_cents=parse_dh_to_cents(autre_dh, allow_zero=True, field_label="Tarif Autre"),
                reason=reason,
                actor=actor,
                ip_address=get_client_ip(request),
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse(f"/tresorerie{_year_qs(year_id)}", status_code=303)

    flash(request, "Tarifs des cotisations mis à jour.", "success")
    return RedirectResponse(f"/tresorerie{_year_qs(year_id)}", status_code=303)


@router.get("/recus/{receipt_number}")
def finance_receipt_view(request: Request, receipt_number: str):
    with db_session() as conn:
        actor, redir = _require_viewer_redirect(request, conn)
        if redir:
            return redir
        receipt = get_dues_receipt_details(conn, receipt_number)
    if not receipt:
        raise HTTPException(status_code=404, detail="Reçu de cotisation introuvable.")

    return _render_finance(
        request,
        "tresorerie/recu.html",
        {"receipt": receipt},
        actor=actor,
        active_nav="cotisations",
        page_title=f"Reçu {receipt['receipt_number']} — Trésorerie ANEM Rabat",
    )


# ---------------------------------------------------------------------------
# Exercices & Budgets prévisionnels (/tresorerie/budgets)
# ---------------------------------------------------------------------------

@router.get("/budgets")
def finance_budgets(request: Request, year_id: int | None = Query(default=None)):
    with db_session() as conn:
        actor, redir = _require_viewer_redirect(request, conn)
        if redir:
            return redir
        years, active_year = _select_year(conn, year_id)
        all_categories = list_finance_categories(conn, include_inactive=True)
        active_categories = [c for c in all_categories if int(c["is_active"]) == 1]
        suggested_opening_cents, prev_year_label = get_suggested_opening_balance(conn)

    today = date.today()
    default_start = f"{today.year}-09-01"
    default_end = f"{today.year + 1}-08-31"
    default_label = f"{today.year}-{today.year + 1}"

    return _render_finance(
        request,
        "tresorerie/budgets.html",
        {
            "years": years,
            "active_year": active_year,
            "categories": active_categories,
            "income_categories": [c for c in all_categories if c["kind"] == "income"],
            "expense_categories": [c for c in all_categories if c["kind"] == "expense"],
            "suggested_opening_cents": suggested_opening_cents,
            "prev_year_label": prev_year_label,
            "default_label": default_label,
            "default_start": default_start,
            "default_end": default_end,
        },
        actor=actor,
        active_nav="budgets",
        page_title="Réglages & Catégories — Trésorerie ANEM Rabat",
    )


@router.post("/budgets/create_year")
def finance_budgets_create_year(
    request: Request,
    csrf_token: str = Form(...),
    label: str = Form(...),
    start_date: str = Form(...),
    end_date: str = Form(...),
    opening_balance_dh: str = Form("0"),
    dues_etudiant_dh: str = Form("0"),
    dues_stagiaire_dh: str = Form("0"),
    dues_travailleur_dh: str = Form("0"),
    dues_autre_dh: str = Form("0"),
    set_current: str = Form("1"),
):
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        try:
            year_id = create_finance_year(
                conn,
                label=label,
                start_date=start_date,
                end_date=end_date,
                opening_balance_cents=parse_dh_to_cents(
                    opening_balance_dh, allow_zero=True, allow_negative=True, field_label="Solde d'ouverture"
                ),
                default_dues_etudiant_cents=parse_dh_to_cents(
                    dues_etudiant_dh, allow_zero=True, field_label="Cotisation Étudiant"
                ),
                default_dues_stagiaire_cents=parse_dh_to_cents(
                    dues_stagiaire_dh, allow_zero=True, field_label="Cotisation Stagiaire"
                ),
                default_dues_travailleur_cents=parse_dh_to_cents(
                    dues_travailleur_dh, allow_zero=True, field_label="Cotisation Travailleur"
                ),
                default_dues_autre_cents=parse_dh_to_cents(
                    dues_autre_dh, allow_zero=True, field_label="Cotisation Autre"
                ),
                set_current=set_current in ("1", "true", "on"),
                actor=actor,
                ip_address=get_client_ip(request),
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse("/tresorerie/budgets", status_code=303)

    flash(request, f"Année « {label.strip()} » créée.", "success")
    return RedirectResponse(f"/tresorerie/budgets?year_id={year_id}", status_code=303)


@router.post("/budgets/update_year")
def finance_budgets_update_year(
    request: Request,
    csrf_token: str = Form(...),
    year_id: int = Form(...),
    label: str = Form(...),
    start_date: str = Form(...),
    end_date: str = Form(...),
    opening_balance_dh: str = Form("0"),
    reason: str = Form(""),
):
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        try:
            update_finance_year(
                conn,
                year_id=year_id,
                label=label,
                start_date=start_date,
                end_date=end_date,
                opening_balance_cents=parse_dh_to_cents(
                    opening_balance_dh, allow_zero=True, allow_negative=True, field_label="Argent au départ"
                ),
                reason=reason,
                actor=actor,
                ip_address=get_client_ip(request),
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse(f"/tresorerie/budgets{_year_qs(year_id)}", status_code=303)

    flash(request, f"Réglages de l'année « {label.strip()} » mis à jour.", "success")
    return RedirectResponse(f"/tresorerie/budgets{_year_qs(year_id)}", status_code=303)


@router.post("/budgets/categories/create")
def finance_category_create(
    request: Request,
    csrf_token: str = Form(...),
    kind: str = Form(...),
    name: str = Form(...),
    year_id: int | None = Form(default=None),
):
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        try:
            create_finance_category(
                conn,
                name=name,
                kind=kind,
                actor=actor,
                ip_address=get_client_ip(request),
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse(f"/tresorerie/budgets{_year_qs(year_id)}#categories", status_code=303)

    flash(request, f"Catégorie « {name.strip()} » ajoutée.", "success")
    return RedirectResponse(f"/tresorerie/budgets{_year_qs(year_id)}#categories", status_code=303)


@router.post("/budgets/categories/{category_id}/rename")
def finance_category_rename(
    request: Request,
    category_id: int,
    csrf_token: str = Form(...),
    new_name: str = Form(...),
    year_id: int | None = Form(default=None),
):
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        try:
            res = rename_finance_category(
                conn,
                category_id=category_id,
                new_name=new_name,
                actor=actor,
                ip_address=get_client_ip(request),
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse(f"/tresorerie/budgets{_year_qs(year_id)}#categories", status_code=303)

    flash(request, f"Catégorie renommée en « {res['name']} ».", "success")
    return RedirectResponse(f"/tresorerie/budgets{_year_qs(year_id)}#categories", status_code=303)


@router.post("/budgets/categories/{category_id}/toggle")
def finance_category_toggle(
    request: Request,
    category_id: int,
    csrf_token: str = Form(...),
    is_active: str = Form(...),
    year_id: int | None = Form(default=None),
):
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        enable = is_active.strip() in ("1", "true", "on")
        try:
            res = toggle_finance_category_active(
                conn,
                category_id=category_id,
                is_active=enable,
                actor=actor,
                ip_address=get_client_ip(request),
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse(f"/tresorerie/budgets{_year_qs(year_id)}#categories", status_code=303)

    lbl = "réaffichée" if enable else "masquée"
    flash(request, f"Catégorie « {res['name']} » {lbl}.", "success")
    return RedirectResponse(f"/tresorerie/budgets{_year_qs(year_id)}#categories", status_code=303)


@router.post("/budgets/set_current")
def finance_budgets_set_current(
    request: Request,
    csrf_token: str = Form(...),
    year_id: int = Form(...),
):
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        try:
            row = set_current_finance_year(
                conn, year_id=year_id, actor=actor, ip_address=get_client_ip(request)
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse("/tresorerie/budgets", status_code=303)

    flash(request, f"Exercice « {row['label']} » défini comme exercice courant.", "success")
    return RedirectResponse(f"/tresorerie/budgets?year_id={year_id}", status_code=303)


@router.post("/budgets/update_budget")
def finance_budgets_update(
    request: Request,
    csrf_token: str = Form(...),
    year_id: int = Form(...),
    category_id: int = Form(...),
    planned_dh: str = Form(...),
    reason: str = Form(""),
):
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        try:
            planned_cents = parse_dh_to_cents(planned_dh, allow_zero=True, field_label="Budget prévisionnel")
            upsert_finance_budget(
                conn,
                year_id=year_id,
                category_id=category_id,
                planned_cents=planned_cents,
                reason=reason,
                actor=actor,
                ip_address=get_client_ip(request),
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse(f"/tresorerie/budgets{_year_qs(year_id)}", status_code=303)

    flash(request, "Objectif de budget enregistré.", "success")
    return RedirectResponse(f"/tresorerie/budgets{_year_qs(year_id)}", status_code=303)


@router.post("/budgets/close_year")
def finance_budgets_close_year(
    request: Request,
    csrf_token: str = Form(...),
    year_id: int = Form(...),
    confirm_text: str = Form(""),
):
    with db_session() as conn:
        actor = _require_writer(request, conn)
        _check_csrf(request, csrf_token)
        year_row = get_finance_year(conn, year_id)
        if not year_row:
            flash(request, "Année introuvable.", "error")
            return RedirectResponse("/tresorerie/budgets", status_code=303)

        expected_phrase = f"CLOTURER {year_row['label']}".upper()
        typed_norm = " ".join((confirm_text or "").strip().upper().replace("Ô", "O").split())
        if typed_norm != expected_phrase:
            flash(
                request,
                f"Clôture annulée : recopiez exactement « {expected_phrase} » pour confirmer.",
                "error",
            )
            return RedirectResponse(f"/tresorerie/budgets{_year_qs(year_id)}", status_code=303)

        try:
            totals = close_finance_year(
                conn, year_id=year_id, actor=actor, ip_address=get_client_ip(request)
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse(f"/tresorerie/budgets{_year_qs(year_id)}", status_code=303)

    flash(
        request,
        f"Année clôturée. Argent final en caisse : {format_dh(totals['closing_balance_cents'])}.",
        "success",
    )
    return RedirectResponse(f"/tresorerie/budgets{_year_qs(year_id)}", status_code=303)


# ---------------------------------------------------------------------------
# Bilan annuel imprimable & Exports (.xlsx / .csv)
# ---------------------------------------------------------------------------

@router.get("/bilan")
def finance_bilan(
    request: Request,
    year_id: int | None = Query(default=None),
    show_annex: str = Query(default="0"),
):
    with db_session() as conn:
        actor, redir = _require_viewer_redirect(request, conn)
        if redir:
            return redir
        years, active_year = _select_year(conn, year_id)
        report = build_annual_report(conn, active_year) if active_year else None
        last_integrity = get_last_integrity_check(conn)

    return _render_finance(
        request,
        "tresorerie/bilan.html",
        {
            "years": years,
            "active_year": active_year,
            "report": report,
            "last_integrity": last_integrity,
            "show_annex": show_annex in ("1", "true", "oui"),
        },
        actor=actor,
        active_nav="bilan",
        page_title="Bilan annuel — Trésorerie ANEM Rabat",
    )


@router.get("/bilan/export.xlsx")
def finance_bilan_export_xlsx(request: Request, year_id: int | None = Query(default=None)):
    with db_session() as conn:
        actor, redir = _require_viewer_redirect(request, conn)
        if redir:
            return redir
        _, active_year = _select_year(conn, year_id)
        if not active_year:
            raise HTTPException(status_code=404, detail="Aucun exercice financier disponible.")
        report = build_annual_report(conn, active_year)
        ledger_rows = list_year_ledger_all(conn, int(active_year["id"]))
        log_finance_audit(
            conn,
            actor=actor,
            action="export_xlsx",
            target_type="finance_year",
            target_id=active_year["id"],
            details={"year_label": active_year["label"], "entries_count": len(ledger_rows)},
            ip_address=get_client_ip(request),
        )

    payload = export_bilan_xlsx(report, ledger_rows)
    safe_lbl = "".join(c if c.isalnum() or c in "-_" else "-" for c in str(active_year["label"]))
    filename = f"bilan-anem-rabat-{safe_lbl}.xlsx"
    return Response(
        content=payload,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/bilan/export.csv")
def finance_bilan_export_csv(request: Request, year_id: int | None = Query(default=None)):
    with db_session() as conn:
        actor, redir = _require_viewer_redirect(request, conn)
        if redir:
            return redir
        _, active_year = _select_year(conn, year_id)
        if not active_year:
            raise HTTPException(status_code=404, detail="Aucun exercice financier disponible.")
        report = build_annual_report(conn, active_year)
        ledger_rows = list_year_ledger_all(conn, int(active_year["id"]))
        log_finance_audit(
            conn,
            actor=actor,
            action="export_csv",
            target_type="finance_year",
            target_id=active_year["id"],
            details={"year_label": active_year["label"], "entries_count": len(ledger_rows)},
            ip_address=get_client_ip(request),
        )

    payload = export_bilan_csv(report, ledger_rows)
    safe_lbl = "".join(c if c.isalnum() or c in "-_" else "-" for c in str(active_year["label"]))
    filename = f"bilan-anem-rabat-{safe_lbl}.csv"
    return Response(
        content=payload,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ---------------------------------------------------------------------------
# Intégrité cryptographique SHA-256 & Journal d'audit (/tresorerie/integrite)
# ---------------------------------------------------------------------------

@router.get("/integrite")
def finance_integrity_page(
    request: Request,
    year_id: int | None = Query(default=None),
    action: str = Query(default=""),
    q: str = Query(default=""),
    page: str = Query(default="1"),
):
    page_num = parse_page(page)
    clean_action = action if action in IMPORTANT_AUDIT_ACTIONS else ""
    with db_session() as conn:
        actor, redir = _require_viewer_redirect(request, conn)
        if redir:
            return redir
        years, active_year = _select_year(conn, year_id)
        integrity = get_cached_integrity(conn)
        last_check = get_last_integrity_check(conn)
        audit_rows, pagination = list_audit_log_paginated(
            conn,
            action=clean_action,
            q=q,
            only_important=True,
            page=page_num,
            per_page=25,
        )

    visible_action_labels = {k: v for k, v in AUDIT_ACTION_LABELS.items() if k in IMPORTANT_AUDIT_ACTIONS}

    return _render_finance(
        request,
        "tresorerie/integrite.html",
        {
            "years": years,
            "active_year": active_year,
            "integrity": integrity,
            "last_check": last_check,
            "audit_rows": audit_rows,
            "pagination": pagination,
            "action_labels": visible_action_labels,
            "filters": {"action": clean_action, "q": q.strip()},
            "page_url": lambda p: _page_url(
                "/tresorerie/integrite",
                p,
                year_id=active_year["id"] if active_year else None,
                action=clean_action,
                q=q.strip(),
            ),
        },
        actor=actor,
        active_nav="integrite",
        page_title="Historique & Contrôle — Trésorerie ANEM Rabat",
    )


@router.post("/integrite/verify")
def finance_integrity_verify(request: Request, csrf_token: str = Form(...)):
    with db_session() as conn:
        actor = _resolve_finance_actor(request, conn)
        if actor is None:
            raise HTTPException(status_code=403, detail="Connexion requise.")
        _check_csrf(request, csrf_token)
        invalidate_integrity_cache()
        res = verify_finance_integrity(
            conn,
            actor=actor,
            ip_address=get_client_ip(request),
            record_audit=True,
        )

    if res["ok"]:
        flash(
            request,
            f"Tout est en ordre : {res['ledger']['count']} opération(s), "
            f"{res['dues']['count']} cotisation(s) et {res['receipts']['count']} justificatif(s) vérifiés.",
            "success",
        )
    else:
        flash(
            request,
            "Attention : une anomalie a été détectée dans les comptes ou un justificatif. Voir le détail ci-dessous.",
            "error",
        )
    return RedirectResponse("/tresorerie/integrite", status_code=303)
