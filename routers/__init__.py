"""Utilitaires partagés pour les routeurs Jinja2 (flash messages, contexte global, auth)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from config import (
    HTTPS_ONLY,
    SITE_URL,
    TEMPLATES_DIR,
    build_whatsapp_url,
    ensure_csrf_token,
    format_whatsapp_display,
)
from database import db_session
from finance import cents_to_input, format_dh
from models import get_settings_map

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.auto_reload = not HTTPS_ONLY
templates.env.globals["wa_url"] = build_whatsapp_url
templates.env.globals["wa_display"] = format_whatsapp_display
templates.env.globals["now_year"] = lambda: datetime.now().year
templates.env.globals["format_dh"] = format_dh
templates.env.globals["cents_to_input"] = cents_to_input


def flash(request: Request, message: str, category: str = "success") -> None:
    """Enregistre un message flash dans la session."""
    messages = request.session.get("_flashes", [])
    messages.append({"message": message, "category": category})
    request.session["_flashes"] = messages


def pop_flashes(request: Request) -> list[dict[str, str]]:
    """Lit et vide les messages flash de la session."""
    return request.session.pop("_flashes", [])


def push_manage_notice(
    request: Request,
    *,
    module: str,
    ad_id: int,
    title: str,
    manage_url: str,
) -> None:
    """Enregistre temporairement le lien secret de retrait en session (affiché 1 seule fois)."""
    labels = {"logement": "Logement", "colis": "Colis & Kilos", "services": "Service"}
    request.session["_manage_notice"] = {
        "module": module,
        "module_label": labels.get(module, module),
        "id": int(ad_id),
        "title": title.strip()[:120],
        "url": manage_url,
    }


def pop_manage_notice(request: Request) -> dict[str, Any] | None:
    """Lit et consomme le lien secret post-publication."""
    return request.session.pop("_manage_notice", None)


def parse_page(raw: str | int | None) -> int:
    """Parse un numéro de page de manière sûre (retombe proprement sur 1 si invalide)."""
    try:
        val = int(str(raw or "1").strip())
        return max(1, min(val, 10_000))
    except (ValueError, TypeError):
        return 1


def get_client_ip(request: Request) -> str:
    """Récupère la vraie IP cliente (priorité CF-Connecting-IP derrière Cloudflare Tunnel/proxy local)."""
    direct_host = request.client.host if request.client and request.client.host else ""
    if direct_host in ("127.0.0.1", "::1"):
        cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
        if cf_ip:
            return cf_ip[:64]
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip:
            return real_ip[:64]
        forwarded = (request.headers.get("x-forwarded-for") or "").strip()
        if forwarded:
            first_ip = forwarded.split(",", 1)[0].strip()
            if first_ip:
                return first_ip[:64]
    return direct_host[:64] if direct_host else "unknown"


def render_page(
    request: Request,
    template_name: str,
    context: dict[str, Any] | None = None,
    *,
    active_nav: str = "",
    page_title: str = "",
    page_description: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    """Rend un template Jinja2 avec le contexte global ANEM Rabat (settings, OG, flashes)."""
    ctx: dict[str, Any] = dict(context or {})
    if "settings" not in ctx:
        with db_session() as conn:
            ctx["settings"] = get_settings_map(conn)

    settings = ctx["settings"]
    base_url = SITE_URL if SITE_URL and "localhost" not in SITE_URL else str(request.base_url).rstrip("/")
    ctx.setdefault("active_nav", active_nav)
    ctx.setdefault("page_title", page_title or settings.get("org_name", "ANEM Rabat"))
    ctx.setdefault(
        "page_description",
        page_description
        or "Portail des étudiants nigériens à Rabat : guide du nouvel arrivant, pièces carte de séjour, logement, colis, agenda et bureau ANEM Rabat.",
    )
    ctx.setdefault("canonical_url", f"{base_url}{request.url.path}")
    ctx.setdefault("og_image_url", f"{base_url}/static/uploads/brand/og-anem-rabat.jpg")
    ctx.setdefault("flashes", pop_flashes(request))
    ctx.setdefault("manage_notice", pop_manage_notice(request))
    ctx.setdefault("csrf_token", ensure_csrf_token(request.session))
    ctx.setdefault("is_admin", bool(request.session.get("admin_user")))
    return templates.TemplateResponse(request, template_name, ctx, status_code=status_code)
