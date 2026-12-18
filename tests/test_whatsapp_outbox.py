"""Suite pytest pour la file WhatsApp decouplee ANEM Rabat (appels HTTP mockes, DB SQLite temporaire)."""

from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import config
import database
import main
import models
import whatsapp_outbox as wo


@pytest.fixture()
def isolated_env(monkeypatch: pytest.MonkeyPatch):
    """Isole chaque test sur une base SQLite WAL temporaire sans jamais toucher data/anemrabat.db."""
    with tempfile.TemporaryDirectory(prefix="anem_wa_test_", ignore_cleanup_errors=True) as tmp_dir:
        db_file = Path(tmp_dir) / "test_anemrabat.db"
        monkeypatch.setattr(config, "DATABASE_PATH", db_file)
        monkeypatch.setattr(database, "DATABASE_PATH", db_file)
        monkeypatch.setattr(main, "DATABASE_PATH", db_file)
        monkeypatch.setattr(config, "WA_ENABLED", False)
        monkeypatch.setattr(config, "WA_GATEWAY_URL", "http://127.0.0.1:3015")
        monkeypatch.setattr(config, "WA_API_KEY", "test-secret-key-123456")
        monkeypatch.setattr(config, "WA_TIMEOUT_SEC", 5.0)
        monkeypatch.setattr(config, "WA_MAX_RETRIES", 3)
        monkeypatch.setattr(config, "WA_TEST_ALLOWLIST", "")
        database.close_thread_connection()
        main.reset_rate_limiter()
        database.init_db()
        try:
            yield db_file
        finally:
            database.close_thread_connection()


def _make_mock_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler), timeout=5.0)


def _create_member(conn: sqlite3.Connection, full_name: str, whatsapp: str) -> tuple[int, str]:
    member_id, _ = models.upsert_member(
        conn,
        full_name=full_name,
        whatsapp=whatsapp,
        email=f"{models.normalize_whatsapp(whatsapp)}@example.com",
        district="Agdal",
        profile_status="Étudiant",
        housing_type="Appartement",
        school="ENSIAS",
        field_of_study="Informatique",
    )
    return member_id, models.get_member_code(conn, member_id)


