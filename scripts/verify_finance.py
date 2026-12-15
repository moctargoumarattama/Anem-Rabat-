#!/usr/bin/env python3
"""Suite de tests automatisés du module Trésorerie & Cotisations ANEM Rabat.

S'exécute 100 % sur une base SQLite temporaire et un dossier justificatifs temporaire
(ne modifie ni ne pollue jamais la base locale data/anemrabat.db).

Usage :
    python scripts/verify_finance.py
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import sqlite3
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from PIL import Image


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, "Jeton csrf_token introuvable dans le HTML"
    return m.group(1)


def _make_jpeg_with_exif() -> bytes:
    """Crée une image JPEG de test contenant un tag EXIF Software afin de vérifier le nettoyage EXIF."""
    img = Image.new("RGB", (320, 200), color=(15, 76, 58))
    exif = img.getexif()
    exif[0x0131] = "SecretCameraTool-EXIF-Test"
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90, exif=exif.tobytes())
    raw = buf.getvalue()
    assert b"SecretCameraTool-EXIF-Test" in raw, "Tag EXIF non présent dans le JPEG d'entrée"
    return raw


def _make_minimal_pdf() -> bytes:
    return (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [] /Count 0 >> endobj\n"
        b"trailer << /Root 1 0 R >>\n%%EOF\n"
    )


def run_all_tests() -> None:
    tmp_ctx = tempfile.TemporaryDirectory(prefix="anem_finance_test_")
    tmp_root = Path(tmp_ctx.name)
    db_path = tmp_root / "test_anemrabat.db"
    receipts_dir = tmp_root / "finance_receipts"
    backup_dir = tmp_root / "external_backups"

    # Pré-crée une base existante avec la table `members` pour tester la migration additive sans perte
    pre_conn = sqlite3.connect(str(db_path))
    pre_conn.executescript(
        """
        CREATE TABLE members (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            school TEXT NOT NULL DEFAULT '',
            field_of_study TEXT NOT NULL DEFAULT '',
            whatsapp TEXT NOT NULL UNIQUE,
            whatsapp_display TEXT NOT NULL,
            email TEXT NOT NULL DEFAULT '',
            district TEXT NOT NULL DEFAULT '',
            profile_status TEXT NOT NULL DEFAULT 'Étudiant',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        INSERT INTO members (full_name, school, field_of_study, whatsapp, whatsapp_display, email, district, profile_status)
        VALUES
            ('Moussa Ibrahim', 'FSR', 'Informatique', '212600111222', '+212 600 111 222', 'moussa.test@example.org', 'Agdal', 'Étudiant'),
            ('Aminata Issoufou', 'ENSIAS', 'Data', '212600333444', '+212 600 333 444', 'aminata.test@example.org', 'Al Irfane', 'Stagiaire'),
            ('Oumarou Salifou', 'Cabinet Rabat', 'Finance', '212600555666', '+212 600 555 666', 'oumarou.test@example.org', 'Hassan', 'Travailleur');
        """
    )
    pre_conn.commit()
    pre_conn.close()

    # Configure les variables d'environnement isolées AVANT tout import applicatif
    admin_pw = "TestAdminStrongPass2026!"
    os.environ["DATABASE_PATH"] = str(db_path)
    os.environ["FINANCE_RECEIPTS_DIR"] = str(receipts_dir)
    os.environ["HTTPS_ONLY"] = "false"
    os.environ["ADMIN_USERNAME"] = "admin"
    os.environ["SECRET_KEY"] = "test-ephemeral-secret-key-for-finance-suite"

    import config  # noqa: E402

    config.ADMIN_PASSWORD_HASH = config.hash_password(admin_pw)
    os.environ["ADMIN_PASSWORD_HASH"] = config.ADMIN_PASSWORD_HASH

    import database  # noqa: E402
    import finance  # noqa: E402
    import main  # noqa: E402
    from fastapi.testclient import TestClient  # noqa: E402
    from scripts.backup_finance import run_backup  # noqa: E402

    try:
        # ------------------------------------------------------------------
        # 1. Migrations idempotentes sans perte sur une table members existante
        # ------------------------------------------------------------------
        database.init_db()
        database.init_db()  # idempotence

        with database.db_session() as conn:
            members = conn.execute("SELECT id, member_code, full_name, profile_status FROM members ORDER BY id ASC").fetchall()
            assert len(members) == 3, f"Attendu 3 membres préservés, obtenu {len(members)}"
            assert members[0]["full_name"] == "Moussa Ibrahim"
            assert [m["member_code"] for m in members] == ["ANEM-0001", "ANEM-0002", "ANEM-0003"], (
                f"Codes membres attendus ANEM-0001..0003, obtenu {[m['member_code'] for m in members]}"
            )
            cats = conn.execute("SELECT COUNT(*) FROM finance_categories").fetchone()[0]
            assert cats == 12, f"Attendu 12 catégories seedées, obtenu {cats}"
            assert not finance.is_public_transparency_enabled(conn), "/transparence doit être désactivée par défaut"
            triggers = {
                r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall()
            }
            for req_trig in (
                "trg_members_assign_code",
                "trg_finance_ledger_no_update",
                "trg_finance_ledger_no_delete",
                "trg_finance_dues_events_no_update",
                "trg_finance_dues_events_no_delete",
                "trg_finance_audit_log_no_update",
                "trg_finance_audit_log_no_delete",
            ):
                assert req_trig in triggers, f"Trigger manquant : {req_trig}"
        print("[OK] 1. Migrations idempotentes sans perte de `members` + IDs ANEM-0001..0003 + triggers + 12 catégories")

        # ------------------------------------------------------------------
        # 2. Isolation stricte des rôles, en-têtes noindex, robots.txt et CSRF
        # ------------------------------------------------------------------
        anon_client = TestClient(main.app, follow_redirects=False)
        r = anon_client.get("/tresorerie")
        assert r.status_code == 303 and r.headers["location"] == "/tresorerie/login"
        assert "noindex" in r.headers.get("x-robots-tag", "").lower()
        assert "no-store" in r.headers.get("cache-control", "").lower()

        r_robots = anon_client.get("/robots.txt")
        assert r_robots.status_code == 200 and "Disallow: /tresorerie" in r_robots.text

        # /transparence doit renvoyer 404 par défaut
        assert anon_client.get("/transparence").status_code == 404

        # Connexion Admin + création comptes tresoriere & lecture via /admin/tresorerie-comptes
        admin_client = TestClient(main.app, follow_redirects=False)
        login_page = admin_client.get("/admin/login")
        csrf_admin = _extract_csrf(login_page.text)
        resp = admin_client.post(
            "/admin/login",
            data={"username": "admin", "password": admin_pw, "csrf_token": csrf_admin},
        )
        assert resp.status_code == 303 and resp.headers["location"] == "/admin"

        acc_page = admin_client.get("/admin/tresorerie-comptes")
        assert acc_page.status_code == 200
        assert "/tresorerie/login" in acc_page.text, "Lien dédié /tresorerie/login absent de /admin/tresorerie-comptes"
        csrf_acc = _extract_csrf(acc_page.text)

        # Admin consulte /tresorerie en lecture seule (200 en GET, 403 en POST d'écriture)
        r_admin_fin = admin_client.get("/tresorerie")
        assert r_admin_fin.status_code == 200
        assert "Mode lecture seule (Admin)" in r_admin_fin.text or "Lecture seule" in r_admin_fin.text
        assert admin_client.post(
            "/tresorerie/budgets/create_year",
            data={
                "csrf_token": _extract_csrf(r_admin_fin.text),
                "label": "2026-2027",
                "start_date": "2026-09-01",
                "end_date": "2027-08-31",
                "opening_balance_dh": "100",
            },
        ).status_code == 403, "Admin devrait être en lecture seule sur /tresorerie"

        # Mot de passe trop court (< 12 car.) refusé
        r_short = admin_client.post(
            "/admin/tresorerie-comptes/create",
            data={
                "csrf_token": csrf_acc,
                "username": "treso_short",
                "full_name": "Test Short",
                "role": "tresoriere",
                "password": "short",
                "confirm_password": "short",
            },
        )
        assert r_short.status_code == 303
        with database.db_session() as conn:
            assert finance.get_finance_user_by_username(conn, "treso_short") is None

        treso_pw = "TresoriereStrong2026!"
        lect_pw = "LectureSeuleStrong2026!"
        for uname, fname, role, pw in (
            ("treso2026", "Aïssatou Abdou", "tresoriere", treso_pw),
            ("commissaire", "Hassane Mahamadou", "lecture", lect_pw),
        ):
            r_c = admin_client.post(
                "/admin/tresorerie-comptes/create",
                data={
                    "csrf_token": csrf_acc,
                    "username": uname,
                    "full_name": fname,
                    "role": role,
                    "password": pw,
                    "confirm_password": pw,
                },
            )
            assert r_c.status_code == 303

        # Connexion Trésorière
        treso_client = TestClient(main.app, follow_redirects=False)
        t_login = treso_client.get("/tresorerie/login")
        csrf_t_login = _extract_csrf(t_login.text)
        # CSRF invalide refusé (403)
        r_bad_csrf = treso_client.post(
            "/tresorerie/login",
            data={"username": "treso2026", "password": treso_pw, "csrf_token": "INVALID-CSRF"},
        )
        assert r_bad_csrf.status_code == 403

        r_t_ok = treso_client.post(
            "/tresorerie/login",
            data={"username": "treso2026", "password": treso_pw, "csrf_token": csrf_t_login},
        )
        assert r_t_ok.status_code == 303 and r_t_ok.headers["location"] == "/tresorerie"
        assert treso_client.get("/tresorerie").status_code == 200

        # Trésorière bloquée (403) sur /admin/settings, /admin/members et /admin/tresorerie-comptes
        for forbidden_admin_path in ("/admin/settings", "/admin/members", "/admin/tresorerie-comptes", "/admin"):
            r_forb = treso_client.get(forbidden_admin_path)
            assert r_forb.status_code == 403, f"tresoriere aurait dû être bloquée sur {forbidden_admin_path}, eu {r_forb.status_code}"

        # Connexion Lecture seule
        lect_client = TestClient(main.app, follow_redirects=False)
        l_login = lect_client.get("/tresorerie/login")
        csrf_l_login = _extract_csrf(l_login.text)
        r_l_ok = lect_client.post(
            "/tresorerie/login",
            data={"username": "commissaire", "password": lect_pw, "csrf_token": csrf_l_login},
        )
        assert r_l_ok.status_code == 303 and r_l_ok.headers["location"] == "/tresorerie"
        l_dash = lect_client.get("/tresorerie")
        assert l_dash.status_code == 200
        csrf_lect = _extract_csrf(l_dash.text)

        # Lecture seule bloquée en 403 sur tous les POST d'écriture
        assert lect_client.post(
            "/tresorerie/budgets/create_year",
            data={
                "csrf_token": csrf_lect,
                "label": "2026-2027",
                "start_date": "2026-09-01",
                "end_date": "2027-08-31",
                "opening_balance_dh": "100",
            },
        ).status_code == 403
        assert lect_client.post(
            "/tresorerie/journal",
            data={
                "csrf_token": csrf_lect,
                "year_id": "1",
                "entry_type": "income",
                "entry_date": "2026-10-01",
                "amount_dh": "50",
                "category_id": "8",
                "payment_method": "especes",
                "label": "Test interdit",
            },
        ).status_code == 403
        # Mais Lecture seule PEUT lancer la vérification d'intégrité (POST /tresorerie/integrite/verify)
        assert lect_client.post(
            "/tresorerie/integrite/verify",
            data={"csrf_token": csrf_lect},
        ).status_code == 303
        print("[OK] 2. Isolation stricte des rôles, blocage 403 /admin pour trésorière, lecture seule & CSRF")

        # ------------------------------------------------------------------
        # 4. Exercice, budgets, recette + dépense avec justificatifs JPEG (Pillow EXIF) & PDF
        # ------------------------------------------------------------------
        main.reset_rate_limiter()
        b_page = treso_client.get("/tresorerie/budgets")
        assert b_page.status_code == 200
        csrf_treso = _extract_csrf(b_page.text)

        r_year = treso_client.post(
            "/tresorerie/budgets/create_year",
            data={
                "csrf_token": csrf_treso,
                "label": "2026-2027",
                "start_date": "2026-09-01",
                "end_date": "2027-08-31",
                "opening_balance_dh": "500.00",
                "dues_etudiant_dh": "50.00",
                "dues_stagiaire_dh": "50.00",
                "dues_travailleur_dh": "100.00",
                "dues_autre_dh": "50.00",
                "set_current": "1",
            },
        )
        assert r_year.status_code == 303

        with database.db_session() as conn:
            yr = finance.get_finance_year(conn)
            assert yr and yr["label"] == "2026-2027"
            year_id = int(yr["id"])
            inc_cat = conn.execute("SELECT id FROM finance_categories WHERE kind='income' AND name='Dons'").fetchone()["id"]
            exp_cat = conn.execute("SELECT id FROM finance_categories WHERE kind='expense' AND name='Événements'").fetchone()["id"]

        # Mise à jour budget prévisionnel (auditée)
        r_bud = treso_client.post(
            "/tresorerie/budgets/update_budget",
            data={
                "csrf_token": csrf_treso,
                "year_id": str(year_id),
                "category_id": str(exp_cat),
                "planned_dh": "1500.00",
                "reason": "Budget voté AG",
            },
        )
        assert r_bud.status_code == 303

        # Recette (300,00 DH) avec justificatif JPEG contenant EXIF
        jpeg_bytes = _make_jpeg_with_exif()
        r_inc = treso_client.post(
            "/tresorerie/journal",
            data={
                "csrf_token": csrf_treso,
                "year_id": str(year_id),
                "entry_type": "income",
                "entry_date": "2026-10-05",
                "amount_dh": "300,00",
                "category_id": str(inc_cat),
                "payment_method": "virement",
                "label": "Don partenaires rentrée",
                "counterparty": "+CMD|' /C calc'!A0",  # teste la neutralisation formule à l'export
            },
            files={"receipt": ("recu_don.jpg", jpeg_bytes, "image/jpeg")},
        )
        assert r_inc.status_code == 303

        # Dépense (120,50 DH) avec justificatif PDF valide + libellé testant l'injection de formule
        pdf_bytes = _make_minimal_pdf()
        r_exp = treso_client.post(
            "/tresorerie/journal",
            data={
                "csrf_token": csrf_treso,
                "year_id": str(year_id),
                "entry_type": "expense",
                "entry_date": "2026-10-10",
                "amount_dh": "120.50",
                "category_id": str(exp_cat),
                "payment_method": "especes",
                "label": "=SUM(1,2) Location salle",
                "counterparty": "@SUM(A1:A5)",
            },
            files={"receipt": ("facture.pdf", pdf_bytes, "application/pdf")},
        )
        assert r_exp.status_code == 303

        # Faux PDF sans en-tête %PDF- rejeté
        r_bad_pdf = treso_client.post(
            "/tresorerie/journal",
            data={
                "csrf_token": csrf_treso,
                "year_id": str(year_id),
                "entry_type": "expense",
                "entry_date": "2026-10-11",
                "amount_dh": "10.00",
                "category_id": str(exp_cat),
                "payment_method": "especes",
                "label": "Faux PDF",
            },
            files={"receipt": ("fake.pdf", b"NOT A REAL PDF FILE", "application/pdf")},
        )
        assert r_bad_pdf.status_code == 303

        with database.db_session() as conn:
            ledger_rows = conn.execute("SELECT * FROM finance_ledger ORDER BY id ASC").fetchall()
            assert len(ledger_rows) == 2, f"Attendu 2 écritures valides (faux PDF rejeté), obtenu {len(ledger_rows)}"
            inc_row, exp_row = dict(ledger_rows[0]), dict(ledger_rows[1])
            assert inc_row["receipt_filename"].startswith("2026-2027/") and inc_row["receipt_filename"].endswith(".jpg")
            assert exp_row["receipt_filename"].startswith("2026-2027/") and exp_row["receipt_filename"].endswith(".pdf")

            # Vérifie que le JPEG sauvegardé est hors static/uploads/ et EXIF nettoyé
            saved_jpg = finance.resolve_receipt_path(inc_row["receipt_filename"])
            assert saved_jpg is not None and saved_jpg.is_file()
            assert "uploads" not in str(saved_jpg)
            assert b"SecretCameraTool-EXIF-Test" not in saved_jpg.read_bytes(), "EXIF aurait dû être retiré !"

            # Vérifie refus de path traversal
            for bad_path in ("../test_anemrabat.db", "2026-2027/../../etc/passwd", "/etc/passwd", "2026-2027\\a.jpg", "a\x00.pdf"):
                assert finance.resolve_receipt_path(bad_path) is None, f"Path traversal non bloqué : {bad_path}"

        # Accès justificatif privé : refusé hors session (403), autorisé en session (200 + private, no-store)
        assert anon_client.get(f"/tresorerie/justificatifs/{inc_row['id']}").status_code == 403
        r_dl_jpg = treso_client.get(f"/tresorerie/justificatifs/{inc_row['id']}")
        assert r_dl_jpg.status_code == 200
        assert "private" in r_dl_jpg.headers.get("cache-control", "")
        assert "no-store" in r_dl_jpg.headers.get("cache-control", "")
        assert r_dl_jpg.headers.get("x-content-type-options") == "nosniff"
        assert hashlib.sha256(r_dl_jpg.content).hexdigest() == inc_row["receipt_sha256"]

        r_dl_pdf = lect_client.get(f"/tresorerie/justificatifs/{exp_row['id']}")
        assert r_dl_pdf.status_code == 200 and r_dl_pdf.content == pdf_bytes
        print("[OK] 4. Exercice, budgets, JPEG nettoyé EXIF & PDF privés, accès protégé & anti path traversal")

        # ------------------------------------------------------------------
        # 5. Contre-passation avec motif obligatoire, blocage double annulation & solde exact
        # ------------------------------------------------------------------
        # Motif vide/trop court refusé
        treso_client.post(
            f"/tresorerie/journal/{exp_row['id']}/reverse",
            data={"csrf_token": csrf_treso, "year_id": str(year_id), "reason": "  "},
        )
        with database.db_session() as conn:
            assert conn.execute("SELECT COUNT(*) FROM finance_ledger WHERE entry_type='reversal'").fetchone()[0] == 0

        # Contre-passation valide de la dépense 120,50 DH
        r_rev = treso_client.post(
            f"/tresorerie/journal/{exp_row['id']}/reverse",
            data={"csrf_token": csrf_treso, "year_id": str(year_id), "reason": "Doublon de facture annulé"},
        )
        assert r_rev.status_code == 303

        # Tentative de double contre-passation bloquée
        treso_client.post(
            f"/tresorerie/journal/{exp_row['id']}/reverse",
            data={"csrf_token": csrf_treso, "year_id": str(year_id), "reason": "Seconde tentative interdite"},
        )
        with database.db_session() as conn:
            assert conn.execute("SELECT COUNT(*) FROM finance_ledger WHERE entry_type='reversal'").fetchone()[0] == 1
            totals = finance.compute_year_totals(conn, finance.get_finance_year(conn, year_id))
            # 500,00 (ouverture) + 300,00 (recette) - (120,50 - 120,50) = 800,00 DH (80000 centimes)
            assert totals["total_income_cents"] == 30000
            assert totals["total_expense_cents"] == 0
            assert totals["closing_balance_cents"] == 80000, f"Solde attendu 80000, obtenu {totals['closing_balance_cents']}"
        print("[OK] 5. Contre-passation avec motif obligatoire, blocage double annulation & solde exact (800,00 DH)")

        # ------------------------------------------------------------------
        # 6. Cotisations liées à members (partiel -> payé -> reçu -> annulation -> partiel + exonération)
        # ------------------------------------------------------------------
        main.reset_rate_limiter()
        with database.db_session() as conn:
            m1_id = conn.execute("SELECT id FROM members WHERE full_name='Moussa Ibrahim'").fetchone()["id"]
            m2_id = conn.execute("SELECT id FROM members WHERE full_name='Aminata Issoufou'").fetchone()["id"]

        # Paiement partiel 20,00 DH sur 50,00 DH (Étudiant)
        r_p1 = treso_client.post(
            "/tresorerie/cotisations/pay",
            data={
                "csrf_token": csrf_treso,
                "year_id": str(year_id),
                "member_id": str(m1_id),
                "amount_dh": "20.00",
                "payment_method": "especes",
                "entry_date": "2026-10-15",
                "notes": "1re tranche",
            },
        )
        assert r_p1.status_code == 303 and "/tresorerie/recus/REC-2627-0001" in r_p1.headers["location"]

        with database.db_session() as conn:
            ov = finance.compute_dues_overview(conn, finance.get_finance_year(conn, year_id))
            m1 = next(x for x in ov["all_rows"] if x["id"] == m1_id)
            assert m1["dues_status"] == "Partiel" and m1["paid_cents"] == 2000 and m1["remaining_cents"] == 3000

        # Complément 30,00 DH -> Payé + reçu unique REC-2627-0002
        r_p2 = treso_client.post(
            "/tresorerie/cotisations/pay",
            data={
                "csrf_token": csrf_treso,
                "year_id": str(year_id),
                "member_id": str(m1_id),
                "amount_dh": "30.00",
                "payment_method": "mobile",
                "entry_date": "2026-10-20",
                "notes": "Solde cotisation",
            },
        )
        assert r_p2.status_code == 303 and "/tresorerie/recus/REC-2627-0002" in r_p2.headers["location"]

        # Vérifie la page reçu imprimable + lien WhatsApp
        r_rec_page = treso_client.get("/tresorerie/recus/REC-2627-0002")
        assert r_rec_page.status_code == 200
        assert "REC-2627-0002" in r_rec_page.text and "https://wa.me/212600111222" in r_rec_page.text

        with database.db_session() as conn:
            ov = finance.compute_dues_overview(conn, finance.get_finance_year(conn, year_id))
            m1 = next(x for x in ov["all_rows"] if x["id"] == m1_id)
            assert m1["dues_status"] == "Payé" and m1["paid_cents"] == 5000 and m1["remaining_cents"] == 0
            ev2_id = m1["active_payments"][-1]["id"]

        # Contre-passation du 2e paiement -> retour à Partiel + contre-passation simultanée du grand livre
        r_drev = treso_client.post(
            "/tresorerie/cotisations/reverse",
            data={
                "csrf_token": csrf_treso,
                "year_id": str(year_id),
                "event_id": str(ev2_id),
                "reason": "Virement mobile non reçu",
            },
        )
        assert r_drev.status_code == 303
        with database.db_session() as conn:
            ov = finance.compute_dues_overview(conn, finance.get_finance_year(conn, year_id))
            m1 = next(x for x in ov["all_rows"] if x["id"] == m1_id)
            assert m1["dues_status"] == "Partiel" and m1["paid_cents"] == 2000 and m1["remaining_cents"] == 3000
            totals = finance.compute_year_totals(conn, finance.get_finance_year(conn, year_id))
            # 800,00 + 20,00 (cotisation nette) = 820,00 DH (82000 centimes)
            assert totals["closing_balance_cents"] == 82000

        # Exonération membre 2 -> Exonéré
        r_ex = treso_client.post(
            "/tresorerie/cotisations/exempt",
            data={
                "csrf_token": csrf_treso,
                "year_id": str(year_id),
                "member_id": str(m2_id),
                "reason": "Situation sociale validée en bureau",
            },
        )
        assert r_ex.status_code == 303
        with database.db_session() as conn:
            ov = finance.compute_dues_overview(conn, finance.get_finance_year(conn, year_id))
            m2 = next(x for x in ov["all_rows"] if x["id"] == m2_id)
            assert m2["dues_status"] == "Exonéré" and m2["remaining_cents"] == 0
        print("[OK] 6. Cotisations liées à `members` (Partiel -> Payé -> Reçu WA -> Annulation -> Partiel + Exonéré)")

        # ------------------------------------------------------------------
        # 6bis. Flexibilité : catégories modifiables, édition année ouverte, correction 1 clic & ajout reçu après coup
        # ------------------------------------------------------------------
        main.reset_rate_limiter()
        # Créer, renommer, masquer et réafficher une catégorie
        assert treso_client.post(
            "/tresorerie/budgets/categories/create",
            data={"csrf_token": csrf_treso, "year_id": str(year_id), "kind": "expense", "name": "Rupture Ramadan"},
        ).status_code == 303
        with database.db_session() as conn:
            new_cat = conn.execute(
                "SELECT id, name, is_active FROM finance_categories WHERE name='Rupture Ramadan' AND kind='expense'"
            ).fetchone()
            assert new_cat is not None and int(new_cat["is_active"]) == 1
            custom_cat_id = int(new_cat["id"])

        assert treso_client.post(
            f"/tresorerie/budgets/categories/{custom_cat_id}/rename",
            data={"csrf_token": csrf_treso, "year_id": str(year_id), "new_name": "Iftar Ramadan"},
        ).status_code == 303
        assert treso_client.post(
            f"/tresorerie/budgets/categories/{custom_cat_id}/toggle",
            data={"csrf_token": csrf_treso, "year_id": str(year_id), "is_active": "0"},
        ).status_code == 303
        assert treso_client.post(
            f"/tresorerie/budgets/categories/{custom_cat_id}/toggle",
            data={"csrf_token": csrf_treso, "year_id": str(year_id), "is_active": "1"},
        ).status_code == 303

        # Modifier l'année ouverte (solde de départ 500 -> 550 puis retour à 500 pour garder la suite exacte)
        assert treso_client.post(
            "/tresorerie/budgets/update_year",
            data={
                "csrf_token": csrf_treso,
                "year_id": str(year_id),
                "label": "2026-2027",
                "start_date": "2026-09-01",
                "end_date": "2027-08-31",
                "opening_balance_dh": "550.00",
            },
        ).status_code == 303
        with database.db_session() as conn:
            assert finance.get_finance_year(conn, year_id)["opening_balance_cents"] == 55000
        assert treso_client.post(
            "/tresorerie/budgets/update_year",
            data={
                "csrf_token": csrf_treso,
                "year_id": str(year_id),
                "label": "2026-2027",
                "start_date": "2026-09-01",
                "end_date": "2027-08-31",
                "opening_balance_dh": "500.00",
            },
        ).status_code == 303

        # Ajouter une dépense sans reçu (40 DH), la corriger en 1 clic (50 DH), puis ajouter la photo PDF après coup
        assert treso_client.post(
            "/tresorerie/journal",
            data={
                "csrf_token": csrf_treso,
                "year_id": str(year_id),
                "entry_type": "expense",
                "entry_date": "2026-10-22",
                "amount_dh": "40.00",
                "category_id": str(custom_cat_id),
                "payment_method": "especes",
                "label": "Achat dattes (erreur montant)",
            },
        ).status_code == 303
        with database.db_session() as conn:
            e_tmp_id = conn.execute("SELECT id FROM finance_ledger ORDER BY id DESC LIMIT 1").fetchone()["id"]
            assert finance.compute_year_totals(conn, finance.get_finance_year(conn, year_id))["expenses_without_receipt_count"] == 1

        assert treso_client.post(
            f"/tresorerie/journal/{e_tmp_id}/correct",
            data={
                "csrf_token": csrf_treso,
                "year_id": str(year_id),
                "entry_date": "2026-10-22",
                "amount_dh": "50.00",
                "category_id": str(custom_cat_id),
                "payment_method": "especes",
                "label": "Achat dattes Iftar",
                "reason": "Correction 40 -> 50 DH",
            },
        ).status_code == 303
        with database.db_session() as conn:
            e_cor_id = conn.execute("SELECT id FROM finance_ledger ORDER BY id DESC LIMIT 1").fetchone()["id"]
            # Solde : 820,00 - 50,00 = 770,00 DH (77000 centimes)
            assert finance.compute_year_totals(conn, finance.get_finance_year(conn, year_id))["closing_balance_cents"] == 77000

        # Ajout du reçu PDF après coup sur la dépense corrigée
        assert treso_client.post(
            f"/tresorerie/journal/{e_cor_id}/attach-receipt",
            data={"csrf_token": csrf_treso, "year_id": str(year_id)},
            files={"receipt": ("recu_dattes.pdf", pdf_bytes, "application/pdf")},
        ).status_code == 303
        with database.db_session() as conn:
            t_after = finance.compute_year_totals(conn, finance.get_finance_year(conn, year_id))
            assert t_after["expenses_without_receipt_count"] == 0, "Le compteur sans reçu devrait retomber à 0"
            assert t_after["closing_balance_cents"] == 77000
        # Annule cette dépense de test pour retrouver 820,00 DH avant la suite
        with database.db_session() as conn:
            e_att_id = conn.execute("SELECT id FROM finance_ledger ORDER BY id DESC LIMIT 1").fetchone()["id"]
        assert treso_client.post(
            f"/tresorerie/journal/{e_att_id}/reverse",
            data={"csrf_token": csrf_treso, "year_id": str(year_id), "reason": "Nettoyage test"},
        ).status_code == 303
        # Lecture seule bloquée (403) sur création catégorie & édition année
        assert lect_client.post(
            "/tresorerie/budgets/categories/create",
            data={"csrf_token": csrf_lect, "kind": "expense", "name": "Interdit"},
        ).status_code == 403
        print("[OK] 6bis. Catégories modifiables, édition année ouverte, correction 1 clic & ajout reçu après coup")

        # ------------------------------------------------------------------
        # 3. Triggers SQLite : UPDATE et DELETE directs bloqués sur les 3 tables append-only
        # ------------------------------------------------------------------
        with database.db_session() as conn:
            for tbl, col, val in (
                ("finance_ledger", "label", "'Hack'"),
                ("finance_dues_events", "reason", "'Hack'"),
                ("finance_audit_log", "action", "'hack'"),
            ):
                blocked_upd = False
                try:
                    conn.execute(f"UPDATE {tbl} SET {col} = {val} WHERE id = 1")
                except sqlite3.DatabaseError as exc:
                    blocked_upd = "ecriture seule" in str(exc).lower()
                assert blocked_upd, f"Trigger BEFORE UPDATE non déclenché sur {tbl} !"

                blocked_del = False
                try:
                    conn.execute(f"DELETE FROM {tbl} WHERE id = 1")
                except sqlite3.DatabaseError as exc:
                    blocked_del = "insupprimable" in str(exc).lower()
                assert blocked_del, f"Trigger BEFORE DELETE non déclenché sur {tbl} !"
        print("[OK] 3. Triggers SQLite BEFORE UPDATE / BEFORE DELETE bloqués sur ledger, dues_events et audit_log")

        # ------------------------------------------------------------------
        # 7. Intégrité SHA-256 : OK puis détection immédiate sur copie altérée (SQL + justificatif)
        # ------------------------------------------------------------------
        with database.db_session() as conn:
            integ_ok = finance.verify_finance_integrity(conn)
            assert integ_ok["ok"], f"Intégrité devrait être OK : {integ_ok}"
            assert integ_ok["ledger"]["count"] == 12
            assert integ_ok["dues"]["count"] == 4
            assert integ_ok["receipts"]["count"] == 3

        # Copie WAL-safe de test via SQLite .backup() pour simuler une altération SQL
        tamper_db = tmp_root / "tamper_copy.db"
        tconn = sqlite3.connect(str(tamper_db))
        tconn.row_factory = sqlite3.Row
        try:
            with database.db_session() as src_conn:
                src_conn.backup(tconn)
            tconn.execute("DROP TRIGGER trg_finance_ledger_no_update")
            tconn.execute("UPDATE finance_ledger SET amount_cents = 999999 WHERE id = 1")
            tconn.commit()
            integ_bad = finance.verify_finance_integrity(tconn)
            assert not integ_bad["ok"], "Altération SQL non détectée !"
            assert any(e["id"] == 1 for e in integ_bad["ledger"]["errors"]), "ID exact #1 non remonté !"
            assert "trg_finance_ledger_no_update" in integ_bad["triggers"]["missing"]
        finally:
            tconn.close()

        # Simule l'altération d'1 octet d'un fichier justificatif sur disque (puis restaure)
        orig_jpg_bytes = saved_jpg.read_bytes()
        try:
            saved_jpg.write_bytes(orig_jpg_bytes + b"X")
            with database.db_session() as conn:
                integ_bad_file = finance.verify_finance_integrity(conn)
                assert not integ_bad_file["ok"], "Altération fichier justificatif non détectée !"
                assert len(integ_bad_file["receipts"]["errors"]) == 1
        finally:
            saved_jpg.write_bytes(orig_jpg_bytes)

        # Clôture refusée sans la phrase de confirmation exacte
        r_close_bad = treso_client.post(
            "/tresorerie/budgets/close_year",
            data={"csrf_token": csrf_treso, "year_id": str(year_id), "confirm_text": "oui"},
        )
        assert r_close_bad.status_code == 303
        with database.db_session() as conn:
            assert finance.get_finance_year(conn, year_id)["status"] == "open", "Clôture aurait dû être refusée sans confirmation exacte"

        # Clôture de l'exercice avec la phrase exacte + vérification du blocage des écritures après clôture
        r_close = treso_client.post(
            "/tresorerie/budgets/close_year",
            data={"csrf_token": csrf_treso, "year_id": str(year_id), "confirm_text": "CLOTURER 2026-2027"},
        )
        assert r_close.status_code == 303
        with database.db_session() as conn:
            assert finance.get_finance_year(conn, year_id)["status"] == "closed"
            suggested_next, prev_lbl = finance.get_suggested_opening_balance(conn)
            assert suggested_next == 82000 and prev_lbl == "2026-2027"
            # Toute nouvelle écriture sur exercice clôturé doit lever ValueError
            blocked_closed = False
            try:
                finance.add_ledger_entry(
                    conn,
                    year_id=year_id,
                    entry_date="2026-11-01",
                    entry_type="income",
                    amount_cents=1000,
                    category_id=inc_cat,
                    payment_method="especes",
                    label="Interdit sur clos",
                    actor=finance.make_actor(0, "admin", "Admin", "admin"),
                )
            except ValueError:
                blocked_closed = True
            assert blocked_closed, "Une écriture sur exercice clôturé aurait dû être bloquée !"
        print("[OK] 7. Intégrité SHA-256 OK, détection immédiate d'altération SQL & fichier, clôture verrouillée")

        # ------------------------------------------------------------------
        # 8. Exports Excel (.xlsx) & CSV (anti-injection formule), /transparence, désactivation & backup
        # ------------------------------------------------------------------
        main.reset_rate_limiter()
        r_csv = treso_client.get(f"/tresorerie/bilan/export.csv?year_id={year_id}")
        assert r_csv.status_code == 200
        csv_text = r_csv.content.decode("utf-8")
        assert "'=SUM(1,2) Location salle" in csv_text, "Injection = non neutralisée dans CSV !"
        assert "'+CMD|" in csv_text, "Injection + non neutralisée dans CSV !"
        assert "'@SUM(A1:A5)" in csv_text, "Injection @ non neutralisée dans CSV !"

        r_xlsx = lect_client.get(f"/tresorerie/bilan/export.xlsx?year_id={year_id}")
        assert r_xlsx.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_xlsx.content), "r") as zf:
            names = set(zf.namelist())
            assert "xl/workbook.xml" in names and "xl/worksheets/sheet3.xml" in names and "xl/worksheets/sheet4.xml" in names
            sheet3_xml = zf.read("xl/worksheets/sheet3.xml").decode("utf-8")
            sheet4_xml = zf.read("xl/worksheets/sheet4.xml").decode("utf-8")
            ET.fromstring(sheet3_xml)  # XML strictement valide
            ET.fromstring(sheet4_xml)  # XML strictement valide
            assert "'=SUM(1,2) Location salle" in sheet3_xml, "Injection = non neutralisée dans XLSX !"
            assert "'+CMD|" in sheet3_xml, "Injection + non neutralisée dans XLSX !"
            assert "'@SUM(A1:A5)" in sheet3_xml, "Injection @ non neutralisée dans XLSX !"
            assert "ANEM-0001" in sheet4_xml, "ID membre ANEM-0001 absent de la feuille Cotisations XLSX !"
            assert "ANEM-0001" in csv_text, "ID membre ANEM-0001 absent de l'export CSV !"

        # Vérifie recherche & affichage de l'ID membre partout (Admin, Cotisations, Caisse, Reçu, Recensement)
        r_am = admin_client.get("/admin/members?q=ANEM-0001")
        assert r_am.status_code == 200 and "ANEM-0001" in r_am.text and "Moussa Ibrahim" in r_am.text
        r_am_csv = admin_client.get("/admin/members/export.csv")
        assert r_am_csv.status_code == 200 and "ANEM-0001" in r_am_csv.content.decode("utf-8")
        r_fc = lect_client.get(f"/tresorerie/cotisations?year_id={year_id}&q=ANEM-0001")
        assert r_fc.status_code == 200 and "ANEM-0001" in r_fc.text and "Moussa Ibrahim" in r_fc.text
        r_fd = lect_client.get(f"/tresorerie?year_id={year_id}&q=ANEM-0001")
        assert r_fd.status_code == 200 and "ANEM-0001" in r_fd.text
        r_rec_page = lect_client.get("/tresorerie/recus/REC-2627-0001")
        assert r_rec_page.status_code == 200 and "ANEM-0001" in r_rec_page.text

        # Nouveau recensement public -> attribue ANEM-0004 et l'affiche sur la page de confirmation
        pub_client = TestClient(main.app, follow_redirects=False)
        r_sub = pub_client.post(
            "/recensement",
            data={
                "first_name": "Khadija",
                "last_name": "Bello",
                "whatsapp": "+212 611 223 344",
                "profile_status": "Étudiant",
                "district": "Agdal",
            },
        )
        assert r_sub.status_code == 303 and r_sub.headers["location"] == "/recensement?ok=1"
        r_ok_rec = pub_client.get("/recensement?ok=1")
        assert r_ok_rec.status_code == 200 and "ANEM-0004" in r_ok_rec.text

        # Active /transparence via admin et vérifie l'absence absolue de données personnelles (y compris ANEM-0001)
        r_tr_on = admin_client.post(
            "/admin/tresorerie-comptes/transparency",
            data={"csrf_token": csrf_acc, "enabled": "1"},
        )
        assert r_tr_on.status_code == 303
        r_pub = anon_client.get("/transparence")
        assert r_pub.status_code == 200
        for forbidden_pii in (
            "ANEM-0001",
            "ANEM-0004",
            "Moussa Ibrahim",
            "Aminata Issoufou",
            "Oumarou Salifou",
            "moussa.test@example.org",
            "212600111222",
            "REC-2627-0001",
            "justificatifs/",
        ):
            assert forbidden_pii not in r_pub.text, f"Fuite de donnée sur /transparence : {forbidden_pii}"

        # Désactivation compte trésorière -> session rejetée sur requête suivante
        with database.db_session() as conn:
            treso_id = finance.get_finance_user_by_username(conn, "treso2026")["id"]
        admin_client.post(
            f"/admin/tresorerie-comptes/{treso_id}/toggle-active",
            data={"csrf_token": csrf_acc, "is_active": "0"},
        )
        r_kicked = treso_client.get("/tresorerie")
        assert r_kicked.status_code == 303 and r_kicked.headers["location"] == "/tresorerie/login"

        # Vérifie que toutes les vues HTML Trésorerie répondent 200 sans erreur serveur
        for html_route in (
            "/tresorerie",
            f"/tresorerie/journal?year_id={year_id}",
            f"/tresorerie/cotisations?year_id={year_id}",
            f"/tresorerie/budgets?year_id={year_id}",
            f"/tresorerie/bilan?year_id={year_id}",
            f"/tresorerie/bilan?year_id={year_id}&show_annex=1",
            "/tresorerie/integrite",
        ):
            r_html = lect_client.get(html_route)
            assert r_html.status_code == 200, f"Échec rendu HTML {html_route}: {r_html.status_code}"
            assert "Erreur serveur" not in r_html.text, f"Erreur serveur dans le rendu de {html_route}"

        # Test du script de sauvegarde externe scripts/backup_finance.py
        manifest_path = run_backup(backup_dir)
        assert manifest_path.is_file()
        lines = [ln.strip() for ln in manifest_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(lines) == 2
        for line in lines:
            expected_sha, fname = line.split("  ", 1)
            fpath = backup_dir / fname
            assert fpath.is_file()
            assert hashlib.sha256(fpath.read_bytes()).hexdigest() == expected_sha
            if fname.endswith(".tar.gz"):
                with tarfile.open(fpath, "r:gz") as tf:
                    members_tar = tf.getnames()
                    assert any(m.endswith(".jpg") for m in members_tar)
                    assert any(m.endswith(".pdf") for m in members_tar)

        # Contrôle final d'intégrité après toute la batterie de tests
        with database.db_session() as conn:
            final_check = finance.verify_finance_integrity(conn)
            assert final_check["ok"], f"Intégrité finale échouée : {final_check}"
        print("[OK] 8. Exports XLSX/CSV anti-formules, /transparence sans PII, révocation compte & backup SHA-256")
        print("\n=== TOUS LES TESTS TRÉSORERIE & COTISATIONS ONT RÉUSSI (8/8) ===")
    finally:
        for cli in (locals().get("anon_client"), locals().get("admin_client"), locals().get("treso_client"), locals().get("lect_client")):
            if cli is not None:
                try:
                    cli.close()
                except Exception:
                    pass
        database.close_all_connections()
        tmp_ctx.cleanup()


if __name__ == "__main__":
    run_all_tests()
