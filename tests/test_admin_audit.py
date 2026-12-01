"""Trang quản trị: nhật ký truy cập, đo thời gian, phân quyền, và quyền riêng tư (không ghi nội dung)."""
import sqlite3

import pytest
from fastapi.testclient import TestClient

from api import audit
from api.main import create_app
from test_api import NOW, SECRET, new_patient, parts, register  # noqa: F401 - fixture `parts`

ADMIN = "quantri@example.com"


@pytest.fixture
def client(tmp_path, parts, monkeypatch):  # noqa: F811
    monkeypatch.setenv("DIACARE_ADMIN_EMAILS", f" {ADMIN.upper()} , khac@example.com")
    app = create_app(db_path=tmp_path / "api.db", parts=parts, secret=SECRET, clock=lambda: NOW,
                     cors_origins=["http://localhost:3000"])
    with TestClient(app) as c:
        c.db_path = tmp_path / "api.db"
        c.audit = app.state.audit
        yield c


def flush(client):
    client.audit.flush()


def test_admin_flag_and_permissions(client):
    admin = register(client, ADMIN)
    user = register(client, "an@example.com")
    assert client.get("/me", headers=admin).json()["is_admin"] is True
    assert client.get("/me", headers=user).json()["is_admin"] is False
    for path in ("/admin/overview", "/admin/routes", "/admin/access", "/admin/agents", "/admin/users",
                 "/admin/logins", "/admin/pages"):
        assert client.get(path, headers=user).status_code == 403, path
        assert client.get(path).status_code == 401, path
        assert client.get(path, headers=admin).status_code == 200, path


def test_no_admin_when_variable_unset(client, monkeypatch):
    monkeypatch.delenv("DIACARE_ADMIN_EMAILS")
    auth = register(client, ADMIN)
    assert client.get("/me", headers=auth).json()["is_admin"] is False
    assert client.get("/admin/overview", headers=auth).status_code == 403


def test_who_opened_whose_profile(client):
    admin = register(client, ADMIN)
    an = register(client, "an@example.com")
    pid = new_patient(client, an, name="Cô Hường")
    assert client.get(f"/patients/{pid}", headers=an).status_code == 200
    # người khác thử mở hồ sơ không phải của mình: 404, vẫn phải để lại dấu vết
    bao = register(client, "bao@example.com")
    assert client.get(f"/patients/{pid}", headers=bao).status_code == 404
    flush(client)
    rows = client.get("/admin/access", params={"patient_id": pid}, headers=admin).json()
    by_email = {r["email"]: r for r in rows if r["route"] == "/patients/{patient_id}"}
    assert by_email["an@example.com"]["status"] == 200
    assert by_email["bao@example.com"]["status"] == 404
    assert by_email["an@example.com"]["patient_owner"] == "an@example.com"
    assert by_email["bao@example.com"]["patient_owner"] == "an@example.com"  # Bảo vào hồ sơ của An


def test_logins_recorded_with_email_and_result(client):
    admin = register(client, ADMIN)
    register(client, "an@example.com")
    client.post("/auth/token", data={"username": "an@example.com", "password": "matkhau123"})
    client.post("/auth/token", data={"username": "an@example.com", "password": "sai"})
    client.post("/auth/token", data={"username": "la@example.com", "password": "sai"})
    flush(client)
    logins = client.get("/admin/logins", headers=admin).json()
    tokens = [r for r in logins if r["route"] == "/auth/token"]
    assert [(r["email"], r["ok"]) for r in tokens] == [
        ("la@example.com", False), ("an@example.com", False), ("an@example.com", True)]
    assert all(r["ip"] for r in tokens)
    ov = client.get("/admin/overview", headers=admin).json()
    assert ov["logins_ok"] == 1 and ov["logins_failed"] == 2


def test_log_has_no_health_content(client):
    """Quyền riêng tư: nội dung câu hỏi, số đo, tên hồ sơ không được nằm trong nhật ký truy cập."""
    an = register(client, "an@example.com", password="mat-khau-rat-bi-mat")
    pid = new_patient(client, an, name="Tên-Bí-Mật-Của-Hồ-Sơ")
    client.post(f"/patients/{pid}/readings/glucose", headers=an,
                json={"value": 7.77, "unit": "mmol/L", "context": "fasting"})
    client.post(f"/patients/{pid}/chat", headers=an, json={"question": "câu-hỏi-sức-khoẻ-riêng-tư-xyz"})
    flush(client)
    raw = sqlite3.connect(client.db_path)
    dump = " ".join(str(v) for row in raw.execute("SELECT * FROM access_log") for v in row)
    raw.close()
    for secret in ("Tên-Bí-Mật", "câu-hỏi-sức-khoẻ", "7.77", "mat-khau-rat-bi-mat", "matkhau"):
        assert secret not in dump, secret


def test_route_template_not_raw_ids(client):
    admin = register(client, ADMIN)
    an = register(client, "an@example.com")
    for _ in range(3):
        pid = new_patient(client, an)
        client.get(f"/patients/{pid}/readings", headers=an)
    flush(client)
    routes = {(r["method"], r["route"]): r for r in client.get("/admin/routes", headers=admin).json()}
    r = routes[("GET", "/patients/{patient_id}/readings")]
    assert r["count"] == 3 and r["p95_ms"] is not None and r["max_ms"] >= r["p50_ms"]
    assert not any("/1/" in k[1] or k[1].endswith("/1") for k in routes)