def test_recensement_enqueues_without_sync_http_and_deduplicates(isolated_env, monkeypatch):
    """Un recensement reussi insere 1 ligne pending dans whatsapp_outbox sans appel HTTP vers la passerelle."""
    orig_send = httpx.Client.send
    gateway_called = False

    def _guard_gateway(self, request: httpx.Request, *args, **kwargs):
        nonlocal gateway_called
        if request.url.port == 3015:
            gateway_called = True
            raise AssertionError("Aucun appel HTTP vers la passerelle ne doit avoir lieu pendant POST /recensement")
        return orig_send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "send", _guard_gateway)

    client = TestClient(main.app)
    resp = client.post(
        "/recensement",
        data={
            "first_name": "Aissatou",
            "last_name": "Abdou",
            "whatsapp": "06 44 55 66 77",
            "email": "aissatou.abdou@example.com",
            "profile_status": "Étudiant",
            "housing_type": "Appartement",
            "district": "Agdal",
            "school": "ENSIAS",
            "field_of_study": "Génie Logiciel",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/recensement?ok=1"
    assert not gateway_called

    with database.db_session() as conn:
        rows = conn.execute("SELECT * FROM whatsapp_outbox").fetchall()
        assert len(rows) == 1
        row = dict(rows[0])
        assert row["status"] == "pending"
        assert row["phone"] == "212644556677"
        assert row["dedup_key"] == f"recensement:{row['member_id']}"
        assert "Aissatou Abdou" in row["message"]
        assert "ANEM-" in row["message"]

        # Un second appel enqueue avec le meme member_id ne cree aucun doublon
        inserted_again = wo.enqueue_recensement_confirmation(
            conn,
            member_id=row["member_id"],
            full_name="Aissatou Abdou",
            member_code="ANEM-0001",
            whatsapp="06 44 55 66 77",
        )
        assert inserted_again is False
        assert conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0] == 1


def test_wa_disabled_keeps_messages_pending_without_calling_gateway(isolated_env, monkeypatch):
    """Quand WA_ENABLED=false, le worker n'appelle jamais la passerelle et laisse la file intacte."""
    monkeypatch.setattr(config, "WA_ENABLED", False)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    with database.db_session() as conn:
        mid, mcode = _create_member(conn, "Ibrahim Sani", "+212655112233")
        wo.enqueue_recensement_confirmation(
            conn,
            member_id=mid,
            full_name="Ibrahim Sani",
            member_code=mcode,
            whatsapp="+212655112233",
        )
        outcome = wo.process_one_outbox_message(conn, client=_make_mock_client(handler))
        assert outcome == "disabled"
        assert calls == []
        status = conn.execute("SELECT status FROM whatsapp_outbox WHERE member_id = ?", (mid,)).fetchone()["status"]
        assert status == "pending"


def test_send_success_checks_status_and_sends_with_api_key(isolated_env, monkeypatch):
    """Quand WA_ENABLED=true et passerelle connectee, le message passe en sent avec gateway_msg_id."""
    monkeypatch.setattr(config, "WA_ENABLED", True)
    seen_requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.method, request.url.path, request.headers.get("X-API-Key")))
        if request.url.path == "/status":
            return httpx.Response(200, json={"ok": True, "status": "connected", "connected": True})
        if request.url.path == "/send":
            return httpx.Response(200, json={"ok": True, "message_id": "wamid.ANEM123"})
        return httpx.Response(404)

    with database.db_session() as conn:
        mid, mcode = _create_member(conn, "Mariama Issa", "+212655112244")
        wo.enqueue_recensement_confirmation(
            conn,
            member_id=mid,
            full_name="Mariama Issa",
            member_code=mcode,
            whatsapp="+212655112244",
        )
        outcome = wo.process_one_outbox_message(conn, client=_make_mock_client(handler))
        assert outcome == "sent"
        assert seen_requests == [
            ("GET", "/status", "test-secret-key-123456"),
            ("POST", "/send", "test-secret-key-123456"),
        ]
        row = dict(conn.execute("SELECT * FROM whatsapp_outbox WHERE member_id = ?", (mid,)).fetchone())
        assert row["status"] == "sent"
        assert row["gateway_msg_id"] == "wamid.ANEM123"
        assert row["sent_at"] is not None
        assert row["attempts"] == 1


def test_gateway_disconnected_leaves_message_pending(isolated_env, monkeypatch):
    """Si /status indique deconnecte (ex: qr_ready), la ligne reste pending sans consommer de tentative."""
    monkeypatch.setattr(config, "WA_ENABLED", True)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/status":
            return httpx.Response(200, json={"ok": True, "status": "qr_ready", "connected": False})
        raise AssertionError("/send ne doit pas etre appele si la passerelle est deconnectee")

    with database.db_session() as conn:
        mid, mcode = _create_member(conn, "Oumarou Adamou", "+212655112255")
        wo.enqueue_recensement_confirmation(
            conn,
            member_id=mid,
            full_name="Oumarou Adamou",
            member_code=mcode,
            whatsapp="+212655112255",
        )
        outcome = wo.process_one_outbox_message(conn, client=_make_mock_client(handler))
        assert outcome == "gateway_unavailable"
        row = dict(conn.execute("SELECT status, attempts FROM whatsapp_outbox WHERE member_id = ?", (mid,)).fetchone())
        assert row["status"] == "pending"
        assert row["attempts"] == 0


