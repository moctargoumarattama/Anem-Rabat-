"""Tests de montée en charge (concurrence SQLite WAL) et de fiabilité des formulaires ANEM Rabat."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
import tempfile
import time

import pytest
from fastapi.testclient import TestClient

import config
import database
import main
import models
from seed import seed_all


@pytest.fixture()
def load_env(monkeypatch: pytest.MonkeyPatch):
    """Base SQLite WAL isolée et peuplée pour tester charge concurrente et formulaires."""
    with tempfile.TemporaryDirectory(prefix="anem_load_test_", ignore_cleanup_errors=True) as tmp_dir:
        db_file = Path(tmp_dir) / "load_test.db"
        monkeypatch.setattr(config, "DATABASE_PATH", db_file)
        monkeypatch.setattr(database, "DATABASE_PATH", db_file)
        monkeypatch.setattr(main, "DATABASE_PATH", db_file)
        monkeypatch.setattr(config, "WA_ENABLED", False)
        database.close_all_connections()
        main.reset_rate_limiter()
        models.invalidate_settings_cache()
        seed_all()
        try:
            yield db_file
        finally:
            database.close_all_connections()


def test_concurrent_reads_under_heavy_burst(load_env):
    """120 requêtes GET concurrentes sur toutes les pages publiques : 100 % HTTP 200, zéro erreur."""
    pages = [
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
        "/api/recherche?q=agdal",
    ]

    with TestClient(main.app) as client:
        def _hit(i: int) -> tuple[int, float]:
            path = pages[i % len(pages)]
            ip = f"198.51.100.{(i % 20) + 1}"
            t0 = time.perf_counter()
            resp = client.get(path, headers={"CF-Connecting-IP": ip})
            return resp.status_code, (time.perf_counter() - t0) * 1000.0

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(_hit, range(120)))

    statuses = [st for st, _ in results]
    assert all(st == 200 for st in statuses), f"Statuts inattendus: {set(statuses)}"


def test_concurrent_recensement_and_duplicate_race_safety(load_env):
    """24 inscriptions simultanées depuis un même Wi-Fi partagé + doublons simultanés : zéro 500, dédup exacte."""
    shared_campus_ip = "198.51.100.77"

    # 20 personnes distinctes + 4 doublons exacts lancés simultanément sur le même Wi-Fi
    payloads = []
    for idx in range(20):
        payloads.append(
            {
                "first_name": f"Etudiant{idx}",
                "last_name": "Rabat",
                "whatsapp": f"+21265500{idx:04d}",
                "email": f"etudiant{idx}@anem-test.ma",
                "profile_status": "Étudiant",
                "housing_type": "Cité universitaire",
                "district": "Madinat Al Irfane",
                "school": "ENSIAS",
                "field_of_study": "Informatique",
            }
        )
    # 4 doublons simultanés sur Etudiant0 (même WhatsApp) et Etudiant1 (même email)
    payloads.append(dict(payloads[0]))
    payloads.append(dict(payloads[0]))
    dup_email = dict(payloads[1])
    dup_email["whatsapp"] = "+212699887766"
    payloads.append(dup_email)
    payloads.append(dict(payloads[2]))

    with TestClient(main.app) as client:
        def _submit(data: dict[str, str]) -> int:
            r = client.post(
                "/recensement",
                data=data,
                headers={"CF-Connecting-IP": shared_campus_ip},
                follow_redirects=False,
            )
            return r.status_code

        with ThreadPoolExecutor(max_workers=10) as pool:
            statuses = list(pool.map(_submit, payloads))

    # Aucune 500, aucune 429 sur Wi-Fi partagé (< 30/h)
    assert all(st == 303 for st in statuses), f"Statuts inattendus: {statuses}"

    with database.db_session() as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM members WHERE email LIKE '%@anem-test.ma'").fetchone()[0]
        assert cnt == 20, f"Attendu 20 membres uniques, obtenu {cnt}"


def test_concurrent_event_registrations_no_500(load_env):
    """20 inscriptions simultanées à un événement (dont doublons) : zéro 500, zéro database locked."""
    with database.db_session() as conn:
        ev = conn.execute("SELECT id FROM events ORDER BY id ASC LIMIT 1").fetchone()
        assert ev is not None
        event_id = int(ev["id"])

    with TestClient(main.app) as client:
        def _reg(i: int) -> int:
            # Les 5 derniers répètent les 5 premiers simultanément
            uid = i % 15
            r = client.post(
                f"/evenements/{event_id}/inscrire",
                data={
                    "full_name": f"Participant {uid}",
                    "school": "FSR",
                    "field_of_study": "Maths",
                    "whatsapp": f"+21267700{uid:04d}",
                },
                headers={"CF-Connecting-IP": "198.51.100.88"},
                follow_redirects=False,
            )
            return r.status_code

        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(_reg, range(20)))

    assert all(st == 303 for st in statuses)
    with database.db_session() as conn:
        regs = conn.execute(
            "SELECT COUNT(*) FROM event_registrations WHERE event_id = ?",
            (event_id,),
        ).fetchone()[0]
        assert regs == 15


def test_all_public_forms_reliability_and_validation(load_env):
    """Vérifie que chaque formulaire public valide proprement les erreurs sans 500 ni quota gaspillé."""
    client = TestClient(main.app)
    hdrs = {"CF-Connecting-IP": "198.51.100.99"}
    tomorrow = (date.today() + timedelta(days=2)).isoformat()
    yesterday = (date.today() - timedelta(days=2)).isoformat()

    # 1) Recensement invalide (WhatsApp trop court) -> 303 propre et ne crée rien
    r_bad_rec = client.post(
        "/recensement",
        data={
            "first_name": "Ali",
            "last_name": "Sani",
            "whatsapp": "0612",
            "email": "ali@example.com",
            "profile_status": "Étudiant",
            "housing_type": "Appartement",
            "district": "Agdal",
            "school": "ENSIAS",
            "field_of_study": "Info",
        },
        headers=hdrs,
        follow_redirects=False,
    )
    assert r_bad_rec.status_code == 303
    assert r_bad_rec.headers["location"] == "/recensement"

    # 2) Logement prix invalide -> 303 propre (jamais 500), puis soumission valide -> 303 OK
    r_bad_h = client.post(
        "/logement",
        data={
            "title": "Chambre Agdal",
            "district": "Agdal",
            "price_dh": "abc",
            "housing_type": "Colocation",
            "description": "Chambre calme proche tramway Agdal.",
            "contact_name": "Moussa",
            "whatsapp": "+212611223344",
        },
        headers=hdrs,
        follow_redirects=False,
    )
    assert r_bad_h.status_code == 303
    r_ok_h = client.post(
        "/logement",
        data={
            "title": "Chambre calme proche tram Agdal",
            "district": "Agdal",
            "price_dh": "1400",
            "housing_type": "Colocation",
            "description": "Chambre propre et lumineuse proche du tramway Agdal.",
            "contact_name": "Moussa",
            "whatsapp": "+212611223344",
        },
        headers=hdrs,
        follow_redirects=False,
    )
    assert r_ok_h.status_code == 303

    # 3) Colis date passée -> refus propre, puis date future -> OK
    r_bad_c = client.post(
        "/colis",
        data={
            "ad_type": "kilos_vente",
            "title": "Rabat vers Niamey",
            "departure_city": "Rabat",
            "arrival_city": "Niamey",
            "travel_date": yesterday,
            "description": "15 kg disponibles sur vol Royal Air Maroc.",
            "contact_name": "Sani",
            "whatsapp": "+212611223355",
        },
        headers=hdrs,
        follow_redirects=False,
    )
    assert r_bad_c.status_code == 303
    r_ok_c = client.post(
        "/colis",
        data={
            "ad_type": "kilos_vente",
            "title": "Rabat vers Niamey 15 kg",
            "departure_city": "Rabat",
            "arrival_city": "Niamey",
            "travel_date": tomorrow,
            "capacity_or_weight": "15 kg",
            "price_text": "100 DH/kg",
            "description": "15 kg disponibles sur vol direct Rabat Niamey.",
            "contact_name": "Sani",
            "whatsapp": "+212611223355",
        },
        headers=hdrs,
        follow_redirects=False,
    )
    assert r_ok_c.status_code == 303

    # 4) Service + Contact feedback valides
    r_ok_s = client.post(
        "/services",
        data={
            "business_name": "Tresses & Coiffure Rabat",
            "category": "Coiffure",
            "district": "Agdal",
            "price_hint": "150 DH",
            "description": "Tresses africaines propres et rapides à Agdal.",
            "whatsapp": "+212611223366",
        },
        headers=hdrs,
        follow_redirects=False,
    )
    assert r_ok_s.status_code == 303

    r_ok_fb = client.post(
        "/contact/feedback",
        data={
            "category": "idee",
            "message": "Super idée d'organiser une journée d'orientation en janvier.",
            "author_name": "",
            "contact": "",
        },
        headers=hdrs,
        follow_redirects=False,
    )
    assert r_ok_fb.status_code == 303

    # Vérifie que les enregistrements valides sont bien en base et l'invalide n'y est pas
    with database.db_session() as conn:
        assert conn.execute("SELECT COUNT(*) FROM members WHERE email = 'ali@example.com'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM housing_listings WHERE title = 'Chambre calme proche tram Agdal'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM travel_ads WHERE title = 'Rabat vers Niamey 15 kg'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM community_services WHERE business_name = 'Tresses & Coiffure Rabat'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM feedback WHERE message LIKE '%orientation en janvier%'").fetchone()[0] == 1


def test_session_idle_timeout_and_sliding_window():
    """Une session active se prolonge tant qu'on travaille, mais expire après 2 h d'inactivité."""
    t0 = 1_800_000_000
    sess = {"admin_user": "admin"}
    config.mark_session_active(sess, now=t0)
    assert sess["last_activity_ts"] == t0

    # 1 h 30 plus tard : toujours actif et fenêtre glissante mise à jour
    t1 = t0 + 90 * 60
    assert config.check_session_idle(sess, now=t1) is True
    assert sess["admin_user"] == "admin"
    assert sess["last_activity_ts"] == t1

    # Encore 1 h 30 après t1 (3 h après t0, mais 1 h 30 depuis t1) : toujours actif
    t2 = t1 + 90 * 60
    assert config.check_session_idle(sess, now=t2) is True
    assert sess["last_activity_ts"] == t2

    # 2 h + 5 s d'inactivité après t2 : expiration automatique et purge de la session
    t3 = t2 + config.SESSION_IDLE_TIMEOUT_SECONDS + 5
    assert config.check_session_idle(sess, now=t3) is False
    assert "admin_user" not in sess
    assert "last_activity_ts" not in sess

    # Même comportement pour un compte Trésorerie
    fin_sess = {"finance_user_id": 7}
    config.mark_session_active(fin_sess, now=t0)
    assert config.check_session_idle(fin_sess, now=t0 + config.SESSION_IDLE_TIMEOUT_SECONDS + 1) is False
    assert "finance_user_id" not in fin_sess


def test_admin_idle_expiration_and_tresorerie_switch(load_env, monkeypatch: pytest.MonkeyPatch):
    """Un Admin connecté peut ouvrir /tresorerie/login, et sa session expire automatiquement après 2 h d'inactivité."""
    import re
    import routers.admin as admin_router

    now_box = [1_800_000_000.0]
    monkeypatch.setattr(config.time, "time", lambda: now_box[0])
    test_pw = "TestAdminPass2026!"
    monkeypatch.setattr(admin_router, "ADMIN_PASSWORD_HASH", config.hash_password(test_pw))

    with TestClient(main.app) as client:
        r_login = client.get("/admin/login")
        assert r_login.status_code == 200
        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_login.text)
        assert m
        r_post = client.post(
            "/admin/login",
            data={
                "username": config.ADMIN_USERNAME,
                "password": test_pw,
                "csrf_token": m.group(1),
            },
            follow_redirects=False,
        )
        assert r_post.status_code == 303
        assert r_post.headers.get("location") == "/admin"

        # 1 h 30 plus tard : session toujours active et /tresorerie/login accessible pour changer de compte
        now_box[0] += 90 * 60
        assert client.get("/admin", follow_redirects=False).status_code == 200
        r_switch = client.get("/tresorerie/login", follow_redirects=False)
        assert r_switch.status_code == 200

        # 2 h + 10 s sans activité : session expirée automatiquement -> redirection /admin/login
        now_box[0] += config.SESSION_IDLE_TIMEOUT_SECONDS + 10
        r_expired = client.get("/admin", follow_redirects=False)
        assert r_expired.status_code == 303
        assert r_expired.headers.get("location") == "/admin/login"


