"""Assistant de recherche interne ANEM Rabat (Gemini Flash-Lite + repli SQLite, zéro PII envoyée)."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import unicodedata
from typing import Any

from config import GEMINI_API_KEY, GEMINI_MODEL, build_whatsapp_url, format_whatsapp_display
from models import (
    TRAVEL_AD_TYPES,
    check_and_record_submission,
    format_date_fr,
    get_settings_map,
)

# Cache mémoire simple sur les requêtes fréquentes (8 min pour IA, 45s pour repli)
_CACHE_LOCK = threading.Lock()
_SEARCH_CACHE: dict[str, tuple[float, float, dict[str, Any]]] = {}
_CATALOG_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_CATALOG_CACHE_TTL_S = 60.0
_SEARCH_CACHE_TTL_S = 480.0
_SEARCH_FALLBACK_TTL_S = 45.0
_SEARCH_CACHE_MAX = 120
AI_RATE_LIMIT_PER_HOUR = 10

_GENAI_CLIENT = None

# Fiches institutionnelles publiques (sans aucune donnée personnelle)
STATIC_GUIDE_PAGES: list[dict[str, Any]] = [
    {
        "id": "carte-sejour-prive",
        "title": "Carte de séjour — Étudiant Privé (11 pièces & homologation)",
        "badge": "Démarches",
        "meta": "Guichet homologation : Lun & Mer 09h30–12h30, Ven 09h30–12h00 • Timbre 100 DH (1 an) / 300 DH (3 ans)",
        "excerpt": "Liste complète des pièces pour les écoles privées : passeport légalisé, attestation homologuée, bail, REDAL, certificat médical, casier judiciaire et 7 photos.",
        "url": "/carte-sejour",
        "keywords": "carte sejour titre prive homologation ecole timbre 100 300 dh renouvellement premiere demande papier dossier prefecture moqataa",
    },
    {
        "id": "carte-sejour-public",
        "title": "Carte de séjour — Étudiant Public / Boursier AMCI",
        "badge": "Démarches",
        "meta": "L'attestation de cité universitaire remplace le bail, la facture REDAL et la quittance de loyer",
        "excerpt": "Liste interactive des pièces pour les facultés publiques et boursiers (option résidence en cité universitaire incluse).",
        "url": "/carte-sejour",
        "keywords": "carte sejour public boursier amci cite universitaire faculte attestation hebergement timbre renouvellement dossier",
    },
    {
        "id": "guide-urgences",
        "title": "Urgences Maroc (19, 15, 177) & Ambassade du Niger",
        "badge": "Guide",
        "meta": "Police 19 • Pompiers/Ambulance 15 • Gendarmerie 177 • Ambassade du Niger à Souissi, Rabat",
        "excerpt": "Numéros d'urgence, adresse, horaires, téléphone et localisation Google Maps de l'Ambassade du Niger au Maroc.",
        "url": "/guide",
        "keywords": "urgence police 19 pompier ambulance 15 gendarmerie 177 ambassade niger souissi sidi larbi passeport consulat aide",
    },
    {
        "id": "guide-installation",
        "title": "Guide du nouvel arrivant : SIM, banque, tramway & quartiers",
        "badge": "Guide",
        "meta": "Tramway 7 DH (carte étudiant 160 DH/mois, moins de 26 ans) • Bus ALSA 6,5 DH • SIM & Banque",
        "excerpt": "L'essentiel pour vos premiers jours à Rabat : carte SIM, compte bancaire étudiant, tramway (7 DH / carte 160 DH avec attestation, photo et fiche cachetée par l'école), bus (6,5 DH) et quartiers.",
        "url": "/guide",
        "keywords": "nouvel arrivant sim inwi orange maroc telecom banque cih compte tramway 7 dh 160 abonnement 26 ans fiche bus alsa 6.5 taxi quartier agdal irfane sale hassan ocean",
    },
    {
        "id": "bureau",
        "title": "Bureau Exécutif ANEM Rabat & contacts WhatsApp",
        "badge": "Association",
        "meta": "Secrétaire Général, Chargé Académique, Communication, Sportif et membres élus",
        "excerpt": "Consultez le trombinoscope du bureau en cours ou écrivez directement au responsable concerné.",
        "url": "/bureau",
        "keywords": "bureau sg secretaire general responsable contact whatsapp equipe membres president comite",
    },
    {
        "id": "support-technique",
        "title": "Support technique & Aide — Portail ANEM Rabat",
        "badge": "Support & Aide",
        "meta": "Bug, formulaire bloqué, annonce, recensement, vidéo ou question technique • WhatsApp direct",
        "excerpt": "Besoin d'aide sur le site, un problème technique ou une autre demande ? Écrivez directement au support sur WhatsApp.",
        "url": "/contact",
        "keywords": "support technique aide assistance bug erreur probleme panne bloque recensement connexion mot de passe formulaire photo video annonce question contact admin depannage sos help autre",
    },
]


def invalidate_search_cache() -> None:
    """Purge le cache des réponses et du catalogue après publication/suppression d'annonce."""
    global _CATALOG_CACHE
    with _CACHE_LOCK:
        _SEARCH_CACHE.clear()
        _CATALOG_CACHE = None


