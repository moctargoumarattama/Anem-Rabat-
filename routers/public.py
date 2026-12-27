"""Routes publiques de l'application ANEM Rabat (pagination serveur, zéro compte requis)."""

from __future__ import annotations

import asyncio
from datetime import date
import html as html_lib
import random
import re
import secrets
import threading
import time
from typing import List
from urllib.parse import quote, urlencode
import urllib.request

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from config import SITE_URL, STATIC_DIR, UPLOADS_DIR, build_whatsapp_url, normalize_whatsapp
from ai_search import invalidate_search_cache, search_site_with_ai
from database import db_session
from finance import (
    build_annual_report,
    get_finance_year,
    is_public_transparency_enabled,
    list_finance_years,
)
from media import delete_upload_file, save_uploaded_image, save_uploaded_video
from models import (
    AD_TOKEN_MAX_FAILS,
    AD_TOKEN_WINDOW_MINUTES,
    MEMBER_HOUSING_TYPES,
    MEMBER_PROFILE_STATUSES,
    SERVICE_CATEGORIES,
    TRAVEL_AD_TYPES,
    add_housing_media,
    build_ics_payload,
    check_and_record_submission,
    clear_security_failures,
    create_ad_report,
    create_community_service,
    create_housing_listing,
    create_travel_ad,
    delete_ad_with_token,
    generate_manage_token,
    get_active_housing_by_id,
    get_active_mandate_summary,
    get_active_service_by_id,
    get_active_travel_ad_by_id,
    get_ad_for_manage,
    get_checklist_data,
    get_event_by_id,
    get_lock_remaining_seconds,
    get_settings_map,
    is_auto_publish_enabled,
    list_active_housing_paginated,
    list_active_services_paginated,
    list_active_travel_ads_paginated,
    list_events_paginated,
    list_gallery_albums_filter,
    list_gallery_media_paginated,
    list_gallery_years,
    get_member_code,
    list_mandates_with_members,
    record_security_failure,
    register_member_to_event,
    register_recensement_member,
    serialize_housing_for_viewer,
    upsert_member,
)
from routers import flash, get_client_ip, parse_page, push_manage_notice, render_page
from whatsapp_outbox import enqueue_recensement_confirmation

router = APIRouter()


def _public_base_url(request: Request) -> str:
    return SITE_URL if SITE_URL and "localhost" not in SITE_URL else str(request.base_url).rstrip("/")


def _page_url(base_path: str, page: int, **extra_params) -> str:
    params = {k: v for k, v in extra_params.items() if v is not None and v != ""}
    params["page"] = page
    return f"{base_path}?{urlencode(params)}"


@router.get("/favicon.ico", include_in_schema=False)
def favicon():
    ico = UPLOADS_DIR / "brand" / "favicon.ico"
    if ico.is_file():
        return FileResponse(ico, media_type="image/x-icon")
    raise HTTPException(status_code=404)


@router.get("/health", include_in_schema=False)
def health():
    return {"status": "ok"}


@router.get("/api/recherche", include_in_schema=False)
def api_smart_search(request: Request, q: str = Query(default="", max_length=160)):
    client_ip = get_client_ip(request)
    with db_session() as conn:
        data = search_site_with_ai(conn, q, client_ip=client_ip)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@router.get("/manifest.webmanifest", include_in_schema=False)
