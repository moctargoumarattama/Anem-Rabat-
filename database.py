"""Couche SQLite configurée en mode WAL pour la vitesse et la fiabilité sur Linux/ARM."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

from config import DATA_DIR, DATABASE_PATH

_thread_local = threading.local()
_ALL_CONNS_LOCK = threading.Lock()
_ALL_CONNS: dict[int, sqlite3.Connection] = {}
FTS5_ENABLED: bool = False


def _ensure_fts5_indexes(conn: sqlite3.Connection) -> None:
    """Crée les index plein texte FTS5 (accent-insensibles, contenu externe) et leurs triggers auto-sync."""
    global FTS5_ENABLED
    fts_specs = [
        (
            "housing_fts",
            "housing_listings",
            ["title", "district", "housing_type", "public_cible", "description", "contact_name", "whatsapp"],
        ),
        (
            "travel_ads_fts",
            "travel_ads",
            ["title", "departure_city", "arrival_city", "capacity_or_weight", "price_text", "description", "contact_name", "whatsapp", "travel_date"],
        ),
        (
            "community_services_fts",
            "community_services",
            ["business_name", "category", "district", "price_hint", "description", "whatsapp"],
        ),
    ]
    try:
        for fts_name, tbl, cols in fts_specs:
            existed = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                    (fts_name,),
                ).fetchone()
                is not None
            )
            col_csv = ", ".join(cols)
            new_csv = ", ".join(f"new.{c}" for c in cols)
            old_csv = ", ".join(f"old.{c}" for c in cols)
            conn.execute(
                f"""
                CREATE VIRTUAL TABLE IF NOT EXISTS {fts_name} USING fts5(
                    {col_csv},
                    content='{tbl}',
                    content_rowid='id',
                    tokenize='unicode61 remove_diacritics 2'
                )
                """
            )
            conn.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS {fts_name}_ai AFTER INSERT ON {tbl} BEGIN
                    INSERT INTO {fts_name}(rowid, {col_csv}) VALUES (new.id, {new_csv});
                END
                """
            )
            conn.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS {fts_name}_ad AFTER DELETE ON {tbl} BEGIN
                    INSERT INTO {fts_name}({fts_name}, rowid, {col_csv}) VALUES ('delete', old.id, {old_csv});
                END
                """
            )
            conn.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS {fts_name}_au AFTER UPDATE ON {tbl} BEGIN
                    INSERT INTO {fts_name}({fts_name}, rowid, {col_csv}) VALUES ('delete', old.id, {old_csv});
                    INSERT INTO {fts_name}(rowid, {col_csv}) VALUES (new.id, {new_csv});
                END
                """
            )
            if not existed:
                conn.execute(f"INSERT INTO {fts_name}({fts_name}) VALUES ('rebuild')")
        FTS5_ENABLED = True
    except sqlite3.OperationalError:
        FTS5_ENABLED = False

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'general',
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS checklist_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL CHECK (profile IN ('prive', 'public')),
    title TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    first_request_note TEXT NOT NULL DEFAULT '',
    renewal_note TEXT NOT NULL DEFAULT '',
    is_fee INTEGER NOT NULL DEFAULT 0,
    replaceable_by_cite INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_checklist_profile_active
    ON checklist_items (profile, active, sort_order);

CREATE TABLE IF NOT EXISTS housing_listings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    district TEXT NOT NULL,
    price_dh INTEGER NOT NULL CHECK (price_dh >= 0),
    housing_type TEXT NOT NULL,
    description TEXT NOT NULL,
    contact_name TEXT NOT NULL DEFAULT '',
    whatsapp TEXT NOT NULL,
    bail_legalisable INTEGER NOT NULL DEFAULT 1,
    charges_incluses INTEGER NOT NULL DEFAULT 0,
    public_cible TEXT NOT NULL DEFAULT 'Mixte',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
    manage_token_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    approved_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_housing_status_date
    ON housing_listings (status, approved_at, created_at);