def test_universal_video_upload_conversion(monkeypatch: pytest.MonkeyPatch):
    """Tous les formats vidéo courants (.mov, .mkv, .avi, .webm) sont acceptés et convertis en MP4 H.264 + poster."""
    import asyncio
    import io
    import shutil
    import subprocess
    from starlette.datastructures import Headers, UploadFile
    import media

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg non installé")

    with tempfile.TemporaryDirectory(prefix="anem_vid_test_", ignore_cleanup_errors=True) as tmp_dir:
        tmp_path = Path(tmp_dir)
        monkeypatch.setattr(media, "UPLOADS_DIR", tmp_path / "uploads")
        monkeypatch.setattr(media, "STATIC_DIR", tmp_path)

        samples = [
            ("iphone_clip.mov", "video/quicktime", ["-f", "mov", "-c:v", "mpeg4"]),
            ("film_matroska.mkv", "video/x-matroska", ["-f", "matroska", "-c:v", "mpeg4"]),
            ("camera_pc.avi", "video/x-msvideo", ["-f", "avi", "-c:v", "mpeg4"]),
            ("clip_web.webm", "video/webm", ["-f", "webm", "-c:v", "libvpx"]),
        ]

        converted_count = 0
        for fname, ctype, enc_args in samples:
            src = tmp_path / fname
            # Dimensions volontairement impaires (321x241) pour tester le filtre pad pair libx264
            proc = subprocess.run(
                [
                    ffmpeg, "-y",
                    "-f", "lavfi", "-i", "color=c=green:s=320x240:d=1",
                    "-vf", "scale=321:241",
                    *enc_args,
                    str(src),
                ],
                capture_output=True,
                timeout=30,
                check=False,
            )
            if proc.returncode != 0 or not src.is_file():
                continue

            assert media.is_video_upload(fname, ctype) is True
            up = UploadFile(
                file=io.BytesIO(src.read_bytes()),
                filename=fname,
                headers=Headers({"content-type": ctype}),
            )
            url, w, h, dur, poster_url = asyncio.run(media.save_uploaded_video(up))
            assert url.endswith(".mp4"), f"{fname} devait être converti en .mp4, obtenu {url}"
            assert w > 0 and h > 0
            assert (w % 2 == 0) and (h % 2 == 0)
            assert poster_url.endswith(".poster.webp")
            saved_mp4 = tmp_path / "uploads" / "videos" / Path(url).name
            assert saved_mp4.is_file() and saved_mp4.stat().st_size > 1_024
            converted_count += 1

        assert converted_count >= 3

        # Vérifie qu'un faux fichier renommé en .mkv est bien rejeté proprement
        fake = UploadFile(
            file=io.BytesIO(b"ceci-nest-pas-une-video-du-tout-1234567890"),
            filename="faux.mkv",
            headers=Headers({"content-type": "application/octet-stream"}),
        )
        with pytest.raises(ValueError):
            asyncio.run(media.save_uploaded_video(fake))


