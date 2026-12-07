"""Campañas con Gmail: conexión OAuth, lanzamiento, ritmo de envío, hilo, respuestas, rebotes,
aperturas, clics y bajas. Google y Gmail se simulan con un transporte HTTP falso."""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Iterator
from datetime import timedelta
from email import message_from_bytes
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from orkesta.campaigns import service as svc
from orkesta.research import fetch
from tests.conftest import register


class FakeGoogle:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.threads: dict[str, list[dict[str, Any]]] = {}

    def route(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            form = parse_qs(request.content.decode())
            if form.get("grant_type") == ["refresh_token"]:
                return httpx.Response(200, json={"access_token": "at-2", "expires_in": 3600})
            id_token = jwt.encode(
                {"email": "ana@lacteos.co", "email_verified": True, "name": "Ana López"},
                "x" * 32, algorithm="HS256",
            )  # fmt: skip
            return httpx.Response(200, json={
                "access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600,
                "scope": "openid email https://www.googleapis.com/auth/gmail.send "
                         "https://www.googleapis.com/auth/gmail.readonly",
                "id_token": id_token,
            })  # fmt: skip
        if url.endswith("/messages/send"):
            body = json.loads(request.content)
            raw = message_from_bytes(base64.urlsafe_b64decode(body["raw"]))
            n = len(self.sent) + 1
            thread = body.get("threadId") or f"th-{n}"
            self.sent.append({"msg": raw, "thread": body.get("threadId"), "id": f"m-{n}"})
            self.threads.setdefault(thread, []).append(
                {
                    "labelIds": ["SENT"],
                    "payload": {"headers": [{"name": "From", "value": "ana@lacteos.co"}]},
                }
            )
            return httpx.Response(200, json={"id": f"m-{n}", "threadId": thread})
        if "/messages/m-" in url:
            gid = url.split("/messages/")[1].split("?")[0]
            return httpx.Response(200, json={"payload": {"headers": [
                {"name": "Message-ID", "value": f"<{gid}@mail.gmail.com>"}]}})  # fmt: skip
        if "/threads/" in url:
            tid = url.split("/threads/")[1].split("?")[0]
            return httpx.Response(200, json={"messages": self.threads.get(tid, [])})
        return httpx.Response(404)

    def reply(self, thread: str, sender: str, subject: str = "Re: hola", snippet: str = "") -> None:
        self.threads[thread].append({"snippet": snippet, "payload": {"headers": [
            {"name": "From", "value": sender}, {"name": "Subject", "value": subject}]}})  # fmt: skip


@pytest.fixture()
def google(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGoogle]:
    from orkesta.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "google_client_id", "cliente")
    monkeypatch.setattr(settings, "google_client_secret", "secreto")
    monkeypatch.setattr(settings, "public_base_url", "https://orkesta.test")
    monkeypatch.setattr(svc, "_in_window", lambda _settings: True)
    fake = FakeGoogle()
    fetch.TRANSPORT = httpx.MockTransport(fake.route)
    yield fake
    fetch.TRANSPORT = None


def _connect(client: TestClient) -> dict[str, Any]:
    start = client.get("/api/mail/google/start", follow_redirects=False)
    assert start.status_code == 303 and "accounts.google.com" in start.headers["location"]
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    # Sin la cookie del navegador que inició el flujo, el estado no sirve.
    bad = TestClient(client.app).get(
        "/api/mail/google/callback", params={"code": "c", "state": state}, follow_redirects=False
    )
    assert bad.headers["location"].endswith("gmail=error")
    done = client.get(
        "/api/mail/google/callback", params={"code": "c", "state": state}, follow_redirects=False
    )
    assert done.headers["location"].endswith("gmail=conectado"), done.headers["location"]
    boxes = client.get("/api/mailboxes").json()
    assert boxes["enabled"] and len(boxes["items"]) == 1
    return dict(boxes["items"][0])


def _contacts(client: TestClient) -> list[str]:
    ids = []
    for first, last, email in [
        ("Laura", "Gómez", "laura@bancoandino.co"),
        ("Pedro", "Ruiz", "pedro@bancoandino.co"),
        ("Sofía", "Mena", "sofia@bancoandino.co"),
    ]:
        r = client.post("/api/contacts", json={"first_name": first, "last_name": last,
                        "company": "Banco Andino", "email": email})  # fmt: skip
        ids.append(r.json()["id"])
    client.post("/api/contacts", json={"first_name": "Sin", "last_name": "Correo",
                "company": "Banco Andino"})  # fmt: skip
    return ids


def _flush(factory: sessionmaker[Session], times: int = 1) -> int:
    return sum(svc.tick(factory) for _ in range(times))


def _rewind(database: tuple[str, str]) -> None:
    """Simula que pasó el tiempo: la pausa del buzón y la última revisión del hilo."""
    with psycopg.connect(database[0], autocommit=True) as conn:
        conn.execute("UPDATE orkesta.mailboxes SET next_send_after = NULL")
        conn.execute("UPDATE orkesta.campaign_recipients SET checked_at = NULL")