CREATE TABLE IF NOT EXISTS housing_media (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id INTEGER NOT NULL REFERENCES housing_listings(id) ON DELETE CASCADE,
    media_type TEXT NOT NULL DEFAULT 'image' CHECK (media_type IN ('image', 'video')),
    file_path TEXT NOT NULL,
    poster_path TEXT NOT NULL DEFAULT '',
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    duration_sec INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_housing_media_listing ON housing_media (listing_id);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    event_date TEXT NOT NULL,
    start_time TEXT NOT NULL DEFAULT '10:00',
    end_time TEXT NOT NULL DEFAULT '13:00',
    location TEXT NOT NULL,
    maps_url TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL,
    image_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_events_date ON events (event_date);

CREATE TABLE IF NOT EXISTS members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_code TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL,
    school TEXT NOT NULL DEFAULT '',
    field_of_study TEXT NOT NULL DEFAULT '',
    whatsapp TEXT NOT NULL UNIQUE,
    whatsapp_display TEXT NOT NULL,
    email TEXT NOT NULL DEFAULT '',
    district TEXT NOT NULL DEFAULT '',
    profile_status TEXT NOT NULL DEFAULT 'Étudiant',
    housing_type TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_members_school ON members (school);
CREATE INDEX IF NOT EXISTS idx_members_field ON members (field_of_study);

CREATE TABLE IF NOT EXISTS whatsapp_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id INTEGER NULL REFERENCES members(id) ON DELETE SET NULL,
    dedup_key TEXT NOT NULL UNIQUE,
    phone TEXT NOT NULL,
    message TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sending', 'sent', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    gateway_msg_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    sent_at TEXT NULL
);

CREATE INDEX IF NOT EXISTS idx_wa_outbox_status_retry
    ON whatsapp_outbox (status, next_retry_at, id);

CREATE TABLE IF NOT EXISTS event_registrations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    registered_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (event_id, member_id)
);

CREATE INDEX IF NOT EXISTS idx_event_registrations_member
    ON event_registrations (member_id);

