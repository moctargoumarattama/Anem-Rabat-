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