def test_full_campaign_flow(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch, database: tuple[str, str],
) -> None:  # fmt: skip
    register(client, "ana@lacteos.co")
    mailbox = _connect(client)
    client.patch(f"/api/mailboxes/{mailbox['id']}", json={"signature": "Ana · Lácteos"})
    _contacts(client)
    client.post("/api/suppressions", json={"email": "sofia@bancoandino.co"})

    campaign = client.post("/api/campaigns", json={"name": "Bancos Q4"}).json()
    assert campaign["mailbox"]["email"] == "ana@lacteos.co" and campaign["steps_count"] == 3
    preview_audience = client.post(
        "/api/campaigns/audience", json={"audience": {"filters": {"q": "banco andino"}}}
    ).json()
    assert preview_audience["eligible"] == 2
    assert preview_audience["no_email"] == 1 and preview_audience["suppressed"] == 1

    bad = client.patch(f"/api/campaigns/{campaign['id']}", json={"steps": [
        {"subject": "Hola {{nombr}}", "body": "Un mensaje suficientemente largo", "delay_days": 0}
    ]})  # fmt: skip
    assert bad.status_code == 200
    assert "nombr" in client.post(f"/api/campaigns/{campaign['id']}/launch").json()["detail"]

    client.patch(f"/api/campaigns/{campaign['id']}", json={"settings": {"first_plain": False},
        "steps": [
            {"subject": "{{nombre}}, idea para {{empresa}}", "delay_days": 0,
             "body": "Hola {{nombre}}, mira https://lacteos.co/demo y me cuentas."},
            {"subject": "", "delay_days": 0, "body": "¿Pudiste verlo, {{nombre}}?"},
        ],
        "audience": {"filters": {"q": "banco andino"}},
    })  # fmt: skip
    preview = client.post(f"/api/campaigns/{campaign['id']}/preview", json={"step": 1}).json()
    assert preview["subject"].startswith("Re: ") and preview["threaded"]
    # Vista previa en vivo: lo que se está escribiendo, sin guardar (incluso un paso nuevo).
    live = client.post(f"/api/campaigns/{campaign['id']}/preview", json={
        "step": 2, "first_subject": "Propuesta para {{empresa}}",
        "draft": {"subject": "", "body": "<p>Último intento, {{nombre}}</p>", "delay_days": 3},
    }).json()  # fmt: skip
    assert live["subject"].startswith("Re: Propuesta para ") and "Último intento" in live["html"]
    assert "{{" not in live["html"]

    launched = client.post(f"/api/campaigns/{campaign['id']}/launch")
    assert launched.status_code == 200, launched.text
    assert launched.json()["stats"]["recipients"] == 2

    # Ritmo humano: un correo por buzón por vuelta, con pausa entre envíos.
    assert _flush(session_factory) == 1
    assert _flush(session_factory) == 0
    monkeypatch.setattr(svc, "_gap", lambda *a: timedelta(0))
    _rewind(database)
    assert _flush(session_factory, 3) == 3  # segundo destinatario + los dos seguimientos
    assert len(google.sent) == 4

    first = google.sent[0]["msg"]
    assert first["Subject"].endswith("idea para Banco Andino")
    assert first["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    html = (
        next(p for p in first.walk() if p.get_content_type() == "text/html")
        .get_payload(decode=True)
        .decode()
    )
    assert "https://orkesta.test/t/o/" in html and "https://orkesta.test/t/c/" in html
    text = (
        next(p for p in first.walk() if p.get_content_type() == "text/plain")
        .get_payload(decode=True)
        .decode()
    )
    assert "Ana · Lácteos" in text

    follow = next(s for s in google.sent if s["thread"])
    assert follow["msg"]["Subject"].startswith("Re: ")
    assert follow["msg"]["In-Reply-To"].endswith("@mail.gmail.com>")

    # Apertura, clic y estadística.
    monkeypatch.setattr(svc, "PREFETCH", timedelta(0))
    token = html.split("/t/o/")[1].split(".gif")[0]
    assert client.get(f"/t/o/{token}.gif").headers["content-type"] == "image/gif"
    link = html.split('href="')[1].split('"')[0].replace("&amp;", "&")
    path = urlsplit(link)
    r = client.get(f"{path.path}?{path.query}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://lacteos.co/demo"
    tampered = client.get(
        f"{path.path}?{path.query}".replace("demo", "malo"), follow_redirects=False
    )
    assert tampered.status_code == 404

    # Respuesta del cliente → se detecta en el hilo.
    thread = google.sent[0]["id"].replace("m-", "th-")
    google.reply(thread, "Laura <laura@bancoandino.co>",
                 snippet="Estoy fuera de la oficina hasta el lunes.")  # fmt: skip
    _rewind(database)
    _flush(session_factory)
    # Un «fuera de oficina» escrito a mano no detiene la secuencia.
    assert client.get(f"/api/campaigns/{campaign['id']}").json()["stats"]["replied"] == 0
    google.reply(thread, "Laura <laura@bancoandino.co>",
                 snippet="Hola, me interesa. ¿Agendamos una llamada el jueves?")  # fmt: skip
    _rewind(database)
    _flush(session_factory)
    stats = client.get(f"/api/campaigns/{campaign['id']}").json()["stats"]
    assert stats["opened"] == 1 and stats["clicked"] == 1 and stats["replied"] == 1
    assert stats["emails_sent"] == 4
    recipients = client.get(f"/api/campaigns/{campaign['id']}/recipients").json()["items"]
    replied = next(r for r in recipients if r["status"] == "replied")
    timeline = client.get("/api/crm/timeline", params={"contacto": replied["contact_id"]}).json()
    assert any("Respondió a la campaña" in a["body"] for a in timeline)
    assert any(a["type"] == "task" for a in timeline)
    # Clasificada sola: quiere reunión → oportunidad en el CRM con su tarea.
    assert replied["reply_category"] == "reunion" and replied["deal_id"]
    assert stats["replies"]["reunion"] == 1 and stats["replies"]["deals"] == 1
    deals = client.get("/api/crm/deals", params={"contacto": replied["contact_id"]}).json()
    assert len(deals["deals"]) == 1
    assert any(a["type"] == "task" and "reunión" in a["body"] for a in timeline)
    # Corregir la clasificación no duplica la oportunidad.
    fix = client.post(f"/api/campaigns/{campaign['id']}/recipients/{replied['id']}/category",
                      json={"category": "interesado"})  # fmt: skip
    assert fix.json()["deal_id"] == replied["deal_id"]
    # Atribución: la oportunidad nació de esta campaña.
    credited = client.get("/api/crm/attribution").json()["campaigns"]
    assert credited[0]["campaign_id"] == campaign["id"] and credited[0]["deals"] == 1

    # Baja con un clic desde el correo.
    other = next(s for s in google.sent if s["id"] == "m-2")["msg"]
    unsub = other["List-Unsubscribe"].split("<")[1].split(">")[0]
    assert "baja" in client.post(urlsplit(unsub).path).text
    supp = {s["email"]: s["reason"] for s in client.get("/api/suppressions").json()}
    to = other["To"].split("<")[-1].rstrip(">")
    assert supp.get(to) == "unsubscribed"

    # Otra empresa no ve nada de esta.
    register(client, "otro@otra.co", company="Otra Empresa")
    assert client.get(f"/api/campaigns/{campaign['id']}").status_code == 404
    assert client.get("/api/mailboxes").json()["items"] == []


def test_bounce_suppresses_and_marks_invalid(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
    database: tuple[str, str],
) -> None:  # fmt: skip
    register(client, "ana@lacteos.co")
    _connect(client)
    ids = _contacts(client)
    campaign = client.post("/api/campaigns", json={"name": "Una"}).json()
    client.patch(f"/api/campaigns/{campaign['id']}", json={
        "steps": [{"subject": "Hola", "body": "Mensaje de prueba largo", "delay_days": 0},
                  {"subject": "", "body": "Seguimiento de prueba", "delay_days": 2}],
        "audience": {"contact_ids": [ids[0]]},
    })  # fmt: skip
    assert client.post(f"/api/campaigns/{campaign['id']}/launch").status_code == 200
    assert _flush(session_factory) == 1
    google.reply("th-1", "Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
                 "Delivery Status Notification (Failure)",
                 "No se ha encontrado la dirección Tu mensaje no se ha entregado")  # fmt: skip
    _rewind(database)
    _flush(session_factory)
    contact = client.get(f"/api/contacts/{ids[0]}").json()
    assert contact["email_status"] == "invalido"
    stats = client.get(f"/api/campaigns/{campaign['id']}").json()
    assert stats["stats"]["bounced"] == 1 and stats["status"] == "completed"
    # Una campaña nueva ya no le escribe.
    again = client.post("/api/campaigns/audience", json={"audience": {"contact_ids": [ids[0]]}})
    assert again.json()["eligible"] == 0


def test_pause_and_disabled_gmail(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    register(client, "ana@lacteos.co")
    start = client.get("/api/mail/google/start", follow_redirects=False)
    assert start.headers["location"].endswith("gmail=pendiente")
    campaign = client.post("/api/campaigns", json={"name": "Sin buzón"}).json()
    r = client.post(f"/api/campaigns/{campaign['id']}/launch")
    assert r.status_code == 400 and "buzón" in r.json()["detail"]
    assert client.post(f"/api/campaigns/{campaign['id']}/pause").status_code == 409


def test_next_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    # Domingo 1 nov 2026, 9:54 en Bogotá → el lunes a las 8:00.
    monkeypatch.setattr(svc, "now", lambda: datetime(2026, 11, 1, 14, 54, tzinfo=UTC))
    nxt = svc.next_window(dict(svc.DEFAULT_SETTINGS))
    assert nxt is not None and nxt.isoweekday() == 1 and nxt.hour == 8
    assert svc.next_window({**svc.DEFAULT_SETTINGS, "days": [7]}) is None


def test_gmail_403_explained() -> None:
    from orkesta.campaigns import gmail

    def route(_: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"code": 403, "message": "Gmail API has not "
                              "been used in project 1 before or it is disabled.",
                              "errors": [{"reason": "accessNotConfigured"}]}})  # fmt: skip

    fetch.TRANSPORT = httpx.MockTransport(route)
    try:
        with pytest.raises(gmail.GmailError, match="no está habilitada"):
            gmail.send("t", b"raw")
    finally:
        fetch.TRANSPORT = None


def test_rich_html_body_signature_and_images(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
) -> None:  # fmt: skip
    register(client, "ana@lacteos.co")
    mailbox = _connect(client)
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    up = client.post("/api/email-assets", files={"file": ("banner.png", png, "image/png")})
    assert up.status_code == 201, up.text
    url = up.json()["url"]
    # Relativa: no depende del dominio del servidor (al cambiar de servidor siguen cargando).
    assert url.startswith("/t/i/") and url.endswith(".png")
    assert client.get(urlsplit(url).path).content == png
    bad = client.post("/api/email-assets", files={"file": ("x.png", b"<svg/>", "image/png")})
    assert bad.status_code == 400

    client.patch(f"/api/mailboxes/{mailbox['id']}", json={
        "signature": '<p><b>Jennifer Schmidt</b><br>Strategic Business Development</p>'
                     f'<img src="{url}" width="120"><script>alert(1)</script>'
    })  # fmt: skip
    ids = _contacts(client)
    campaign = client.post("/api/campaigns", json={"name": "Rica"}).json()
    client.patch(f"/api/campaigns/{campaign['id']}", json={"settings": {"first_plain": False},
        "steps": [{"subject": "Hola {{nombre}}", "delay_days": 0,
                   "body": "<p>Hola <strong>{{nombre}}</strong>,</p><ul><li>Miami</li></ul>"
                           f'<p><img src="{url}"></p>'
                           '<p><a href="https://cal.com/jenn">Agendar llamada</a></p>'
                           '<p onclick="x()">Fin</p>'}],
        "audience": {"contact_ids": [ids[0]]},
    })  # fmt: skip
    stored = client.get(f"/api/campaigns/{campaign['id']}").json()["steps"][0]["body"]
    assert "onclick" not in stored and "<strong>" in stored
    preview = client.post(f"/api/campaigns/{campaign['id']}/preview", json={"step": 0}).json()
    assert "<strong>Laura</strong>" in preview["html"] and "script" not in preview["html"]
    assert "Agendar llamada (https://cal.com/jenn)" in preview["body"]

    assert client.post(f"/api/campaigns/{campaign['id']}/launch").status_code == 200
    assert _flush(session_factory) == 1
    msg = google.sent[0]["msg"]
    html = (
        next(p for p in msg.walk() if p.get_content_type() == "text/html")
        .get_payload(decode=True)
        .decode()
    )
    text = (
        next(p for p in msg.walk() if p.get_content_type() == "text/plain")
        .get_payload(decode=True)
        .decode()
    )
    # En el correo enviado la imagen lleva la dirección pública completa.
    assert f'src="https://orkesta.test{url}"' in html and f'src="{url}"' not in html
    assert "<li>Miami</li>" in html and "Strategic Business Development" in html
    assert "https://orkesta.test/t/c/" in html and "cal.com" not in html.split("t/c/")[0][-20:]
    assert "max-width:100%" in html and "alert(1)" not in html
    assert "• Miami" in text and "Jennifer Schmidt" in text