def test_event_whatsapp_reminders_and_dedup(load_env, monkeypatch: pytest.MonkeyPatch):
    """Rappel WhatsApp aux inscrits d'un événement : file d'attente, dédup 1/jour, retry sur failed."""
    import re
    import routers.admin as admin_router

    test_pw = "TestAdminPass2026!"
    monkeypatch.setattr(admin_router, "ADMIN_PASSWORD_HASH", config.hash_password(test_pw))

    with database.db_session() as conn:
        ev_id = int(conn.execute("SELECT id FROM events ORDER BY id ASC LIMIT 1").fetchone()[0])
        m1, _ = models.upsert_member(
            conn,
            full_name="Issaka Moussa",
            whatsapp="+212611111111",
            email="issaka@example.com",
            profile_status="Étudiant",
            housing_type="Appartement",
            district="Agdal",
            school="FSR",
            field_of_study="Maths",
        )
        m2, _ = models.upsert_member(
            conn,
            full_name="Fati Oumarou",
            whatsapp="+212622222222",
            email="fati@example.com",
            profile_status="Étudiant",
            housing_type="Cité universitaire",
            district="Al Irfane",
            school="ENSIAS",
            field_of_study="Info",
        )
        # m1 est inscrit, m2 NE L'EST PAS
        conn.execute(
            "INSERT OR IGNORE INTO event_registrations (event_id, member_id) VALUES (?, ?)",
            (ev_id, m1),
        )
        conn.commit()

    with TestClient(main.app) as client:
        r_login = client.get("/admin/login")
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_login.text).group(1)
        assert client.post(
            "/admin/login",
            data={"username": config.ADMIN_USERNAME, "password": test_pw, "csrf_token": csrf},
            follow_redirects=False,
        ).status_code == 303

        r_ev = client.get("/admin/events")
        assert r_ev.status_code == 200
        assert "Rappel WhatsApp" in r_ev.text
        csrf_ev = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_ev.text).group(1)

        # Envoi avec m1 (inscrit) + m2 (non inscrit, doit être ignoré côté serveur)
        r_rem = client.post(
            f"/admin/events/{ev_id}/remind",
            data={
                "csrf_token": csrf_ev,
                "member_ids": [str(m1), str(m2)],
                "custom_note": "Rendez-vous 15 min avant",
            },
            follow_redirects=False,
        )
        assert r_rem.status_code == 303

        with database.db_session() as conn:
            rows = conn.execute(
                "SELECT member_id, phone, message, status FROM whatsapp_outbox WHERE dedup_key LIKE ?",
                (f"event_reminder:{ev_id}:%",),
            ).fetchall()
            assert len(rows) == 1
            assert int(rows[0]["member_id"]) == m1
            assert rows[0]["status"] == "pending"
            assert "Rendez-vous 15 min avant" in rows[0]["message"]

        # Deuxième envoi le même jour : dédupliqué (toujours 1 ligne)
        client.post(
            f"/admin/events/{ev_id}/remind",
            data={"csrf_token": csrf_ev, "member_ids": [str(m1)]},
            follow_redirects=False,
        )
        with database.db_session() as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE dedup_key LIKE ?",
                (f"event_reminder:{ev_id}:%",),
            ).fetchone()[0]
            assert cnt == 1

            # Si échec précédent, on peut relancer proprement
            conn.execute(
                "UPDATE whatsapp_outbox SET status = 'failed', last_error = '503' WHERE dedup_key LIKE ?",
                (f"event_reminder:{ev_id}:%",),
            )
            conn.commit()

        client.post(
            f"/admin/events/{ev_id}/remind",
            data={"csrf_token": csrf_ev, "member_ids": [str(m1)], "custom_note": "Nouvelle note"},
            follow_redirects=False,
        )
        with database.db_session() as conn:
            row = conn.execute(
                "SELECT status, message FROM whatsapp_outbox WHERE dedup_key LIKE ?",
                (f"event_reminder:{ev_id}:%",),
            ).fetchone()
            assert row["status"] == "pending"
            assert "Nouvelle note" in row["message"]


