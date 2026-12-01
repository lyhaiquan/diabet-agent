"""Nhật ký truy cập và đo thời gian cho trang quản trị.

Chỉ ghi SIÊU DỮ LIỆU: ai (tài khoản), hồ sơ nào (số id, không phải tên), đường dẫn mẫu, mã trạng thái, thời gian.
Không bao giờ ghi nội dung câu hỏi, câu trả lời, số đo hay thân request: đúng lời hứa riêng tư của hệ thống
(dữ liệu sức khoẻ được mã hoá trong DB, nhật ký này không được làm lộ lại).

Gồm ba phần:
- AccessLogger: hàng đợi và một luồng nền ghi theo lô, nên việc ghi log không làm chậm request.
- AccessLogMiddleware: ASGI thuần (không dùng BaseHTTPMiddleware vì nó làm hỏng luồng SSE của /chat). Đo hai mốc:
  `ttfb_ms` (tới lúc có byte phản hồi đầu tiên) và `ms` (tới khi gửi xong, với SSE là cả lượt trả lời).
- Hàm tổng hợp: phân vị p50/p95 theo đường dẫn, theo trang, theo agent.
"""
import queue
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from api import security
from diacare.db import Store

SKIP_PATHS = ("/health", "/docs", "/redoc", "/openapi.json", "/favicon.ico")
RETENTION_DAYS = 30
_ID = re.compile(r"/\d+")


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def since_iso(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


class AccessLogger:
    """Hàng đợi có giới hạn; đầy thì bỏ dòng mới thay vì làm chậm request."""

    def __init__(self, db_path, batch=100):
        self.db_path = db_path
        self.batch = batch
        self.q = queue.Queue(maxsize=20000)
        self._thread = None
        self._guard = threading.Lock()
        self.dropped = 0

    def record(self, row):
        self._ensure_thread()
        try:
            self.q.put_nowait(row)
        except queue.Full:
            self.dropped += 1

    def _ensure_thread(self):
        with self._guard:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="access-logger", daemon=True)
                self._thread.start()

    def _run(self):
        store = None
        while True:
            rows = [self.q.get()]
            try:
                while len(rows) < self.batch:
                    rows.append(self.q.get_nowait())
            except queue.Empty:
                pass
            try:
                if store is None:
                    store = Store(self.db_path, init_schema=False)
                store.add_access(rows)
            except Exception:  # noqa: BLE001 - ghi log lỗi không được làm chết luồng; thử mở lại kết nối lần sau
                try:
                    if store is not None:
                        store.close()
                finally:
                    store = None
            for _ in rows:
                self.q.task_done()

    def flush(self, timeout=5.0):
        """Chờ ghi hết hàng đợi (dùng trong test)."""
        end = time.time() + timeout
        while self.q.unfinished_tasks and time.time() < end:
            time.sleep(0.01)

    def purge(self):
        store = Store(self.db_path, init_schema=False)
        try:
            store.purge_audit(since_iso(RETENTION_DAYS * 24))
        finally:
            store.close()


def normalize(path):
    """Đường dẫn thô thành mẫu: /patients/12/meals -> /patients/:id/meals (khi chưa có mẫu của FastAPI)."""
    return _ID.sub("/:id", path)


class AccessLogMiddleware:
    def __init__(self, app, logger, secret_of):
        self.app = app
        self.logger = logger
        self.secret_of = secret_of  # hàm không tham số trả về khoá ký token hiện tại

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] == "OPTIONS" or scope["path"] in SKIP_PATHS:
            return await self.app(scope, receive, send)
        t0 = time.perf_counter()
        seen = {"status": 500, "first": None}

        async def send_wrapped(message):
            if message["type"] == "http.response.start":
                seen["status"] = message["status"]
                seen["first"] = time.perf_counter()
            await send(message)

        try:
            await self.app(scope, receive, send_wrapped)
        finally:
            try:
                self._record(scope, t0, seen)
            except Exception:  # noqa: BLE001 - đo lường không bao giờ làm hỏng request
                pass

    def _record(self, scope, t0, seen):
        end = time.perf_counter()
        route = scope.get("route")
        template = getattr(route, "path", None) or normalize(scope["path"])
        headers = dict(scope.get("headers") or [])
        user_id = None
        auth = headers.get(b"authorization", b"").decode("latin-1")
        if auth.lower().startswith("bearer "):
            try:
                user_id = security.decode_token(auth[7:].strip(), self.secret_of())
            except Exception:  # noqa: BLE001 - token sai: dòng log không có user_id
                user_id = None
        params = scope.get("path_params") or {}
        pid = params.get("patient_id")
        state = scope.get("state") or {}
        client = scope.get("client")
        self.logger.record({
            "ts": now_iso(), "method": scope["method"], "route": template, "status": seen["status"],
            "ms": round((end - t0) * 1000, 1),
            "ttfb_ms": round((seen["first"] - t0) * 1000, 1) if seen["first"] else None,
            "user_id": user_id if user_id is not None else state.get("user_id"),
            "patient_id": int(pid) if pid is not None and str(pid).isdigit() else None,
            "ip": client[0] if client else None,
            "actor": state.get("actor"),
        })