def test_gap_fits_daily_limit_in_window() -> None:
    settings = {"start_hour": 8, "end_hour": 17}
    fast = [svc._gap(settings, 1500).total_seconds() for _ in range(200)]
    assert min(fast) >= 12 and max(fast) <= 31  # ~1.500 correos en 9 horas
    slow = [svc._gap(settings, 80).total_seconds() for _ in range(200)]
    assert min(slow) >= 70  # buzones pequeños: ritmo humano


def test_estimated_email_that_bounces_teaches_and_proposes_next_format(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
    database: tuple[str, str],
) -> None:  # fmt: skip
    from orkesta.research import memory

    register(client, "ana@lacteos.co")
    _connect(client)
    r = client.post("/api/contacts", json={"first_name": "Laura", "last_name": "Gómez",
                                           "company": "Banco Andino",
                                           "email": "laura.gomez@bancoandino.co"})  # fmt: skip
    cid = r.json()["id"]
    with psycopg.connect(database[0], autocommit=True) as conn:
        conn.execute("UPDATE orkesta.contacts SET email_status = 'estimado' WHERE id = %s", (cid,))
    campaign = client.post("/api/campaigns", json={"name": "Una"}).json()
    client.patch(f"/api/campaigns/{campaign['id']}", json={
        "steps": [{"subject": "Hola", "body": "Mensaje de prueba largo", "delay_days": 0}],
        "audience": {"contact_ids": [cid], "include_estimated": True},
    })  # fmt: skip
    assert client.post(f"/api/campaigns/{campaign['id']}/launch").status_code == 200
    assert _flush(session_factory) == 1
    google.reply("th-1", "Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
                 "Delivery Status Notification (Failure)",
                 "No se ha encontrado la dirección Tu mensaje no se ha entregado")  # fmt: skip
    _rewind(database)
    _flush(session_factory)

    contact = client.get(f"/api/contacts/{cid}").json()
    # El formato nombre.apellido quedó descartado en ese dominio: se propone el siguiente.
    assert contact["email"] == "lgomez@bancoandino.co" and contact["email_status"] == "estimado"
    chain, bounced = memory.candidates(session_factory, "bancoandino.co", "first.last")
    assert "first.last" not in chain and chain[0] == "flast"
    assert memory.address_hash("laura.gomez@bancoandino.co") in bounced
    supp = {s["email"] for s in client.get("/api/suppressions").json()}
    assert "laura.gomez@bancoandino.co" in supp
    detail = client.get(f"/api/campaigns/{campaign['id']}").json()
    assert detail["learning"]["reproposed"] == 1
    retry = client.post(f"/api/campaigns/{campaign['id']}/retry-bounced").json()
    assert retry["status"] == "draft" and retry["name"].endswith("reintento")
    again = client.post(f"/api/campaigns/{campaign['id']}/retry-bounced").json()
    assert again["id"] == retry["id"]  # no se duplican los borradores de reintento
    assert client.get(f"/api/campaigns/{retry['id']}").json()["audience"]["contact_ids"] == [cid]


