"""Point d'entrée FastAPI de l'application web ANEM Rabat."""

from __future__ import annotations

from collections import deque
from contextlib import asynccontextmanager
import logging
import mimetypes
import threading
import time

# Garantit les types MIME modernes (Windows / conteneurs Linux minimaux) pour nosniff et GZip
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/avif", ".avif")
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/webm", ".webm")

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from config import (
    DATABASE_PATH,
    HTTPS_ONLY,
    IS_DEFAULT_ADMIN_PASSWORD,
    IS_DEFAULT_SECRET_KEY,
    SECRET_KEY,
    STATIC_DIR,
    check_session_idle,
)
import config as app_config
from database import close_thread_connection, init_db
from media import ensure_upload_dirs
from routers import render_page
from routers.admin import router as admin_router
from routers.finance import router as finance_router
from routers.public import router as public_router
from seed import seed_all
from whatsapp_outbox import WhatsAppOutboxWorker

logger = logging.getLogger("anemrabat")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_upload_dirs()
    if not DATABASE_PATH.is_file():
        seed_all()
    else:
        init_db()
    if IS_DEFAULT_SECRET_KEY:
        logger.warning(
            "SECURITE : SECRET_KEY utilise la valeur de developpement par defaut. "
            "Definissez une vraie SECRET_KEY aleatoire dans .env en production."
        )
    if HTTPS_ONLY and IS_DEFAULT_ADMIN_PASSWORD:
        logger.warning(
            "SECURITE : ADMIN_PASSWORD_HASH utilise le mot de passe par defaut. "
            "Assurez-vous de l'avoir change dans /admin/settings."
        )
    wa_worker: WhatsAppOutboxWorker | None = None
    if app_config.WA_ENABLED:
        wa_worker = WhatsAppOutboxWorker()
        wa_worker.start()
    try:
        yield
    finally:
        if wa_worker is not None:
            await wa_worker.stop()
        close_thread_connection()


app = FastAPI(
    title="ANEM Rabat",
    description="Portail associatif des Nigériens Élèves, Étudiants et Stagiaires au Maroc — Sous-section Rabat",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)

_RL_LOCK = threading.Lock()
_RL_BUCKETS: dict[tuple[str, str], deque[float]] = {}
_RL_LAST_PRUNE = 0.0

_RL_SKIP_PREFIXES = ("/static/",)
_RL_SKIP_EXACT = {"/favicon.ico", "/sw.js", "/manifest.webmanifest", "/robots.txt"}


def reset_rate_limiter() -> None:
    """Vide les compteurs en mémoire du rate-limiter (utile pour les tests)."""
    with _RL_LOCK:
        _RL_BUCKETS.clear()


def _extract_scope_ip(scope: Scope) -> str:
    client = scope.get("client")
    direct_host = client[0] if client and client[0] else ""
    if direct_host in ("127.0.0.1", "::1"):
        cf_ip = ""
        real_ip = ""
        forwarded = ""
        for raw_name, raw_val in scope.get("headers") or ():
            lname = raw_name.lower()
            if lname == b"cf-connecting-ip" and not cf_ip:
                cf_ip = raw_val.decode("latin-1", "ignore").strip()
            elif lname == b"x-real-ip" and not real_ip:
                real_ip = raw_val.decode("latin-1", "ignore").strip()
            elif lname == b"x-forwarded-for" and not forwarded:
                forwarded = raw_val.decode("latin-1", "ignore").split(",", 1)[0].strip()
        picked = cf_ip or real_ip or forwarded
        if picked:
            return picked[:64]
    return direct_host[:64] if direct_host else "unknown"


def _check_sliding_limit(ip: str, bucket: str, limit: int, window_s: float, now: float) -> int:
    """Retourne 0 si autorisé, ou le délai Retry-After (en secondes) si bloqué."""
    global _RL_LAST_PRUNE
    key = (ip, bucket)
    with _RL_LOCK:
        if (now - _RL_LAST_PRUNE > 120.0 and len(_RL_BUCKETS) > 1000) or len(_RL_BUCKETS) > 5000:
            stale = [k for k, dq in _RL_BUCKETS.items() if not dq or (now - dq[-1]) > 360.0]
            for k in stale:
                _RL_BUCKETS.pop(k, None)
            _RL_LAST_PRUNE = now

        dq = _RL_BUCKETS.get(key)
        if dq is None:
            dq = deque()
            _RL_BUCKETS[key] = dq
        cutoff = now - window_s
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= limit:
            retry_after = max(1, int(window_s - (now - dq[0])) + 1)
            return retry_after
        dq.append(now)
        return 0