def test_security_headers_url_sanitization_and_session_revocation(load_env, monkeypatch: pytest.MonkeyPatch):
    """Vérifie CSP/HSTS, sanitisation URLs externes et révocation immédiate des sessions au changement de mot de passe."""
    import re
    import finance
    import routers.admin as admin_router

    # 1) Sanitisation URLs externes
    assert config.sanitize_external_url("javascript:alert(1)") == ""
    assert config.sanitize_external_url("data:text/html,<script>x</script>") == ""
    assert config.sanitize_external_url("https://maps.google.com/?q=Rabat") == "https://maps.google.com/?q=Rabat"

    # 2) Headers CSP + HSTS quand HTTPS_ONLY=True
    monkeypatch.setattr(main, "HTTPS_ONLY", True)
    test_pw = "InitialAdminPass2026!"
    monkeypatch.setattr(admin_router, "ADMIN_PASSWORD_HASH", config.hash_password(test_pw))

    with TestClient(main.app) as client_a, TestClient(main.app) as client_b:
        r_home = client_a.get("/")
        assert r_home.status_code == 200
        assert "default-src 'self'" in r_home.headers.get("content-security-policy", "")
        assert "max-age=31536000" in r_home.headers.get("strict-transport-security", "")

        # Connecte 2 appareils distincts (client_a et client_b) en Admin
        for cl in (client_a, client_b):
            r_l = cl.get("/admin/login")
            csrf_l = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_l.text).group(1)
            r_p = cl.post(
                "/admin/login",
                data={"username": config.ADMIN_USERNAME, "password": test_pw, "csrf_token": csrf_l},
                follow_redirects=False,
            )
            assert r_p.status_code == 303 and r_p.headers["location"] == "/admin"

        # client_a change le mot de passe -> client_a reste connecté, client_b est immédiatement révoqué
        r_set = client_a.get("/admin/settings")
        csrf_set = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_set.text).group(1)
        r_chg = client_a.post(
            "/admin/settings/password",
            data={
                "csrf_token": csrf_set,
                "current_password": test_pw,
                "new_password": "NewStrongAdminPass2026!",
                "confirm_password": "NewStrongAdminPass2026!",
            },
            follow_redirects=False,
        )
        assert r_chg.status_code == 303
        assert client_a.get("/admin", follow_redirects=False).status_code == 200
        r_b = client_b.get("/admin", follow_redirects=False)
        assert r_b.status_code == 303 and r_b.headers["location"] == "/admin/login"

        # 3) Révocation immédiate session Trésorerie après reset mot de passe
        with database.db_session() as conn:
            uid = finance.create_finance_user(
                conn,
                username="tg_sec_test",
                full_name="Trésorière Test",
                role="tresoriere",
                password="FinancePassInitial2026!",
                actor=finance.make_actor(0, "admin", "Admin", "admin"),
            )
            conn.commit()

        r_fl = client_b.get("/tresorerie/login")
        csrf_fl = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_fl.text).group(1)
        r_fp = client_b.post(
            "/tresorerie/login",
            data={"username": "tg_sec_test", "password": "FinancePassInitial2026!", "csrf_token": csrf_fl},
            follow_redirects=False,
        )
        assert r_fp.status_code == 303 and r_fp.headers["location"] == "/tresorerie"
        assert client_b.get("/tresorerie", follow_redirects=False).status_code == 200

        with database.db_session() as conn:
            finance.reset_finance_user_password(
                conn,
                user_id=uid,
                new_password="FinancePassReset2026!",
                actor=finance.make_actor(0, "admin", "Admin", "admin"),
            )
            conn.commit()

        r_revoked = client_b.get("/tresorerie", follow_redirects=False)
        assert r_revoked.status_code == 303 and r_revoked.headers["location"] == "/tresorerie/login"