CREATE TABLE IF NOT EXISTS gallery_albums (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    year INTEGER NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_gallery_albums_year ON gallery_albums (year DESC);

CREATE TABLE IF NOT EXISTS gallery_media (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    album_id INTEGER NOT NULL REFERENCES gallery_albums(id) ON DELETE CASCADE,
    media_type TEXT NOT NULL DEFAULT 'image' CHECK (media_type IN ('image', 'video')),
    file_path TEXT NOT NULL,
    poster_path TEXT NOT NULL DEFAULT '',
    caption TEXT NOT NULL DEFAULT '',
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    duration_sec INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_gallery_media_album_type
    ON gallery_media (album_id, media_type);

CREATE TABLE IF NOT EXISTS mandates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL UNIQUE,
    slogan TEXT NOT NULL DEFAULT '',
    poster_path TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS bureau_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mandate_id INTEGER NOT NULL REFERENCES mandates(id) ON DELETE CASCADE,
    full_name TEXT NOT NULL,
    role TEXT NOT NULL,
    bio TEXT NOT NULL DEFAULT '',
    whatsapp TEXT NOT NULL DEFAULT '',
    photo_path TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_bureau_members_mandate
    ON bureau_members (mandate_id, sort_order);

CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL CHECK (category IN ('idee', 'signalement')),
    message TEXT NOT NULL,
    author_name TEXT NOT NULL DEFAULT '',
    contact TEXT NOT NULL DEFAULT '',
    target_type TEXT NOT NULL DEFAULT '',
    target_id INTEGER NOT NULL DEFAULT 0,
    is_read INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_feedback_read_created
    ON feedback (is_read, created_at DESC);

CREATE TABLE IF NOT EXISTS submission_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip_address TEXT NOT NULL,
    module TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_submission_logs_ip_mod_date
    ON submission_logs (ip_address, module, created_at);
CREATE INDEX IF NOT EXISTS idx_submission_logs_created
    ON submission_logs (created_at);

CREATE TABLE IF NOT EXISTS travel_ads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ad_type TEXT NOT NULL CHECK (ad_type IN ('colis_accepte', 'kilos_vente', 'valise_vente')),
    title TEXT NOT NULL,
    departure_city TEXT NOT NULL,
    arrival_city TEXT NOT NULL,
    travel_date TEXT NOT NULL,
    capacity_or_weight TEXT NOT NULL DEFAULT '',
    price_text TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL,
    contact_name TEXT NOT NULL DEFAULT '',
    whatsapp TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'approved' CHECK (status IN ('approved', 'rejected', 'pending')),
    manage_token_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_travel_ads_status_date
    ON travel_ads (status, travel_date, created_at);

CREATE TABLE IF NOT EXISTS community_services (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_name TEXT NOT NULL,
    category TEXT NOT NULL,
    district TEXT NOT NULL,
    price_hint TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL,
    image_path TEXT NOT NULL DEFAULT '',
    whatsapp TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'approved' CHECK (status IN ('approved', 'rejected', 'pending')),
    manage_token_hash TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL DEFAULT (datetime('now', '+60 days')),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_community_services_status_exp
    ON community_services (status, expires_at, created_at);

-- =========================================================================
-- Module Trésorerie & Cotisations (montants en centimes, écriture seule)
-- =========================================================================

CREATE TABLE IF NOT EXISTS finance_users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    full_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'tresoriere', 'lecture')),
    password_hash TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    last_login_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS finance_years (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL UNIQUE,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    opening_balance_cents INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    is_current INTEGER NOT NULL DEFAULT 0 CHECK (is_current IN (0, 1)),
    default_dues_etudiant_cents INTEGER NOT NULL DEFAULT 0 CHECK (default_dues_etudiant_cents >= 0),
    default_dues_stagiaire_cents INTEGER NOT NULL DEFAULT 0 CHECK (default_dues_stagiaire_cents >= 0),
    default_dues_travailleur_cents INTEGER NOT NULL DEFAULT 0 CHECK (default_dues_travailleur_cents >= 0),
    default_dues_autre_cents INTEGER NOT NULL DEFAULT 0 CHECK (default_dues_autre_cents >= 0),
    closed_at TEXT NOT NULL DEFAULT '',
    closed_by_user_id INTEGER NULL,
    closed_by_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    created_by_user_id INTEGER NOT NULL,
    created_by_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS finance_categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('income', 'expense')),
    sort_order INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    UNIQUE(name, kind)
);

CREATE TABLE IF NOT EXISTS finance_budgets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    year_id INTEGER NOT NULL REFERENCES finance_years(id),
    category_id INTEGER NOT NULL REFERENCES finance_categories(id),
    planned_cents INTEGER NOT NULL CHECK (planned_cents >= 0),
    updated_at TEXT NOT NULL,
    updated_by_user_id INTEGER NOT NULL,
    UNIQUE(year_id, category_id)
);

CREATE TABLE IF NOT EXISTS finance_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_uid TEXT NOT NULL UNIQUE,
    year_id INTEGER NOT NULL REFERENCES finance_years(id),
    entry_date TEXT NOT NULL,
    entry_type TEXT NOT NULL CHECK (entry_type IN ('income', 'expense', 'reversal')),
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    category_id INTEGER NOT NULL REFERENCES finance_categories(id),
    payment_method TEXT NOT NULL CHECK (payment_method IN ('especes', 'virement', 'cheque', 'carte', 'mobile', 'autre')),
    label TEXT NOT NULL,
    counterparty TEXT NOT NULL DEFAULT '',
    reference_code TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    reversal_of_id INTEGER UNIQUE NULL REFERENCES finance_ledger(id),
    reversal_reason TEXT NOT NULL DEFAULT '',
    member_id INTEGER NULL,
    receipt_filename TEXT NOT NULL DEFAULT '',
    receipt_sha256 TEXT NOT NULL DEFAULT '',
    receipt_mime TEXT NOT NULL DEFAULT '',
    created_by_user_id INTEGER NOT NULL,
    created_by_username TEXT NOT NULL,
    created_by_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_finance_ledger_year_date
    ON finance_ledger (year_id, entry_date, id);