class RateLimitMiddleware:
    """Protection globale anti-flood et anti-brute-force (ASGI pur, zéro accès SQLite en cas de 429)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        if path in _RL_SKIP_EXACT or path.startswith(_RL_SKIP_PREFIXES):
            await self.app(scope, receive, send)
            return

        method: str = (scope.get("method") or "GET").upper()
        ip = _extract_scope_ip(scope)
        now = time.monotonic()

        # Plafonds calibrés pour absorber un Wi-Fi partagé (Cité U / amphi) tout en bloquant le flood
        rules: list[tuple[str, int, float]] = [("global_req", 240, 60.0)]
        if method in ("POST", "PUT", "DELETE", "PATCH"):
            rules.append(("global_post", 60, 60.0))
        if path == "/admin/login" and method == "POST":
            rules.append(("login_post", 10, 300.0))
        elif path == "/tresorerie/login" and method == "POST":
            rules.append(("finance_login_post", 10, 300.0))
        elif path == "/api/recherche":
            rules.append(("search_api", 45, 60.0))

        retry_after = 0
        for bucket, limit, window_s in rules:
            wait_s = _check_sliding_limit(ip, bucket, limit, window_s, now)
            if wait_s > retry_after:
                retry_after = wait_s

        if retry_after > 0:
            accept = ""
            for raw_name, raw_val in scope.get("headers") or ():
                if raw_name.lower() == b"accept":
                    accept = raw_val.decode("latin-1", "ignore").lower()
                    break
            wants_json = (
                path.startswith("/api/")
                or path.startswith("/admin/affiches/")
                or ("application/json" in accept and "text/html" not in accept)
            )
            if wants_json:
                resp = JSONResponse(
                    {"detail": f"Trop de requêtes. Réessayez dans {retry_after} s."},
                    status_code=429,
                    headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
                )
            else:
                wait_txt = (
                    f"{(retry_after + 59) // 60} minute(s)"
                    if retry_after >= 60
                    else f"{retry_after} seconde(s)"
                )
                html = (
                    "<!DOCTYPE html><html lang='fr'><head><meta charset='UTF-8'>"
                    "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                    "<title>Trop de requêtes — ANEM Rabat</title>"
                    "<style>body{font-family:system-ui,sans-serif;background:#F6F9F7;color:#11231C;display:grid;place-items:center;min-height:100vh;margin:0;padding:1rem}"
                    ".box{max-width:460px;background:#fff;border:1px solid #D7E3DC;border-radius:16px;padding:1.6rem;text-align:center;box-shadow:0 10px 28px rgba(15,76,58,.08)}"
                    "h1{margin:0 0 .5rem;font-size:1.25rem;color:#0F4C3A}p{margin:0 0 1.1rem;color:#475B53;line-height:1.5}"
                    "a{display:inline-block;padding:.65rem 1.2rem;border-radius:10px;background:#0F4C3A;color:#fff;text-decoration:none;font-weight:700}</style></head>"
                    f"<body><div class='box'><h1>Trop de demandes rapides</h1>"
                    f"<p>Pour protéger le site ANEM Rabat, votre accès est temporairement ralenti. Réessayez dans {wait_txt}.</p>"
                    "<a href='/'>Retour à l’accueil</a></div></body></html>"
                )
                resp = HTMLResponse(
                    html,
                    status_code=429,
                    headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
                )
            await resp(scope, receive, send)
            return

        await self.app(scope, receive, send)


class CacheAndSecurityHeadersMiddleware:
    """Middleware ASGI léger : en-têtes de sécurité et Cache-Control sans surcoût BaseHTTPMiddleware."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        query: bytes = scope.get("query_string", b"")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "SAMEORIGIN")
                headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
                headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
                if HTTPS_ONLY:
                    headers.setdefault(
                        "Strict-Transport-Security",
                        "max-age=31536000; includeSubDomains",
                    )
                headers.setdefault(
                    "Content-Security-Policy",
                    "default-src 'self'; "
                    "script-src 'self' 'unsafe-inline'; "
                    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                    "font-src 'self' https://fonts.gstatic.com data:; "
                    "img-src 'self' data: blob: https://drive.google.com https://*.googleusercontent.com; "
                    "media-src 'self' blob: data:; "
                    "connect-src 'self'; "
                    "object-src 'none'; "
                    "base-uri 'self'; "
                    "form-action 'self'; "
                    "frame-ancestors 'self'",
                )

                if path.startswith("/admin"):
                    headers["Cache-Control"] = "no-store"
                    headers["X-Robots-Tag"] = "noindex, nofollow"
                elif path.startswith("/tresorerie"):
                    headers["Cache-Control"] = "private, no-store"
                    headers["Referrer-Policy"] = "no-referrer"
                    headers["X-Robots-Tag"] = "noindex, nofollow"
                elif path.startswith("/annonce/"):
                    headers["Cache-Control"] = "no-store"
                    headers["Referrer-Policy"] = "no-referrer"
                    headers["X-Robots-Tag"] = "noindex, nofollow"
                elif path.startswith("/static/uploads/"):
                    headers.setdefault("Cache-Control", "public, max-age=86400, must-revalidate")
                elif path.startswith("/static/") and b"v=" in query:
                    headers["Cache-Control"] = "public, max-age=31536000, immutable"
                elif path.startswith("/static/"):
                    headers.setdefault("Cache-Control", "public, max-age=3600")
            await send(message)

        await self.app(scope, receive, send_with_headers)