def test_finance_hide_dues_filter_and_deleted_member_dues_consistency(load_env):
    """Filtre Hors cotisations + cohérence du total cotisations même si un membre payé est supprimé."""
    import finance

    with database.db_session() as conn:
        actor = finance.make_actor(1, "tg_test", "Trésorière", "tresoriere")
        years = finance.list_finance_years(conn)
        if not years:
            yid = finance.create_finance_year(
                conn,
                label="2026-2027",
                start_date="2026-09-01",
                end_date="2027-08-31",
                opening_balance_cents=100_000,
                actor=actor,
            )
            year_row = finance.get_finance_year(conn, yid)
        else:
            year_row = years[0]
            yid = int(year_row["id"])

        mid, _ = models.upsert_member(
            conn,
            full_name="Ancien Membre Test",
            whatsapp="+212655555555",
            email="ancien.membre@example.com",
            profile_status="Étudiant",
            housing_type="Appartement",
            district="Agdal",
            school="FSR",
            field_of_study="Info",
        )
        pm_code = finance.PAYMENT_METHODS[0][0]
        # 1) Encaissement d'une cotisation (50 DH)
        finance.record_dues_payment(
            conn,
            year_id=yid,
            member_id=mid,
            amount_cents=5000,
            payment_method=pm_code,
            entry_date=date.today().isoformat(),
            notes="",
            actor=actor,
        )
        # 2) Autre dépense (location salle 150 DH)
        exp_cat = next(c for c in finance.list_finance_categories(conn) if c["kind"] == "expense")
        finance.add_ledger_entry(
            conn,
            year_id=yid,
            entry_date=date.today().isoformat(),
            entry_type="expense",
            amount_cents=15000,
            category_id=int(exp_cat["id"]),
            payment_method=pm_code,
            label="Location salle AG",
            actor=actor,
        )
        conn.commit()

        # Sans filtre : 2 opérations ; avec exclude_dues=True : uniquement la dépense hors cotisation
        all_rows, _ = finance.list_ledger_paginated(conn, year_id=yid, include_cancelled=False, exclude_dues=False)
        non_dues, _ = finance.list_ledger_paginated(conn, year_id=yid, include_cancelled=False, exclude_dues=True)
        assert len(all_rows) >= 2
        assert any("Location salle AG" in r["label"] for r in non_dues)
        assert all("Ancien Membre Test" not in r["label"] for r in non_dues)

        # Supprime le membre de la table members : le total Cotisations reçues reste cohérent (+50 DH)
        conn.execute("DELETE FROM members WHERE id = ?", (mid,))
        conn.commit()
        ov = finance.compute_dues_overview(conn, year_row)
        assert ov["summary"]["total_collected_cents"] >= 5000
        assert ov["summary"]["archived_collected_cents"] >= 5000


