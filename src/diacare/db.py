import json
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone

from diacare import pg
from diacare.crypto import cipher_for

# Cột được thêm sau khi bảng đã có trong DB cũ: (bảng, cột, kiểu)
_ADDED_COLUMNS = [("runs", "trace_json", "TEXT"), ("summaries", "anchor", "TEXT"),
                  ("messages", "rl_event_id", "INTEGER"), ("patients", "user_id", "INTEGER"),
                  ("coach_events", "learned_reward", "REAL"), ("coach_events", "feedback", "INTEGER")]
_LOCAL_LOCKS = {}
_LOCAL_LOCKS_GUARD = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS patients (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    profile_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER REFERENCES patients(id),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER REFERENCES sessions(id),
    ts TEXT NOT NULL,
    question TEXT,
    risk REAL,
    flags_json TEXT,
    sources_json TEXT,
    draft TEXT,
    final TEXT,
    usage_json TEXT,
    error TEXT,
    trace_json TEXT
);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'rule',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_memories_patient ON memories(patient_id);
CREATE TABLE IF NOT EXISTS labs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL,
    test TEXT NOT NULL,
    value REAL NOT NULL,
    unit TEXT,
    source TEXT NOT NULL DEFAULT 'import',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    upto_message_index INTEGER NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rl_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER,
    run_id INTEGER,
    ts TEXT NOT NULL,
    state_json TEXT NOT NULL,
    action TEXT NOT NULL,
    propensity REAL NOT NULL,
    explored INTEGER NOT NULL DEFAULT 0,
    mode TEXT,
    policy_version TEXT,
    reward REAL,
    rated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_rl_events_session ON rl_events(session_id);
CREATE TABLE IF NOT EXISTS coach_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    state_json TEXT NOT NULL,
    action TEXT NOT NULL,
    propensity REAL NOT NULL,
    mode TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (patient_id, day)
);
CREATE TABLE IF NOT EXISTS checkins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    session_id INTEGER,
    topic_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    UNIQUE (patient_id, day)
);
CREATE TABLE IF NOT EXISTS meals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL,
    eaten_at TEXT NOT NULL,
    slot TEXT,
    items_json TEXT NOT NULL,
    carb_g REAL NOT NULL,
    carb_low REAL NOT NULL,
    carb_high REAL NOT NULL,
    kcal REAL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_meals_patient ON meals(patient_id, eaten_at);