def test_error_and_slow_filters(client):
    admin = register(client, ADMIN)
    an = register(client, "an@example.com")
    client.get("/patients/999/readings", headers=an)  # 404
    flush(client)
    errs = client.get("/admin/access", params={"errors_only": True}, headers=admin).json()
    assert errs and all(r["status"] >= 400 for r in errs)
    assert client.get("/admin/access", params={"min_ms": 600000}, headers=admin).json() == []


def test_page_telemetry(client):
    admin = register(client, ADMIN)
    an = register(client, "an@example.com")
    bao = register(client, "bao@example.com")
    pid = new_patient(client, an)
    view = {"page": "/today", "nav_ms": 120, "data_ms": 850, "total_ms": 1100, "api_calls": 4,
            "slowest_api": "/patients/:id/summary", "slowest_ms": 640, "patient_id": pid}
    assert client.post("/telemetry/page", json=view, headers=an).status_code == 204
    assert client.post("/telemetry/page", json={**view, "total_ms": 3000}, headers=an).status_code == 204
    assert client.post("/telemetry/page", json=view).status_code == 401
    assert client.post("/telemetry/page", json={**view, "total_ms": -1}, headers=an).status_code == 422
    assert client.post("/telemetry/page", json={**view, "total_ms": 10 ** 9}, headers=an).status_code == 422
    # Bảo gửi số hồ sơ của An: bị bỏ qua, không gán nhầm hồ sơ
    assert client.post("/telemetry/page", json=view, headers=bao).status_code == 204
    pages = client.get("/admin/pages", headers=admin).json()
    today = next(p for p in pages if p["page"] == "/today")
    assert today["views"] == 3 and today["total_p95_ms"] == 3000
    assert today["slowest_api"] == "/patients/:id/summary" and today["slowest_api_ms"] == 640
    raw = sqlite3.connect(client.db_path)
    owners = dict(raw.execute("SELECT user_id, patient_id FROM page_views GROUP BY user_id").fetchall())
    raw.close()
    assert owners[2] == pid and owners[3] is None


def test_agent_timing_from_runs(client):
    admin = register(client, ADMIN)
    an = register(client, "an@example.com")
    pid = new_patient(client, an)
    assert client.post(f"/patients/{pid}/chat", headers=an, json={"question": "Tôi nên ăn gì?"}).status_code == 200
    data = client.get("/admin/agents", headers=admin).json()
    assert data["runs"] >= 1
    names = {a["agent"] for a in data["agents"]}
    assert {"advisor", "rules"} <= {n.lower() for n in names}
    assert abs(sum(a["share"] for a in data["agents"]) - 1.0) < 0.01


def test_users_overview_and_sse_total_includes_stream(client):
    admin = register(client, ADMIN)
    an = register(client, "an@example.com")
    pid = new_patient(client, an)
    with client.stream("POST", f"/patients/{pid}/chat", headers=an,
                       json={"question": "Tôi nên ăn gì?", "stream": True}) as r:
        assert r.status_code == 200
        list(r.iter_lines())
    flush(client)
    users = {u["email"]: u for u in client.get("/admin/users", headers=admin).json()}
    assert users["an@example.com"]["patients"] == 1 and users["an@example.com"]["requests"] >= 2
    chat = [r for r in client.get("/admin/access", params={"route": "/chat"}, headers=admin).json()]
    assert chat and chat[0]["ttfb_ms"] is not None and chat[0]["ms"] >= chat[0]["ttfb_ms"]


def test_percentiles():
    assert audit.pct([], 95) is None
    assert audit.pct([5], 95) == 5
    xs = list(range(1, 101))
    assert audit.pct(xs, 50) == 51 or audit.pct(xs, 50) == 50
    assert audit.pct(xs, 95) in (95, 96)
    assert audit.normalize("/patients/12/meals/3") == "/patients/:id/meals/:id"


def test_health_and_docs_not_logged(client):
    admin = register(client, ADMIN)
    client.get("/health")
    client.get("/openapi.json")
    flush(client)
    routes = [r["route"] for r in client.get("/admin/access", headers=admin).json()]
    assert "/health" not in routes and "/openapi.json" not in routes


def test_admin_own_requests_hidden_by_default(client):
    admin = register(client, ADMIN)
    an = register(client, "an@example.com")
    pid = new_patient(client, an)
    client.get(f"/patients/{pid}/readings", headers=an)
    client.get("/admin/overview", headers=admin)
    flush(client)
    routes = {r["route"] for r in client.get("/admin/access", headers=admin).json()}
    assert "/patients/{patient_id}/readings" in routes
    assert not any(r.startswith("/admin") or r.startswith("/telemetry") for r in routes)
    # ai đã xem trang quản trị vẫn tra được khi lọc đúng: quản trị viên cũng để lại dấu vết
    seen = client.get("/admin/access", params={"route": "admin"}, headers=admin).json()
    assert any(r["email"] == ADMIN and r["route"] == "/admin/overview" for r in seen)
    assert all(not r["route"].startswith("/admin") for r in client.get("/admin/routes", headers=admin).json())