def web_manifest():
    with db_session() as conn:
        settings = get_settings_map(conn)
    org_name = settings.get("org_name") or "ANEM Rabat"
    manifest = {
        "name": f"{org_name} — Communauté Étudiante",
        "short_name": org_name,
        "description": "Guide du nouvel arrivant, pièces carte de séjour, logement et agenda ANEM Rabat.",
        "start_url": "/?source=pwa",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait-primary",
        "background_color": "#0F4C3A",
        "theme_color": "#0F4C3A",
        "lang": "fr",
        "categories": ["education", "lifestyle", "social"],
        "icons": [
            {
                "src": "/static/uploads/brand/icon-192.png?v=2",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": "/static/uploads/brand/icon-512.png?v=2",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": "/static/uploads/brand/icon-maskable-512.png?v=2",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
        "shortcuts": [
            {
                "name": "Carte de séjour",
                "short_name": "Carte séjour",
                "url": "/carte-sejour",
                "icons": [{"src": "/static/uploads/brand/icon-192.png?v=2", "sizes": "192x192", "type": "image/png"}],
            },
            {
                "name": "Logement & Colocation",
                "short_name": "Logement",
                "url": "/logement",
                "icons": [{"src": "/static/uploads/brand/icon-192.png?v=2", "sizes": "192x192", "type": "image/png"}],
            },
            {
                "name": "Événements",
                "short_name": "Agenda",
                "url": "/evenements",
                "icons": [{"src": "/static/uploads/brand/icon-192.png?v=2", "sizes": "192x192", "type": "image/png"}],
            },
            {
                "name": "Guide Nouvel Arrivant",
                "short_name": "Guide",
                "url": "/guide",
                "icons": [{"src": "/static/uploads/brand/icon-192.png?v=2", "sizes": "192x192", "type": "image/png"}],
            },
        ],
    }
    return JSONResponse(
        content=manifest,
        media_type="application/manifest+json; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.get("/sw.js", include_in_schema=False)
def service_worker():
    sw_path = STATIC_DIR / "sw.js"
    if not sw_path.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(
        sw_path,
        media_type="application/javascript; charset=utf-8",
        headers={
            "Cache-Control": "no-cache",
            "Service-Worker-Allowed": "/",
        },
    )


@router.get("/offline", include_in_schema=False)
def offline_page(request: Request):
    return render_page(
        request,
        "offline.html",
        page_title="Sans Internet — ANEM Rabat",
    )


@router.get("/robots.txt", include_in_schema=False)
def robots_txt(request: Request):
    base = _public_base_url(request)
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        "Disallow: /tresorerie\n"
        "Disallow: /annonce/\n"
        "Disallow: /api/\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )
    return Response(content=body, media_type="text/plain; charset=utf-8")


@router.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml(request: Request):
    base = _public_base_url(request)
    paths = [
        ("/", "1.0", "weekly"),
        ("/guide", "0.9", "monthly"),
        ("/carte-sejour", "0.9", "monthly"),
        ("/logement", "0.9", "daily"),
        ("/colis", "0.9", "daily"),
        ("/services", "0.9", "weekly"),
        ("/evenements", "0.9", "weekly"),
        ("/galerie", "0.8", "weekly"),
        ("/bureau", "0.8", "monthly"),
        ("/contact", "0.8", "monthly"),
    ]
    urls = "".join(
        f"<url><loc>{base}{p}</loc><changefreq>{freq}</changefreq><priority>{prio}</priority></url>"
        for p, prio, freq in paths
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{urls}</urlset>"
    )
    return Response(content=xml, media_type="application/xml; charset=utf-8")


@router.get("/")
def home(request: Request):
    with db_session() as conn:
        settings = get_settings_map(conn)
        upcoming_events, _, upcoming_total, _ = list_events_paginated(conn, tab="upcoming", page=1, per_page=1)
        housing_preview, housing_pag = list_active_housing_paginated(conn, page=1, per_page=4)
        active_mandate = get_active_mandate_summary(conn)
        photo_rows = conn.execute(
            """
            SELECT m.file_path, m.caption, m.width, m.height, a.title AS album_title, a.year AS album_year
            FROM gallery_media m
            JOIN gallery_albums a ON a.id = m.album_id
            WHERE m.media_type = 'image'
            ORDER BY a.year DESC, m.id ASC
            LIMIT 4
            """
        ).fetchall()
        community_photos = [dict(r) for r in photo_rows]
        members_count = int(conn.execute("SELECT COUNT(*) FROM members").fetchone()[0])

    return render_page(
        request,
        "index.html",
        {
            "settings": settings,
            "upcoming_events": upcoming_events,
            "housing_preview": housing_preview,
            "housing_viewer_data": serialize_housing_for_viewer(housing_preview),
            "community_photos": community_photos,
            "active_mandate": active_mandate,
            "stats": {
                "upcoming_events": upcoming_total,
                "housing_active": housing_pag["total"],
                "members_count": members_count,
            },
        },
        active_nav="accueil",
        page_title="ANEM Rabat — Communauté Étudiante Nigérienne au Maroc",
    )


@router.get("/guide")
def guide_page(request: Request):
    with db_session() as conn:
        settings = get_settings_map(conn)
    return render_page(
        request,
        "guide.html",
        {"settings": settings},
        active_nav="guide",
        page_title="Guide du nouvel arrivant à Rabat — ANEM Rabat",
        page_description="Numéros d'urgence, Ambassade du Niger, carte SIM, banque étudiante, tramway Rabat-Salé et quartiers étudiants.",
    )


@router.get("/carte-sejour")
def carte_sejour_page(request: Request):
    with db_session() as conn:
        settings = get_settings_map(conn)
        checklist = get_checklist_data(conn)
    return render_page(
        request,
        "carte_sejour.html",
        {
            "settings": settings,
            "checklist": checklist,
        },
        active_nav="carte_sejour",
        page_title="Pièces Carte de Séjour — ANEM Rabat",
        page_description="Préparez votre dossier de carte de séjour étudiant au Maroc (Privé ou Public/Boursier, 1ère demande 100 DH ou renouvellement 300 DH).",
    )


@router.get("/logement")
def logement_page(
    request: Request,
    id: str = Query(default=""),
    q: str = Query(default=""),
    district: str = Query(default=""),
    housing_type: str = Query(default=""),
    max_price: str = Query(default=""),
    public_cible: str = Query(default=""),
    bail_only: str = Query(default=""),
    sort: str = Query(default="recent"),
    page: str = Query(default="1"),
):
    page_num = parse_page(page)
    shared_id = int(id.strip()) if id.strip().isdigit() else None
    clean_q = q.strip()[:100]
    parsed_max_price: int | None = None
    if max_price.strip().isdigit():
        val = int(max_price.strip())
        if val > 0:
            parsed_max_price = val
    is_bail_only = bail_only.strip() in ("1", "true", "on")
    clean_cible = public_cible.strip() if public_cible.strip() in ("Mixte", "Filles", "Garçons") else ""
    clean_sort = "price_asc" if sort == "price_asc" else "recent"

    shared_item = None
    with db_session() as conn:
        settings = get_settings_map(conn)
        listings, pagination = list_active_housing_paginated(
            conn,
            q=clean_q,
            district=district,
            housing_type=housing_type,
            max_price=parsed_max_price,
            public_cible=clean_cible,
            bail_only=is_bail_only,
            sort=clean_sort,
            page=page_num,
            per_page=8,
        )
        if shared_id is not None:
            shared_item = get_active_housing_by_id(conn, shared_id)
            if shared_item and not any(int(x["id"]) == shared_id for x in listings):
                listings = [shared_item, *listings]
        auto_publish = is_auto_publish_enabled(conn)

    has_active_filters = bool(
        clean_q or district or housing_type or parsed_max_price or clean_cible or is_bail_only or clean_sort != "recent"
    )

    page_title = "Logement & Colocation à Rabat — ANEM Rabat"
    page_description = "Annonces de colocation, chambres et studios partagées par la communauté étudiante à Rabat."
    extra_og: dict[str, str] = {}
    if shared_item:
        base_url = _public_base_url(request)
        page_title = f"{shared_item['title']} — {shared_item['price_formatted']} DH/mois ({shared_item['district']}) · ANEM Rabat"
        page_description = (shared_item.get("description") or page_description)[:180]
        extra_og["canonical_url"] = f"{base_url}/logement?id={shared_item['id']}"
        media_list = shared_item.get("media") or []
        first_img = next((m["file_path"] for m in media_list if m.get("media_type") == "image" and m.get("file_path")), "")
        if not first_img:
            first_img = next((m["poster_path"] for m in media_list if m.get("poster_path")), "")
        if first_img and first_img.startswith("/"):
            extra_og["og_image_url"] = f"{base_url}{first_img}"

    return render_page(
        request,
        "logement.html",
        {
            "settings": settings,
            "listings": listings,
            "housing_viewer_data": serialize_housing_for_viewer(listings),
            "q": clean_q,
            "sort": clean_sort,
            "auto_publish": auto_publish,
            "has_active_filters": has_active_filters,
            "pagination": pagination,
            "page_url": lambda p: _page_url(
                "/logement",
                p,
                q=clean_q,
                district=district,
                housing_type=housing_type,
                max_price=str(parsed_max_price) if parsed_max_price else "",
                public_cible=clean_cible,
                bail_only="1" if is_bail_only else "",
                sort=clean_sort if clean_sort != "recent" else "",
            ),
            **extra_og,
        },
        active_nav="logement",
        page_title=page_title,
        page_description=page_description,
    )


@router.post("/logement")
async def submit_housing(
    request: Request,
    title: str = Form(...),
    district: str = Form(...),
    price_dh: str = Form("0"),
    housing_type: str = Form(...),
    description: str = Form(...),
    contact_name: str = Form(""),
    whatsapp: str = Form(...),
    public_cible: str = Form("Mixte"),
    bail_legalisable: str | None = Form(None),
    charges_incluses: str | None = Form(None),
    photos: List[UploadFile] = File(default=[]),
    video: UploadFile | None = File(None),
    website: str = Form(""),  # Honeypot anti-spam invisible
):
    if website.strip():
        flash(request, "Votre annonce est publiée ! Elle restera visible pendant 30 jours.", "success")
        return RedirectResponse("/logement", status_code=303)

    digits_price = re.sub(r"\D+", "", str(price_dh or ""))
    parsed_price = min(500_000, int(digits_price)) if digits_price else 0
    if parsed_price <= 0:
        flash(request, "Veuillez indiquer un loyer mensuel valide en dirhams.", "error")
        return RedirectResponse("/logement", status_code=303)

    if (
        len(title.strip()) < 4
        or len(description.strip()) < 10
        or len(contact_name.strip()) < 2
        or len(normalize_whatsapp(whatsapp)) < 8
    ):
        flash(request, "Veuillez renseigner un titre, une description claire, votre nom et un numéro WhatsApp valide.", "error")
        return RedirectResponse("/logement", status_code=303)

    client_ip = get_client_ip(request)
    with db_session() as conn:
        if not check_and_record_submission(conn, client_ip, "logement"):
            flash(request, "Trop d'annonces envoyées récemment. Veuillez réessayer un peu plus tard.", "warning")
            return RedirectResponse("/logement", status_code=303)
        initial_status = "approved" if is_auto_publish_enabled(conn) else "pending"

    saved_media: list[tuple[str, str, int, int, str, int]] = []
    media_warnings: list[str] = []

    # Jusqu'à 5 photos validées et compressées en WebP
    valid_photos = [p for p in photos if p and p.filename][:5]
    for photo in valid_photos:
        try:
            url, w, h = await save_uploaded_image(photo, "housing", max_width=1400, quality=80)
            saved_media.append(("image", url, w, h, "", 0))
        except ValueError as exc:
            media_warnings.append(f"{photo.filename} : {exc}")

    # 1 courte vidéo de visite optionnelle (tous formats -> MP4 H.264, max 40 Mo brut)
    if video and video.filename:
        try:
            v_url, vw, vh, vdur, vposter = await save_uploaded_video(video, max_bytes=40 * 1024 * 1024)
            saved_media.append(("video", v_url, vw, vh, vposter, vdur))
        except ValueError as exc:
            media_warnings.append(f"{video.filename} : {exc}")

    raw_token, token_hash = generate_manage_token()
    try:
        with db_session() as conn:
            listing_id = create_housing_listing(
                conn,
                title=title,
                district=district,
                price_dh=parsed_price,
                housing_type=housing_type,
                description=description,
                contact_name=contact_name,
                whatsapp=whatsapp,
                bail_legalisable=bool(bail_legalisable),
                charges_incluses=bool(charges_incluses),
                public_cible=public_cible,
                status=initial_status,
                manage_token_hash=token_hash,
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

    manage_url = f"{_public_base_url(request)}/annonce/logement/{listing_id}/gerer?token={raw_token}"
    push_manage_notice(request, module="logement", ad_id=listing_id, title=title, manage_url=manage_url)
    invalidate_search_cache()

    if initial_status == "approved":
        flash(request, "Votre annonce est publiée ! Elle restera visible pendant 30 jours.", "success")
    else:
        flash(
            request,
            "Merci ! Votre annonce a été transmise au bureau pour validation avant mise en ligne.",
            "success",
        )
    for warn in media_warnings:
        flash(request, warn, "warning")
    return RedirectResponse("/logement", status_code=303)


@router.post("/logement/{listing_id}/signaler")
def report_housing_ad(request: Request, listing_id: int, reason: str = Form("")):
    client_ip = get_client_ip(request)
    with db_session() as conn:
        if not check_and_record_submission(conn, client_ip, "report", max_per_hour=8):
            flash(request, "Trop de signalements envoyés récemment. Veuillez réessayer plus tard.", "warning")
            return RedirectResponse("/logement", status_code=303)
        row = conn.execute(
            "SELECT id, title, district, price_dh, contact_name FROM housing_listings WHERE id = ?",
            (listing_id,),
        ).fetchone()
        if not row:
            flash(request, "Annonce introuvable.", "error")
            return RedirectResponse("/logement", status_code=303)

        summary = (
            f"Annonce signalée : « {row['title']} » "
            f"({row['district']} — {row['price_dh']} DH/mois, annonceur : {row['contact_name'] or 'Non précisé'})."
        )
        create_ad_report(
            conn,
            target_type="logement",
            target_id=int(row["id"]),
            summary=summary,
            reason=reason,
        )

    flash(request, "Merci ! Votre signalement a bien été transmis au bureau.", "info")
    return RedirectResponse("/logement", status_code=303)


# ---------------------------------------------------------------------------
# Colis, Kilos & Valises (/colis — publication directe, masquage auto après date)
# ---------------------------------------------------------------------------

@router.get("/colis")
def colis_page(
    request: Request,
    id: str = Query(default=""),
    q: str = Query(default=""),
    ad_type: str = Query(default=""),
    arrival_city: str = Query(default=""),
    direction: str = Query(default=""),
    sort: str = Query(default="soon"),
    page: str = Query(default="1"),
):
    page_num = parse_page(page)
    shared_id = int(id.strip()) if id.strip().isdigit() else None
    clean_q = q.strip()[:100]
    clean_type = ad_type.strip() if ad_type.strip() in TRAVEL_AD_TYPES else ""
    clean_city = arrival_city.strip()
    clean_dir = direction.strip() if direction.strip() in ("ma_ne", "ne_ma") else ""
    clean_sort = "recent" if sort == "recent" else "soon"

    shared_ad = None
    with db_session() as conn:
        settings = get_settings_map(conn)
        ads, pagination = list_active_travel_ads_paginated(
            conn,
            q=clean_q,
            ad_type=clean_type,
            arrival_city=clean_city,
            direction=clean_dir,
            sort=clean_sort,
            page=page_num,
            per_page=6,
        )
        if shared_id is not None:
            shared_ad = get_active_travel_ad_by_id(conn, shared_id)
            if shared_ad and not any(int(x["id"]) == shared_id for x in ads):
                ads = [shared_ad, *ads]
        auto_publish = is_auto_publish_enabled(conn)

    has_active_filters = bool(clean_q or clean_type or clean_city or clean_dir or clean_sort != "soon")

    page_title = "Colis, Kilos & Valises — ANEM Rabat"
    page_description = "Entraide voyageurs Niger–Maroc : colis acceptés, kilos disponibles et valises entre Rabat et Niamey."
    extra_og: dict[str, str] = {}
    if shared_ad:
        base_url = _public_base_url(request)
        route_txt = f"{shared_ad['departure_city']} → {shared_ad['arrival_city']}"
        page_title = f"{shared_ad['title']} ({route_txt}) · ANEM Rabat"
        parts = [route_txt, shared_ad.get("travel_date_fr") or "", shared_ad.get("price_text") or "", shared_ad.get("description") or ""]
        page_description = " · ".join([p for p in parts if p])[:180]
        extra_og["canonical_url"] = f"{base_url}/colis?id={shared_ad['id']}"

    return render_page(
        request,
        "colis.html",
        {
            "settings": settings,
            "ads": ads,
            "q": clean_q,
            "selected_type": clean_type,
            "direction": clean_dir,
            "sort": clean_sort,
            "ad_types": TRAVEL_AD_TYPES,
            "auto_publish": auto_publish,
            "has_active_filters": has_active_filters,
            "today_iso": date.today().isoformat(),
            "pagination": pagination,
            "page_url": lambda p: _page_url(
                "/colis",
                p,
                q=clean_q,
                ad_type=clean_type,
                arrival_city=clean_city,
                direction=clean_dir,
                sort=clean_sort if clean_sort != "soon" else "",
            ),
            **extra_og,
        },
        active_nav="colis",
        page_title=page_title,
        page_description=page_description,
    )


@router.post("/colis")
def submit_colis_ad(
    request: Request,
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
    website: str = Form(""),  # Honeypot anti-spam invisible
):
    if website.strip():
        flash(request, "Votre annonce a bien été publiée !", "success")
        return RedirectResponse("/colis", status_code=303)

    try:
        parsed_date = date.fromisoformat(travel_date.strip())
    except ValueError:
        flash(request, "Veuillez indiquer une date de voyage valide.", "error")
        return RedirectResponse("/colis", status_code=303)

    if (
        ad_type.strip() not in TRAVEL_AD_TYPES
        or len(title.strip()) < 4
        or len(departure_city.strip()) < 2
        or len(arrival_city.strip()) < 2
        or len(description.strip()) < 10
        or len(normalize_whatsapp(whatsapp)) < 8
    ):
        flash(request, "Veuillez remplir tous les champs obligatoires (trajet, date, description et WhatsApp valide).", "error")
        return RedirectResponse("/colis", status_code=303)

    if parsed_date < date.today():
        flash(request, "La date du voyage doit être aujourd'hui ou dans les prochains jours.", "error")
        return RedirectResponse("/colis", status_code=303)

    raw_token, token_hash = generate_manage_token()
    client_ip = get_client_ip(request)
    with db_session() as conn:
        if not check_and_record_submission(conn, client_ip, "colis"):
            flash(request, "Trop d'annonces envoyées récemment. Veuillez réessayer un peu plus tard.", "warning")
            return RedirectResponse("/colis", status_code=303)
        initial_status = "approved" if is_auto_publish_enabled(conn) else "pending"
        ad_id = create_travel_ad(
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
            status=initial_status,
            manage_token_hash=token_hash,
        )

    manage_url = f"{_public_base_url(request)}/annonce/colis/{ad_id}/gerer?token={raw_token}"
    push_manage_notice(request, module="colis", ad_id=ad_id, title=title, manage_url=manage_url)
    invalidate_search_cache()

    if initial_status == "approved":
        flash(request, "Votre annonce est en ligne ! Elle disparaîtra automatiquement après la date du voyage.", "success")
    else:
        flash(request, "Merci ! Votre annonce a été transmise au bureau pour validation.", "success")
    return RedirectResponse("/colis", status_code=303)


@router.post("/colis/{ad_id}/signaler")
def report_colis_ad(request: Request, ad_id: int, reason: str = Form("")):
    client_ip = get_client_ip(request)
    with db_session() as conn:
        if not check_and_record_submission(conn, client_ip, "report", max_per_hour=8):
            flash(request, "Trop de signalements envoyés récemment. Veuillez réessayer plus tard.", "warning")
            return RedirectResponse("/colis", status_code=303)
        row = conn.execute(
            "SELECT id, title, departure_city, arrival_city, travel_date, contact_name FROM travel_ads WHERE id = ?",
            (ad_id,),
        ).fetchone()
        if not row:
            flash(request, "Annonce introuvable.", "error")
            return RedirectResponse("/colis", status_code=303)

        summary = (
            f"Annonce colis signalée : « {row['title']} » "
            f"({row['departure_city']} → {row['arrival_city']}, le {row['travel_date']}, contact : {row['contact_name'] or 'Non précisé'})."
        )
        create_ad_report(
            conn,
            target_type="colis",
            target_id=int(row["id"]),
            summary=summary,
            reason=reason,
        )

    flash(request, "Merci ! Votre signalement a bien été transmis au bureau.", "info")
    return RedirectResponse("/colis", status_code=303)


# ---------------------------------------------------------------------------
# Services & Business de la communauté (/services — publication directe, +60 j)
# ---------------------------------------------------------------------------

@router.get("/services")
def services_page(
    request: Request,
    id: str = Query(default=""),
    q: str = Query(default=""),
    category: str = Query(default=""),
    district: str = Query(default=""),
    page: str = Query(default="1"),
):
    page_num = parse_page(page)
    shared_id = int(id.strip()) if id.strip().isdigit() else None
    clean_q = q.strip()[:100]
    clean_cat = category.strip() if category.strip() in SERVICE_CATEGORIES else ""
    clean_district = district.strip()

    shared_svc = None
    with db_session() as conn:
        settings = get_settings_map(conn)
        services, pagination = list_active_services_paginated(
            conn,
            q=clean_q,
            category=clean_cat,
            district=clean_district,
            page=page_num,
            per_page=9,
        )
        if shared_id is not None:
            shared_svc = get_active_service_by_id(conn, shared_id)
            if shared_svc and not any(int(x["id"]) == shared_id for x in services):
                services = [shared_svc, *services]
        auto_publish = is_auto_publish_enabled(conn)

    has_active_filters = bool(clean_q or clean_cat or clean_district)

    page_title = "Services entre étudiants — ANEM Rabat"
    page_description = "Annuaire des services étudiants nigériens à Rabat : coiffure, couture, plats nigériens, dépannage informatique et cours particuliers."
    extra_og: dict[str, str] = {}
    if shared_svc:
        base_url = _public_base_url(request)
        price_part = f" · {shared_svc['price_hint']}" if shared_svc.get("price_hint") else ""
        page_title = f"{shared_svc['business_name']} ({shared_svc['category']}{price_part}) · ANEM Rabat"
        page_description = (shared_svc.get("description") or page_description)[:180]
        extra_og["canonical_url"] = f"{base_url}/services?id={shared_svc['id']}"
        img_p = (shared_svc.get("image_path") or "").strip()
        if img_p.startswith("/"):
            extra_og["og_image_url"] = f"{base_url}{img_p}"

    return render_page(
        request,
        "services.html",
        {
            "settings": settings,
            "services": services,
            "q": clean_q,
            "selected_category": clean_cat,
            "categories": SERVICE_CATEGORIES,
            "auto_publish": auto_publish,
            "has_active_filters": has_active_filters,
            "pagination": pagination,
            "page_url": lambda p: _page_url(
                "/services",
                p,
                q=clean_q,
                category=clean_cat,
                district=clean_district,
            ),
            **extra_og,
        },
        active_nav="services",
        page_title=page_title,
        page_description=page_description,
    )


@router.post("/services")
async def submit_service(
    request: Request,
    business_name: str = Form(...),
    category: str = Form(...),
    district: str = Form(...),
    price_hint: str = Form(""),
    description: str = Form(...),
    whatsapp: str = Form(...),
    photo: UploadFile | None = File(None),
    website: str = Form(""),  # Honeypot anti-spam invisible
):
    if website.strip():
        flash(request, "Votre service a bien été publié ! Il restera visible pendant 60 jours.", "success")
        return RedirectResponse("/services", status_code=303)

    if (
        len(business_name.strip()) < 2
        or len(district.strip()) < 2
        or len(description.strip()) < 10
        or len(normalize_whatsapp(whatsapp)) < 8
    ):
        flash(request, "Veuillez indiquer le nom de votre service, le quartier, une description claire et un WhatsApp valide.", "error")
        return RedirectResponse("/services", status_code=303)

    client_ip = get_client_ip(request)
    with db_session() as conn:
        if not check_and_record_submission(conn, client_ip, "services"):
            flash(request, "Trop d'annonces envoyées récemment. Veuillez réessayer un peu plus tard.", "warning")
            return RedirectResponse("/services", status_code=303)
        initial_status = "approved" if is_auto_publish_enabled(conn) else "pending"

    image_path = ""
    media_warning = ""
    if photo and photo.filename:
        try:
            image_path, _, _ = await save_uploaded_image(photo, "services", max_width=1200, quality=80)
        except ValueError as exc:
            media_warning = f"{photo.filename} : {exc}"

    raw_token, token_hash = generate_manage_token()
    try:
        with db_session() as conn:
            service_id = create_community_service(
                conn,
                business_name=business_name,
                category=category,
                district=district,
                price_hint=price_hint,
                description=description,
                image_path=image_path,
                whatsapp=whatsapp,
                status=initial_status,
                manage_token_hash=token_hash,
            )
    except Exception:
        if image_path:
            delete_upload_file(image_path)
        raise

    manage_url = f"{_public_base_url(request)}/annonce/services/{service_id}/gerer?token={raw_token}"
    push_manage_notice(request, module="services", ad_id=service_id, title=business_name, manage_url=manage_url)
    invalidate_search_cache()

    if initial_status == "approved":
        flash(request, "Votre service est en ligne ! Il restera visible pendant 60 jours.", "success")
    else:
        flash(request, "Merci ! Votre service a été transmis au bureau pour validation.", "success")
    if media_warning:
        flash(request, media_warning, "warning")
    return RedirectResponse("/services", status_code=303)


@router.post("/services/{service_id}/signaler")
def report_service_ad(request: Request, service_id: int, reason: str = Form("")):
    client_ip = get_client_ip(request)
    with db_session() as conn:
        if not check_and_record_submission(conn, client_ip, "report", max_per_hour=8):
            flash(request, "Trop de signalements envoyés récemment. Veuillez réessayer plus tard.", "warning")
            return RedirectResponse("/services", status_code=303)
        row = conn.execute(
            "SELECT id, business_name, category, district FROM community_services WHERE id = ?",
            (service_id,),
        ).fetchone()
        if not row:
            flash(request, "Service introuvable.", "error")
            return RedirectResponse("/services", status_code=303)

        summary = (
            f"Service signalé : « {row['business_name']} » "
            f"({row['category']} — {row['district']})."
        )
        create_ad_report(
            conn,
            target_type="services",
            target_id=int(row["id"]),
            summary=summary,
            reason=reason,
        )

    flash(request, "Merci ! Votre signalement a bien été transmis au bureau.", "info")
    return RedirectResponse("/services", status_code=303)


# ---------------------------------------------------------------------------
# Lien privé de suppression d'annonce (/annonce/{module}/{id}/gerer?token=...)
# ---------------------------------------------------------------------------

@router.get("/annonce/{module}/{ad_id}/gerer")
async def manage_ad_page(
    request: Request,
    module: str,
    ad_id: int,
    token: str = Query(default=""),
):
    if module not in ("logement", "colis", "services"):
        raise HTTPException(status_code=404)
    client_ip = get_client_ip(request)
    with db_session() as conn:
        rem_sec = get_lock_remaining_seconds(
            conn,
            client_ip,
            "ad_token_fail",
            max_fails=AD_TOKEN_MAX_FAILS,
            window_minutes=AD_TOKEN_WINDOW_MINUTES,
        )
        if rem_sec > 0:
            raise HTTPException(
                status_code=429,
                detail="Trop de liens privés invalides testés. Réessayez dans quelques minutes.",
            )
        settings = get_settings_map(conn)
        ad = get_ad_for_manage(conn, module, ad_id, token)
        if ad is None and token.strip():
            record_security_failure(
                conn, client_ip, "ad_token_fail", window_minutes=AD_TOKEN_WINDOW_MINUTES
            )
            await asyncio.sleep(0.35 + secrets.randbelow(100) / 1000.0)
        elif ad is not None:
            clear_security_failures(conn, client_ip, "ad_token_fail")

    return render_page(
        request,
        "gerer_annonce.html",
        {
            "settings": settings,
            "ad": ad,
            "module": module,
            "ad_id": ad_id,
            "token": token,
            "ad_types": TRAVEL_AD_TYPES,
            "categories": SERVICE_CATEGORIES,
            "today_iso": date.today().isoformat(),
            "back_url": f"/{module}",
        },
        active_nav=module,
        page_title="Gérer mon annonce — ANEM Rabat",
    )


@router.post("/annonce/{module}/{ad_id}/modifier")
async def manage_ad_update(
    request: Request,
    module: str,
    ad_id: int,
):
    if module not in ("logement", "colis", "services"):
        raise HTTPException(status_code=404)

    form = await request.form()
    token = str(form.get("token", "")).strip()
    back_manage = f"/annonce/{module}/{ad_id}/gerer?token={quote(token, safe='')}"

    client_ip = get_client_ip(request)
    with db_session() as conn:
        rem_sec = get_lock_remaining_seconds(
            conn,
            client_ip,
            "ad_token_fail",
            max_fails=AD_TOKEN_MAX_FAILS,
            window_minutes=AD_TOKEN_WINDOW_MINUTES,
        )
        if rem_sec > 0:
            raise HTTPException(
                status_code=429,
                detail="Trop de tentatives invalides. Réessayez dans quelques minutes.",
            )
        ad = get_ad_for_manage(conn, module, ad_id, token)
        if not ad:
            record_security_failure(
                conn, client_ip, "ad_token_fail", window_minutes=AD_TOKEN_WINDOW_MINUTES
            )
            await asyncio.sleep(0.35 + secrets.randbelow(100) / 1000.0)
            flash(request, "Ce lien privé est invalide ou l'annonce a déjà été retirée.", "error")
            return RedirectResponse(f"/{module}", status_code=303)
        clear_security_failures(conn, client_ip, "ad_token_fail")
        if not check_and_record_submission(conn, client_ip, "ad_modify", max_per_hour=12):
            flash(request, "Trop de modifications envoyées récemment. Veuillez patienter un peu.", "warning")
            return RedirectResponse(back_manage, status_code=303)

    if module == "logement":
        title = str(form.get("title", "")).strip()
        district = str(form.get("district", "")).strip()
        description = str(form.get("description", "")).strip()
        contact_name = str(form.get("contact_name", "")).strip()
        whatsapp = str(form.get("whatsapp", "")).strip()
        housing_type = str(form.get("housing_type", "Colocation")).strip()
        public_cible = str(form.get("public_cible", "Mixte")).strip()
        bail_legalisable = 1 if form.get("bail_legalisable") else 0
        charges_incluses = 1 if form.get("charges_incluses") else 0
        try:
            price_dh = int(str(form.get("price_dh", "0")).strip())
        except ValueError:
            price_dh = 0

        if (
            len(title) < 4
            or len(district) < 2
            or price_dh < 200
            or price_dh > 500_000
            or len(description) < 10
            or len(normalize_whatsapp(whatsapp)) < 8
        ):
            flash(request, "Veuillez vérifier les champs obligatoires (titre, quartier, loyer, description et WhatsApp).", "error")
            return RedirectResponse(back_manage, status_code=303)

        clean_cible = public_cible if public_cible in ("Mixte", "Filles", "Garçons") else "Mixte"
        clean_type = housing_type if housing_type in ("Colocation", "Chambre", "Studio", "Appartement") else "Colocation"
        remove_set = {
            int(v) for v in form.getlist("remove_media_ids") if str(v).strip().isdigit()
        }

        existing_media = ad.get("media", [])
        remaining_images = sum(
            1 for m in existing_media if m["media_type"] == "image" and int(m["id"]) not in remove_set
        )
        allowed_new_photos = max(0, 5 - remaining_images)

        raw_photos = [
            f for f in form.getlist("photos") if hasattr(f, "read") and getattr(f, "filename", "")
        ]
        raw_video = form.get("video")
        has_new_video = bool(raw_video and hasattr(raw_video, "read") and getattr(raw_video, "filename", ""))

        saved_media: list[tuple[str, str, int, int, str, int]] = []
        warnings: list[str] = []
        if len(raw_photos) > allowed_new_photos:
            warnings.append(f"Maximum 5 photos par annonce ({allowed_new_photos} emplacement(s) libre(s)).")
        for photo in raw_photos[:allowed_new_photos]:
            try:
                url, w, h = await save_uploaded_image(photo, "housing", max_width=1400, quality=80)
                saved_media.append(("image", url, w, h, "", 0))
            except ValueError as exc:
                warnings.append(f"{photo.filename} : {exc}")

        if has_new_video:
            try:
                v_url, vw, vh, vdur, vposter = await save_uploaded_video(raw_video, max_bytes=40 * 1024 * 1024)
                saved_media.append(("video", v_url, vw, vh, vposter, vdur))
                # Si une nouvelle vidéo remplace une ancienne vidéo non cochée, on retire l'ancienne
                for m in existing_media:
                    if m["media_type"] == "video":
                        remove_set.add(int(m["id"]))
            except ValueError as exc:
                warnings.append(f"{raw_video.filename} : {exc}")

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
                        title,
                        district,
                        price_dh,
                        clean_type,
                        description,
                        contact_name,
                        normalize_whatsapp(whatsapp) or whatsapp,
                        bail_legalisable,
                        charges_incluses,
                        clean_cible,
                        ad_id,
                    ),
                )
                for m in existing_media:
                    if int(m["id"]) in remove_set:
                        conn.execute(
                            "DELETE FROM housing_media WHERE id = ? AND listing_id = ?",
                            (int(m["id"]), ad_id),
                        )
                        if m.get("file_path"):
                            files_to_delete.append(m["file_path"])
                        if m.get("poster_path"):
                            files_to_delete.append(m["poster_path"])
                for mtype, url, w, h, poster_path, dur in saved_media:
                    add_housing_media(
                        conn,
                        listing_id=ad_id,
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
        flash(request, "Votre annonce logement a bien été mise à jour.", "success")
        for w_msg in warnings:
            flash(request, w_msg, "warning")
        return RedirectResponse(back_manage, status_code=303)

    if module == "colis":
        ad_type = str(form.get("ad_type", "")).strip()
        title = str(form.get("title", "")).strip()
        departure_city = str(form.get("departure_city", "")).strip()
        arrival_city = str(form.get("arrival_city", "")).strip()
        travel_date = str(form.get("travel_date", "")).strip()
        capacity_or_weight = str(form.get("capacity_or_weight", "")).strip()
        price_text = str(form.get("price_text", "")).strip()
        description = str(form.get("description", "")).strip()
        contact_name = str(form.get("contact_name", "")).strip()
        whatsapp = str(form.get("whatsapp", "")).strip()

        try:
            parsed_date = date.fromisoformat(travel_date)
        except ValueError:
            flash(request, "Veuillez indiquer une date de voyage valide.", "error")
            return RedirectResponse(back_manage, status_code=303)

        if (
            ad_type not in TRAVEL_AD_TYPES
            or len(title) < 4
            or len(departure_city) < 2
            or len(arrival_city) < 2
            or len(description) < 10
            or len(normalize_whatsapp(whatsapp)) < 8
        ):
            flash(request, "Veuillez vérifier tous les champs obligatoires (trajet, date, description et WhatsApp).", "error")
            return RedirectResponse(back_manage, status_code=303)

        with db_session() as conn:
            conn.execute(
                """
                UPDATE travel_ads
                SET ad_type = ?, title = ?, departure_city = ?, arrival_city = ?, travel_date = ?,
                    capacity_or_weight = ?, price_text = ?, description = ?, contact_name = ?, whatsapp = ?
                WHERE id = ?
                """,
                (
                    ad_type,
                    title,
                    departure_city,
                    arrival_city,
                    parsed_date.isoformat(),
                    capacity_or_weight,
                    price_text,
                    description,
                    contact_name,
                    normalize_whatsapp(whatsapp) or whatsapp,
                    ad_id,
                ),
            )
        invalidate_search_cache()
        flash(request, "Votre annonce colis a bien été mise à jour.", "success")
        return RedirectResponse(back_manage, status_code=303)

    # module == "services"
    business_name = str(form.get("business_name", "")).strip()
    category = str(form.get("category", "Autre")).strip()
    district = str(form.get("district", "")).strip()
    price_hint = str(form.get("price_hint", "")).strip()
    description = str(form.get("description", "")).strip()
    whatsapp = str(form.get("whatsapp", "")).strip()
    remove_photo = bool(form.get("remove_photo"))
    raw_photo = form.get("photo")
    has_new_photo = bool(raw_photo and hasattr(raw_photo, "read") and getattr(raw_photo, "filename", ""))

    if (
        len(business_name) < 2
        or len(district) < 2
        or len(description) < 10
        or len(normalize_whatsapp(whatsapp)) < 8
    ):
        flash(request, "Veuillez vérifier le nom du service, le quartier, la description et le WhatsApp.", "error")
        return RedirectResponse(back_manage, status_code=303)

    clean_cat = category if category in SERVICE_CATEGORIES else "Autre"
    old_path = ad.get("image_path") or ""
    image_path = old_path
    media_warning = ""
    old_to_delete = ""

    if has_new_photo:
        try:
            new_path, _, _ = await save_uploaded_image(raw_photo, "services", max_width=1200, quality=80)
            if old_path and old_path != new_path:
                old_to_delete = old_path
            image_path = new_path
        except ValueError as exc:
            media_warning = f"{raw_photo.filename} : {exc}"
    elif remove_photo:
        if old_path:
            old_to_delete = old_path
        image_path = ""

    with db_session() as conn:
        conn.execute(
            """
            UPDATE community_services
            SET business_name = ?, category = ?, district = ?, price_hint = ?,
                description = ?, whatsapp = ?, image_path = ?
            WHERE id = ?
            """,
            (
                business_name,
                clean_cat,
                district,
                price_hint,
                description,
                normalize_whatsapp(whatsapp) or whatsapp,
                image_path,
                ad_id,
            ),
        )
    if old_to_delete:
        delete_upload_file(old_to_delete)
    invalidate_search_cache()
    flash(request, "Votre service a bien été mis à jour.", "success")
    if media_warning:
        flash(request, media_warning, "warning")
    return RedirectResponse(back_manage, status_code=303)


@router.post("/annonce/{module}/{ad_id}/gerer")
async def manage_ad_delete(
    request: Request,
    module: str,
    ad_id: int,
    token: str = Form(default=""),
):
    if module not in ("logement", "colis", "services"):
        raise HTTPException(status_code=404)
    client_ip = get_client_ip(request)
    with db_session() as conn:
        rem_sec = get_lock_remaining_seconds(
            conn,
            client_ip,
            "ad_token_fail",
            max_fails=AD_TOKEN_MAX_FAILS,
            window_minutes=AD_TOKEN_WINDOW_MINUTES,
        )
        if rem_sec > 0:
            raise HTTPException(
                status_code=429,
                detail="Trop de tentatives invalides. Réessayez dans quelques minutes.",
            )
        deleted = delete_ad_with_token(conn, module, ad_id, token)
        if not deleted:
            record_security_failure(
                conn, client_ip, "ad_token_fail", window_minutes=AD_TOKEN_WINDOW_MINUTES
            )
        else:
            clear_security_failures(conn, client_ip, "ad_token_fail")

    if deleted:
        invalidate_search_cache()
        flash(request, "Votre annonce a bien été retirée du site.", "success")
        return RedirectResponse(f"/{module}?removed={module}:{ad_id}", status_code=303)

    await asyncio.sleep(0.35 + secrets.randbelow(100) / 1000.0)
    flash(request, "Ce lien de suppression est invalide ou l'annonce a déjà été retirée.", "error")
    return RedirectResponse(f"/{module}", status_code=303)


@router.get("/evenements")
def events_page(
    request: Request,
    id: str = Query(default=""),
    tab: str = Query(default="upcoming"),
    page: str = Query(default="1"),
):
    page_num = parse_page(page)
    shared_id = int(id.strip()) if id.strip().isdigit() else None
    active_tab = "archives" if tab == "archives" else "upcoming"
    shared_ev = None
    with db_session() as conn:
        settings = get_settings_map(conn)
        events, pagination, upcoming_total, archives_total = list_events_paginated(
            conn, tab=active_tab, page=page_num, per_page=6
        )
        if shared_id is not None:
            shared_ev = get_event_by_id(conn, shared_id)
            if shared_ev and not any(int(x["id"]) == shared_id for x in events):
                events = [shared_ev, *events]

    page_title = "Agenda & Événements — ANEM Rabat"
    page_description = "Calendrier des prochains événements de l'ANEM Rabat, inscription rapide, ajout au calendrier et archives."
    extra_og: dict[str, str] = {}
    if shared_ev:
        base_url = _public_base_url(request)
        page_title = f"{shared_ev['title']} ({shared_ev['date_fr']}) · ANEM Rabat"
        page_description = f"{shared_ev['location']} — {(shared_ev.get('description') or '')}"[:180]
        extra_og["canonical_url"] = f"{base_url}/evenements?id={shared_ev['id']}"
        img_p = (shared_ev.get("image_path") or "").strip()
        if img_p.startswith("/"):
            extra_og["og_image_url"] = f"{base_url}{img_p}"

    return render_page(
        request,
        "evenements.html",
        {
            "settings": settings,
            "events": events,
            "active_tab": active_tab,
            "upcoming_total": upcoming_total,
            "archives_total": archives_total,
            "pagination": pagination,
            "page_url": lambda p: _page_url("/evenements", p, tab=active_tab),
            **extra_og,
        },
        active_nav="evenements",
        page_title=page_title,
        page_description=page_description,
    )


@router.post("/evenements/{event_id}/inscrire")
def register_event(
    request: Request,
    event_id: int,
    full_name: str = Form(...),
    school: str = Form(...),
    field_of_study: str = Form(...),
    whatsapp: str = Form(...),
    website: str = Form(""),  # Honeypot
):
    if website.strip():
        flash(request, "Inscription enregistrée.", "success")
        return RedirectResponse("/evenements", status_code=303)

    if (
        len(full_name.strip()) < 2
        or len(school.strip()) < 2
        or len(field_of_study.strip()) < 2
        or len(normalize_whatsapp(whatsapp)) < 8
    ):
        flash(request, "Veuillez renseigner votre nom, école/faculté, filière et un numéro WhatsApp valide.", "error")
        return RedirectResponse("/evenements", status_code=303)

    client_ip = get_client_ip(request)
    with db_session() as conn:
        if not check_and_record_submission(conn, client_ip, "event_register", max_per_hour=40):
            flash(request, "Trop d'inscriptions envoyées depuis cet appareil. Réessayez un peu plus tard.", "warning")
            return RedirectResponse("/evenements", status_code=303)
        ev = get_event_by_id(conn, event_id)
        if not ev:
            raise HTTPException(status_code=404, detail="Événement introuvable.")
        try:
            already_registered, is_new_member, member_code = register_member_to_event(
                conn,
                event_id=event_id,
                full_name=full_name,
                school=school,
                field_of_study=field_of_study,
                whatsapp=whatsapp,
            )
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse("/evenements", status_code=303)

    if already_registered:
        flash(
            request,
            f"Vous étiez déjà inscrit(e) à « {ev['title']} ».",
            "info",
        )
    elif is_new_member:
        flash(
            request,
            f"Inscription confirmée pour « {ev['title']} » ! Votre identifiant ANEM : {member_code}.",
            "success",
        )
    else:
        flash(
            request,
            f"Inscription confirmée pour « {ev['title']} » !",
            "success",
        )
    return RedirectResponse("/evenements", status_code=303)


@router.get("/evenements/{event_id}/calendar.ics")
def event_ics(event_id: int):
    with db_session() as conn:
        ev = get_event_by_id(conn, event_id)
    if not ev:
        raise HTTPException(status_code=404, detail="Événement introuvable.")
    ics_content = build_ics_payload(ev)
    filename = f"anem-rabat-evenement-{ev['id']}.ics"
    return Response(
        content=ics_content.encode("utf-8"),
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


_DRIVE_PREVIEW_CACHE: dict[str, tuple[float, list[tuple[str, str]], int]] = {}
_DRIVE_PREVIEW_LOCK = threading.Lock()
_DRIVE_FETCH_LOCK = threading.Lock()
_DRIVE_PREVIEW_TTL = 3600.0  # Rafraîchissement de la liste Drive toutes les heures
_DRIVE_IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".bmp")


def _extract_drive_folder_id(url: str) -> str:
    m = re.search(r"(?:/folders/|[?&]id=)([A-Za-z0-9_-]{10,})", (url or "").strip())
    return m.group(1) if m else ""


def _build_hourly_drive_payload(
    folder_id: str,
    source: list[tuple[str, str]],
    total_count: int,
    limit: int = 10,
) -> dict:
    """Sélectionne `limit` photos différentes automatiquement chaque heure."""
    if not source:
        return {"items": [], "total_count": total_count, "folder_id": folder_id}
    if len(source) <= limit:
        picked = list(source)
    else:
        hour_slot = int(time.time() // 3600)
        rng = random.Random(f"{folder_id}:{hour_slot}")
        picked = rng.sample(source, limit)

    items = []
    for fid, title in picked:
        clean_title = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", title).replace("_", " ").strip() or "Photo ANEM Rabat"
        items.append(
            {
                "id": fid,
                "title": clean_title,
                "thumb": f"https://drive.google.com/thumbnail?id={fid}&sz=w480",
                "full": f"https://drive.google.com/thumbnail?id={fid}&sz=w1600",
                "drive_url": f"https://drive.google.com/file/d/{fid}/view",
            }
        )
    return {"items": items, "total_count": total_count, "folder_id": folder_id}


def _get_drive_preview_items(folder_id: str, limit: int = 10, allow_fetch: bool = True) -> dict | None:
    """Retourne `limit` photos variées d'un dossier Google Drive public (single-flight + rotation horaire)."""
    if not folder_id:
        return None
    now = time.monotonic()
    stale_fallback: tuple[list[tuple[str, str]], int] | None = None
    with _DRIVE_PREVIEW_LOCK:
        cached = _DRIVE_PREVIEW_CACHE.get(folder_id)
        if cached:
            if (now - cached[0]) < _DRIVE_PREVIEW_TTL:
                return _build_hourly_drive_payload(folder_id, cached[1], cached[2], limit=limit)
            stale_fallback = (cached[1], cached[2])
    if not allow_fetch:
        if stale_fallback:
            return _build_hourly_drive_payload(folder_id, stale_fallback[0], stale_fallback[1], limit=limit)
        return None

    # Un seul fetch externe Google Drive à la fois pour éviter tout thundering herd sous fort trafic
    with _DRIVE_FETCH_LOCK:
        now = time.monotonic()
        with _DRIVE_PREVIEW_LOCK:
            cached = _DRIVE_PREVIEW_CACHE.get(folder_id)
            if cached and (now - cached[0]) < _DRIVE_PREVIEW_TTL:
                return _build_hourly_drive_payload(folder_id, cached[1], cached[2], limit=limit)

        try:
            req = urllib.request.Request(
                f"https://drive.google.com/embeddedfolderview?id={folder_id}#grid",
                headers={"User-Agent": "Mozilla/5.0 (compatible; ANEMRabat/1.0)"},
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                raw_html = resp.read().decode("utf-8", "ignore")
        except Exception:
            if stale_fallback:
                return _build_hourly_drive_payload(folder_id, stale_fallback[0], stale_fallback[1], limit=limit)
            return {"items": [], "total_count": 0, "folder_id": folder_id}

        raw_entries = re.findall(
            r'id="entry-([A-Za-z0-9_-]{15,})".*?class="flip-entry-title">([^<]+)<',
            raw_html,
            flags=re.DOTALL,
        )
        total_count = len(raw_entries)
        photos = []
        seen_ids = set()
        for fid, raw_title in raw_entries:
            if fid in seen_ids:
                continue
            title = html_lib.unescape(raw_title).strip()
            low = title.lower()
            if any(low.endswith(ext) for ext in _DRIVE_IMG_EXTS):
                seen_ids.add(fid)
                photos.append((fid, title))

        # Si le dossier contient uniquement des fichiers sans extension image standard, garder les entrées brutes
        source = photos if photos else raw_entries
        if source:
            with _DRIVE_PREVIEW_LOCK:
                _DRIVE_PREVIEW_CACHE[folder_id] = (now, source, total_count)
        elif stale_fallback:
            return _build_hourly_drive_payload(folder_id, stale_fallback[0], stale_fallback[1], limit=limit)
        return _build_hourly_drive_payload(folder_id, source, total_count, limit=limit)


@router.get("/api/galerie/drive-preview")
async def api_galerie_drive_preview():
    """Charge en arrière-plan 10 aperçus photo du dossier Google Drive public (renouvelés chaque heure)."""
    with db_session() as conn:
        settings = get_settings_map(conn)
    folder_id = _extract_drive_folder_id(settings.get("social_drive_album") or "")
    if not folder_id:
        return JSONResponse({"items": [], "total_count": 0, "folder_id": ""})
    data = await asyncio.to_thread(_get_drive_preview_items, folder_id, 10, True)
    return JSONResponse(
        data or {"items": [], "total_count": 0, "folder_id": folder_id},
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.get("/galerie")
def gallery_page(
    request: Request,
    year: str = Query(default=""),
    album_id: str = Query(default=""),
    media_type: str = Query(default="all"),
    page: str = Query(default="1"),
):
    page_num = parse_page(page)
    parsed_year: int | None = int(year.strip()) if year.strip().isdigit() else None
    parsed_album: int | None = int(album_id.strip()) if album_id.strip().isdigit() else None
    clean_type = media_type if media_type in ("image", "video") else "all"

    with db_session() as conn:
        settings = get_settings_map(conn)
        all_years = list_gallery_years(conn)
        albums = list_gallery_albums_filter(conn, year=parsed_year)
        if parsed_album is not None and not any(a["id"] == parsed_album for a in albums):
            parsed_album = None
        media_items, pagination, media_counts = list_gallery_media_paginated(
            conn,
            year=parsed_year,
            album_id=parsed_album,
            media_type=clean_type,
            page=page_num,
            per_page=12,
        )

    has_filters = bool(parsed_year is not None or parsed_album is not None or clean_type != "all")
    drive_folder_id = _extract_drive_folder_id(settings.get("social_drive_album") or "")
    drive_preview = _get_drive_preview_items(drive_folder_id, limit=10, allow_fetch=False)

    return render_page(
        request,
        "galerie.html",
        {
            "settings": settings,
            "media_items": media_items,
            "all_years": all_years,
            "albums": albums,
            "selected_year": parsed_year,
            "selected_album": parsed_album,
            "selected_type": clean_type,
            "media_counts": media_counts,
            "has_filters": has_filters,
            "drive_folder_id": drive_folder_id,
            "drive_preview": drive_preview,
            "pagination": pagination,
            "page_url": lambda p: _page_url(
                "/galerie",
                p,
                year=parsed_year if parsed_year is not None else "",
                album_id=parsed_album if parsed_album is not None else "",
                media_type=clean_type if clean_type != "all" else "",
            ),
        },
        active_nav="galerie",
        page_title="Galerie Photos & Vidéos — ANEM Rabat",
        page_description="Souvenirs des activités de l'ANEM Rabat classés par année et par album.",
    )


@router.get("/bureau")
def bureau_page(request: Request):
    with db_session() as conn:
        settings = get_settings_map(conn)
        active_mandate, archive_mandates = list_mandates_with_members(conn)

    return render_page(
        request,
        "bureau.html",
        {
            "settings": settings,
            "active_mandate": active_mandate,
            "archive_mandates": archive_mandates,
        },
        active_nav="bureau",
        page_title="Bureau Exécutif & Archives — ANEM Rabat",
        page_description="Trombinoscope du Bureau Exécutif de l'ANEM Rabat et historique des mandats précédents.",
    )


@router.get("/contact")
def contact_page(request: Request):
    with db_session() as conn:
        settings = get_settings_map(conn)
        active_mandate, _ = list_mandates_with_members(conn)

    members = active_mandate["members"] if active_mandate else []
    by_wa = {normalize_whatsapp(m.get("whatsapp", "")): m for m in members if m.get("whatsapp")}
    by_role = {(m.get("role") or "").strip().lower(): m for m in members}

    raw_contacts = [
        ("Secrétaire Général", "Coordination générale et renseignements", settings.get("whatsapp_sg", ""), "Bonjour ANEM Rabat, je souhaite contacter le Secrétaire Général."),
        ("Secrétaire Général Adjoint", "Suivi des dossiers et appui associatif", settings.get("whatsapp_sga", ""), "Bonjour ANEM Rabat, je souhaite contacter le Secrétaire Général Adjoint."),
        ("Trésorière Générale", "Cotisations, reçus et trésorerie", settings.get("whatsapp_tg", ""), "Bonjour ANEM Rabat, je souhaite contacter la Trésorière Générale."),
        ("Responsable Logement", "Colocation, bail et accueil à Rabat", settings.get("whatsapp_logement", ""), "Bonjour ANEM Rabat, j'ai une question concernant le logement à Rabat."),
        ("Chargé Académique Scientifique", "Orientation, inscriptions et tutorat", settings.get("whatsapp_academique", ""), "Bonjour ANEM Rabat, je souhaite des informations académiques."),
        ("Chargé Communication", "Annonces, événements et démarches", settings.get("whatsapp_communication", ""), "Bonjour ANEM Rabat, je contacte la cellule communication."),
        ("Chargé Sportif", "Tournois universitaires et activités sportives", settings.get("whatsapp_sportif", ""), "Bonjour ANEM Rabat, je contacte le Chargé Sportif."),
        ("Support technique & Aide", "Problème sur le site, recensement, annonce ou autre demande", settings.get("whatsapp_support", "+212 770 010 264"), "Bonjour, j'ai besoin d'aide / support technique sur le site ANEM Rabat."),
    ]

    contacts = []
    for role, desc, number, wa_msg in raw_contacts:
        if not number:
            continue
        norm = normalize_whatsapp(number)
        matched = by_wa.get(norm) or by_role.get(role.lower())
        contacts.append(
            {
                "role": role,
                "desc": desc,
                "number": number,
                "url": build_whatsapp_url(number, wa_msg),
                "person_name": matched["full_name"] if matched else "",
                "photo_path": matched.get("photo_path", "") if matched else "",
                "initials": matched.get("initials", role[:2].upper()) if matched else role[:2].upper(),
            }
        )

    return render_page(
        request,
        "contact.html",
        {"settings": settings, "contacts": contacts},
        active_nav="contact",
        page_title="Contacts & Boîte à idées — ANEM Rabat",
        page_description="Contacter les responsables du bureau ANEM Rabat sur WhatsApp ou envoyer une idée / un signalement.",
    )


@router.post("/contact/feedback")
def submit_feedback(
    request: Request,
    category: str = Form(...),
    message: str = Form(...),
    author_name: str = Form(""),
    contact: str = Form(""),
    website: str = Form(""),  # Honeypot anti-spam
):
    if website.strip():
        flash(request, "Votre message a bien été transmis au bureau.", "success")
        return RedirectResponse("/contact#boite-idees", status_code=303)

    if category not in ("idee", "signalement"):
        category = "idee"
    if len(message.strip()) < 8:
        flash(request, "Merci de détailler un peu plus votre message (au moins 8 caractères).", "error")
        return RedirectResponse("/contact#boite-idees", status_code=303)

    client_ip = get_client_ip(request)
    with db_session() as conn:
        if not check_and_record_submission(conn, client_ip, "feedback", max_per_hour=5):
            flash(request, "Trop de messages envoyés récemment. Veuillez réessayer un peu plus tard.", "warning")
            return RedirectResponse("/contact#boite-idees", status_code=303)
        conn.execute(
            """
            INSERT INTO feedback (category, message, author_name, contact)
            VALUES (?, ?, ?, ?)
            """,
            (category, message.strip(), author_name.strip(), contact.strip()),
        )

    flash(request, "Merci ! Votre message a été transmis au Bureau Exécutif.", "success")
    return RedirectResponse("/contact#boite-idees", status_code=303)


# ---------------------------------------------------------------------------
# Recensement communautaire Rabat (lien partageable sur WhatsApp)
# ---------------------------------------------------------------------------

@router.get("/recensement")
def recensement_page(request: Request, ok: str = Query(default="")):
    rec_url = f"{_public_base_url(request)}/recensement"
    share_text = (
        "Salam ! Le Bureau ANEM Rabat recense les étudiants, stagiaires et travailleurs nigériens "
        f"à Rabat, Salé et Témara. Inscris-toi en 30 secondes ici : {rec_url}"
    )
    done = ok == "1"
    member_code = ""
    member_name = ""
    if done:
        try:
            last_ts = int(request.session.get("last_member_ts") or 0)
        except (TypeError, ValueError):
            last_ts = 0
        if last_ts > 0 and (time.time() - last_ts) <= 600:
            member_code = str(request.session.get("last_member_code") or "")
            member_name = str(request.session.get("last_member_name") or "")
        else:
            request.session.pop("last_member_code", None)
            request.session.pop("last_member_name", None)
            request.session.pop("last_member_ts", None)
            done = False
    else:
        request.session.pop("last_member_code", None)
        request.session.pop("last_member_name", None)
        request.session.pop("last_member_ts", None)
    return render_page(
        request,
        "recensement.html",
        {
            "statuses": MEMBER_PROFILE_STATUSES,
            "housing_types": MEMBER_HOUSING_TYPES,
            "done": done,
            "member_code": member_code,
            "member_name": member_name,
            "share_text": share_text,
        },
        active_nav="recensement",
        page_title="Recensement de la communauté — ANEM Rabat",
        page_description="Inscrivez-vous en 30 secondes au recensement des étudiants, stagiaires et travailleurs nigériens de Rabat.",
    )


@router.post("/recensement")
def recensement_submit(
    request: Request,
    first_name: str = Form(...),
    last_name: str = Form(...),
    whatsapp: str = Form(...),
    email: str = Form(""),
    district: str = Form(""),
    profile_status: str = Form(""),
    housing_type: str = Form(""),
    school: str = Form(""),
    field_of_study: str = Form(""),
    website: str = Form(""),  # Honeypot anti-spam
):
    if website.strip():
        flash(request, "Merci ! Votre inscription a bien été enregistrée.", "success")
        return RedirectResponse("/recensement?ok=1", status_code=303)

    fn = first_name.strip()
    ln = last_name.strip()
    if len(fn) < 2 or len(ln) < 2:
        flash(request, "Veuillez indiquer votre prénom et votre nom.", "error")
        return RedirectResponse("/recensement", status_code=303)

    clean_email = email.strip()
    email_parts = clean_email.split("@")
    if (
        not clean_email
        or len(email_parts) != 2
        or not email_parts[0]
        or "." not in email_parts[1]
        or len(email_parts[1].split(".")[-1]) < 2
    ):
        flash(request, "Veuillez indiquer une adresse email valide.", "error")
        return RedirectResponse("/recensement", status_code=303)

    clean_status = profile_status.strip()
    if clean_status not in MEMBER_PROFILE_STATUSES:
        flash(request, "Veuillez sélectionner votre statut.", "error")
        return RedirectResponse("/recensement", status_code=303)

    clean_housing = housing_type.strip()
    if clean_housing not in MEMBER_HOUSING_TYPES:
        flash(request, "Veuillez sélectionner votre type de logement.", "error")
        return RedirectResponse("/recensement", status_code=303)

    clean_district = district.strip()
    if len(clean_district) < 2:
        flash(request, "Veuillez indiquer votre quartier à Rabat, Salé ou Témara.", "error")
        return RedirectResponse("/recensement", status_code=303)

    clean_school = school.strip()
    clean_field = field_of_study.strip()
    if clean_status == "Étudiant" and (len(clean_school) < 2 or len(clean_field) < 2):
        flash(request, "Pour un étudiant, l'école / faculté et la filière sont obligatoires.", "error")
        return RedirectResponse("/recensement", status_code=303)

    if len(normalize_whatsapp(whatsapp)) < 8:
        flash(request, "Veuillez saisir un numéro WhatsApp valide (ex: +212 6XX XXX XXX ou +227 XX XX XX XX).", "error")
        return RedirectResponse("/recensement", status_code=303)

    full_name = f"{fn} {ln}".strip()
    client_ip = get_client_ip(request)
    try:
        with db_session() as conn:
            if not check_and_record_submission(conn, client_ip, "recensement", max_per_hour=30):
                flash(request, "Trop d'inscriptions envoyées récemment depuis cet appareil. Réessayez plus tard.", "warning")
                return RedirectResponse("/recensement", status_code=303)
            member_id, member_code, completed_existing = register_recensement_member(
                conn,
                full_name=full_name,
                whatsapp=whatsapp,
                school=clean_school,
                field_of_study=clean_field,
                email=clean_email,
                district=clean_district,
                profile_status=clean_status,
                housing_type=clean_housing,
            )
            try:
                enqueue_recensement_confirmation(
                    conn,
                    member_id=member_id,
                    full_name=full_name,
                    member_code=member_code,
                    whatsapp=whatsapp,
                )
            except Exception:
                # La file WhatsApp ne doit jamais bloquer ni faire echouer un recensement
                pass
    except ValueError as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/recensement", status_code=303)

    request.session["last_member_code"] = member_code
    request.session["last_member_name"] = fn
    request.session["last_member_ts"] = int(time.time())
    if completed_existing:
        flash(request, f"Merci {fn} ! Votre fiche de recensement a été complétée (ID : {member_code}).", "success")
    else:
        flash(request, f"Merci {fn} ! Vous êtes bien recensé(e) — votre ID ANEM : {member_code}.", "success")
    return RedirectResponse("/recensement?ok=1", status_code=303)


# ---------------------------------------------------------------------------
# Synthèse financière publique /transparence (404 tant que désactivée)
# ---------------------------------------------------------------------------

@router.get("/transparence")
def public_transparence_page(request: Request, year_id: int | None = Query(default=None)):
    with db_session() as conn:
        if not is_public_transparency_enabled(conn):
            raise HTTPException(status_code=404, detail="Page introuvable.")
        years = list_finance_years(conn)
        active_year = get_finance_year(conn, year_id)
        public_summary = None
        if active_year:
            full = build_annual_report(conn, active_year)
            # Filtre strictement aux totaux agrégés et catégories : ZÉRO nom, email, WhatsApp, reçu ou justificatif
            public_summary = {
                "year_label": active_year["label"],
                "start_date": active_year["start_date"],
                "end_date": active_year["end_date"],
                "status": active_year["status"],
                "opening_balance_cents": full["totals"]["opening_balance_cents"],
                "total_income_cents": full["totals"]["total_income_cents"],
                "total_expense_cents": full["totals"]["total_expense_cents"],
                "closing_balance_cents": full["totals"]["closing_balance_cents"],
                "planned_income_total": full["planned_income_total"],
                "planned_expense_total": full["planned_expense_total"],
                "income_lines": [
                    {
                        "name": ln["name"],
                        "planned_cents": ln["planned_cents"],
                        "actual_cents": ln["actual_cents"],
                        "bar_pct": ln["bar_pct"],
                    }
                    for ln in full["income_lines"]
                ],
                "expense_lines": [
                    {
                        "name": ln["name"],
                        "planned_cents": ln["planned_cents"],
                        "actual_cents": ln["actual_cents"],
                        "bar_pct": ln["bar_pct"],
                    }
                    for ln in full["expense_lines"]
                ],
            }

    return render_page(
        request,
        "transparence.html",
        {
            "years": [{"id": y["id"], "label": y["label"], "status": y["status"]} for y in years],
            "active_year_id": active_year["id"] if active_year else None,
            "summary": public_summary,
        },
        active_nav="transparence",
        page_title="Transparence financière — ANEM Rabat",
        page_description="Synthèse globale des comptes par catégorie de l'ANEM Rabat.",
    )