def test_admin_and_finance_space_isolation_until_logout(load_env, monkeypatch):
    """Un compte Admin ou Trésorerie connecté ne peut pas revenir sur les pages client tant qu'il ne s'est pas déconnecté."""
    import re
    import config
    import database
    import finance
    import main
    import routers.admin as admin_router

    test_pw = "IsoAdminPass2026!"
    monkeypatch.setattr(admin_router, "ADMIN_PASSWORD_HASH", config.hash_password(test_pw))

    with database.db_session() as conn:
        actor = finance.make_actor(1, "sys", "Admin", "tresoriere")
        finance.create_finance_user(
            conn,
            username="tg_iso",
            full_name="Trésorière Iso",
            role="tresoriere",
            password="IsoFinancePassword2026!",
            actor=actor,
        )

    # 1) Isolation Admin -> client bloqué (303 /admin) jusqu'à déconnexion
    with TestClient(main.app) as c_adm:
        assert c_adm.get("/", follow_redirects=False).status_code == 200
        r_l = c_adm.get("/admin/login")
        csrf_l = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_l.text).group(1)
        assert c_adm.post(
            "/admin/login",
            data={"username": config.ADMIN_USERNAME, "password": test_pw, "csrf_token": csrf_l},
            follow_redirects=False,
        ).status_code == 303

        for pub_path in ("/", "/logement", "/recensement", "/contact"):
            r_blk = c_adm.get(pub_path, follow_redirects=False)
            assert r_blk.status_code == 303 and r_blk.headers["location"] == "/admin"

        r_adm = c_adm.get("/admin")
        assert 'Voir le site' not in r_adm.text
        csrf_out = re.search(r'action="/admin/logout"[\s\S]*?name="csrf_token"\s+value="([^"]+)"', r_adm.text).group(1)
        assert c_adm.post("/admin/logout", data={"csrf_token": csrf_out}, follow_redirects=False).status_code == 303
        assert c_adm.get("/", follow_redirects=False).status_code == 200

    # 2) Isolation Trésorerie -> client bloqué (303 /tresorerie) jusqu'à déconnexion
    with TestClient(main.app) as c_fin:
        r_fl = c_fin.get("/tresorerie/login")
        csrf_fl = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_fl.text).group(1)
        assert c_fin.post(
            "/tresorerie/login",
            data={"username": "tg_iso", "password": "IsoFinancePassword2026!", "csrf_token": csrf_fl},
            follow_redirects=False,
        ).status_code == 303

        for pub_path in ("/", "/logement", "/recensement"):
            r_blk = c_fin.get(pub_path, follow_redirects=False)
            assert r_blk.status_code == 303 and r_blk.headers["location"] == "/tresorerie"

        r_fin = c_fin.get("/tresorerie")
        assert 'Voir le site' not in r_fin.text
        csrf_fout = re.search(r'action="/tresorerie/logout"[\s\S]*?name="csrf_token"\s+value="([^"]+)"', r_fin.text).group(1)
        assert c_fin.post("/tresorerie/logout", data={"csrf_token": csrf_fout}, follow_redirects=False).status_code == 303
        assert c_fin.get("/", follow_redirects=False).status_code == 200

    # 3) Une session Trésorerie qui ouvre /admin est déconnectée proprement vers /admin/login (pas de page 403 bloquée)
    with TestClient(main.app) as c_cross:
        r_fl = c_cross.get("/tresorerie/login")
        csrf_fl = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_fl.text).group(1)
        assert c_cross.post(
            "/tresorerie/login",
            data={"username": "tg_iso", "password": "IsoFinancePassword2026!", "csrf_token": csrf_fl},
            follow_redirects=False,
        ).status_code == 303

        r_adm_from_fin = c_cross.get("/admin", follow_redirects=False)
        assert r_adm_from_fin.status_code == 303 and r_adm_from_fin.headers["location"] == "/admin/login"
        # La session Trésorerie a bien été fermée
        r_fin_after = c_cross.get("/tresorerie", follow_redirects=False)
        assert r_fin_after.status_code == 303 and r_fin_after.headers["location"] == "/tresorerie/login"