# ---- tổng hợp ------------------------------------------------------------------------

def pct(values, p):
    """Phân vị p (0-100) theo cách xếp hạng gần nhất; rỗng thì None."""
    if not values:
        return None
    xs = sorted(values)
    k = max(0, min(len(xs) - 1, int(round(p / 100 * len(xs) + 0.5)) - 1))
    return round(xs[k], 1)


def _avg(values):
    return round(sum(values) / len(values), 1) if values else None


def route_stats(samples):
    groups = {}
    for s in samples:
        groups.setdefault((s["method"], s["route"]), []).append(s)
    out = []
    for (method, route), rows in groups.items():
        ms = [r["ms"] for r in rows]
        ttfb = [r["ttfb_ms"] for r in rows if r["ttfb_ms"] is not None]
        out.append({"method": method, "route": route, "count": len(rows),
                    "errors_5xx": sum(1 for r in rows if r["status"] >= 500),
                    "errors_4xx": sum(1 for r in rows if 400 <= r["status"] < 500),
                    "avg_ms": _avg(ms), "p50_ms": pct(ms, 50), "p95_ms": pct(ms, 95), "max_ms": round(max(ms), 1),
                    "ttfb_p95_ms": pct(ttfb, 95)})
    out.sort(key=lambda r: (r["p95_ms"] or 0), reverse=True)
    return out


def page_stats(samples):
    groups = {}
    for s in samples:
        groups.setdefault(s["page"], []).append(s)
    out = []
    for page, rows in groups.items():
        total = [r["total_ms"] for r in rows]
        data = [r["data_ms"] for r in rows if r["data_ms"] is not None]
        nav = [r["nav_ms"] for r in rows if r["nav_ms"] is not None]
        worst = max(rows, key=lambda r: r["slowest_ms"] or 0)
        out.append({"page": page, "views": len(rows), "total_p50_ms": pct(total, 50), "total_p95_ms": pct(total, 95),
                    "data_p95_ms": pct(data, 95), "nav_p95_ms": pct(nav, 95),
                    "avg_api_calls": _avg([r["api_calls"] for r in rows if r["api_calls"] is not None]),
                    "slowest_api": worst["slowest_api"], "slowest_api_ms": worst["slowest_ms"]})
    out.sort(key=lambda r: (r["total_p95_ms"] or 0), reverse=True)
    return out


def agent_stats(traces):
    groups, totals, errors = {}, [], 0
    for run in traces:
        if run["error"]:
            errors += 1
        secs = run["usage"].get("seconds")
        if secs is not None:
            totals.append(secs * 1000)
        elif run["trace"]:  # chạy không có số giây (mô hình giả): lấy tổng thời gian các bước
            totals.append(sum(st.get("ms") or 0 for st in run["trace"]))
        for step in run["trace"]:
            groups.setdefault(step.get("agent", "?"), []).append(step.get("ms") or 0)
    out = [{"agent": a, "calls": len(ms), "avg_ms": _avg(ms), "p95_ms": pct(ms, 95), "max_ms": round(max(ms), 1),
            "total_ms": round(sum(ms), 1)} for a, ms in groups.items()]
    grand = sum(r["total_ms"] for r in out) or 1
    for r in out:
        r["share"] = round(r["total_ms"] / grand, 3)
    out.sort(key=lambda r: r["total_ms"], reverse=True)
    return {"runs": len(traces), "error_runs": errors, "run_p50_ms": pct(totals, 50), "run_p95_ms": pct(totals, 95),
            "agents": out}


def overview(samples, pages):
    ms = [s["ms"] for s in samples]
    logins = [s for s in samples if s["route"] == "/auth/token"]
    return {"requests": len(samples),
            "errors_5xx": sum(1 for s in samples if s["status"] >= 500),
            "errors_4xx": sum(1 for s in samples if 400 <= s["status"] < 500),
            "slow_over_1s": sum(1 for s in samples if s["ms"] > 1000),
            "p50_ms": pct(ms, 50), "p95_ms": pct(ms, 95),
            "active_users": len({s["user_id"] for s in samples if s["user_id"] is not None}),
            "logins_ok": sum(1 for s in logins if s["status"] == 200),
            "logins_failed": sum(1 for s in logins if s["status"] != 200),
            "page_views": len(pages)}