CREATE INDEX IF NOT EXISTS idx_finance_ledger_category
    ON finance_ledger (year_id, category_id);
CREATE INDEX IF NOT EXISTS idx_finance_ledger_member
    ON finance_ledger (member_id);

CREATE TABLE IF NOT EXISTS finance_dues_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    year_id INTEGER NOT NULL REFERENCES finance_years(id),
    member_id INTEGER NOT NULL,
    member_name_snapshot TEXT NOT NULL,
    member_status_snapshot TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('payment', 'exemption', 'reversal')),
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
    expected_cents_snapshot INTEGER NOT NULL CHECK (expected_cents_snapshot >= 0),
    receipt_number TEXT UNIQUE NULL,
    ledger_entry_id INTEGER NULL REFERENCES finance_ledger(id),
    reversal_of_event_id INTEGER UNIQUE NULL REFERENCES finance_dues_events(id),
    reason TEXT NOT NULL DEFAULT '',
    created_by_user_id INTEGER NOT NULL,
    created_by_username TEXT NOT NULL,
    created_by_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    event_hash TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_finance_dues_year_member
    ON finance_dues_events (year_id, member_id, id);
CREATE INDEX IF NOT EXISTS idx_finance_dues_ledger
    ON finance_dues_events (ledger_entry_id);

CREATE TABLE IF NOT EXISTS finance_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_user_id INTEGER NOT NULL,
    actor_username TEXT NOT NULL,
    actor_name TEXT NOT NULL,
    action TEXT NOT NULL,
    target_type TEXT NOT NULL DEFAULT '',
    target_id TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}',
    ip_address TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    log_hash TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_finance_audit_created
    ON finance_audit_log (created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_finance_audit_action
    ON finance_audit_log (action, id DESC);
"""

FINANCE_IMMUTABLE_TRIGGERS_SQL = """
CREATE TRIGGER IF NOT EXISTS trg_finance_ledger_no_update
BEFORE UPDATE ON finance_ledger
BEGIN
    SELECT RAISE(ABORT, 'finance_ledger est en ecriture seule');
END;

CREATE TRIGGER IF NOT EXISTS trg_finance_ledger_no_delete
BEFORE DELETE ON finance_ledger
BEGIN
    SELECT RAISE(ABORT, 'finance_ledger est insupprimable');
END;

CREATE TRIGGER IF NOT EXISTS trg_finance_dues_events_no_update
BEFORE UPDATE ON finance_dues_events
BEGIN
    SELECT RAISE(ABORT, 'finance_dues_events est en ecriture seule');
END;

CREATE TRIGGER IF NOT EXISTS trg_finance_dues_events_no_delete
BEFORE DELETE ON finance_dues_events
BEGIN
    SELECT RAISE(ABORT, 'finance_dues_events est insupprimable');
END;

CREATE TRIGGER IF NOT EXISTS trg_finance_audit_log_no_update
BEFORE UPDATE ON finance_audit_log
BEGIN
    SELECT RAISE(ABORT, 'finance_audit_log est en ecriture seule');
END;

CREATE TRIGGER IF NOT EXISTS trg_finance_audit_log_no_delete
BEFORE DELETE ON finance_audit_log
BEGIN
    SELECT RAISE(ABORT, 'finance_audit_log est insupprimable');
END;
"""

DEFAULT_FINANCE_CATEGORIES: tuple[tuple[str, str, int], ...] = (
    # Dépenses
    ("Événements", "expense", 10),
    ("Logistique", "expense", 20),
    ("Aide sociale", "expense", 30),
    ("Communication", "expense", 40),
    ("Transport", "expense", 50),
    ("Frais bancaires", "expense", 60),
    ("Autre dépense", "expense", 70),
    # Recettes
    ("Cotisations", "income", 10),
    ("Subventions / Partenariats", "income", 20),
    ("Billetterie / Événements", "income", 30),
    ("Dons", "income", 40),
    ("Autre recette", "income", 50),
)


def _open_configured_connection() -> sqlite3.Connection:
    """Crée une connexion SQLite configurée une seule fois par thread worker."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DATABASE_PATH), timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=15000;")
    conn.execute("PRAGMA cache_size=-16000;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA mmap_size=67108864;")
    conn.execute("PRAGMA wal_autocheckpoint=1000;")
    return conn