def _normalize_query(q: str) -> str:
    nfkd = unicodedata.normalize("NFKD", q.lower()).encode("ascii", "ignore").decode("ascii")
    return " ".join(re.findall(r"[a-z0-9]+", nfkd))


def get_genai_client():
    global _GENAI_CLIENT
    if not GEMINI_API_KEY:
        return None
    if _GENAI_CLIENT is None:
        from google import genai

        _GENAI_CLIENT = genai.Client(api_key=GEMINI_API_KEY, http_options={"timeout": 9500})
    return _GENAI_CLIENT


def build_sanitized_catalog(conn: sqlite3.Connection, *, use_cache: bool = True) -> list[dict[str, Any]]:
    """
    Construit un index public ÉPURÉ pour Gemini (mis en cache 60 s en RAM).
    CONFIDENTIALITÉ : ne contient JAMAIS de numéro WhatsApp, ni nom complet d'étudiant,
    ni table members/feedback.
    """
    global _CATALOG_CACHE
    now = time.monotonic()
    with _CACHE_LOCK:
        if use_cache and _CATALOG_CACHE is not None and (now - _CATALOG_CACHE[0]) < _CATALOG_CACHE_TTL_S:
            return _CATALOG_CACHE[1]

    catalog: list[dict[str, Any]] = []

    # 1. Fiches institutionnelles
    for page in STATIC_GUIDE_PAGES:
        catalog.append(
            {
                "m": "page",
                "id": page["id"],
                "t": page["title"],
                "info": page["meta"],
            }
        )

    # 2. Logements actifs (30j max) — SANS contact_name ni whatsapp
    h_rows = conn.execute(
        """
        SELECT id, title, district, price_dh, housing_type, public_cible, bail_legalisable
        FROM housing_listings
        WHERE status = 'approved'
          AND COALESCE(approved_at, created_at) >= datetime('now', '-30 days')
        ORDER BY COALESCE(approved_at, created_at) DESC
        LIMIT 35
        """
    ).fetchall()
    for r in h_rows:
        catalog.append(
            {
                "m": "logement",
                "id": str(r["id"]),
                "t": r["title"][:90],
                "type": r["housing_type"],
                "q": r["district"],
                "p": f"{r['price_dh']} DH",
                "c": r["public_cible"] or "Mixte",
                "b": "bail" if r["bail_legalisable"] else "",
            }
        )

    # 3. Colis / Kilos / Valises à venir — SANS contact_name ni whatsapp
    c_rows = conn.execute(
        """
        SELECT id, ad_type, title, departure_city, arrival_city, travel_date, capacity_or_weight, price_text
        FROM travel_ads
        WHERE status = 'approved'
          AND travel_date >= date('now', 'localtime')
        ORDER BY travel_date ASC
        LIMIT 30
        """
    ).fetchall()
    for r in c_rows:
        catalog.append(
            {
                "m": "colis",
                "id": str(r["id"]),
                "t": r["title"][:90],
                "type": TRAVEL_AD_TYPES.get(r["ad_type"], r["ad_type"]),
                "r": f"{r['departure_city']} -> {r['arrival_city']}",
                "d": r["travel_date"],
                "cap": (r["capacity_or_weight"] or "")[:40],
                "p": (r["price_text"] or "")[:30],
            }
        )

    # 4. Services communautaires actifs (60j max) — SANS whatsapp
    s_rows = conn.execute(
        """
        SELECT id, business_name, category, district, price_hint
        FROM community_services
        WHERE status = 'approved'
          AND expires_at >= datetime('now')
        ORDER BY created_at DESC
        LIMIT 35
        """
    ).fetchall()
    for r in s_rows:
        catalog.append(
            {
                "m": "services",
                "id": str(r["id"]),
                "t": r["business_name"][:90],
                "cat": r["category"],
                "q": r["district"],
                "p": (r["price_hint"] or "")[:30],
            }
        )

    # 5. Prochains événements
    e_rows = conn.execute(
        """
        SELECT id, title, event_date, location
        FROM events
        WHERE event_date >= date('now', 'localtime')
        ORDER BY event_date ASC
        LIMIT 12
        """
    ).fetchall()
    for r in e_rows:
        catalog.append(
            {
                "m": "evenements",
                "id": str(r["id"]),
                "t": r["title"][:90],
                "d": r["event_date"],
                "l": r["location"][:60],
            }
        )

    if use_cache:
        with _CACHE_LOCK:
            _CATALOG_CACHE = (now, catalog)
    return catalog