def test_member_privacy_anti_overwrite_and_delete_guard(load_env, monkeypatch):
    """Vérifie : pas d'écrasement ni fuite d'ID via événement/recensement, expiration carte ?ok=1, et protection suppression membre payé."""
    import re
    import time
    from datetime import date
    import config
    import database
    import finance
    import main
    import models
    import routers.admin as admin_router
    import routers.public as public_router

    test_pw = "AuditAdminPass2026!"
    monkeypatch.setattr(admin_router, "ADMIN_PASSWORD_HASH", config.hash_password(test_pw))

    with database.db_session() as conn:
        mid, _ = models.upsert_member(
            conn,
            full_name="Oumar Real Name",
            whatsapp="+212611223344",
            email="oumar.real@example.com",
            profile_status="Étudiant",
            housing_type="Appartement",
            district="Agdal",
            school="ENSIAS",
            field_of_study="Génie Logiciel",
        )
        mcode = models.get_member_code(conn, mid)
        ev_id = conn.execute(
            """
            INSERT INTO events (title, event_date, start_time, end_time, location, description)
            VALUES ('Atelier Audit', '2027-02-15', '10:00', '12:00', 'Rabat', 'Atelier test')
            """
        ).lastrowid
        # Crée un paiement en Trésorerie pour ce membre afin de tester le garde-fou de suppression
        actor = finance.make_actor(1, "tg_audit", "Trésorière", "tresoriere")
        years = finance.list_finance_years(conn)
        yid = int(years[0]["id"]) if years else finance.create_finance_year(
            conn,
            label="2026-2027",
            start_date="2026-09-01",
            end_date="2027-08-31",
            opening_balance_cents=0,
            actor=actor,
        )
        finance.record_dues_payment(
            conn,
            year_id=yid,
            member_id=mid,
            amount_cents=5000,
            payment_method=finance.PAYMENT_METHODS[0][0],
            entry_date=date.today().isoformat(),
            actor=actor,
        )

    # 1) Événement avec le WhatsApp d'un membre existant : ne doit PAS écraser sa fiche ni révéler ANEM-XXXX
    with TestClient(main.app) as client:
        r_ev = client.post(
            f"/evenements/{ev_id}/inscrire",
            data={
                "full_name": "Faux Nom Piraté",
                "school": "Fausse École",
                "field_of_study": "Fausse Filière",
                "whatsapp": "+212611223344",
                "website": "",
            },
            follow_redirects=True,
        )
        assert r_ev.status_code == 200
        assert mcode not in r_ev.text

        with database.db_session() as conn:
            row = conn.execute("SELECT full_name, school, field_of_study FROM members WHERE id = ?", (mid,)).fetchone()
            assert row["full_name"] == "Oumar Real Name"
            assert row["school"] == "ENSIAS"
            assert row["field_of_study"] == "Génie Logiciel"

        # 2) Doublon recensement : ne révèle pas l'ID ANEM-XXXX
        r_dup = client.post(
            "/recensement",
            data={
                "first_name": "Autre",
                "last_name": "Personne",
                "whatsapp": "+212611223344",
                "email": "autre.unique@example.com",
                "district": "Hassan",
                "profile_status": "Étudiant",
                "housing_type": "Studio",
                "school": "FSR",
                "field_of_study": "Maths",
                "website": "",
            },
            follow_redirects=True,
        )
        assert r_dup.status_code == 200
        assert mcode not in r_dup.text

        # 3) Nouveau recensement -> carte visible sur ?ok=1 puis purgée dès retour sur /recensement ou >10 min
        r_new = client.post(
            "/recensement",
            data={
                "first_name": "Nadia",
                "last_name": "Test",
                "whatsapp": "+212699887766",
                "email": "nadia.test@example.com",
                "district": "Agdal",
                "profile_status": "Stagiaire",
                "housing_type": models.MEMBER_HOUSING_TYPES[0],
                "school": "OCP",
                "field_of_study": "Data",
                "website": "",
            },
            follow_redirects=True,
        )
        assert r_new.status_code == 200
        assert "Nadia" in r_new.text
        # Simule >11 minutes écoulées -> ?ok=1 n'affiche plus l'ancienne carte
        real_time = time.time
        monkeypatch.setattr(public_router.time, "time", lambda: real_time() + 700)
        r_expired = client.get("/recensement?ok=1")
        assert r_expired.status_code == 200
        assert "Carte membre officielle" not in r_expired.text

        # 4) /logement n'impose plus step="50" sur le loyer
        r_log = client.get("/logement")
        assert 'step="50"' not in r_log.text

    # 5) Admin ne peut pas supprimer un membre ayant déjà un paiement en Trésorerie
    with TestClient(main.app) as c_adm:
        r_l = c_adm.get("/admin/login")
        csrf_l = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_l.text).group(1)
        assert c_adm.post(
            "/admin/login",
            data={"username": config.ADMIN_USERNAME, "password": test_pw, "csrf_token": csrf_l},
            follow_redirects=False,
        ).status_code == 303
        r_m = c_adm.get("/admin/members")
        csrf_m = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_m.text).group(1)
        r_del = c_adm.post(f"/admin/members/{mid}/delete", data={"csrf_token": csrf_m}, follow_redirects=True)
        assert r_del.status_code == 200
        assert "historique en Trésorerie" in r_del.text
        with database.db_session() as conn:
            assert conn.execute("SELECT 1 FROM members WHERE id = ?", (mid,)).fetchone() is not None