def test_retry_with_backoff_on_503_and_timeout_until_failed(isolated_env, monkeypatch):
    """Sur 503 puis timeout, le worker applique un backoff exponentiel puis passe en failed apres WA_MAX_RETRIES."""
    monkeypatch.setattr(config, "WA_ENABLED", True)
    monkeypatch.setattr(config, "WA_MAX_RETRIES", 2)
    attempt_calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/status":
            return httpx.Response(200, json={"ok": True, "status": "connected", "connected": True})
        attempt_calls["n"] += 1
        if attempt_calls["n"] == 1:
            return httpx.Response(503, json={"ok": False, "error": "gateway_not_connected"})
        raise httpx.ReadTimeout("timeout simule")

    mock_http = _make_mock_client(handler)
    with database.db_session() as conn:
        mid, mcode = _create_member(conn, "Salifou Moussa", "+212655112266")
        wo.enqueue_recensement_confirmation(
            conn,
            member_id=mid,
            full_name="Salifou Moussa",
            member_code=mcode,
            whatsapp="+212655112266",
        )
        # 1re tentative -> 503 -> retry avec next_retry_at
        out1 = wo.process_one_outbox_message(conn, client=mock_http)
        assert out1 == "retry"
        r1 = dict(conn.execute("SELECT * FROM whatsapp_outbox WHERE member_id = ?", (mid,)).fetchone())
        assert r1["status"] == "pending"
        assert r1["attempts"] == 1
        assert r1["next_retry_at"] is not None
        assert "503" in r1["last_error"]

        # Tant que next_retry_at est dans le futur, le worker n'envoie pas immediatement
        assert wo.process_one_outbox_message(conn, client=mock_http) == "idle"

        # On avance l'echeance de retry -> 2e tentative -> timeout -> atteint WA_MAX_RETRIES -> failed
        conn.execute("UPDATE whatsapp_outbox SET next_retry_at = datetime('now', '-5 seconds') WHERE id = ?", (r1["id"],))
        conn.commit()
        out2 = wo.process_one_outbox_message(conn, client=mock_http)
        assert out2 == "failed"
        r2 = dict(conn.execute("SELECT * FROM whatsapp_outbox WHERE id = ?", (r1["id"],)).fetchone())
        assert r2["status"] == "failed"
        assert r2["attempts"] == 2
        assert "Timeout" in r2["last_error"]

        # Relance manuelle + recovery des lignes 'sending' bloquees
        assert wo.retry_outbox_item(conn, r1["id"]) is True
        conn.execute("UPDATE whatsapp_outbox SET status = 'sending' WHERE id = ?", (r1["id"],))
        conn.commit()
        assert wo.reset_stuck_sending(conn) == 1
        assert conn.execute("SELECT status FROM whatsapp_outbox WHERE id = ?", (r1["id"],)).fetchone()["status"] == "pending"


def test_allowlist_blocks_unlisted_numbers_and_allows_listed(isolated_env, monkeypatch):
    """WA_TEST_ALLOWLIST bloque les numeros non autorises et laisse passer les numeros autorises."""
    monkeypatch.setattr(config, "WA_ENABLED", True)
    monkeypatch.setattr(config, "WA_TEST_ALLOWLIST", "+212 699 000 111")
    sent_phones = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/status":
            return httpx.Response(200, json={"ok": True, "status": "connected", "connected": True})
        sent_phones.append(request.read().decode("utf-8"))
        return httpx.Response(200, json={"ok": True, "message_id": "wamid.ALLOW"})

    mock_http = _make_mock_client(handler)
    with database.db_session() as conn:
        mid1, mcode1 = _create_member(conn, "Hors Liste", "+212600000001")
        mid2, mcode2 = _create_member(conn, "Dans Liste", "06 99 00 01 11")
        wo.enqueue_recensement_confirmation(
            conn,
            member_id=mid1,
            full_name="Hors Liste",
            member_code=mcode1,
            whatsapp="+212600000001",
        )
        wo.enqueue_recensement_confirmation(
            conn,
            member_id=mid2,
            full_name="Dans Liste",
            member_code=mcode2,
            whatsapp="06 99 00 01 11",
        )
        assert wo.process_one_outbox_message(conn, client=mock_http) == "blocked_allowlist"
        assert sent_phones == []
        assert wo.process_one_outbox_message(conn, client=mock_http) == "sent"
        assert len(sent_phones) == 1
        assert "212699000111" in sent_phones[0]