def hydrate_matches(conn: sqlite3.Connection, matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Recharge localement depuis SQLite par lots (zéro N+1) les vraies cartes avec boutons WhatsApp."""
    ordered: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    ids_by_mod: dict[str, list[int]] = {"logement": [], "colis": [], "services": [], "evenements": []}

    for entry in matches[:6]:
        mod = str(entry.get("module") or entry.get("m") or "").strip().lower()
        raw_id = str(entry.get("id") or "").strip()
        key = (mod, raw_id)
        if not mod or not raw_id or key in seen:
            continue
        seen.add(key)
        ordered.append(key)
        if mod in ids_by_mod and raw_id.isdigit():
            ids_by_mod[mod].append(int(raw_id))

    if not ordered:
        return []

    settings = get_settings_map(conn)
    page_map = {p["id"]: p for p in STATIC_GUIDE_PAGES}
    by_key: dict[tuple[str, str], dict[str, Any]] = {}

    # 1. Batch logements actifs
    if ids_by_mod["logement"]:
        ph = ",".join("?" for _ in ids_by_mod["logement"])
        for r in conn.execute(
            f"""
            SELECT id, title, district, price_dh, housing_type, public_cible, description, contact_name, whatsapp
            FROM housing_listings
            WHERE id IN ({ph}) AND status = 'approved'
              AND COALESCE(approved_at, created_at) >= datetime('now', '-30 days')
            """,
            ids_by_mod["logement"],
        ).fetchall():
            poster = (r["contact_name"] or "").strip()
            greet = f"Bonjour {poster}," if poster else "Bonjour,"
            wa_msg = f"{greet} je vous contacte suite à votre annonce sur ANEM Rabat : {r['title']} ({r['district']} — {r['price_dh']} DH/mois)."
            by_key[("logement", str(r["id"]))] = {
                "module": "logement",
                "badge": f"Logement • {r['price_dh']} DH/mois",
                "title": r["title"],
                "meta": f"{r['housing_type']} • {r['district']} • {r['public_cible'] or 'Mixte'}",
                "excerpt": r["description"][:150],
                "url": f"/logement#logement-{r['id']}",
                "url_label": "Voir sur Logement",
                "whatsapp_url": build_whatsapp_url(r["whatsapp"], wa_msg),
                "whatsapp_label": f"Contacter {poster}" if poster else "WhatsApp",
            }

    # 2. Batch colis actifs
    if ids_by_mod["colis"]:
        ph = ",".join("?" for _ in ids_by_mod["colis"])
        for r in conn.execute(
            f"""
            SELECT id, ad_type, title, departure_city, arrival_city, travel_date, price_text, description, contact_name, whatsapp
            FROM travel_ads
            WHERE id IN ({ph}) AND status = 'approved' AND travel_date >= date('now', 'localtime')
            """,
            ids_by_mod["colis"],
        ).fetchall():
            date_fr = format_date_fr(r["travel_date"])
            poster = (r["contact_name"] or "").strip()
            greet = f"Bonjour {poster}," if poster else "Bonjour,"
            wa_msg = f"{greet} je vous contacte suite à votre annonce sur ANEM Rabat : {r['title']} ({r['departure_city']} → {r['arrival_city']} — {date_fr})."
            price = f" • {r['price_text']}" if r["price_text"] else ""
            by_key[("colis", str(r["id"]))] = {
                "module": "colis",
                "badge": TRAVEL_AD_TYPES.get(r["ad_type"], "Colis"),
                "title": r["title"],
                "meta": f"{r['departure_city']} → {r['arrival_city']} • {date_fr}{price}",
                "excerpt": r["description"][:150],
                "url": f"/colis#colis-{r['id']}",
                "url_label": "Voir sur Colis",
                "whatsapp_url": build_whatsapp_url(r["whatsapp"], wa_msg),
                "whatsapp_label": f"Contacter {poster}" if poster else "WhatsApp",
            }

    # 3. Batch services actifs
    if ids_by_mod["services"]:
        ph = ",".join("?" for _ in ids_by_mod["services"])
        for r in conn.execute(
            f"""
            SELECT id, business_name, category, district, price_hint, description, whatsapp
            FROM community_services
            WHERE id IN ({ph}) AND status = 'approved' AND expires_at >= datetime('now')
            """,
            ids_by_mod["services"],
        ).fetchall():
            wa_msg = f"Bonjour, je vous contacte via ANEM Rabat au sujet de votre service « {r['business_name']} » ({r['category']} — {r['district']})."
            price = f" • {r['price_hint']}" if r["price_hint"] else ""
            by_key[("services", str(r["id"]))] = {
                "module": "services",
                "badge": f"Service • {r['category']}",
                "title": r["business_name"],
                "meta": f"{r['district']}{price}",
                "excerpt": r["description"][:150],
                "url": f"/services#service-{r['id']}",
                "url_label": "Voir sur Services",
                "whatsapp_url": build_whatsapp_url(r["whatsapp"], wa_msg),
                "whatsapp_label": "WhatsApp",
            }

    # 4. Batch événements
    if ids_by_mod["evenements"]:
        ph = ",".join("?" for _ in ids_by_mod["evenements"])
        for r in conn.execute(
            f"SELECT id, title, event_date, start_time, location, description FROM events WHERE id IN ({ph})",
            ids_by_mod["evenements"],
        ).fetchall():
            by_key[("evenements", str(r["id"]))] = {
                "module": "evenements",
                "badge": "Événement",
                "title": r["title"],
                "meta": f"{format_date_fr(r['event_date'])} ({r['start_time']}) • {r['location']}",
                "excerpt": r["description"][:150],
                "url": f"/evenements#event-{r['id']}",
                "url_label": "Détails & inscription",
                "whatsapp_url": "",
                "whatsapp_label": "",
            }

    cards: list[dict[str, Any]] = []
    for mod, raw_id in ordered:
        if mod == "page" and raw_id in page_map:
            p = dict(page_map[raw_id])
            wa_url = ""
            wa_label = ""
            url_label = "Ouvrir la page"
            if raw_id == "carte-sejour-prive" and settings.get("homologation_horaires"):
                p["meta"] = f"Guichet homologation : {settings['homologation_horaires']}"
            elif raw_id == "support-technique":
                support_wa = (settings.get("whatsapp_support") or "+212 770 010 264").strip()
                disp = format_whatsapp_display(support_wa)
                p["meta"] = f"Assistance technique & autres demandes • {disp}"
                wa_url = build_whatsapp_url(
                    support_wa,
                    "Bonjour, j'ai besoin d'aide / support technique sur le site ANEM Rabat.",
                )
                wa_label = f"Support {disp}"
                url_label = "Page Contact"
            cards.append(
                {
                    "module": "page",
                    "badge": p["badge"],
                    "title": p["title"],
                    "meta": p["meta"],
                    "excerpt": p["excerpt"],
                    "url": p["url"],
                    "url_label": url_label,
                    "whatsapp_url": wa_url,
                    "whatsapp_label": wa_label,
                }
            )
        elif (mod, raw_id) in by_key:
            cards.append(by_key[(mod, raw_id)])

    return cards


_STOPWORDS = {
    "de", "du", "la", "le", "les", "un", "une", "des", "au", "aux", "en", "et", "ou",
    "sur", "dans", "pour", "vers", "avec", "sans", "par", "que", "qui", "quoi", "est",
    "je", "tu", "il", "on", "nous", "vous", "mon", "ma", "mes", "son", "sa", "ses",
    "cherche", "chercher", "besoin", "comment", "trouver", "voir", "info", "infos",
}


def _score_tokens(tokens: list[str], text: str) -> int:
    if not tokens:
        return 0
    hay = _normalize_query(text)
    if not hay:
        return 0
    hay_words = set(hay.split())
    score = 0
    for tok in tokens:
        if tok in hay_words:
            score += 3
        elif tok in hay:
            score += 2
        elif len(tok) >= 4 and any(w.startswith(tok[:4]) for w in hay_words):
            score += 1
    return score


def local_sqlite_search(conn: sqlite3.Connection, query: str) -> dict[str, Any]:
    """Repli 100 % local SQLite + fiches pratiques (instantané en cas de 429, timeout ou quota IP)."""
    norm = _normalize_query(query)
    raw_tokens = [t for t in norm.split() if len(t) >= 2]
    tokens = [t for t in raw_tokens if t not in _STOPWORDS] or raw_tokens
    scored: list[tuple[int, str, str]] = []

    # 1. Fiches pratiques & démarches
    for p in STATIC_GUIDE_PAGES:
        s = _score_tokens(tokens, f"{p['title']} {p['meta']} {p['keywords']}")
        if s >= 2:
            scored.append((s, "page", p["id"]))

    # 2. Logements actifs (30j)
    for r in conn.execute(
        """
        SELECT id, title, district, housing_type, public_cible, description
        FROM housing_listings
        WHERE status = 'approved' AND COALESCE(approved_at, created_at) >= datetime('now', '-30 days')
        ORDER BY COALESCE(approved_at, created_at) DESC
        LIMIT 60
        """
    ).fetchall():
        s = _score_tokens(
            tokens,
            f"logement colocation studio chambre {r['title']} {r['district']} {r['housing_type']} {r['public_cible']} {r['description']}",
        )
        if s >= 2:
            scored.append((s, "logement", str(r["id"])))

    # 3. Colis, kilos & valises à venir
    for r in conn.execute(
        """
        SELECT id, ad_type, title, departure_city, arrival_city, capacity_or_weight, description
        FROM travel_ads
        WHERE status = 'approved' AND travel_date >= date('now', 'localtime')
        ORDER BY travel_date ASC
        LIMIT 60
        """
    ).fetchall():
        type_lbl = TRAVEL_AD_TYPES.get(r["ad_type"], r["ad_type"])
        s = _score_tokens(
            tokens,
            f"colis kilos kg valise voyage bagage {type_lbl} {r['title']} {r['departure_city']} {r['arrival_city']} {r['capacity_or_weight']} {r['description']}",
        )
        if s >= 2:
            scored.append((s, "colis", str(r["id"])))

    # 4. Services & business actifs (60j)
    for r in conn.execute(
        """
        SELECT id, business_name, category, district, description
        FROM community_services
        WHERE status = 'approved' AND expires_at >= datetime('now')
        ORDER BY created_at DESC
        LIMIT 60
        """
    ).fetchall():
        s = _score_tokens(
            tokens,
            f"service business {r['business_name']} {r['category']} {r['district']} {r['description']}",
        )
        if s >= 2:
            scored.append((s, "services", str(r["id"])))

    # 5. Prochains événements
    for r in conn.execute(
        """
        SELECT id, title, location, description
        FROM events
        WHERE event_date >= date('now', 'localtime')
        ORDER BY event_date ASC
        LIMIT 20
        """
    ).fetchall():
        s = _score_tokens(tokens, f"evenement activite {r['title']} {r['location']} {r['description']}")
        if s >= 2:
            scored.append((s, "evenements", str(r["id"])))

    scored.sort(key=lambda x: x[0], reverse=True)
    matches = [{"module": mod, "id": rid} for _, mod, rid in scored[:5]]
    cards = hydrate_matches(conn, matches)
    if cards:
        answer = f"Voici {len(cards)} résultat{'s' if len(cards) > 1 else ''} trouvé{'s' if len(cards) > 1 else ''} sur le site ANEM Rabat."
    else:
        cards = hydrate_matches(conn, [{"module": "page", "id": "support-technique"}])
        answer = "Aucun résultat exact pour cette recherche. Essayez un autre mot-clé ou contactez directement le support technique ci-dessous."

    return {"answer": answer, "cards": cards, "source": "local"}


def search_site_with_ai(
    conn: sqlite3.Connection,
    query: str,
    *,
    client_ip: str,
    allow_ai: bool = True,
) -> dict[str, Any]:
    """
    Recherche intelligente avec Gemini (gemini-3.5-flash-lite), protégée par :
    - Cache mémoire (8 min) sur les questions fréquentes
    - Limite par IP (10 appels IA/heure -> bascule transparente SQLite)
    - Repli SQLite automatique en cas d'erreur 429, timeout ou clé absente
    - Zéro PII (ni WhatsApp ni nom complet) envoyée à Google.
    """
    clean_q = query.strip()[:160]
    if len(clean_q) < 2:
        return {"answer": "Tapez au moins 2 caractères pour lancer la recherche.", "cards": [], "source": "local"}

    norm_key = _normalize_query(clean_q)
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _SEARCH_CACHE.get(norm_key)
    if cached and now < cached[0]:
        out = dict(cached[2])
        out["source"] = "cache"
        return out

    client = get_genai_client() if allow_ai else None
    can_use_ai = False
    if client is not None:
        try:
            can_use_ai = check_and_record_submission(
                conn, client_ip, "ai_search", max_per_hour=AI_RATE_LIMIT_PER_HOUR
            )
            # Libère immédiatement le verrou d'écriture SQLite avant l'appel réseau externe Gemini
            if conn.in_transaction:
                conn.commit()
        except sqlite3.OperationalError:
            if conn.in_transaction:
                conn.rollback()
            can_use_ai = False

    result: dict[str, Any] | None = None
    if can_use_ai:
        try:
            from google.genai import types

            catalog = build_sanitized_catalog(conn)
            prompt = (
                "Tu es l'assistant de recherche interne du portail ANEM Rabat (étudiants nigériens à Rabat).\n"
                "Règles strictes :\n"
                "1. Réponds UNIQUEMENT à partir du catalogue JSON ci-dessous, sans jamais rien inventer.\n"
                "2. Retourne uniquement un objet JSON valide avec deux clés :\n"
                '   - "answer": 1 à 2 phrases courtes, naturelles et utiles en français.\n'
                '   - "matches": tableau (0 à 5 éléments max) de {"module": "logement|colis|services|evenements|page", "id": "..."} '
                "triés par pertinence.\n"
                f"Question utilisateur : {clean_q}\n"
                f"Catalogue ANEM Rabat : {json.dumps(catalog, ensure_ascii=False)}"
            )
            resp = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.1,
                    max_output_tokens=320,
                ),
            )
            parsed = json.loads((resp.text or "").strip())
            if not isinstance(parsed, dict):
                raise ValueError("Réponse JSON inattendue")
            answer = str(parsed.get("answer") or "").strip()[:320]
            raw_matches = parsed.get("matches") if isinstance(parsed.get("matches"), list) else []
            cards = hydrate_matches(conn, raw_matches)

            # Si Gemini n'a renvoyé aucun ID valide mais que SQLite trouve des correspondances, complète proprement
            if not cards:
                local_fb = local_sqlite_search(conn, clean_q)
                if local_fb["cards"]:
                    cards = local_fb["cards"]
            if not answer:
                answer = (
                    f"Voici {len(cards)} résultat{'s' if len(cards) > 1 else ''} sur ANEM Rabat."
                    if cards
                    else "Aucun résultat exact pour le moment. Contactez le support technique si besoin."
                )
            result = {"answer": answer, "cards": cards, "source": "ai"}
        except Exception:
            # Repli silencieux sur SQLite en cas de 429, timeout ou erreur réseau
            result = None

    if result is None:
        result = local_sqlite_search(conn, clean_q)

    # Stockage cache mémoire borné (8 min pour IA, 45s pour repli local)
    ttl = _SEARCH_CACHE_TTL_S if result["source"] == "ai" else _SEARCH_FALLBACK_TTL_S
    with _CACHE_LOCK:
        if len(_SEARCH_CACHE) >= _SEARCH_CACHE_MAX:
            oldest_key = min(_SEARCH_CACHE, key=lambda k: _SEARCH_CACHE[k][1])
            _SEARCH_CACHE.pop(oldest_key, None)
        _SEARCH_CACHE[norm_key] = (now + ttl, now, result)
    return result