def test_blocked_is_not_a_bounce_and_old_bounces_are_repaired(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
    database: tuple[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setattr(svc, "_gap", lambda *a: timedelta(0))
    from orkesta.campaigns.gmail import classify_bounce
    from orkesta.research import memory

    assert classify_bounce("El mensaje se ha bloqueado Tu mensaje para x@banco.co") == "blocked"
    assert classify_bounce("Address not found Your message wasn't delivered") == "bounced"
    assert classify_bounce("Delivery incomplete, will retry") == ""

    register(client, "ana@lacteos.co")
    _connect(client)
    ids = _contacts(client)
    campaign = client.post("/api/campaigns", json={"name": "Bancos"}).json()
    client.patch(f"/api/campaigns/{campaign['id']}", json={
        "steps": [{"subject": "Hola", "body": "Mensaje de prueba largo", "delay_days": 0}],
        "audience": {"contact_ids": ids[:2]},
    })  # fmt: skip
    client.post(f"/api/campaigns/{campaign['id']}/launch")
    _flush(session_factory, 3)
    assert {"th-1", "th-2"} <= set(google.threads)
    with psycopg.connect(database[0], autocommit=True) as conn:
        threads = dict(conn.execute("SELECT email, thread_id FROM orkesta.campaign_recipients"))
    laura_th, pedro_th = threads["laura@bancoandino.co"], threads["pedro@bancoandino.co"]
    blocked = "El mensaje se ha bloqueado Tu mensaje para laura@bancoandino.co se ha bloqueado"
    google.reply(laura_th, "Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
                 "Delivery Status Notification (Failure)", blocked)  # fmt: skip
    # Simula un rebote registrado con la versión anterior (sin distinción) para el segundo.
    with session_factory.begin() as s:
        memory.feedback(s, "pedro@bancoandino.co", "first", "bounced")
    with psycopg.connect(database[0]) as conn, conn.transaction():  # todo junto: sin carreras
        tid = conn.execute("SELECT tenant_id FROM orkesta.campaigns").fetchone()[0]
        conn.execute("INSERT INTO orkesta.suppressions (id, tenant_id, email, reason) VALUES "
                     "(gen_random_uuid(), %s, 'pedro@bancoandino.co', 'bounced')", (tid,))  # fmt: skip
        conn.execute("UPDATE orkesta.campaign_recipients SET status = 'bounced', error = NULL "
                     "WHERE thread_id = %s", (pedro_th,))  # fmt: skip
    google.reply(pedro_th, "Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
                 "Delivery Status Notification (Failure)", blocked.replace("laura", "pedro"))  # fmt: skip
    _rewind(database)
    _flush(session_factory)

    detail = client.get(f"/api/campaigns/{campaign['id']}").json()
    assert detail["stats"]["blocked"] == 2 and detail["stats"]["bounced"] == 0
    contacts = {c["email"]: c for c in (client.get(f"/api/contacts/{i}").json() for i in ids[:2])}
    assert all(c["email_status"] != "invalido" for c in contacts.values())
    assert client.get("/api/suppressions").json() == []  # el bloqueo no es una dirección inválida
    chain, bounced = memory.candidates(session_factory, "bancoandino.co", "first")
    assert "first" in chain and not bounced  # lo aprendido por error se deshizo


def test_campaign_auto_pauses_with_high_failure_rate(
    client: TestClient, session_factory: sessionmaker[Session], database: tuple[str, str],
) -> None:  # fmt: skip
    register(client, "ana@lacteos.co")
    client.post("/api/campaigns", json={"name": "Masiva"})
    with psycopg.connect(database[0], autocommit=True) as conn:
        conn.execute("UPDATE orkesta.campaigns SET status = 'active'")
        tid, cid = conn.execute("SELECT tenant_id, id FROM orkesta.campaigns").fetchone()
        for i in range(25):
            contact = conn.execute(
                "INSERT INTO orkesta.contacts (id, tenant_id, dedup_key, first_name, last_name, "
                "full_name, email, status, source, search_text) VALUES (gen_random_uuid(), %s, "
                "%s, 'A', 'B', 'A B', %s, 'nuevo', 'manual', '') RETURNING id",
                (tid, f"k{i}", f"p{i}@x.co"),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO orkesta.campaign_recipients (id, tenant_id, campaign_id, contact_id, "
                "email, status, step, sent_count, open_count, click_count) VALUES (gen_random_uuid(), %s, %s, %s, %s, %s, 1, 1, 0, 0)",
                (tid, cid, contact, f"p{i}@x.co", "blocked" if i < 6 else "completed"),
            )
    from orkesta.campaigns.models import Campaign, Mailbox
    from orkesta.core.db import set_context

    with session_factory.begin() as s:
        set_context(s, tenant_id=tid)
        c = s.get(Campaign, cid)
        assert c is not None
        svc._guard(s, c, Mailbox(user_id=None, email="a@b.co"))
        assert c.status == "paused" and c.settings["auto_paused_at"]
        assert c.settings["guard_base"] == {"contacted": 25, "failed": 6, "bounced": 0}
        # Reanudada, sigue protegida: no se vuelve a pausar por lo ya medido...
        c.status = "active"
        svc._guard(s, c, Mailbox(user_id=None, email="a@b.co"))
        assert c.status == "active"
        # ...pero sí si lo nuevo vuelve a rebotar demasiado.
        c.settings = {**c.settings, "guard_base": {"contacted": 5, "failed": 0}}
        svc._guard(s, c, Mailbox(user_id=None, email="a@b.co"))
        assert c.status == "paused"


def test_bounces_pause_campaign_and_rest_the_mailbox(
    client: TestClient, session_factory: sessionmaker[Session], database: tuple[str, str]
) -> None:
    """Direcciones inexistentes: la campaña se pausa con 8 % (antes del 15 % general) y el buzón
    que hoy rebota demasiado descansa hasta mañana en todas sus campañas."""
    import secrets as _secrets

    from orkesta.campaigns.models import Campaign, Mailbox, Message, Recipient
    from orkesta.core.db import set_context
    from orkesta.data.models import Contact

    register(client, "ana@lacteos.co")
    cid = client.post("/api/campaigns", json={"name": "Lista dudosa"}).json()["id"]
    with psycopg.connect(database[0], autocommit=True) as conn:
        tid = conn.execute("SELECT tenant_id FROM orkesta.campaigns").fetchone()[0]
    with session_factory.begin() as s:
        set_context(s, tenant_id=tid)
        c = s.get(Campaign, uuid.UUID(cid))
        assert c is not None
        c.status = "active"
        mb = Mailbox(tenant_id=tid, email="ana@lacteos.co", refresh_token="x", daily_limit=100)
        s.add(mb)
        s.flush()
        for i in range(40):
            contact = Contact(tenant_id=tid, dedup_key=f"b{i}", first_name="A", last_name="B",
                              full_name="A B", email=f"p{i}@x.co", status="nuevo",
                              source="manual", search_text="")  # fmt: skip
            s.add(contact)
            s.flush()
            r = Recipient(tenant_id=tid, campaign_id=c.id, contact_id=contact.id, email=contact.email,
                          status="bounced" if i < 4 else "completed", step=1, sent_count=1)  # fmt: skip
            s.add(r)
            s.flush()
            s.add(Message(tenant_id=tid, campaign_id=c.id, recipient_id=r.id, mailbox_id=mb.id,
                          step=0, subject="Hola", token=_secrets.token_urlsafe(24)))  # fmt: skip
        s.flush()
        # 4 de 40 (10 %) no existen: bajo el 15 % general, pero se pausa por correos inexistentes.
        svc._guard(s, c, mb)
        assert c.status == "paused"
        # 4 rebotes hoy no alcanzan el freno del buzón (mínimo 5)...
        assert svc._brake(s, mb, svc._tz("America/Bogota")) is False
        r5 = s.scalars(select(Recipient).where(Recipient.status == "completed")).first()
        assert r5 is not None
        r5.status = "bounced"
        s.flush()
        # ...con 5 de 40 (12,5 %) el buzón descansa hasta mañana.
        assert svc._brake(s, mb, svc._tz("America/Bogota")) is True
        assert mb.next_send_after is not None and mb.next_send_after > svc.now() + timedelta(
            hours=1
        )


def test_with_a_verifier_only_checked_addresses_get_the_first_email(
    client: TestClient, session_factory: sessionmaker[Session], database: tuple[str, str]
) -> None:
    """Con MillionVerifier conectado: el primer correo solo sale a direcciones comprobadas; las
    demás se verifican antes; la que no existe o no se pudo verificar no se envía. Los
    contactos que importó la persona salen igual, salvo que se compruebe que no existen."""
    from datetime import UTC, datetime

    from orkesta.campaigns.models import Campaign, Mailbox, Recipient
    from orkesta.core.db import set_context
    from orkesta.data.models import Contact
    from orkesta.validation.api_verifier import save_key
    from orkesta.validation.models import ValidationRun

    register(client, "ana@lacteos.co")
    cid = client.post("/api/campaigns", json={"name": "Solo comprobados"}).json()["id"]
    with psycopg.connect(database[0], autocommit=True) as conn:
        tid = conn.execute("SELECT tenant_id FROM orkesta.campaigns").fetchone()[0]
    with session_factory.begin() as s:
        set_context(s, tenant_id=tid)
        save_key(s, "clave-de-prueba")
        c = s.get(Campaign, uuid.UUID(cid))
        assert c is not None
        c.status = "active"
        mb = Mailbox(tenant_id=tid, email="ana@lacteos.co", refresh_token="x", daily_limit=100)
        s.add(mb)
        s.flush()
        made = {}
        for name, status, source in (
            ("ok", "valido", "investigacion"),
            ("duda", "desconocido", "investigacion"),
            ("nunca", "sin_validar", "investigacion"),
            ("mio", "sin_validar", "importacion"),
            ("mio2", "sin_validar", "importacion"),
        ):
            contact = Contact(tenant_id=tid, dedup_key=name, first_name=name, last_name="B",
                              full_name=f"{name} B", email=f"{name}@x.co", status="nuevo",
                              email_status=status, source=source, search_text="")  # fmt: skip
            s.add(contact)
            s.flush()
            r = Recipient(tenant_id=tid, campaign_id=c.id, contact_id=contact.id,
                          email=contact.email, next_send_at=svc.now())  # fmt: skip
            s.add(r)
            s.flush()
            made[name] = (contact, r)
        assert svc.verifier_ready(s)
        # Solo el comprobado y los importados pueden recibir el primer correo.
        allowed = {made[k][1].id for k in ("ok", "mio", "mio2")}
        for _ in range(3):
            nxt = svc._next_recipient(s, c, mb, svc._tz("America/Bogota"))
            assert nxt is not None and nxt.id in allowed
            allowed.discard(nxt.id)
            nxt.status = "completed" if nxt.id == made["ok"][1].id else "pending"
            nxt.next_send_at = svc.now() + timedelta(days=1)
            s.flush()
        assert not allowed
        assert svc._next_recipient(s, c, mb, svc._tz("America/Bogota")) is None
        for k in ("mio", "mio2"):
            made[k][1].next_send_at = svc.now()
        # Los no comprobados se mandan a verificar una sola vez.
        svc._preverify(s, c)
        run = s.scalars(select(ValidationRun)).one()
        assert sorted(run.scope["ids"]) == sorted(
            str(made[k][0].id) for k in ("duda", "nunca", "mio", "mio2")
        )
        # Resultado: «duda» no existe, «nunca» quedó sin poder verificarse; de los importados,
        # uno no se pudo verificar (sale igual) y el otro no existe (no sale).
        run.status = "completed"
        later = datetime.now(UTC)
        for k, st in (("duda", "invalido"), ("nunca", "desconocido"), ("mio", "desconocido"),
                      ("mio2", "invalido")):  # fmt: skip
            made[k][0].email_status, made[k][0].email_checked_at = st, later
        s.flush()
        svc._preverify(s, c)
        assert made["duda"][1].status == "failed" and "no existe" in (made["duda"][1].error or "")
        assert made["nunca"][1].status == "failed" and "No se pudo verificar" in (
            made["nunca"][1].error or ""
        )
        assert made["mio"][1].status == "pending" and made["mio"][1].error is None
        assert made["mio2"][1].status == "failed"
        nxt = svc._next_recipient(s, c, mb, svc._tz("America/Bogota"))
        assert nxt is not None and nxt.id == made["mio"][1].id
        assert s.scalar(select(func.count()).select_from(ValidationRun)) == 1


def test_delete_draft_and_sent_campaigns(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session]
) -> None:
    register(client, "ana@lacteos.co")
    _connect(client)
    ids = _contacts(client)
    draft = client.post("/api/campaigns", json={"name": "Borrador"}).json()
    assert client.delete(f"/api/campaigns/{draft['id']}").json() == {"ok": True}
    sent = client.post("/api/campaigns", json={"name": "Enviada"}).json()
    client.patch(f"/api/campaigns/{sent['id']}", json={"audience": {"contact_ids": ids[:1]}})
    client.post(f"/api/campaigns/{sent['id']}/launch")
    _flush(session_factory)
    r = client.delete(f"/api/campaigns/{sent['id']}")
    assert r.status_code == 200, r.text
    assert client.get("/api/campaigns").json()["items"] == []
    assert client.get(f"/api/contacts/{ids[0]}").status_code == 200  # el contacto se conserva


def test_sending_domain_health(client: TestClient, google: FakeGoogle) -> None:
    from orkesta.campaigns import deliverability

    records = {
        "lacteos.co": ["v=spf1 include:_spf.google.com ~all", "google-site-verification=x"],
        "google._domainkey.lacteos.co": [],
        "_dmarc.lacteos.co": ["v=DMARC1; p=quarantine; rua=mailto:d@lacteos.co"],
    }
    deliverability.RESOLVER = lambda name: records.get(name, [])
    try:
        register(client, "ana@lacteos.co")
        box = _connect(client)
        health = client.get(f"/api/mailboxes/{box['id']}/health").json()
    finally:
        deliverability.RESOLVER = None
    status = {i["id"]: i["status"] for i in health["items"]}
    assert status == {"spf": "ok", "dkim": "bad", "dmarc": "ok"} and health["overall"] == "bad"


def test_warmup_domain_cap_and_corporate_mode(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
    database: tuple[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setattr(svc, "_gap", lambda *a: timedelta(0))
    register(client, "ana@lacteos.co")
    box = _connect(client)
    listed = client.get("/api/mailboxes").json()["items"][0]
    assert (
        listed["warmup"] is True and listed["effective_limit"] == 20 and listed["warmup_day"] == 1
    )
    ids = _contacts(client)
    campaign = client.post("/api/campaigns", json={"name": "Bancos"}).json()
    client.patch(f"/api/campaigns/{campaign['id']}", json={
        "steps": [{"subject": "Hola", "body": "Mensaje con <a href='https://x.co'>enlace</a>",
                   "delay_days": 0}],
        "settings": {"corporate_mode": True, "per_domain_daily": 2},
        "audience": {"contact_ids": ids},
    })  # fmt: skip
    detail = client.get(f"/api/campaigns/{campaign['id']}").json()
    assert (
        detail["settings"]["track_opens"] is False and detail["settings"]["track_clicks"] is False
    )
    client.post(f"/api/campaigns/{campaign['id']}/launch")
    _flush(session_factory, 5)
    # Tope por empresa: hoy salen 2 de los 3 contactos de bancoandino.co.
    assert len(google.sent) == 2
    msg = google.sent[0]["msg"]
    # Modo corporativo: sin píxel ni enlaces medidos, pero con HTML para que la firma llegue bien.
    assert any(p.get_content_type() == "text/html" for p in msg.walk())
    assert "/t/o/" not in msg.as_string() and "/t/c/" not in msg.as_string()
    client.patch(f"/api/mailboxes/{box['id']}", json={"warmup": False})
    assert client.get("/api/mailboxes").json()["items"][0]["effective_limit"] == 80


def test_prelaunch_quality(client: TestClient, database: tuple[str, str]) -> None:
    """Verificación previa: excluye empresas sin servidor de correo y, si se pide, los correos
    estimados con el formato común (sin evidencia)."""
    register(client, "ana@lacteos.co")
    ids = _contacts(client)
    client.post("/api/contacts", json={"first_name": "Rita", "last_name": "Paz",
                "company": "Fantasma", "email": "rita@sin-correo-sa.co"})  # fmt: skip
    with psycopg.connect(database[0], autocommit=True) as conn:
        conn.execute("UPDATE orkesta.contacts SET email_status = 'estimado' WHERE id = %s",
                     (ids[0],))  # fmt: skip
        conn.execute("UPDATE orkesta.data_points SET confidence = 30 WHERE contact_id = %s "
                     "AND field = 'email'", (ids[0],))  # fmt: skip
    everyone = client.post("/api/campaigns/audience", json={"audience": {}}).json()
    assert everyone["no_mail_domain"] == 1
    assert everyone["eligible"] == 3 and everyone["trusted"] == 2 and everyone["common"] == 1
    trusted = client.post(
        "/api/campaigns/audience", json={"audience": {"quality": "confiables"}}
    ).json()
    # «Solo los de mayor confianza»: únicamente correos verificados.
    assert trusted["eligible"] == 0 and trusted["excluded_common"] == 3
    with psycopg.connect(database[0], autocommit=True) as conn:
        conn.execute("UPDATE orkesta.contacts SET email_status = 'valido' WHERE id = ANY(%s)",
                     ([ids[1], ids[2]],))  # fmt: skip
    trusted = client.post(
        "/api/campaigns/audience", json={"audience": {"quality": "confiables"}}
    ).json()
    assert trusted["eligible"] == 2 and trusted["excluded_common"] == 1


def test_bounce_notices_from_other_servers() -> None:
    """Avisos de Microsoft 365 y otros servidores que dicen «no existe» con otras palabras."""
    from orkesta.campaigns.gmail import classify_bounce
    from orkesta.campaigns.service import _blocked_note

    assert classify_bounce("Undeliverable: Hola. Your message to x couldn't be delivered. "
                           "x wasn't found at banco.co.") == "bounced"  # fmt: skip
    assert classify_bounce("Message blocked 550 5.4.1 Recipient address rejected: "
                           "Access denied") == "bounced"  # fmt: skip
    assert classify_bounce("Mensaje bloqueado: spam detectado por la política") == "blocked"
    note = _blocked_note(["Mensaje bloqueado para ana@banco.co por la política"])
    assert "<correo>" in note and "ana@" not in note


def test_remote_prober(monkeypatch: pytest.MonkeyPatch) -> None:
    """El verificador remoto se usa por HTTPS con huella fijada; si no coincide, no se confía."""
    import hashlib
    import http.client

    from orkesta.validation.checks import RemoteProber, SmtpUnavailable

    cert = b"certificado-falso"
    calls: list[dict[str, Any]] = []

    class FakeSock:
        def getpeercert(self, binary_form: bool = False) -> bytes:
            return cert

    class FakeResponse:
        status = 200

        def read(self) -> bytes:
            return json.dumps({"results": {"a@x.co": [250, "OK"], "b@x.co": [550, "no"]}}).encode()

    class FakeConn:
        def __init__(self, host: str, port: int, **kw: Any) -> None:
            self.sock: FakeSock | None = None
            calls.append({"host": host, "port": port})

        def connect(self) -> None:
            self.sock = FakeSock()

        def request(self, method: str, path: str, body: str, headers: dict[str, str]) -> None:
            calls[-1].update(path=path, auth=headers["Authorization"], body=json.loads(body))

        def getresponse(self) -> FakeResponse:
            return FakeResponse()

        def close(self) -> None:
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", FakeConn)
    good = RemoteProber("https://10.0.0.5:8443", "tok", hashlib.sha256(cert).hexdigest())
    assert good.probe("mx.x.co", ["a@x.co", "b@x.co"]) == {"a@x.co": (250, "OK"),
                                                          "b@x.co": (550, "no")}  # fmt: skip
    assert calls[0]["host"] == "10.0.0.5" and calls[0]["auth"] == "Bearer tok"
    assert calls[0]["body"]["mx"] == "mx.x.co"
    bad = RemoteProber("https://10.0.0.5:8443", "tok", "00" * 32)
    with pytest.raises(SmtpUnavailable):
        bad.probe("mx.x.co", ["a@x.co"])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Hola Ana, me interesa. ¿Podemos agendar una llamada el martes a las 10?", "reunion"),
        ("Gracias, envíame más información y precios por favor", "mas_info"),
        ("No me interesa, gracias.", "no_interesado"),
        ("Ya trabajamos con otro proveedor.", "no_interesado"),
        ("Por favor elimíname de tu lista, no me escribas más", "baja"),
        (
            "No soy la persona indicada, te paso el contacto de Juan, encargado de compras",
            "referido",
        ),
        ("Ahora no es buen momento, escríbeme el próximo año", "no_ahora"),
        ("Estoy de vacaciones, regreso el 15 de noviembre", "fuera_oficina"),
        ("Sounds interesting, I'm interested", "interesado"),
        ("Unsubscribe", "baja"),
        ("Recibido", "otro"),
        ("Me parece interesante.\nEl lun, 2 nov 2026 escribió: no me interesa", "interesado"),
    ],
)
def test_reply_classifier(text: str, expected: str) -> None:
    from orkesta.campaigns.replies import classify

    assert classify(text)[0] == expected


def test_ab_test_sends_both_versions_and_picks_winner(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch, database: tuple[str, str],
) -> None:  # fmt: skip
    """Prueba A/B: cada destinatario recibe una versión estable; con datos claros gana una."""
    register(client, "ana@lacteos.co")
    _connect(client)
    ids = _contacts(client)
    campaign = client.post("/api/campaigns", json={"name": "AB"}).json()
    client.patch(f"/api/campaigns/{campaign['id']}", json={
        "steps": [{"subject": "Versión A {{nombre}}", "body": "Hola {{nombre}}, texto A largo",
                   "delay_days": 0,
                   "variant_b": {"subject": "Versión B {{nombre}}", "body": "Hola, texto B"}}],
        "audience": {"contact_ids": ids},
    })  # fmt: skip
    steps = client.get(f"/api/campaigns/{campaign['id']}").json()["steps"]
    assert steps[0]["variant_b"]["subject"] == "Versión B {{nombre}}"
    preview = client.post(f"/api/campaigns/{campaign['id']}/preview",
                          json={"step": 0, "variant": "B"}).json()  # fmt: skip
    assert preview["subject"].startswith("Versión B")
    monkeypatch.setattr(svc, "_gap", lambda *a: timedelta(0))
    assert client.post(f"/api/campaigns/{campaign['id']}/launch").status_code == 200
    _flush(session_factory, 3)
    with psycopg.connect(database[0], autocommit=True) as conn:
        rows = conn.execute(
            "SELECT m.variant, m.subject, r.id FROM orkesta.campaign_messages m "
            "JOIN orkesta.campaign_recipients r ON r.id = m.recipient_id"
        ).fetchall()
    assert len(rows) == 3
    for variant, subject, rid in rows:
        assert variant == ("B" if rid.int % 2 else "A") and subject.startswith(f"Versión {variant}")
    data = client.get(f"/api/campaigns/{campaign['id']}").json()
    assert data["ab"][0]["A"]["sent"] + data["ab"][0]["B"]["sent"] == 3
    # La IA de redacción ve cada envío solo como estilo (sin textos) y sin respuesta aún.
    from orkesta.brain import copywriting

    with session_factory() as session:
        examples = copywriting.build(session)
    assert len(examples) == 3 and {e.y for e in examples} == {"no"}
    assert all(not any("texto" in f for f in e.x) for e in examples)

    # Con suficiente evidencia, gana la versión con más respuestas y se avisa.
    def results(_session: Session, _campaign: Any) -> list[dict[str, Any]]:
        a = {"sent": 60, "opened": 30, "replied": 1, "reply_rate": 1.7, "open_rate": 50.0}
        b = {"sent": 60, "opened": 31, "replied": 9, "reply_rate": 15.0, "open_rate": 51.7}
        return [{"step": 0, "winner": None, "A": a, "B": b}]

    monkeypatch.setattr(svc, "ab_results", results)
    with session_factory.begin() as session:
        from orkesta.campaigns.models import Campaign
        from orkesta.core.db import set_context

        with psycopg.connect(database[0], autocommit=True) as conn:
            tenant = conn.execute("SELECT tenant_id FROM orkesta.campaigns WHERE id = %s",
                                  (campaign["id"],)).fetchone()  # fmt: skip
        assert tenant is not None
        set_context(session, tenant_id=tenant[0])
        row = session.get(Campaign, uuid.UUID(campaign["id"]))
        assert row is not None
        assert svc.decide_winners(session, row) == [0]
        assert row.steps[0]["winner"] == "B"
    assert svc.pick_variant({"variant_b": {"body": "x"}, "winner": "B"}, uuid.uuid4()) == "B"


def test_copy_insights_lessons() -> None:
    from orkesta.copywriter import insights

    def item(subject: str, body: str, sent: int, replied: int) -> dict[str, Any]:
        return {"sent": sent, "replied": replied, "features": insights._features(subject, body)}

    items = [
        item("Idea para {{empresa}}", "Hola {{nombre}}, ¿hablamos?", 50, 6),
        item("Pregunta rápida", "Hola {{nombre}}, ¿te sirve?", 40, 5),
        item(
            "Propuesta de valor completa para mejorar todos tus procesos",
            "Hola. Te escribo.",
            60,
            1,
        ),
        item("Nuestra solución líder del mercado para tu empresa hoy", "Hola. Saludos.", 50, 1),
    ]
    lessons = {lesson["key"]: lesson for lesson in insights.lessons(items)}
    assert lessons["subject_short"]["good"] and "asuntos cortos" in lessons["subject_short"]["text"]
    assert lessons["question"]["good"]
    checks = insights.learned_checks({"lessons": list(lessons.values())},
                                     "Una propuesta muy larga para todo tu equipo comercial", "Hola.")  # fmt: skip
    assert any(c["status"] == "warn" for c in checks)


def test_campaigns_share_the_mailbox_and_full_companies_are_skipped(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Dos campañas del mismo buzón se turnan, y no hay tope por empresa: una campaña con
    muchas personas de la misma empresa avanza sin detenerse."""
    monkeypatch.setattr(svc, "_gap", lambda *a: timedelta(0))
    register(client, "ana@lacteos.co")
    _connect(client)
    big = []
    for i in range(45):
        r = client.post("/api/contacts", json={"first_name": f"P{i}", "last_name": "Banco",
                        "company": "Banco Andino", "email": f"p{i}@bancoandino.co"})  # fmt: skip
        big.append(r.json()["id"])
    other = client.post("/api/contacts", json={"first_name": "Otra", "last_name": "Empresa",
                        "company": "Otra", "email": "otra@otraempresa.co"}).json()["id"]  # fmt: skip
    steps = [
        {
            "subject": "Hola {{nombre}}",
            "body": "Hola {{nombre}}, te escribo por una idea para tu equipo.",
            "delay_days": 0,
        }
    ]
    first = client.post("/api/campaigns", json={"name": "Banco"}).json()
    client.patch(f"/api/campaigns/{first['id']}",
                 json={"steps": steps, "audience": {"contact_ids": [*big, other]}})  # fmt: skip
    launched = client.post(f"/api/campaigns/{first['id']}/launch")
    assert launched.status_code == 200, launched.text
    second = client.post("/api/campaigns", json={"name": "Segunda"}).json()
    solo = client.post("/api/contacts", json={"first_name": "Solo", "last_name": "Uno",
                       "company": "Tercera", "email": "solo@tercera.co"}).json()["id"]  # fmt: skip
    client.patch(f"/api/campaigns/{second['id']}",
                 json={"steps": steps, "audience": {"contact_ids": [solo]}})  # fmt: skip
    assert client.post(f"/api/campaigns/{second['id']}/launch").status_code == 200

    _flush(session_factory, 6)
    sent = {
        c["name"]: c["stats"]["emails_sent"] for c in client.get("/api/campaigns").json()["items"]
    }
    # La segunda campaña no espera a que termine la primera.
    assert sent["Segunda"] == 1
    # Sin tope por empresa: la campaña sigue enviando a Banco Andino (5 de 6 vueltas).
    assert sent["Banco"] == 5


def test_not_interested_stops_the_contact_in_all_my_campaigns(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
) -> None:  # fmt: skip
    """«No interesado» desde la campaña: no se le vuelve a escribir en mis campañas y queda
    anotado en su historial."""
    register(client, "ana@lacteos.co")
    _connect(client)
    ids = _contacts(client)
    made = []
    for name in ("Primera", "Segunda"):
        c = client.post("/api/campaigns", json={"name": name}).json()
        client.patch(f"/api/campaigns/{c['id']}", json={
            "steps": [{"subject": "Hola", "body": "Mensaje de prueba largo", "delay_days": 0},
                      {"subject": "", "body": "Seguimiento de prueba", "delay_days": 3}],
            "audience": {"contact_ids": [ids[0]]},
        })  # fmt: skip
        assert client.post(f"/api/campaigns/{c['id']}/launch").status_code == 200
        made.append(c["id"])
    first = client.get(f"/api/campaigns/{made[0]}/recipients").json()["items"][0]
    r = client.post(f"/api/campaigns/{made[0]}/recipients/{first['id']}/category",
                    json={"category": "no_interesado"})  # fmt: skip
    assert r.status_code == 200 and r.json()["stopped"] == 1
    now = client.get(f"/api/campaigns/{made[0]}/recipients").json()["items"][0]
    assert now["reply_category"] == "no_interesado" and now["status"] == "replied"
    other = client.get(f"/api/campaigns/{made[1]}/recipients").json()["items"][0]
    assert other["status"] == "skipped" and other["error"] == "Marcado como no interesado"
    timeline = client.get("/api/crm/timeline", params={"contacto": first["contact_id"]}).json()
    assert any("no interesado" in a["body"] for a in timeline)


def test_estimated_emails_probe_one_per_company_before_the_rest(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
    database: tuple[str, str],
) -> None:  # fmt: skip
    """Con correos estimados, primero sale uno por empresa; si no rebota en 48 h, el resto."""
    register(client, "ana@lacteos.co")
    _connect(client)
    ids = []
    for first, last in (("Laura", "Gomez"), ("Mario", "Paz"), ("Sara", "Rey")):
        r = client.post("/api/contacts", json={"first_name": first, "last_name": last,
                                               "email": f"{first.lower()}.{last.lower()}@nuevo.co",
                                               "company": "Nuevo SAS"})  # fmt: skip
        ids.append(r.json()["id"])
    with psycopg.connect(database[0], autocommit=True) as conn:
        conn.execute("UPDATE orkesta.contacts SET email_status = 'estimado'")
    campaign = client.post("/api/campaigns", json={"name": "Prueba"}).json()
    client.patch(f"/api/campaigns/{campaign['id']}", json={
        "steps": [{"subject": "Hola", "body": "Mensaje de prueba largo", "delay_days": 0}],
        "audience": {"contact_ids": ids, "include_estimated": True},
    })  # fmt: skip
    assert client.post(f"/api/campaigns/{campaign['id']}/launch").status_code == 200
    for _ in range(3):
        _rewind(database)
        _flush(session_factory)
    assert len(google.sent) == 1  # el explorador de esa empresa
    with psycopg.connect(database[0], autocommit=True) as conn:
        conn.execute("UPDATE orkesta.campaign_messages SET sent_at = sent_at - interval '49 hours'")
    for _ in range(3):
        _rewind(database)
        _flush(session_factory)
    assert len(google.sent) == 3  # no rebotó: el formato sirve y salen los demás


def test_delivered_estimated_emails_teach_the_format(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
    database: tuple[str, str],
) -> None:  # fmt: skip
    """Un correo estimado que llegó (3 días sin rebote) refuerza el formato del dominio, y los
    contactos cargados enseñan formatos y dominios a toda la plataforma."""
    from orkesta.brain import consolidate
    from orkesta.research import memory
    from orkesta.research.models import CompanyDomain, PatternStat

    register(client, "ana@lacteos.co")
    _connect(client)
    r = client.post("/api/contacts", json={"first_name": "Laura", "last_name": "Gomez",
                                           "email": "lgomez@entrega.co", "company": "Entrega SAS",
                                           "country": "CO"})  # fmt: skip
    cid = r.json()["id"]
    client.post("/api/contacts", json={"first_name": "Pedro", "last_name": "Diaz",
                                       "email": "pdiaz@base.com.co", "company": "Base SAS",
                                       "country": "CO"})  # fmt: skip
    client.post("/api/contacts", json={"first_name": "Rosa", "last_name": "Vega",
                                       "company": "Base SAS", "country": "CO"})  # fmt: skip
    with psycopg.connect(database[0], autocommit=True) as conn:
        conn.execute("UPDATE orkesta.contacts SET email_status = 'estimado' "
                     "WHERE email LIKE '%@entrega.co'")  # fmt: skip
        conn.execute("UPDATE orkesta.companies SET domain = NULL")
        conn.execute("UPDATE orkesta.contacts SET linkedin_url = "
                     "'https://www.linkedin.com/in/pedro-diaz-x1' WHERE first_name = 'Pedro'")  # fmt: skip
    campaign = client.post("/api/campaigns", json={"name": "Prueba"}).json()
    client.patch(f"/api/campaigns/{campaign['id']}", json={
        "steps": [{"subject": "Hola", "body": "Mensaje de prueba largo", "delay_days": 0}],
        "audience": {"contact_ids": [cid], "include_estimated": True},
    })  # fmt: skip
    assert client.post(f"/api/campaigns/{campaign['id']}/launch").status_code == 200
    for _ in range(2):
        _rewind(database)
        _flush(session_factory)
    assert len(google.sent) == 1
    first = consolidate.run(session_factory)
    assert first["delivered"] == 0  # aún no pasan 3 días
    assert first["companies_filled"] >= 1  # Base SAS recupera su sitio web
    # Las personas de la base (con correo corporativo o perfil) pasan al índice de Prospección
    # de todo el ecosistema; los estimados y quienes no tienen correo ni perfil, no.
    from orkesta.research.models import PersonIndex

    assert first["profiles_indexed"] == 1
    with session_factory() as session:
        pedro = session.scalar(select(PersonIndex).where(PersonIndex.full_name == "Pedro Diaz"))
        assert pedro is not None and pedro.country == "CO"
        assert (pedro.email, pedro.email_status) == ("pdiaz@base.com.co", "publicado")
    with psycopg.connect(database[0], autocommit=True) as conn:
        conn.execute("UPDATE orkesta.campaign_messages SET sent_at = sent_at - interval '4 days'")
    result = consolidate.run(session_factory)
    assert result["delivered"] == 1
    assert consolidate.run(session_factory)["delivered"] == 0  # cada envío se aprende una vez
    with session_factory() as session:
        stat = session.get(PatternStat, ("entrega.co", "flast"))
        assert (
            stat is not None and stat.delivered == 1 and stat.seen == 0
        )  # el estimado no es «visto»
        base = session.get(PatternStat, ("base.com.co", "flast"))
        assert base is not None and base.seen == 1
        learned = session.get(CompanyDomain, "CO|base")
        assert learned is not None and learned.domain == "base.com.co"
    pattern, confidence, why = memory.known_pattern(session_factory, "entrega.co")
    assert (pattern, confidence) == ("flast", 60) and "llegaron sin rebotar" in why
    from orkesta.admin.learning import summary

    with session_factory() as session:
        data = summary(session)
    assert data["evidence"]["delivered"] == 1
    assert data["sends"]["estimated"] == {"sent": 1, "delivered": 1, "bounced": 0, "blocked": 0,
                                          "replied": 0}  # fmt: skip
    assert data["last_run"]["delivered"] == 0 and data["platform"]["contacts"] == 3


def test_spam_check_and_variations() -> None:
    """Revisor de spam sin servicios externos y variaciones [[a|b]] estables por persona."""
    from orkesta.campaigns import spamcheck, templating

    bad = spamcheck.check_email(
        "OFERTA GRATIS!!!",
        "<p>Haz clic aquí: https://bit.ly/x y <img src='a.png'> 100% garantizado</p>",
        first=True,
    )
    assert bad["level"] == "riesgo" and bad["score"] < 65
    good = spamcheck.check_email(
        "idea para {{empresa}}",
        "Hola {{nombre}}, vi que en {{empresa}} están creciendo el equipo comercial. ¿Cómo están "
        "consiguiendo hoy las reuniones nuevas? Ayudamos a equipos parecidos a triplicarlas sin "
        "sumar personas. ¿Te sirve que lo conversemos 15 minutos esta semana?",
        first=True,
    )
    assert good["level"] == "bien", good
    report = spamcheck.check_steps([{"subject": "Hola", "body": "Texto"}])
    assert report["tips"]  # sugiere variaciones
    assert templating.spin("[[Hola|Buen día]] Ana", 0) == "Hola Ana"
    assert templating.spin("[[Hola|Buen día]] Ana", 1) == "Buen día Ana"


def test_no_follow_up_after_a_bounce_or_block(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
    database: tuple[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Si el primer correo rebotó o lo bloquearon, la campaña no le manda el seguimiento, aunque
    la revisión periódica de hilos todavía no haya pasado por ese contacto."""
    monkeypatch.setattr(svc, "_gap", lambda *a: timedelta(0))
    register(client, "ana@lacteos.co")
    _connect(client)
    ids = _contacts(client)
    campaign = client.post("/api/campaigns", json={"name": "Seguimiento"}).json()
    client.patch(f"/api/campaigns/{campaign['id']}", json={
        "steps": [{"subject": "Hola", "body": "Mensaje de prueba largo", "delay_days": 0},
                  {"subject": "", "body": "Seguimiento de prueba largo", "delay_days": 0}],
        "audience": {"contact_ids": ids[:2]},
    })  # fmt: skip
    client.post(f"/api/campaigns/{campaign['id']}/launch")
    _flush(session_factory, 2)
    assert len(google.sent) == 2
    with psycopg.connect(database[0], autocommit=True) as conn:
        threads = dict(conn.execute("SELECT email, thread_id FROM orkesta.campaign_recipients"))
    daemon = "Mail Delivery Subsystem <mailer-daemon@googlemail.com>"
    google.reply(threads["laura@bancoandino.co"], daemon, "Delivery Status Notification (Failure)",
                 "Address not found Your message wasn't delivered to laura@bancoandino.co")  # fmt: skip
    google.reply(threads["pedro@bancoandino.co"], daemon, "Delivery Status Notification (Failure)",
                 "El mensaje se ha bloqueado Tu mensaje para pedro@bancoandino.co se ha bloqueado")  # fmt: skip
    with psycopg.connect(database[0], autocommit=True) as conn:
        # La revisión periódica acaba de pasar: solo la revisión previa al envío puede verlo.
        conn.execute("UPDATE orkesta.mailboxes SET next_send_after = NULL")
        conn.execute("UPDATE orkesta.campaign_recipients SET checked_at = now(), "
                     "next_send_at = now() - interval '1 minute'")  # fmt: skip
    _flush(session_factory, 3)
    assert len(google.sent) == 2  # ningún seguimiento
    _rewind(database)
    _flush(session_factory, 3)
    assert len(google.sent) == 2
    detail = client.get(f"/api/campaigns/{campaign['id']}").json()
    assert detail["stats"]["bounced"] == 1 and detail["stats"]["blocked"] == 1


def test_block_notices_keep_the_technical_cause_and_delays_are_not_blocks() -> None:
    """El cuerpo del aviso trae el código del servidor: se guarda la causa (por ejemplo, falta
    DKIM o DMARC). Un aviso de «retraso» no es un bloqueo: Gmail sigue intentando."""
    from orkesta.campaigns import gmail

    notice = ("delivery status notification (failure) El mensaje se ha bloqueado. "
              "The response from the remote server was: 550-5.7.26 Unauthenticated email "
              "from ejemplo.co is not accepted due to domain's DMARC policy.")  # fmt: skip
    assert gmail.classify_bounce(notice) == "blocked"
    note = svc._blocked_note([notice])
    assert "falta autenticar el dominio" in note and "550-5.7.26" in note
    delay = ("delivery status notification (delay) No se ha completado la entrega Se ha "
             "producido un problema temporal al entregar el mensaje")  # fmt: skip
    assert gmail.classify_bounce(delay) == ""


def test_a_block_does_not_stop_the_rest_of_the_company(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
    database: tuple[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Si una persona de una empresa bloqueó un correo, la campaña sigue con las demás de esa
    empresa el mismo día (en texto plano y con el tope por empresa), sin esperar a mañana."""
    monkeypatch.setattr(svc, "_gap", lambda *a: timedelta(0))
    register(client, "ana@lacteos.co")
    _connect(client)
    ids = _contacts(client)
    first = client.post("/api/campaigns", json={"name": "Primera"}).json()
    client.patch(f"/api/campaigns/{first['id']}", json={
        "steps": [{"subject": "Hola", "body": "Mensaje de prueba largo", "delay_days": 0}],
        "audience": {"contact_ids": ids[:1]},
    })  # fmt: skip
    client.post(f"/api/campaigns/{first['id']}/launch")
    _flush(session_factory, 2)
    with psycopg.connect(database[0], autocommit=True) as conn:
        conn.execute("UPDATE orkesta.campaign_recipients SET status = 'blocked'")
    second = client.post("/api/campaigns", json={"name": "Segunda"}).json()
    client.patch(f"/api/campaigns/{second['id']}", json={
        "steps": [{"subject": "Hola", "body": "Mensaje de prueba largo", "delay_days": 0}],
        "audience": {"contact_ids": ids[1:3]},
    })  # fmt: skip
    client.post(f"/api/campaigns/{second['id']}/launch")
    for _ in range(4):
        _rewind(database)
        _flush(session_factory)
    assert len(google.sent) == 3  # Laura (antes del bloqueo) + Pedro y Sofía hoy mismo
    detail = client.get(f"/api/campaigns/{second['id']}").json()
    assert detail["stats"]["emails_sent"] == 2 and detail.get("waiting") is None


def test_signature_arrives_intact_even_in_plain_first_emails(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """La firma nunca se toca: el primer correo (sin medición) lleva igual la firma en HTML, con
    su imagen, sus tamaños y sus estilos, fuera del contenedor del texto."""
    monkeypatch.setattr(svc, "_gap", lambda *a: timedelta(0))
    register(client, "ana@lacteos.co")
    box = _connect(client)
    signature = (
        '<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;min-width:420px">'
        '<tr><td valign="top" style="padding-right:12px;border-right:2px solid #1E40AF">'
        '<img src="https://cdn.lacteos.co/logo.png" width="96" height="40" '
        'style="width:96px;height:40px;display:block" alt="Lácteos"></td>'
        '<td style="white-space:nowrap;text-transform:uppercase;font-size:12px">'
        "<b>Ana Pérez</b><br>Gerente comercial</td></tr></table>"
    )
    client.patch(f"/api/mailboxes/{box['id']}", json={"signature": signature})
    ids = _contacts(client)
    campaign = client.post("/api/campaigns", json={"name": "Firma"}).json()
    client.patch(f"/api/campaigns/{campaign['id']}", json={
        "steps": [{"subject": "Hola", "body": "Mensaje de prueba largo", "delay_days": 0}],
        "audience": {"contact_ids": ids[:1]},
    })  # fmt: skip
    client.post(f"/api/campaigns/{campaign['id']}/launch")
    _flush(session_factory, 2)
    msg = google.sent[0]["msg"]
    html_body = next(
        p.get_payload(decode=True).decode()
        for p in msg.walk()
        if p.get_content_type() == "text/html"
    )
    for piece in ('src="https://cdn.lacteos.co/logo.png"', 'width="96"', "width:96px;height:40px",
                  "border-collapse:collapse", "min-width:420px", "border-right:2px solid #1E40AF",
                  "white-space:nowrap", "text-transform:uppercase", 'valign="top"'):  # fmt: skip
        assert piece in html_body, piece
    assert "max-width:100%;height:auto" not in html_body  # ningún estilo encima de la firma
    assert "/t/o/" not in html_body  # el primer correo sigue sin medición


def test_company_cap_is_per_campaign_and_ignores_personal_email(
    client: TestClient, google: FakeGoogle, session_factory: sessionmaker[Session],
    database: tuple[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Gmail/Hotmail no son una empresa: no tienen tope. Y dos campañas a la misma empresa no se
    quitan el cupo: cada una envía hasta su máximo por empresa."""
    monkeypatch.setattr(svc, "_gap", lambda *a: timedelta(0))
    register(client, "ana@lacteos.co")
    _connect(client)
    personal = [client.post("/api/contacts", json={"first_name": f"P{i}", "email": f"p{i}@gmail.com"}).json()["id"]
                for i in range(5)]  # fmt: skip
    corp = [client.post("/api/contacts", json={"first_name": f"C{i}", "company": "Procaps",
                                               "email": f"c{i}@procaps.com"}).json()["id"]
            for i in range(4)]  # fmt: skip
    step = [{"subject": "Hola", "body": "Mensaje de prueba largo", "delay_days": 0}]
    for name, ids in (("Personales", personal), ("Procaps", corp[:2]), ("Procaps 2", corp[2:])):
        c = client.post("/api/campaigns", json={"name": name}).json()
        client.patch(f"/api/campaigns/{c['id']}", json={
            "steps": step, "settings": {"per_domain_daily": 2}, "audience": {"contact_ids": ids}})  # fmt: skip
        client.post(f"/api/campaigns/{c['id']}/launch")
    for _ in range(16):
        _rewind(database)
        _flush(session_factory)
    to = [str(m["msg"]["To"]) for m in google.sent]
    assert sum("gmail.com" in t for t in to) == 5, to
    assert sum("procaps.com" in t for t in to) == 4, to