def test_non_regression_routes_and_finance_triggers(isolated_env):
    """Non-regression des routes publiques et maintien intact des 6 triggers trg_finance_*."""
    client = TestClient(main.app)
    for path in ("/", "/recensement", "/galerie", "/logement", "/evenements"):
        assert client.get(path).status_code == 200

    # La route admin retry et le proxy QR exigent bien une session admin
    r_unauth = client.post("/admin/settings/whatsapp-retry/1", data={"csrf_token": "x"}, follow_redirects=False)
    assert r_unauth.status_code == 303
    assert "/admin/login" in r_unauth.headers["location"]
    r_qr_unauth = client.get("/admin/settings/whatsapp-qr.json")
    assert r_qr_unauth.status_code == 401
    r_disc_unauth = client.post("/admin/settings/whatsapp-disconnect", data={"csrf_token": "x"})
    assert r_disc_unauth.status_code == 401

    # Verification de fetch_gateway_qr (qr_ready) et disconnect_gateway (POST /logout)
    def qr_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-API-Key") == "test-secret-key-123456"
        if request.url.path == "/logout":
            return httpx.Response(200, json={"ok": True, "status": "connecting"})
        return httpx.Response(200, json={"ok": True, "status": "qr_ready", "qr_data_url": "data:image/png;base64,AAA"})

    qr_res = wo.fetch_gateway_qr(client=_make_mock_client(qr_handler))
    assert qr_res["qr_ready"] is True
    assert qr_res["qr_data_url"].startswith("data:image/png;base64,")
    assert "test-secret-key-123456" not in str(qr_res)
    disc_res = wo.disconnect_gateway(client=_make_mock_client(qr_handler))
    assert disc_res["ok"] is True

    # Verification des 6 triggers SQLite financiers intacts
    with database.db_session() as conn:
        trgs = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        }
    expected_finance_triggers = {
        "trg_finance_ledger_no_update",
        "trg_finance_ledger_no_delete",
        "trg_finance_dues_events_no_update",
        "trg_finance_dues_events_no_delete",
        "trg_finance_audit_log_no_update",
        "trg_finance_audit_log_no_delete",
    }
    assert expected_finance_triggers.issubset(trgs)