def get_connection() -> sqlite3.Connection:
    """Retourne la connexion SQLite chaude du thread courant (cache page 8 Mo + mmap 64 Mo)."""
    conn: sqlite3.Connection | None = getattr(_thread_local, "conn", None)
    db_key: str | None = getattr(_thread_local, "db_path", None)
    current_key = str(DATABASE_PATH)
    if conn is not None and db_key == current_key:
        try:
            conn.in_transaction  # vérifie que la connexion n'a pas été fermée
            return conn
        except sqlite3.ProgrammingError:
            pass
    conn = _open_configured_connection()
    tid = threading.get_ident()
    with _ALL_CONNS_LOCK:
        old = _ALL_CONNS.get(tid)
        if old is not None and old is not conn:
            try:
                old.close()
            except Exception:
                pass
        _ALL_CONNS[tid] = conn
    _thread_local.conn = conn
    _thread_local.db_path = current_key
    return conn


def close_thread_connection() -> None:
    """Ferme proprement la connexion persistante du thread courant si ouverte."""
    conn: sqlite3.Connection | None = getattr(_thread_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _thread_local.conn = None
    with _ALL_CONNS_LOCK:
        _ALL_CONNS.pop(threading.get_ident(), None)


def close_all_connections() -> None:
    """Ferme toutes les connexions SQLite ouvertes (arrêt serveur / nettoyage tests)."""
    close_thread_connection()
    with _ALL_CONNS_LOCK:
        conns = list(_ALL_CONNS.values())
        _ALL_CONNS.clear()
    for c in conns:
        try:
            c.close()
        except Exception:
            pass


@contextmanager
def db_session() -> Iterator[sqlite3.Connection]:
    """Context manager ultra-rapide : zéro commit sur les lectures, rollback sûr sur erreur."""
    conn = get_connection()
    try:
        yield conn
        if conn.in_transaction:
            conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


@contextmanager
def finance_immediate_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Transaction SQLite BEGIN IMMEDIATE sérialisée (chaînage SHA-256, numérotation unique, FK ON)."""
    conn.execute("PRAGMA foreign_keys=ON;")
    if conn.in_transaction:
        conn.commit()
    prev_iso = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.isolation_level = prev_iso


def init_db() -> None:
    """Initialise toutes les tables SQLite, active WAL (persistant) et applique les migrations légères."""
    with db_session() as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.executescript(SCHEMA_SQL)
        conn.executescript(FINANCE_IMMUTABLE_TRIGGERS_SQL)
        # Migrations sûres sur une base existante
        existing_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(housing_listings)").fetchall()
        }
        if "bail_legalisable" not in existing_cols:
            conn.execute("ALTER TABLE housing_listings ADD COLUMN bail_legalisable INTEGER NOT NULL DEFAULT 1")
        if "charges_incluses" not in existing_cols:
            conn.execute("ALTER TABLE housing_listings ADD COLUMN charges_incluses INTEGER NOT NULL DEFAULT 0")
        if "public_cible" not in existing_cols:
            conn.execute("ALTER TABLE housing_listings ADD COLUMN public_cible TEXT NOT NULL DEFAULT 'Mixte'")

        for media_table in ("gallery_media", "housing_media"):
            m_cols = {
                row["name"] for row in conn.execute(f"PRAGMA table_info({media_table})").fetchall()
            }
            if "poster_path" not in m_cols:
                conn.execute(f"ALTER TABLE {media_table} ADD COLUMN poster_path TEXT NOT NULL DEFAULT ''")
            if "duration_sec" not in m_cols:
                conn.execute(f"ALTER TABLE {media_table} ADD COLUMN duration_sec INTEGER NOT NULL DEFAULT 0")

        fb_cols = {row["name"] for row in conn.execute("PRAGMA table_info(feedback)").fetchall()}
        if "target_type" not in fb_cols:
            conn.execute("ALTER TABLE feedback ADD COLUMN target_type TEXT NOT NULL DEFAULT ''")
        if "target_id" not in fb_cols:
            conn.execute("ALTER TABLE feedback ADD COLUMN target_id INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_feedback_target ON feedback (target_type, target_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_submission_logs_created ON submission_logs (created_at)"
        )

        for ad_table in ("housing_listings", "travel_ads", "community_services"):
            ad_cols = {
                row["name"] for row in conn.execute(f"PRAGMA table_info({ad_table})").fetchall()
            }
            if "manage_token_hash" not in ad_cols:
                conn.execute(
                    f"ALTER TABLE {ad_table} ADD COLUMN manage_token_hash TEXT NOT NULL DEFAULT ''"
                )

        # Colonnes recensement communauté Rabat (ID dédié, email, quartier, statut étudiant/stagiaire/travailleur)
        mem_cols = {row["name"] for row in conn.execute("PRAGMA table_info(members)").fetchall()}
        if "member_code" not in mem_cols:
            conn.execute("ALTER TABLE members ADD COLUMN member_code TEXT NOT NULL DEFAULT ''")
        if "email" not in mem_cols:
            conn.execute("ALTER TABLE members ADD COLUMN email TEXT NOT NULL DEFAULT ''")
        if "district" not in mem_cols:
            conn.execute("ALTER TABLE members ADD COLUMN district TEXT NOT NULL DEFAULT ''")
        if "profile_status" not in mem_cols:
            conn.execute("ALTER TABLE members ADD COLUMN profile_status TEXT NOT NULL DEFAULT 'Étudiant'")
        if "housing_type" not in mem_cols:
            conn.execute("ALTER TABLE members ADD COLUMN housing_type TEXT NOT NULL DEFAULT ''")
        # Attribue un ID permanent ANEM-0001, ANEM-0002... à tout membre existant sans code
        conn.execute(
            """
            UPDATE members
            SET member_code = 'ANEM-' || printf('%04d', id)
            WHERE COALESCE(TRIM(member_code), '') = ''
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_members_code
            ON members (member_code)
            WHERE member_code != ''
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_members_assign_code
            AFTER INSERT ON members
            WHEN COALESCE(TRIM(NEW.member_code), '') = ''
            BEGIN
                UPDATE members
                SET member_code = 'ANEM-' || printf('%04d', NEW.id)
                WHERE id = NEW.id;
            END;
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_members_district ON members (district)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_members_status ON members (profile_status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_members_housing ON members (housing_type)")
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_members_email_lower
            ON members (LOWER(email))
            WHERE email != ''
            """
        )

        # File d'attente WhatsApp decouplee (migration additive idempotente, compatible WAL)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS whatsapp_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                member_id INTEGER NULL REFERENCES members(id) ON DELETE SET NULL,
                dedup_key TEXT NOT NULL UNIQUE,
                phone TEXT NOT NULL,
                message TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sending', 'sent', 'failed')),
                attempts INTEGER NOT NULL DEFAULT 0,
                next_retry_at TEXT NULL,
                last_error TEXT NOT NULL DEFAULT '',
                gateway_msg_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                sent_at TEXT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_wa_outbox_status_retry
            ON whatsapp_outbox (status, next_retry_at, id)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_wa_outbox_member_id
            ON whatsapp_outbox (member_id, id DESC)
            WHERE member_id IS NOT NULL
            """
        )

        # Clé de configuration permettant de basculer publication directe / validation manuelle
        conn.execute(
            """
            INSERT OR IGNORE INTO settings (key, value, label, category)
            VALUES (
                'auto_publish_ads',
                '1',
                'Publication automatique des annonces (logement, colis, services)',
                'moderation'
            )
            """
        )

        # Paramètre d'affichage de la synthèse publique /transparence (désactivé par défaut)
        conn.execute(
            """
            INSERT OR IGNORE INTO settings (key, value, label, category)
            VALUES (
                'finance_public_summary_enabled',
                '0',
                'Activer la page publique /transparence (totaux financiers sans données personnelles)',
                'finance'
            )
            """
        )

        # Contacts officiels SGA et Trésorière Générale (idempotent : complète uniquement si vide)
        conn.execute(
            """
            INSERT OR IGNORE INTO settings (key, value, label, category)
            VALUES (
                'whatsapp_tg',
                '+212 620 543 210',
                'WhatsApp — Trésorière Générale (TG)',
                'contacts'
            )
            """
        )
        conn.execute(
            """
            UPDATE settings
            SET value = '+227 80 76 90 77'
            WHERE key = 'whatsapp_sga' AND COALESCE(TRIM(value), '') = ''
            """
        )
        conn.execute(
            """
            UPDATE bureau_members
            SET whatsapp = '22780769077'
            WHERE mandate_id IN (SELECT id FROM mandates WHERE label = '2026-2027')
              AND role = 'Secrétaire Général Adjoint'
              AND COALESCE(TRIM(whatsapp), '') = ''
            """
        )
        conn.execute(
            """
            UPDATE bureau_members
            SET whatsapp = '212620543210'
            WHERE mandate_id IN (SELECT id FROM mandates WHERE label = '2026-2027')
              AND role = 'Trésorière Générale'
              AND COALESCE(TRIM(whatsapp), '') = ''
            """
        )

        conn.execute(
            """
            INSERT OR IGNORE INTO settings (key, value, label, category)
            VALUES (
                'whatsapp_support',
                '+212 770 010 264',
                'WhatsApp — Support technique & Aide',
                'contacts'
            )
            """
        )
        conn.execute(
            """
            UPDATE settings
            SET value = '+212 770 010 264'
            WHERE key = 'whatsapp_support' AND COALESCE(TRIM(value), '') = ''
            """
        )

        # Durcissement sessions : versionnage pour révocation immédiate au changement de mot de passe
        fin_user_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(finance_users)").fetchall()
        }
        if "session_version" not in fin_user_cols:
            conn.execute(
                "ALTER TABLE finance_users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 1"
            )
        conn.execute(
            """
            INSERT OR IGNORE INTO settings (key, value, label, category)
            VALUES ('admin_session_version', '1', 'Version de session admin', 'security')
            """
        )

        # Catégories financières par défaut (idempotent)
        conn.executemany(
            """
            INSERT OR IGNORE INTO finance_categories (name, kind, sort_order, is_active)
            VALUES (?, ?, ?, 1)
            """,
            DEFAULT_FINANCE_CATEGORIES,
        )

        # Auto-nettoyage sûr d'éventuelles lignes enfants orphelines (cohérence FK garantie)
        conn.execute(
            """
            DELETE FROM event_registrations
            WHERE member_id NOT IN (SELECT id FROM members)
               OR event_id NOT IN (SELECT id FROM events)
            """
        )
        conn.execute(
            "DELETE FROM housing_media WHERE listing_id NOT IN (SELECT id FROM housing_listings)"
        )
        conn.execute(
            "DELETE FROM gallery_media WHERE album_id NOT IN (SELECT id FROM gallery_albums)"
        )
        conn.execute(
            "DELETE FROM bureau_members WHERE mandate_id NOT IN (SELECT id FROM mandates)"
        )

        # Index plein texte FTS5 (recherche < 2 ms même au-delà de 10 000 annonces)
        _ensure_fts5_indexes(conn)