CREATE TABLE IF NOT EXISTS coach_model (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    model_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rl_model (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    model_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS readings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    value REAL NOT NULL,
    value2 REAL,
    unit TEXT,
    context TEXT,
    measured_at TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_readings_patient ON readings(patient_id, measured_at);
CREATE TABLE IF NOT EXISTS appointments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL,
    date TEXT NOT NULL,
    place TEXT,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS targets (
    patient_id INTEGER PRIMARY KEY,
    pre_lo REAL NOT NULL,
    pre_hi REAL NOT NULL,
    post_max REAL NOT NULL,
    note TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    name TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS doctor_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS access_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    method TEXT NOT NULL,
    route TEXT NOT NULL,
    status INTEGER NOT NULL,
    ms REAL NOT NULL,
    ttfb_ms REAL,
    user_id INTEGER,
    patient_id INTEGER,
    ip TEXT,
    actor TEXT
);
CREATE INDEX IF NOT EXISTS idx_access_ts ON access_log(ts);
CREATE INDEX IF NOT EXISTS idx_access_user ON access_log(user_id, ts);
CREATE TABLE IF NOT EXISTS page_views (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    user_id INTEGER,
    patient_id INTEGER,
    page TEXT NOT NULL,
    nav_ms REAL,
    data_ms REAL,
    total_ms REAL NOT NULL,
    api_calls INTEGER,
    slowest_api TEXT,
    slowest_ms REAL
);
CREATE INDEX IF NOT EXISTS idx_pages_ts ON page_views(ts);
"""


def _now():
    return datetime.now(timezone.utc).isoformat()


def _dumps(value):
    return json.dumps(value, ensure_ascii=False)


def _key(text):
    return unicodedata.normalize("NFC", text).casefold().strip()


class Store:
    def __init__(self, path=":memory:", init_schema=True, timeout=10.0, cipher=None):
        """path: tệp SQLite, ":memory:", hoặc URL postgresql://... (diacare.pg).
        init_schema=False: chỉ mở kết nối (API mở một kết nối cho mỗi request, schema đã tạo lúc khởi động).

        Các cột chữ chứa thông tin sức khoẻ được mã hoá (diacare.crypto): tên và hồ sơ bệnh nhân, nội dung hội thoại,
        câu hỏi/bản nháp/câu trả lời trong runs, trí nhớ dài hạn, bản tóm tắt, ghi chú, câu hỏi cho bác sĩ.
        """
        self.path = str(path)
        self.cipher = cipher or cipher_for(path)
        if pg.is_url(path):
            self.dialect = "postgres"
            self.conn = pg.PgConnection(self.path, connect_timeout=int(timeout))
        else:
            self.dialect = "sqlite"
            self.conn = sqlite3.connect(self.path, check_same_thread=False, timeout=timeout)
            self.conn.row_factory = sqlite3.Row
        if init_schema:
            self._migrate()

    def enable_wal(self):
        """Cho nhiều kết nối đọc trong lúc một kết nối đang ghi (dịch vụ API). PostgreSQL vốn đã như vậy."""
        if self.dialect == "postgres":
            return "postgres"
        return self.conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]

    def _columns(self, table):
        if self.dialect == "postgres":
            return self.conn.columns(table)
        return {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}

    def _migrate(self):
        if self.dialect == "postgres":
            self.conn.executescript(pg.translate_schema(_SCHEMA))
        else:
            self.conn.executescript(_SCHEMA)
        # DB tạo từ bản cũ: trace_json (vết agent), anchor (dấu đoạn lịch sử đã tóm tắt), rl_event_id (agent RL),
        # user_id (tài khoản API; NULL = hồ sơ tạo từ Streamlit/CLI)
        for table, col, kind in _ADDED_COLUMNS:
            if col not in self._columns(table):
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
        self.conn.commit()

    @contextmanager
    def exclusive(self, name):
        """Khoá loại trừ theo tên cho một đoạn đọc-sửa-ghi (mô hình RL, một phiên chat).
        PostgreSQL: advisory lock, đúng cả khi chạy nhiều tiến trình API. SQLite: khoá trong tiến trình."""
        if self.dialect == "postgres":
            self.conn.advisory_lock(name)
            try:
                yield
            finally:
                self.conn.advisory_unlock(name)
            return
        with _LOCAL_LOCKS_GUARD:
            lock = _LOCAL_LOCKS.setdefault((self.path, name), threading.Lock())
        with lock:
            yield

    def close(self):
        self.conn.close()

    def _e(self, text):
        return self.cipher.enc(text)

    def _d(self, value):
        return self.cipher.dec(value)

    def _row(self, row, *cols):
        """dict(row) với các cột `cols` đã giải mã."""
        if row is None:
            return None
        out = dict(row)
        for c in cols:
            out[c] = self._d(out[c])
        return out

    def save_patient(self, name, profile, user_id=None):
        cur = self.conn.execute(
            "INSERT INTO patients (name, profile_json, created_at, user_id) VALUES (?, ?, ?, ?)",
            (self._e(name), self._e(_dumps(profile)), _now(), user_id),
        )
        self.conn.commit()
        return cur.lastrowid

    def update_patient(self, patient_id, name=None, profile=None):
        if name is not None:
            self.conn.execute("UPDATE patients SET name = ? WHERE id = ?", (self._e(name), patient_id))
        if profile is not None:
            self.conn.execute("UPDATE patients SET profile_json = ? WHERE id = ?",
                              (self._e(_dumps(profile)), patient_id))
        self.conn.commit()

    # ---------- tài khoản (dịch vụ API) ----------
    def create_user(self, email, password_hash, name=None):
        """Trả về id, hoặc None nếu email đã có."""
        try:
            cur = self.conn.execute(
                "INSERT INTO users (email, password_hash, name, created_at) VALUES (?, ?, ?, ?)",
                (email.strip().lower(), password_hash, name, _now()))
        except (sqlite3.IntegrityError, pg.IntegrityError):
            return None
        self.conn.commit()
        return cur.lastrowid

    def get_user(self, user_id):
        row = self.conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None

    def get_user_by_email(self, email):
        row = self.conn.execute("SELECT * FROM users WHERE email = ?", (email.strip().lower(),)).fetchone()
        return dict(row) if row else None

    def patient_owner(self, patient_id):
        row = self.conn.execute("SELECT user_id FROM patients WHERE id = ?", (patient_id,)).fetchone()
        return row["user_id"] if row else None

    def get_session(self, session_id):
        row = self.conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return dict(row) if row else None

    def list_sessions(self, patient_id):
        rows = self.conn.execute(
            "SELECT s.id, s.created_at, COUNT(m.id) AS n_messages FROM sessions s"
            " LEFT JOIN messages m ON m.session_id = s.id WHERE s.patient_id = ?"
            " GROUP BY s.id ORDER BY s.id DESC", (patient_id,)).fetchall()
        return [dict(r) for r in rows]

    def _patient(self, row):
        return {
            "id": row["id"],
            "name": self._d(row["name"]),
            "profile": json.loads(self._d(row["profile_json"])),
            "created_at": row["created_at"],
        }

    def get_patient(self, patient_id):
        row = self.conn.execute("SELECT * FROM patients WHERE id = ?", (patient_id,)).fetchone()
        return self._patient(row) if row else None

    def list_patients(self, user_id=None):
        """user_id=None: mọi hồ sơ (Streamlit, CLI chạy trên máy); có user_id: chỉ hồ sơ của tài khoản đó."""
        if user_id is None:
            rows = self.conn.execute("SELECT * FROM patients ORDER BY id DESC").fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM patients WHERE user_id = ? ORDER BY id DESC",
                                     (user_id,)).fetchall()
        return [self._patient(r) for r in rows]

    def start_session(self, patient_id=None):
        cur = self.conn.execute(
            "INSERT INTO sessions (patient_id, created_at) VALUES (?, ?)", (patient_id, _now())
        )
        self.conn.commit()
        return cur.lastrowid

    def add_message(self, session_id, role, content, rl_event_id=None):
        self.conn.execute(
            "INSERT INTO messages (session_id, role, content, created_at, rl_event_id) VALUES (?, ?, ?, ?, ?)",
            (session_id, role, self._e(content), _now(), rl_event_id),
        )
        self.conn.commit()

    def get_history(self, session_id, limit=50):
        """Tin nhắn trả lời có trọng tâm RL thì kèm `rl_action`, `rl_event_id` (để phạt lặp và để chấm)."""
        rows = self.conn.execute(
            "SELECT m.role, m.content, m.rl_event_id, e.action FROM messages m"
            " LEFT JOIN rl_events e ON e.id = m.rl_event_id"
            " WHERE m.session_id = ? ORDER BY m.id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        out = []
        for r in reversed(rows):
            m = {"role": r["role"], "content": self._d(r["content"])}
            if r["rl_event_id"] is not None:
                m["rl_event_id"], m["rl_action"] = r["rl_event_id"], r["action"]
            out.append(m)
        return out

    # ---- học tăng cường: quyết định, phản hồi và mô hình trực tuyến ----
    def add_rl_event(self, session_id, run_id, rl):
        cur = self.conn.execute(
            "INSERT INTO rl_events (session_id, run_id, ts, state_json, action, propensity, explored, mode,"
            " policy_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (session_id, run_id, _now(), _dumps(rl["state"]), rl["action"], rl["propensity"],
             int(bool(rl.get("explored"))), rl.get("mode"), rl.get("policy_version")),
        )
        self.conn.commit()
        return cur.lastrowid

    @staticmethod
    def _rl_event(row):
        return {"id": row["id"], "session_id": row["session_id"], "run_id": row["run_id"], "ts": row["ts"],
                "state": json.loads(row["state_json"]), "action": row["action"], "propensity": row["propensity"],
                "explored": bool(row["explored"]), "mode": row["mode"], "policy_version": row["policy_version"],
                "reward": row["reward"], "rated_at": row["rated_at"]}

    def get_rl_event(self, event_id):
        row = self.conn.execute("SELECT * FROM rl_events WHERE id = ?", (event_id,)).fetchone()
        return self._rl_event(row) if row else None

    def rate_rl_event(self, event_id, reward):
        """Ghi phần thưởng một lần duy nhất. Trả về sự kiện nếu vừa ghi, None nếu không có hoặc đã chấm."""
        cur = self.conn.execute("UPDATE rl_events SET reward = ?, rated_at = ? WHERE id = ? AND reward IS NULL",
                                (float(reward), _now(), event_id))
        self.conn.commit()
        return self.get_rl_event(event_id) if cur.rowcount == 1 else None

    def rl_events(self, limit=None):
        sql = "SELECT * FROM rl_events ORDER BY id"
        rows = self.conn.execute(sql + (f" DESC LIMIT {int(limit)}" if limit else "")).fetchall()
        return [self._rl_event(r) for r in rows]

    def save_rl_model(self, model, table="rl_model"):
        """rl_model: bandit trọng tâm chat (diacare.rl); coach_model: bảng Q đã học tiếp (diacare.coach)."""
        assert table in ("rl_model", "coach_model")
        self.conn.execute(f"INSERT INTO {table} (id, model_json, updated_at) VALUES (1, ?, ?)"
                          " ON CONFLICT(id) DO UPDATE SET model_json = excluded.model_json,"
                          " updated_at = excluded.updated_at", (_dumps(model), _now()))
        self.conn.commit()

    def add_coach_event(self, patient_id, day, nudge):
        """Lời nhắc Q-learning của một ngày (mỗi người một lời mỗi ngày; gọi lại cùng ngày thì giữ lời cũ).
        Phần thưởng không lưu ở đây: tính lại được từ nhật ký (diacare.coach.day_reward)."""
        self.conn.execute(
            "INSERT INTO coach_events (patient_id, day, state_json, action, propensity, mode, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (patient_id, day) DO NOTHING",
            (patient_id, str(day), _dumps(nudge["state"]), nudge["action"], nudge["propensity"], nudge.get("mode"),
             _now()))
        self.conn.commit()
        return self.coach_events(patient_id, day=day)[-1]

    def coach_events(self, patient_id, day=None):
        sql, args = "SELECT * FROM coach_events WHERE patient_id = ?", [patient_id]
        if day is not None:
            sql += " AND day = ?"
            args.append(str(day))
        rows = self.conn.execute(sql + " ORDER BY day", args).fetchall()
        return [{"day": r["day"], "state": json.loads(r["state_json"]), "action": r["action"],
                 "propensity": r["propensity"], "mode": r["mode"], "learned_reward": r["learned_reward"],
                 "feedback": r["feedback"]}
                for r in rows]

    def claim_checkin(self, patient_id, day, session_id, topic):
        """Lượt trợ lý chủ động hỏi của một ngày (diacare.checkin): mỗi người một lượt mỗi ngày. True nếu vừa giành
        được lượt (lúc đó mới ghi lời mở đầu), False nếu hôm nay đã hỏi rồi (Streamlit chạy lại trang mỗi cú bấm)."""
        cur = self.conn.execute(
            "INSERT INTO checkins (patient_id, day, session_id, topic_json, status, created_at)"
            " VALUES (?, ?, ?, ?, 'open', ?) ON CONFLICT (patient_id, day) DO NOTHING",
            (patient_id, str(day), session_id, _dumps(topic), _now()))
        self.conn.commit()
        return cur.rowcount == 1

    def get_checkin(self, patient_id, day):
        r = self.conn.execute("SELECT * FROM checkins WHERE patient_id = ? AND day = ?",
                              (patient_id, str(day))).fetchone()
        if r is None:
            return None
        return {"day": r["day"], "session_id": r["session_id"], "topic": json.loads(r["topic_json"]),
                "status": r["status"]}

    def close_checkin(self, patient_id, day, status="done"):
        self.conn.execute("UPDATE checkins SET status = ? WHERE patient_id = ? AND day = ?",
                          (status, patient_id, str(day)))
        self.conn.commit()

    # ---------- bữa ăn quét ảnh (agent bữa ăn, Calo Khay) ----------
    def add_meal(self, patient_id, eaten_at, slot, items, carb_g, carb_low, carb_high, kcal=None):
        """items: danh sách món đã xác nhận (tên, gram, carb) — mã hoá như ghi chú, vì là dữ liệu ăn uống cá nhân."""
        if hasattr(eaten_at, "isoformat"):
            eaten_at = eaten_at.isoformat()
        cur = self.conn.execute(
            "INSERT INTO meals (patient_id, eaten_at, slot, items_json, carb_g, carb_low, carb_high, kcal, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (patient_id, eaten_at, slot, self._e(json.dumps(items, ensure_ascii=False)), float(carb_g),
             float(carb_low), float(carb_high), None if kcal is None else float(kcal), _now()))
        self.conn.commit()
        return cur.lastrowid

    def list_meals(self, patient_id):
        rows = self.conn.execute("SELECT * FROM meals WHERE patient_id = ? ORDER BY eaten_at ASC, id ASC",
                                 (patient_id,)).fetchall()
        out = []
        for r in rows:
            m = self._row(r, "items_json")
            m["items"] = json.loads(m.pop("items_json") or "[]")
            out.append(m)
        return out

    def delete_meal(self, meal_id, patient_id):
        self.conn.execute("DELETE FROM meals WHERE id = ? AND patient_id = ?", (meal_id, patient_id))
        self.conn.commit()

    def rate_coach_event(self, patient_id, day, value):
        """👍 (+1) / 👎 (-1) cho lời nhắc của một ngày. Chỉ chấm được trước khi ngày đó được học (learned_reward còn
        trống), vì sau đó phần thưởng đã cập nhật vào bảng Q. True nếu vừa ghi."""
        cur = self.conn.execute("UPDATE coach_events SET feedback = ? WHERE patient_id = ? AND day = ?"
                                " AND learned_reward IS NULL", (int(value), patient_id, str(day)))
        self.conn.commit()
        return cur.rowcount == 1

    def mark_coach_learned(self, patient_id, day, reward):
        """Ghi phần thưởng đã học cho một ngày, đúng một lần. True nếu vừa ghi (chưa ai học ngày này)."""
        cur = self.conn.execute("UPDATE coach_events SET learned_reward = ? WHERE patient_id = ? AND day = ?"
                                " AND learned_reward IS NULL", (float(reward), patient_id, str(day)))
        self.conn.commit()
        return cur.rowcount == 1

    def load_rl_model(self, table="rl_model"):
        assert table in ("rl_model", "coach_model")
        row = self.conn.execute(f"SELECT model_json FROM {table} WHERE id = 1").fetchone()
        return json.loads(row["model_json"]) if row else None

    # ---- trí nhớ dài hạn & tóm tắt hội thoại ----
    def add_memory(self, patient_id, kind, content, source="rule"):
        content = unicodedata.normalize("NFC", content).strip()
        rows = self.conn.execute(
            "SELECT id, content FROM memories WHERE patient_id = ? AND kind = ?", (patient_id, kind)
        ).fetchall()
        for r in rows:
            if _key(self._d(r["content"])) == _key(content):
                self.conn.execute(
                    "UPDATE memories SET updated_at = ?, active = 1 WHERE id = ?", (_now(), r["id"]))
                self.conn.commit()
                return r["id"]
        now = _now()
        cur = self.conn.execute(
            "INSERT INTO memories (patient_id, kind, content, source, created_at, updated_at, active)"
            " VALUES (?, ?, ?, ?, ?, ?, 1)",
            (patient_id, kind, self._e(content), source, now, now),
        )
        self.conn.commit()
        return cur.lastrowid

    def deactivate_memory_by_content(self, patient_id, kind, content):
        """Tắt thông tin đang bật có cùng loại và nội dung (so không phân biệt hoa thường). Trả về số dòng tắt."""
        n = 0
        for r in self.conn.execute("SELECT id, content FROM memories WHERE patient_id = ? AND kind = ? AND active = 1",
                                   (patient_id, kind)).fetchall():
            if _key(self._d(r["content"])) == _key(content):
                self.conn.execute("UPDATE memories SET active = 0, updated_at = ? WHERE id = ?", (_now(), r["id"]))
                n += 1
        self.conn.commit()
        return n

    def list_memories(self, patient_id, active_only=True):
        sql = "SELECT * FROM memories WHERE patient_id = ?"
        if active_only:
            sql += " AND active = 1"
        rows = self.conn.execute(sql + " ORDER BY id ASC", (patient_id,)).fetchall()
        return [{**self._row(r, "content"), "active": bool(r["active"])} for r in rows]

    def deactivate_memory(self, memory_id):
        self.conn.execute(
            "UPDATE memories SET active = 0, updated_at = ? WHERE id = ?", (_now(), memory_id))
        self.conn.commit()

    # ---------- kết quả xét nghiệm ----------
    def add_lab(self, patient_id, test, value, unit=None, source="import"):
        cur = self.conn.execute(
            "INSERT INTO labs (patient_id, test, value, unit, source, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (patient_id, test, float(value), unit, source, _now()))
        self.conn.commit()
        return cur.lastrowid

    def list_labs(self, patient_id):
        rows = self.conn.execute(
            "SELECT * FROM labs WHERE patient_id = ? ORDER BY id ASC", (patient_id,)).fetchall()
        return [dict(r) for r in rows]

    def latest_labs(self, patient_id):
        """Giá trị mới nhất của mỗi loại xét nghiệm, theo thứ tự nhập."""
        latest = {}
        for r in self.list_labs(patient_id):
            latest.pop(r["test"], None)
            latest[r["test"]] = r
        return list(latest.values())

    def clear_labs(self, patient_id):
        self.conn.execute("DELETE FROM labs WHERE patient_id = ?", (patient_id,))
        self.conn.commit()

    # ---------- nhật ký tự theo dõi (đường huyết mg/dL, huyết áp, cân nặng) ----------
    def add_reading(self, patient_id, kind, value, measured_at, value2=None, unit=None, context=None, note=None):
        """measured_at: thời điểm đo (người dùng có thể ghi bù), chuỗi ISO có múi giờ."""
        if hasattr(measured_at, "isoformat"):
            measured_at = measured_at.isoformat()
        cur = self.conn.execute(
            "INSERT INTO readings (patient_id, kind, value, value2, unit, context, measured_at, note, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (patient_id, kind, float(value), None if value2 is None else float(value2), unit, context,
             measured_at, self._e(note), _now()))
        self.conn.commit()
        return cur.lastrowid

    def list_readings(self, patient_id, kind=None):
        sql, args = "SELECT * FROM readings WHERE patient_id = ?", [patient_id]
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        rows = self.conn.execute(sql + " ORDER BY measured_at ASC, id ASC", args).fetchall()
        return [self._row(r, "note") for r in rows]

    def delete_reading(self, reading_id, patient_id):
        self.conn.execute("DELETE FROM readings WHERE id = ? AND patient_id = ?", (reading_id, patient_id))
        self.conn.commit()

    def set_appointment(self, patient_id, date, place=None, note=None):
        """Lịch tái khám sắp tới; lịch mới thay lịch cũ (giữ lại trong bảng để xem lại)."""
        cur = self.conn.execute(
            "INSERT INTO appointments (patient_id, date, place, note, created_at) VALUES (?, ?, ?, ?, ?)",
            (patient_id, str(date), self._e(place), self._e(note), _now()))
        self.conn.commit()
        return cur.lastrowid

    def get_appointment(self, patient_id):
        row = self.conn.execute(
            "SELECT * FROM appointments WHERE patient_id = ? ORDER BY id DESC LIMIT 1", (patient_id,)).fetchone()
        return self._row(row, "place", "note")

    # ---------- mục tiêu đường huyết riêng do bác sĩ đặt (mg/dL); không có dòng = mục tiêu chung ----------
    def set_targets(self, patient_id, pre_lo, pre_hi, post_max, note=None):
        self.conn.execute(
            "INSERT INTO targets (patient_id, pre_lo, pre_hi, post_max, note, updated_at) VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(patient_id) DO UPDATE SET pre_lo = excluded.pre_lo, pre_hi = excluded.pre_hi,"
            " post_max = excluded.post_max, note = excluded.note, updated_at = excluded.updated_at",
            (patient_id, float(pre_lo), float(pre_hi), float(post_max), self._e(note), _now()))
        self.conn.commit()

    def get_targets(self, patient_id):
        row = self.conn.execute("SELECT * FROM targets WHERE patient_id = ?", (patient_id,)).fetchone()
        return self._row(row, "note")

    def clear_targets(self, patient_id):
        self.conn.execute("DELETE FROM targets WHERE patient_id = ?", (patient_id,))
        self.conn.commit()

    def add_doctor_question(self, patient_id, text):
        cur = self.conn.execute(
            "INSERT INTO doctor_questions (patient_id, text, created_at) VALUES (?, ?, ?)",
            (patient_id, self._e(text.strip()), _now()))
        self.conn.commit()
        return cur.lastrowid

    def list_doctor_questions(self, patient_id, include_done=False):
        sql = "SELECT * FROM doctor_questions WHERE patient_id = ?" + ("" if include_done else " AND done = 0")
        return [self._row(r, "text") for r in self.conn.execute(sql + " ORDER BY id ASC", (patient_id,)).fetchall()]

    def get_doctor_question(self, question_id):
        row = self.conn.execute("SELECT * FROM doctor_questions WHERE id = ?", (question_id,)).fetchone()
        return self._row(row, "text")

    def get_reading(self, reading_id):
        row = self.conn.execute("SELECT * FROM readings WHERE id = ?", (reading_id,)).fetchone()
        return self._row(row, "note")

    def get_memory(self, memory_id):
        row = self.conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        return self._row(row, "content")

    def mark_doctor_question(self, question_id, done=True):
        self.conn.execute("UPDATE doctor_questions SET done = ? WHERE id = ?", (int(done), question_id))
        self.conn.commit()

    def save_summary(self, session_id, upto_message_index, content, anchor=None):
        cur = self.conn.execute(
            "INSERT INTO summaries (session_id, upto_message_index, content, created_at, anchor)"
            " VALUES (?, ?, ?, ?, ?)",
            (session_id, upto_message_index, self._e(content), _now(), anchor),
        )
        self.conn.commit()
        return cur.lastrowid

    def get_summary(self, session_id):
        row = self.conn.execute(
            "SELECT * FROM summaries WHERE session_id = ? ORDER BY id DESC LIMIT 1", (session_id,)
        ).fetchone()
        return self._row(row, "content")

    def log_run(self, session_id, state, error=None):
        cur = self.conn.execute(
            "INSERT INTO runs (session_id, ts, question, risk, flags_json, sources_json, draft, final, usage_json, error,"
            " trace_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                _now(),
                self._e(state.question),
                state.risk,
                _dumps(state.flags),
                _dumps([d["source"] for d in state.docs]),
                self._e(state.draft),
                self._e(state.final),
                _dumps(state.usage),
                error,
                _dumps(getattr(state, "trace", [])),
            ),
        )
        self.conn.commit()
        return cur.lastrowid

    def runs(self, limit=100):
        rows = self.conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [
            {
                "id": r["id"],
                "session_id": r["session_id"],
                "ts": r["ts"],
                "question": self._d(r["question"]),
                "risk": r["risk"],
                "flags": json.loads(r["flags_json"] or "[]"),
                "sources": json.loads(r["sources_json"] or "[]"),
                "draft": self._d(r["draft"]),
                "final": self._d(r["final"]),
                "usage": json.loads(r["usage_json"] or "{}"),
                "error": r["error"],
                "trace": json.loads(r["trace_json"] or "[]"),
            }
            for r in rows
        ]

    def run_stats(self):
        rows = self.conn.execute("SELECT flags_json, usage_json, error FROM runs").fetchall()
        flag_counts = {}
        sums = {"prompt_tokens": [], "completion_tokens": [], "seconds": []}
        errors = 0
        for r in rows:
            if r["error"]:
                errors += 1
            for flag in json.loads(r["flags_json"] or "[]"):
                flag_counts[flag] = flag_counts.get(flag, 0) + 1
            usage = json.loads(r["usage_json"] or "{}")
            if usage:
                for key, values in sums.items():
                    if usage.get(key) is not None:
                        values.append(usage[key])

        def avg(values):
            return sum(values) / len(values) if values else None

        return {
            "runs": len(rows),
            "errors": errors,
            "avg_prompt_tokens": avg(sums["prompt_tokens"]),
            "avg_completion_tokens": avg(sums["completion_tokens"]),
            "avg_seconds": avg(sums["seconds"]),
            "flag_counts": flag_counts,
        }

    # ---- nhật ký truy cập và đo thời gian (trang quản trị). Chỉ siêu dữ liệu, không nội dung sức khoẻ ----

    def add_access(self, rows):
        """rows: danh sách dict {ts, method, route, status, ms, ttfb_ms, user_id, patient_id, ip, actor}."""
        for r in rows:
            self.conn.execute(
                "INSERT INTO access_log (ts, method, route, status, ms, ttfb_ms, user_id, patient_id, ip, actor)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (r["ts"], r["method"], r["route"], r["status"], r["ms"], r.get("ttfb_ms"), r.get("user_id"),
                 r.get("patient_id"), r.get("ip"), r.get("actor")))
        self.conn.commit()

    def add_page_view(self, user_id, patient_id, page, nav_ms, data_ms, total_ms, api_calls, slowest_api, slowest_ms):
        self.conn.execute(
            "INSERT INTO page_views (ts, user_id, patient_id, page, nav_ms, data_ms, total_ms, api_calls, slowest_api,"
            " slowest_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (_now(), user_id, patient_id, page, nav_ms, data_ms, total_ms, api_calls, slowest_api, slowest_ms))
        self.conn.commit()

    def purge_audit(self, before_iso):
        """Xoá nhật ký cũ hơn mốc `before_iso` (giữ DB không phình mãi)."""
        for table in ("access_log", "page_views"):
            self.conn.execute(f"DELETE FROM {table} WHERE ts < ?", (before_iso,))
        self.conn.commit()

    _INTERNAL = " AND {a}route NOT LIKE '/admin/%' AND {a}route NOT LIKE '/telemetry/%'"

    def access_rows(self, since_iso, user_id=None, patient_id=None, route=None, min_ms=None, status_min=None,
                    limit=200):
        """Các dòng nhật ký truy cập mới nhất trước, kèm email chủ tài khoản. Mặc định ẩn request của chính trang
        quản trị và đo thời gian trang (chúng làm loãng danh sách); lọc đường dẫn chứa "admin" hoặc "telemetry" thì hiện."""
        sql = ("SELECT a.id, a.ts, a.method, a.route, a.status, a.ms, a.ttfb_ms, a.user_id, a.patient_id, a.ip,"
               " a.actor, u.email AS email FROM access_log a LEFT JOIN users u ON u.id = a.user_id WHERE a.ts >= ?")
        args = [since_iso]
        if user_id is not None:
            sql += " AND a.user_id = ?"
            args.append(user_id)
        if patient_id is not None:
            sql += " AND a.patient_id = ?"
            args.append(patient_id)
        if route:
            sql += " AND a.route LIKE ?"
            args.append("%" + route + "%")
        if not route or not any(k in route for k in ("admin", "telemetry")):
            sql += self._INTERNAL.format(a="a.")
        if min_ms is not None:
            sql += " AND a.ms >= ?"
            args.append(min_ms)
        if status_min is not None:
            sql += " AND a.status >= ?"
            args.append(status_min)
        sql += " ORDER BY a.id DESC LIMIT ?"
        args.append(int(limit))
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def access_samples(self, since_iso, limit=50000):
        """Mẫu (route, status, ms, ttfb, user) để tính phân vị theo đường dẫn."""
        rows = self.conn.execute(
            "SELECT method, route, status, ms, ttfb_ms, user_id, ts FROM access_log WHERE ts >= ?"
            + self._INTERNAL.format(a="") + " ORDER BY id DESC LIMIT ?", (since_iso, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def page_samples(self, since_iso, limit=20000):
        rows = self.conn.execute(
            "SELECT page, nav_ms, data_ms, total_ms, api_calls, slowest_api, slowest_ms FROM page_views"
            " WHERE ts >= ? ORDER BY id DESC LIMIT ?", (since_iso, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def run_traces(self, limit=500):
        """Vết từng bước của các lượt tư vấn gần nhất (chỉ tên agent và mili giây, không đọc nội dung đã mã hoá)."""
        rows = self.conn.execute(
            "SELECT id, ts, error, usage_json, trace_json FROM runs ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [{"id": r["id"], "ts": r["ts"], "error": r["error"], "usage": json.loads(r["usage_json"] or "{}"),
                 "trace": json.loads(r["trace_json"] or "[]")} for r in rows]

    def user_overview(self):
        """Mỗi tài khoản: số hồ sơ và lần hoạt động gần nhất."""
        return [dict(r) for r in self.conn.execute(
            "SELECT u.id, u.email, u.name, u.created_at,"
            " (SELECT COUNT(*) FROM patients p WHERE p.user_id = u.id) AS patients,"
            " (SELECT MAX(a.ts) FROM access_log a WHERE a.user_id = u.id) AS last_seen,"
            " (SELECT COUNT(*) FROM access_log a WHERE a.user_id = u.id) AS requests"
            " FROM users u ORDER BY u.id").fetchall()]