_CLIENT_HTML_PATHS = {
    "/",
    "/guide",
    "/carte-sejour",
    "/logement",
    "/colis",
    "/services",
    "/evenements",
    "/galerie",
    "/bureau",
    "/contact",
    "/recensement",
    "/transparence",
}


class SpaceIsolationMiddleware:
    """Empêche une session Admin ou Trésorerie active de retourner sur les pages publiques client sans se déconnecter."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET")
        path = (scope.get("path", "") or "/").rstrip("/") or "/"
        if method in ("GET", "HEAD") and path in _CLIENT_HTML_PATHS:
            session = scope.get("session")
            if isinstance(session, dict) and (session.get("admin_user") or session.get("finance_user_id")):
                if check_session_idle(session):
                    target = "/admin" if session.get("admin_user") else "/tresorerie"
                    response = RedirectResponse(
                        target,
                        status_code=303,
                        headers={"Cache-Control": "no-store"},
                    )
                    await response(scope, receive, send)
                    return

        await self.app(scope, receive, send)


# Compression GZip automatique (~75-80 % d'économie sur HTML, CSS, JS et JSON ; médias déjà compressés exclus)
app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=6)
app.add_middleware(SpaceIsolationMiddleware)

app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    session_cookie="anemrabat_session",
    same_site="lax",
    https_only=HTTPS_ONLY,
    max_age=60 * 60 * 12,  # 12 heures
)

app.add_middleware(RateLimitMiddleware)
app.add_middleware(CacheAndSecurityHeadersMiddleware)


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

app.include_router(public_router)
app.include_router(admin_router)
app.include_router(finance_router)


def _wants_json(request: Request) -> bool:
    path = request.url.path
    accept = (request.headers.get("accept") or "").lower()
    return path.startswith("/api/") or path.startswith("/admin/affiches/") or (
        "application/json" in accept and "text/html" not in accept
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    if _wants_json(request):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    if exc.status_code == 404:
        return render_page(
            request,
            "404.html",
            page_title="Page introuvable — ANEM Rabat",
            status_code=404,
        )
    titles = {
        400: "Requête invalide",
        401: "Connexion requise",
        403: "Accès refusé ou session expirée",
        413: "Fichier trop volumineux",
        429: "Trop de demandes",
    }
    return render_page(
        request,
        "404.html",
        {
            "error_code": exc.status_code,
            "error_title": titles.get(exc.status_code, f"Erreur {exc.status_code}"),
            "error_detail": exc.detail,
        },
        page_title=f"Erreur {exc.status_code} — ANEM Rabat",
        status_code=exc.status_code,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, _exc: RequestValidationError):
    if _wants_json(request):
        return JSONResponse({"detail": "Paramètres de requête invalides."}, status_code=422)
    return render_page(
        request,
        "404.html",
        {
            "error_code": 400,
            "error_title": "Informations incomplètes ou invalides",
            "error_detail": "Certains champs ou paramètres de cette page ne sont pas valides. Revenez en arrière et réessayez.",
        },
        page_title="Requête invalide — ANEM Rabat",
        status_code=400,
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Erreur interne inattendue sur %s %s: %s", request.method, request.url.path, exc)
    if _wants_json(request):
        return JSONResponse({"detail": "Erreur interne du serveur. Réessayez plus tard."}, status_code=500)
    return render_page(
        request,
        "404.html",
        {
            "error_code": 500,
            "error_title": "Un incident technique est survenu",
            "error_detail": "La page n'a pas pu s'afficher pour le moment. Réessayez dans quelques instants.",
        },
        page_title="Erreur serveur — ANEM Rabat",
        status_code=500,
    )