def test_dues_reminders_queue_filter_and_daily_dedup(isolated_env):
    """Rappels cotisations : réservé trésorière + CSRF, ignore payés/dispensés, anti-doublon journalier."""
    import re
    import finance as fin

    system_actor = fin.make_actor(0, "admin", "Admin Test", "admin")
    with database.db_session() as conn:
        t_uid = fin.create_finance_user(
            conn,
            username="treso_test",
            full_name="Reinatou Test",
            role="tresoriere",
            password="SuperSecretPassword2026!",
            actor=system_actor,
        )
        fin.create_finance_user(
            conn,
            username="lect_test",
            full_name="Lecture Test",
            role="lecture",
            password="SuperSecretPassword2026!",
            actor=system_actor,
        )
        t_actor = fin.make_actor(t_uid, "treso_test", "Reinatou Test", "tresoriere")
        year_id = fin.create_finance_year(
            conn,
            label="2026-2027",
            start_date="2026-09-01",
            end_date="2027-08-31",
            opening_balance_cents=0,
            default_dues_etudiant_cents=10000,  # 100 DH
            actor=t_actor,
        )
        m_unpaid, _ = _create_member(conn, "Oumarou NonPaye", "+212611000001")
        m_partial, _ = _create_member(conn, "Fatima Partiel", "+212611000002")
        m_paid, _ = _create_member(conn, "Moussa Paye", "+212611000003")
        m_exempt, _ = _create_member(conn, "Aicha Dispense", "+212611000004")

        fin.record_dues_payment(
            conn,
            year_id=year_id,
            member_id=m_partial,
            amount_cents=4000,  # 40 DH payés -> reste 60 DH
            payment_method="especes",
            entry_date="2026-10-10",
            actor=t_actor,
        )
        fin.record_dues_payment(
            conn,
            year_id=year_id,
            member_id=m_paid,
            amount_cents=10000,  # 100 DH -> Payé
            payment_method="especes",
            entry_date="2026-10-11",
            actor=t_actor,
        )
        fin.record_dues_exemption(
            conn,
            year_id=year_id,
            member_id=m_exempt,
            reason="Cas social validé",
            actor=t_actor,
        )

    def _extract_csrf(html: str) -> str:
        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
        assert m, "CSRF token introuvable"
        return m.group(1)

    # 1) Rôle lecture bloqué (403)
    c_lect = TestClient(main.app)
    r_login_l = c_lect.get("/tresorerie/login")
    csrf_l = _extract_csrf(r_login_l.text)
    resp_l = c_lect.post(
        "/tresorerie/login",
        data={"csrf_token": csrf_l, "username": "lect_test", "password": "SuperSecretPassword2026!"},
        follow_redirects=False,
    )
    assert resp_l.status_code == 303
    r_forbid = c_lect.post(
        "/tresorerie/cotisations/remind",
        data={"csrf_token": csrf_l, "year_id": str(year_id), "member_ids": [str(m_unpaid)]},
        follow_redirects=False,
    )
    assert r_forbid.status_code == 403

    # 2) Connexion trésorière
    c_treso = TestClient(main.app)
    r_login_t = c_treso.get("/tresorerie/login")
    csrf_t = _extract_csrf(r_login_t.text)
    resp_t = c_treso.post(
        "/tresorerie/login",
        data={"csrf_token": csrf_t, "username": "treso_test", "password": "SuperSecretPassword2026!"},
        follow_redirects=False,
    )
    assert resp_t.status_code == 303

    # Vérifie que la page /tresorerie/cotisations affiche les cases uniquement pour non-payé & partiel
    r_page = c_treso.get(f"/tresorerie/cotisations?year_id={year_id}")
    assert r_page.status_code == 200
    csrf_post = _extract_csrf(r_page.text)
    assert f'value="{m_unpaid}"' in r_page.text
    assert f'value="{m_partial}"' in r_page.text
    assert 'class="fin-check-input fin-remind-cb"' in r_page.text
    # Mauvais CSRF refusé (403)
    assert c_treso.post(
        "/tresorerie/cotisations/remind",
        data={"csrf_token": "invalid-csrf", "year_id": str(year_id), "member_ids": [str(m_unpaid)]},
        follow_redirects=False,
    ).status_code == 403

    # 3) Soumission de TOUS les 4 IDs : seuls m_unpaid et m_partial doivent être mis en file
    r_send = c_treso.post(
        "/tresorerie/cotisations/remind",
        data={
            "csrf_token": csrf_post,
            "year_id": str(year_id),
            "member_ids": [str(m_unpaid), str(m_partial), str(m_paid), str(m_exempt)],
            "custom_note": "Avant le 30 décembre",
        },
        follow_redirects=False,
    )
    assert r_send.status_code == 303

    with database.db_session() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM whatsapp_outbox ORDER BY id ASC").fetchall()]
        assert len(rows) == 2
        by_member = {int(r["member_id"]): r for r in rows}
        assert set(by_member.keys()) == {m_unpaid, m_partial}
        assert "100 DH" in by_member[m_unpaid]["message"]
        assert "Avant le 30 décembre" in by_member[m_unpaid]["message"]
        assert "60 DH" in by_member[m_partial]["message"]
        assert "40 DH" in by_member[m_partial]["message"]

    # 4) Anti-doublon même jour : renvoyer les mêmes IDs ne crée aucune nouvelle ligne
    r_dup = c_treso.post(
        "/tresorerie/cotisations/remind",
        data={
            "csrf_token": csrf_post,
            "year_id": str(year_id),
            "member_ids": [str(m_unpaid), str(m_partial)],
        },
        follow_redirects=False,
    )
    assert r_dup.status_code == 303
    with database.db_session() as conn:
        assert conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0] == 2

        # 5) Si un rappel du jour est en échec (failed), le recocher le remet proprement en pending
        conn.execute("UPDATE whatsapp_outbox SET status = 'failed', attempts = 3 WHERE member_id = ?", (m_unpaid,))

    r_retry = c_treso.post(
        "/tresorerie/cotisations/remind",
        data={
            "csrf_token": csrf_post,
            "year_id": str(year_id),
            "member_ids": [str(m_unpaid)],
        },
        follow_redirects=False,
    )
    assert r_retry.status_code == 303
    with database.db_session() as conn:
        st = conn.execute("SELECT status, attempts FROM whatsapp_outbox WHERE member_id = ?", (m_unpaid,)).fetchone()
        assert st["status"] == "pending"
        assert st["attempts"] == 0

    # Badge « Rappel en attente » bien visible sur la page cotisations
    r_after = c_treso.get(f"/tresorerie/cotisations?year_id={year_id}")
    assert "Rappel en attente" in r_after.text
