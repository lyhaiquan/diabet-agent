"""Dịch vụ API cho DiaCare (FastAPI). Giao diện web/điện thoại gọi vào đây; Streamlit vẫn chạy riêng để demo.

Chạy:  uvicorn api.main:app --app-dir src --port 8000      (tài liệu tương tác: http://localhost:8000/docs)

Thiết kế:
- Phần AI nặng (Predictor, Retriever, LLM, KG, tiên nghiệm RL) dựng MỘT lần khi khởi động, dùng chung.
- Mỗi request mở một kết nối DB riêng (SQLite chế độ WAL, hoặc PostgreSQL qua DIACARE_DATABASE_URL).
- Lượt tư vấn của nhiều người chạy song song, tối đa DIACARE_CHAT_CONCURRENCY lượt (mặc định 4; quá thì chờ tối
  đa DIACARE_CHAT_QUEUE_SECONDS rồi trả 503). Ollama tự xếp hàng các câu gửi tới nếu chỉ chạy được từng câu một.
  Hai lượt trong CÙNG một phiên chạy lần lượt (lịch sử và thứ tự tin nhắn). Phản hồi 👍/👎 sửa mô hình RL dưới
  một khoá riêng (đọc-sửa-ghi); với PostgreSQL đó là advisory lock nên đúng cả khi chạy nhiều tiến trình.
- Mọi tài nguyên đều thuộc về một hồ sơ (patient) của một tài khoản; tài nguyên của người khác trả 404.
"""
import base64
import json
import os
import queue
import threading
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel, Field

from api import audit, security
from diacare import checkin, journal, meal_scan, pg, web_ingest
from diacare.coach import NUDGES, daily_nudge, load_coach
from diacare.crypto import key_dir
from diacare.db import Store
from diacare.factory import DEFAULT_DB_PATH, ROOT, build_parts, orchestrator_from_parts
from diacare.llm import warm_in_background
from diacare.labs import (LABELS as LAB_LABELS, LabAgent, classify, import_photo, parse_lab_file,
                          parse_lab_text, unit_text)
from diacare.memory import KIND_LABELS, has_diagnosis
from diacare.ocr import UploadRejected
from diacare.rl import ACTION_LABELS, RLAgent
from diacare.predictor import compare_models
from diacare.rules import FEATURE_RANGES, SafeStream, risk_band, validate_profile
from diacare.samples import LOW_RISK
from diacare import tts
from diacare.speech import (AudioError, decode_wav, has_speech, make_transcriber, parse_spoken_reading,
                            spoken_decimals)
from diacare.state import State
from diacare.visit_report import build_visit_pdf

API_VERSION = "0.1.0"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_AUDIO_BYTES = 4 * 1024 * 1024  # 60 giây WAV 16 kHz 16 bit khoảng 1,9 MB
# Chống dò mật khẩu: kiểm tra TRƯỚC khi băm scrypt (băm là phần tốn CPU). (số lần, cửa sổ giây)
LOGIN_FAILS_PER_EMAIL = (5, 15 * 60)    # sai 5 lần cho một email trong 15 phút
LOGIN_FAILS_PER_IP = (30, 15 * 60)      # sai 30 lần từ một địa chỉ IP (dò nhiều email)
REGISTER_PER_IP = (20, 60 * 60)         # 20 tài khoản mới mỗi giờ từ một IP
DIAGNOSIS_T2D = "đái tháo đường típ 2"
oauth2 = OAuth2PasswordBearer(tokenUrl="/auth/token")


# ---- dựng ứng dụng ------------------------------------------------------------

def create_app(db_path=None, parts=None, secret=None, clock=None, cors_origins=None, transcriber=None,
               speaker=None):
    """db_path: tệp SQLite hoặc URL postgresql://... Mặc định: DIACARE_DATABASE_URL, rồi DIACARE_DB, rồi data/diacare.db.
    Tham số để test: db_path (tệp SQLite tạm), parts (LLM giả lập), secret, clock (giờ cố định)."""
    db_path = str(db_path or os.environ.get("DIACARE_DATABASE_URL") or os.environ.get("DIACARE_DB")
                  or DEFAULT_DB_PATH)

    @asynccontextmanager
    async def lifespan(app):
        if not pg.is_url(db_path):
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        boot = Store(db_path)  # tạo bảng, nâng cấp DB cũ: chỉ làm một lần, trước khi nhận request
        boot.enable_wal()
        boot.close()
        if app.state.secret is None:  # đọc khi khởi động, không phải lúc import (test đặt khoá riêng)
            # khoá nằm cạnh tệp SQLite, hoặc trong DIACARE_KEY_DIR khi dùng PostgreSQL. Trong Docker đó là volume
            # dữ liệu, tách khỏi data/nutrition của ảnh
            app.state.secret = security.load_secret(key_dir(db_path) / "api_secret.key")
        app.state.parts = parts or build_parts()
        warm_in_background(app.state.parts.llm)  # nạp mô hình vào GPU ngay, không đợi người hỏi đầu tiên
        try:
            app.state.audit.purge()  # nhật ký truy cập chỉ giữ 30 ngày
        except Exception:  # noqa: BLE001 - dọn nhật ký lỗi không được chặn việc khởi động
            pass
        yield

    app = FastAPI(title="DiaCare API", version=API_VERSION, lifespan=lifespan,
                  description="Trợ lý tự theo dõi đái tháo đường típ 2 giữa hai lần khám. "
                              "Không chẩn đoán, không kê đơn; không thay thế bác sĩ.")
    app.state.db_path = db_path
    app.state.secret = secret
    app.state.clock = clock or journal.now_vn
    app.state.chat_slots = threading.BoundedSemaphore(int(os.environ.get("DIACARE_CHAT_CONCURRENCY", "4")))
    app.state.chat_wait = float(os.environ.get("DIACARE_CHAT_QUEUE_SECONDS", "120"))
    app.state.limiter = security.RateLimiter(
        clock=(lambda: app.state.clock().timestamp()) if clock is not None else time.time)
    app.state.transcriber = transcriber  # None: nạp PhoWhisper ở lần nói đầu tiên
    app.state.speaker = speaker  # None: nạp giọng đọc Piper ở lần đọc đầu tiên (POST /tts)
    app.state.coach = load_coach()  # agent Q-learning chọn lời nhắc mỗi ngày; None nếu chưa huấn luyện
    origins = cors_origins if cors_origins is not None else [
        o.strip() for o in os.environ.get("DIACARE_CORS", "http://localhost:3000").split(",") if o.strip()]
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=True,
                       allow_methods=["*"], allow_headers=["*"])
    app.state.audit = audit.AccessLogger(db_path)
    # thêm SAU CORS nên là lớp ngoài cùng: đo cả thời gian của các lớp bên trong
    app.add_middleware(audit.AccessLogMiddleware, logger=app.state.audit, secret_of=lambda: app.state.secret)
    _routes(app)
    return app


# ---- phụ thuộc dùng chung -----------------------------------------------------

def get_store(request: Request):
    store = Store(request.app.state.db_path, init_schema=False)
    try:
        yield store
    finally:
        store.close()


def now_of(request: Request):
    return journal.to_vn(request.app.state.clock())


def current_user(request: Request, token: str = Depends(oauth2), store: Store = Depends(get_store)):
    try:
        uid = security.decode_token(token, request.app.state.secret)
    except security.TokenError:
        uid = None
    user = store.get_user(uid) if uid is not None else None
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Phiên đăng nhập không hợp lệ hoặc đã hết hạn.",
                            headers={"WWW-Authenticate": "Bearer"})
    return user


def owned_patient(patient_id: int, user=Depends(current_user), store: Store = Depends(get_store)):
    """Hồ sơ phải thuộc tài khoản đang đăng nhập; của người khác thì trả 404 như không tồn tại."""
    patient = store.get_patient(patient_id)
    if patient is None or store.patient_owner(patient_id) != user["id"]:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy hồ sơ.")
    return patient


def _admin_emails():
    return {e.strip().lower() for e in os.environ.get("DIACARE_ADMIN_EMAILS", "").split(",") if e.strip()}


def is_admin(user):
    return (user["email"] or "").strip().lower() in _admin_emails()


def admin_user(user=Depends(current_user)):
    """Chỉ email nằm trong DIACARE_ADMIN_EMAILS. Không đặt biến thì không ai là quản trị viên."""
    if not is_admin(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Cần quyền quản trị.")
    return user


def _not_found(what="Không tìm thấy."):
    return HTTPException(status.HTTP_404_NOT_FOUND, what)


def _client_ip(request):
    return request.client.host if request.client else "?"


def _throttle(limiter, checks):
    """checks: [(khoá, (số lần, cửa sổ))]. Khoá nào hết lượt thì trả 429 kèm Retry-After."""
    wait = max(limiter.retry_after(key, *rule) for key, rule in checks)
    if wait:
        minutes = max(1, round(wait / 60))
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            f"Thử quá nhiều lần. Vui lòng thử lại sau khoảng {minutes} phút.",
                            headers={"Retry-After": str(wait)})


# ---- dữ liệu vào ---------------------------------------------------------------

class KgIngestIn(BaseModel):
    url: str | None = Field(None, max_length=2000)
    text: str | None = Field(None, max_length=400_000)   # nội dung dán / HTML đã lưu khi trang chặn tải tự động
    title: str | None = Field(None, max_length=300)
    extractor: Literal["rules", "llm", "both"] | None = None
    commit: bool = False                                  # False: chỉ xem trước, không ghi gì


class RegisterIn(BaseModel):
    email: str = Field(min_length=3, max_length=200, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(min_length=8, max_length=200)
    name: str | None = Field(default=None, max_length=100)


class PatientIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    diagnosed: bool = Field(default=False, description="Đã được bác sĩ chẩn đoán ĐTĐ típ 2")
    profile: dict | None = Field(default=None, description="21 chỉ số BRFSS; thiếu chỉ số nào lấy giá trị mẫu")


class PatientPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    profile: dict | None = None


class GlucoseIn(BaseModel):
    value: float = Field(gt=0)
    unit: Literal["mmol/L", "mg/dL"] = "mmol/L"
    context: Literal["fasting", "before_meal", "after_meal", "bedtime", "random"]
    measured_at: datetime | None = Field(default=None, description="Không có múi giờ thì hiểu là giờ Việt Nam")
    note: str | None = Field(default=None, max_length=300)


class BpIn(BaseModel):
    systolic: int
    diastolic: int
    measured_at: datetime | None = None
    note: str | None = Field(default=None, max_length=300)


class WeightIn(BaseModel):
    kg: float
    measured_at: datetime | None = None
    note: str | None = Field(default=None, max_length=300)


class LabTextIn(BaseModel):
    text: str = Field(min_length=1, max_length=5000)


class AppointmentIn(BaseModel):
    date: date
    place: str | None = Field(default=None, max_length=200)
    note: str | None = Field(default=None, max_length=300)


class TargetsIn(BaseModel):
    """Mục tiêu đường huyết riêng do bác sĩ đặt. Đơn vị theo `unit` (mặc định mmol/L)."""
    pre_meal_low: float = Field(gt=0, description="Cận dưới lúc đói / trước ăn")
    pre_meal_high: float = Field(gt=0, description="Cận trên lúc đói / trước ăn")
    post_meal_max: float = Field(gt=0, description="Mức tối đa 1–2 giờ sau ăn")
    unit: Literal["mmol/L", "mg/dL"] = "mmol/L"
    note: str | None = Field(default=None, max_length=200, description="vd tên bác sĩ, ngày dặn")


class CheckinOpenIn(BaseModel):
    session_id: int | None = Field(default=None, description="Phiên đang mở; trống thì dùng phiên gần nhất hoặc tạo mới")


class CheckinReplyIn(BaseModel):
    session_id: int
    text: str = Field(min_length=1, max_length=2000)


class CheckinSaveIn(BaseModel):
    """Số đo trên thẻ xác nhận (lấy nguyên từ `card.reading` của /checkin/reply); người dùng sửa thời điểm, ngày giờ."""
    session_id: int
    reading: dict
    measured_at: datetime = Field(description="Không có múi giờ thì hiểu là giờ Việt Nam")
    context: Literal["fasting", "before_meal", "after_meal", "bedtime", "random"] | None = None
    use_alternative: bool = Field(default=False, description="Chọn cách đọc thứ hai (vd 65 -> 6,5 mmol/L)")


class CheckinCancelIn(BaseModel):
    session_id: int


class MealItemIn(BaseModel):
    cls: str = Field(min_length=1, max_length=60, description="Mã món trong bảng tinh bột (GET /meals/dishes)")
    grams: float = Field(ge=0, le=2000)
    model_grams: float | None = Field(default=None, description="Gram mô hình đưa ra; trống = người dùng tự thêm món")
    gram_method: str | None = Field(default=None, max_length=40)


class MealItemsIn(BaseModel):
    items: list[MealItemIn] = Field(max_length=30)


class MealIn(MealItemsIn):
    eaten_at: datetime = Field(description="Không có múi giờ thì hiểu là giờ Việt Nam")
    slot: Literal["breakfast", "lunch", "dinner", "snack"]


class QuestionIn(BaseModel):
    text: str = Field(min_length=1, max_length=500)


class ChatIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    session_id: int | None = Field(default=None, description="Bỏ trống để mở phiên mới")
    stream: bool = Field(default=False, description="true: trả về luồng Server-Sent Events")
    voice: bool = Field(default=False, description="câu hỏi nói ra ở chế độ trò chuyện bằng giọng nói: trả lời ngắn, "
                                                   "kiểu nói (advisor.VOICE_REMINDER)")


class SpeakIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class FeedbackIn(BaseModel):
    value: Literal["up", "down"]


# ---- chuyển đổi ra JSON ---------------------------------------------------------

def _nudge_out(request, store, patient_id, now):
    """Lời nhắc hôm nay của agent Q-learning (chỉ cho người đã chẩn đoán), cùng lời với Streamlit."""
    coach = request.app.state.coach
    if coach is None or not has_diagnosis(store.list_memories(patient_id)):
        return None
    n = daily_nudge(store, coach, patient_id, now.date())
    rated = n.get("feedback")
    return {"action": n["action"], "label": ACTION_LABELS[n["action"]], "text": NUDGES[n["action"]],
            "rated": None if not rated else ("up" if rated > 0 else "down")}


def _vn(dt):
    return dt.replace(tzinfo=journal.VN_TZ) if dt.tzinfo is None else journal.to_vn(dt)


def _owned_session(store, patient_id, session_id):
    s = store.get_session(session_id)
    if s is None or s["patient_id"] != patient_id:
        raise _not_found("Không tìm thấy phiên.")
    return s


def _meal_items(items):
    """Món gửi lên -> món để tính tinh bột. Gram khác gram mô hình (hoặc món tự thêm) là gram người dùng nhập."""
    table = meal_scan.load_table()
    out, unknown = [], []
    for it in items:
        if it.cls not in table:
            unknown.append(it.cls)
            continue
        same = it.model_grams is not None and round(it.model_grams) == round(it.grams)
        out.append({"cls": it.cls, "name": table[it.cls]["name"], "grams": it.grams,
                    "gram_source": "model" if same else "user", "gram_method": it.gram_method if same else None})
    if unknown:
        raise HTTPException(422, f"Món không có trong bảng: {', '.join(unknown[:5])}")
    return out, table


def _meal_total(items, table):
    total = meal_scan.meal_carbs(items, table)
    total["text"] = meal_scan.carb_text(total).replace("**", "")
    return total


def _patient_out(store, parts, patient):
    memories = store.list_memories(patient["id"])
    risk = float(parts.predictor.predict(patient["profile"]))
    return {"id": patient["id"], "name": patient["name"], "created_at": patient["created_at"],
            "diagnosed": bool(has_diagnosis(memories)), "profile": patient["profile"],
            "risk": {"probability": round(risk, 4), "band": risk_band(risk),
                     "note": "Ước tính từ 21 câu hỏi lối sống (BRFSS); không có ý nghĩa với người đã chẩn đoán."}}


def _targets_of(store, patient_id):
    return journal.resolve_targets(store.get_targets(patient_id))


def _targets_out(store, patient_id):
    row = store.get_targets(patient_id)
    t = journal.resolve_targets(row)
    mmol = (lambda v: round(journal.to_mmol(v), 1))
    return {"custom": t["custom"], "pre_meal_mmol": [mmol(t["pre"][0]), mmol(t["pre"][1])],
            "post_meal_max_mmol": mmol(t["post"]), "hypo_mmol": 3.9,
            "note": row["note"] if row else None, "updated_at": row["updated_at"] if row else None,
            "source": "bác sĩ điều trị (người dùng tự nhập)" if t["custom"] else journal.SOURCE,
            "default": {"pre_meal_mmol": [mmol(journal.PRE_MEAL_TARGET[0]), mmol(journal.PRE_MEAL_TARGET[1])],
                        "post_meal_max_mmol": mmol(journal.POST_MEAL_MAX)},
            "limits_mmol": {k: [mmol(lo), mmol(hi)] for k, (lo, hi) in journal.TARGET_LIMITS.items()}}


def _reading_out(r, targets=None):
    out = {"id": r["id"], "kind": r["kind"], "measured_at": journal.to_vn(r["measured_at"]).isoformat(),
           "note": r["note"]}
    if r["kind"] == "glucose":
        st = journal.classify_glucose(r["value"], r["context"], targets)
        out.update(mgdl=round(r["value"], 1), mmol=round(journal.to_mmol(r["value"]), 1), unit=r["unit"],
                   context=r["context"], context_text=journal.CONTEXTS.get(r["context"]),
                   status=st, status_text=journal.STATUS_TEXT[st])
    elif r["kind"] == "bp":
        st = journal.classify_bp(r["value"], r["value2"])
        out.update(systolic=r["value"], diastolic=r["value2"], status=st, status_text=journal.STATUS_TEXT[st])
    else:
        out.update(kg=r["value"])
    return out


def _messages(items):
    return [{"level": level, "text": text} for level, text in items]


def _when(value, now):
    when = journal.to_vn(value) if value is not None else now
    if when > now + timedelta(minutes=5):
        raise HTTPException(422, "Thời điểm đo không được ở tương lai.")
    return when


def _labs_out(store, patient_id):
    out = []
    diagnosed = has_diagnosis(store.list_memories(patient_id))
    for row in store.list_labs(patient_id):
        c = classify([{"test": row["test"], "value": row["value"], "unit": row["unit"]}])
        if not c:
            continue
        r = c[0]
        if diagnosed and r["test"] == "hba1c":
            judge = "đạt mục tiêu chung (< 7%)" if r["value_std"] < 7 else "cao hơn mục tiêu chung 7%"
        else:
            judge = r["level_text"]
        out.append({"id": row["id"], "test": r["test"], "label": r["label"], "value": r["value_std"],
                    "unit": r["unit_std"], "level": r["level"], "assessment": judge,
                    "source": row["source"], "created_at": journal.to_vn(row["created_at"]).isoformat()})
    return out


def _import_labs(store, patient_id, results):
    saved = LabAgent(store).import_results(patient_id, results, source="import")
    if not saved:
        raise HTTPException(422, "Không tìm thấy chỉ số hợp lệ. Hỗ trợ: HbA1c, đường huyết lúc đói, "
                                 "đường huyết 2 giờ (OGTT), đường huyết bất kỳ.")
    return {"imported": [{"test": r["test"], "label": LAB_LABELS[r["test"]], "value": r["value"],
                          "unit": unit_text(r.get("unit"))} for r in saved],
            "labs": _labs_out(store, patient_id)}


# ---- tư vấn: chạy pipeline 10 agent ----------------------------------------------

def _chat_slot(app):
    """Giữ một suất chạy tư vấn; hết suất trong thời gian chờ thì 503. Người gọi phải trả suất (release)."""
    if not app.state.chat_slots.acquire(timeout=app.state.chat_wait):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "Trợ lý đang trả lời nhiều người cùng lúc. Vui lòng thử lại sau ít phút.",
                            headers={"Retry-After": "30"})


def _run_chat(app, user_id, patient_id, question, session_id, emit=None, voice=False):
    """Chạy một lượt tư vấn trên kết nối DB riêng (dùng được trong luồng phụ của SSE) và lưu tin nhắn.
    emit(event, data): báo bước agent và chữ đã qua bộ lọc an toàn trong lúc chạy.
    Người gọi đã giữ một suất (_chat_slot); hàm này trả suất khi xong, kể cả khi lỗi."""
    store = None
    try:
        store = Store(app.state.db_path, init_schema=False)
        patient = store.get_patient(patient_id)
        if session_id is None:
            session_id = store.start_session(patient_id)
        # hai lượt trong cùng một phiên chạy lần lượt: lượt sau phải thấy câu hỏi và câu trả lời của lượt trước
        with store.exclusive(f"chat-session:{session_id}"):
            if emit:
                emit("session", {"session_id": session_id})
            orch = orchestrator_from_parts(app.state.parts, store, session_id)
            if orch.journal_agent is not None:  # nhật ký tính theo cùng đồng hồ với các endpoint khác
                orch.journal_agent.now = journal.to_vn(app.state.clock())
            history = store.get_history(session_id)
            sent = {"n": 0}

            def on_text(shown):  # SafeStream đưa toàn bộ phần đã duyệt; chỉ gửi phần mới
                emit("token", {"text": shown[sent["n"]:]})
                sent["n"] = len(shown)

            stream = SafeStream(on_text) if emit else None
            state = orch.run(State(question=question, profile=patient["profile"], history=history,
                                   patient_id=patient_id, voice=voice),
                             on_token=stream,
                             on_step=(lambda e: emit("step", e)) if emit else None)
            if stream is not None:
                stream.flush()
            rl = state.rl or {}
            store.add_message(session_id, "user", question)
            store.add_message(session_id, "assistant", state.final, rl_event_id=rl.get("event_id"))
            diagnosed = has_diagnosis(store.list_memories(patient_id))
        return {
            "session_id": session_id,
            "answer": state.final,  # câu trả lời cuối đã qua Rules: giao diện phải thay bản nháp bằng câu này
            "sources": [d["source"] for d in state.docs],
            "flags": list(state.flags),
            "risk": None if diagnosed or state.risk is None else {"probability": round(state.risk, 4),
                                                                  "band": risk_band(state.risk)},
            "focus": {"event_id": rl.get("event_id"), "action": rl.get("action"),
                      "label": ACTION_LABELS.get(rl.get("action"))} if rl.get("action") else None,
            "steps": [{"agent": e["agent"], "detail": e["detail"], "ms": e["ms"]} for e in state.trace],
            # CriticAgent: bản nháp có căn cứ trong ngữ cảnh không (nguồn trích lạ, con số không có trong ngữ cảnh)
            "grounding": state.grounding,
        }
    finally:
        if store is not None:
            store.close()
        app.state.chat_slots.release()


def _sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


# ---- các đường dẫn --------------------------------------------------------------

def _routes(app):  # noqa: C901 - danh sách endpoint, đọc tuần tự dễ hơn tách nhỏ

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/docs")

    @app.get("/health", tags=["hệ thống"])
    def health(request: Request):
        parts = getattr(request.app.state, "parts", None)
        return {"status": "ok", "version": API_VERSION,
                "features": sorted(parts.features) if parts else [],
                "llm": type(parts.llm).__name__ if parts else None}

    # -- tài khoản --
    @app.post("/auth/register", status_code=201, tags=["tài khoản"])
    def register(body: RegisterIn, request: Request, store: Store = Depends(get_store)):
        limiter, ip_key = request.app.state.limiter, ("register-ip", _client_ip(request))
        request.state.actor = body.email.strip().lower()  # nhật ký truy cập: ai đăng ký
        _throttle(limiter, [(ip_key, REGISTER_PER_IP)])
        limiter.hit(ip_key, REGISTER_PER_IP[1])
        uid = store.create_user(body.email, security.hash_password(body.password), body.name)
        if uid is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "Email này đã có tài khoản.")
        return {"access_token": security.create_token(uid, request.app.state.secret), "token_type": "bearer",
                "user": {"id": uid, "email": body.email.strip().lower(), "name": body.name}}

    @app.post("/auth/token", tags=["tài khoản"])
    def login(request: Request, form: OAuth2PasswordRequestForm = Depends(), store: Store = Depends(get_store)):
        """Chuẩn OAuth2 password flow: trường `username` là email. Nút Authorize ở /docs dùng đường này.
        Sai quá 5 lần cho một email (hoặc 30 lần từ một IP) trong 15 phút thì trả 429 kèm Retry-After,
        như nhau dù email có tài khoản hay không."""
        limiter = request.app.state.limiter
        request.state.actor = form.username.strip().lower()  # nhật ký truy cập: email đang thử đăng nhập
        email_key = ("login-email", form.username.strip().lower())
        ip_key = ("login-ip", _client_ip(request))
        _throttle(limiter, [(email_key, LOGIN_FAILS_PER_EMAIL), (ip_key, LOGIN_FAILS_PER_IP)])
        user = store.get_user_by_email(form.username)
        if user is None or not security.verify_password(form.password, user["password_hash"]):
            limiter.hit(email_key, LOGIN_FAILS_PER_EMAIL[1])
            limiter.hit(ip_key, LOGIN_FAILS_PER_IP[1])
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Email hoặc mật khẩu không đúng.",
                                headers={"WWW-Authenticate": "Bearer"})
        limiter.reset(email_key)  # đăng nhập đúng: xoá đếm của email, giữ đếm theo IP
        request.state.user_id = user["id"]
        return {"access_token": security.create_token(user["id"], request.app.state.secret),
                "token_type": "bearer"}

    @app.get("/me", tags=["tài khoản"])
    def me(user=Depends(current_user)):
        return {"id": user["id"], "email": user["email"], "name": user["name"], "created_at": user["created_at"],
                "is_admin": is_admin(user)}

    # -- hồ sơ --
    @app.get("/patients", tags=["hồ sơ"])
    def list_patients(request: Request, user=Depends(current_user), store: Store = Depends(get_store)):
        return [_patient_out(store, request.app.state.parts, p) for p in store.list_patients(user["id"])]

    @app.post("/patients", status_code=201, tags=["hồ sơ"])
    def create_patient(body: PatientIn, request: Request, user=Depends(current_user),
                       store: Store = Depends(get_store)):
        profile = {**LOW_RISK, **(body.profile or {})}
        unknown = set(profile) - set(FEATURE_RANGES)
        errors = validate_profile(profile) + [f"chỉ số không biết: {k}" for k in sorted(unknown)]
        if errors:
            raise HTTPException(422, "; ".join(errors))
        pid = store.save_patient(body.name.strip(), profile, user_id=user["id"])
        if body.diagnosed:
            store.add_memory(pid, "diagnosis", DIAGNOSIS_T2D, source="form")
        return _patient_out(store, request.app.state.parts, store.get_patient(pid))

    @app.get("/patients/{patient_id}", tags=["hồ sơ"])
    def get_patient(request: Request, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        return _patient_out(store, request.app.state.parts, patient)

    @app.patch("/patients/{patient_id}", tags=["hồ sơ"])
    def patch_patient(body: PatientPatch, request: Request, patient=Depends(owned_patient),
                      store: Store = Depends(get_store)):
        profile = None
        if body.profile is not None:
            profile = {**patient["profile"], **body.profile}
            errors = validate_profile(profile) + [f"chỉ số không biết: {k}"
                                                  for k in sorted(set(profile) - set(FEATURE_RANGES))]
            if errors:
                raise HTTPException(422, "; ".join(errors))
        store.update_patient(patient["id"], body.name.strip() if body.name else None, profile)
        return _patient_out(store, request.app.state.parts, store.get_patient(patient["id"]))

    @app.get("/patients/{patient_id}/risk-models", tags=["hồ sơ"])
    def risk_models(patient=Depends(owned_patient)):
        """Cùng một hồ sơ qua ba mô hình dự đoán: MLP học sâu đa nguồn (mặc định), HGB đa nguồn và MLP V1."""
        return {"current": getattr(app.state.parts.predictor, "kind", None),
                "models": compare_models(ROOT / "models", patient["profile"]),
                "note": "Hai bản đa nguồn đã hiệu chỉnh dùng ngưỡng 0,10 / 0,30; MLP V1 chưa hiệu chỉnh dùng 0,20 / 0,50."}

    @app.get("/patients/{patient_id}/memories", tags=["hồ sơ"])
    def memories(patient=Depends(owned_patient), store: Store = Depends(get_store)):
        return [{"id": m["id"], "kind": m["kind"], "kind_text": KIND_LABELS.get(m["kind"], m["kind"]),
                 "content": m["content"], "source": m["source"]} for m in store.list_memories(patient["id"])]

    @app.delete("/patients/{patient_id}/memories/{memory_id}", status_code=204, tags=["hồ sơ"])
    def forget(memory_id: int, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        m = store.get_memory(memory_id)
        if m is None or m["patient_id"] != patient["id"]:
            raise _not_found()
        store.deactivate_memory(memory_id)
        return Response(status_code=204)

    # -- nhật ký --
    @app.post("/patients/{patient_id}/readings/glucose", status_code=201, tags=["nhật ký"])
    def add_glucose(body: GlucoseIn, request: Request, patient=Depends(owned_patient),
                    store: Store = Depends(get_store)):
        mgdl, err = journal.validate_glucose(body.value, body.unit)
        if err:
            raise HTTPException(422, err)
        when = _when(body.measured_at, now_of(request))
        rid = store.add_reading(patient["id"], "glucose", mgdl, when, unit=body.unit, context=body.context,
                                note=(body.note or "").strip() or None)
        targets = _targets_of(store, patient["id"])
        return {"reading": _reading_out(store.get_reading(rid), targets),
                **journal.describe_glucose(mgdl, body.context, body.unit, targets)}

    @app.post("/patients/{patient_id}/readings/bp", status_code=201, tags=["nhật ký"])
    def add_bp(body: BpIn, request: Request, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        err = journal.validate_bp(body.systolic, body.diastolic)
        if err:
            raise HTTPException(422, err)
        when = _when(body.measured_at, now_of(request))
        rid = store.add_reading(patient["id"], "bp", body.systolic, when, value2=body.diastolic, unit="mmHg",
                                note=(body.note or "").strip() or None)
        st = journal.classify_bp(body.systolic, body.diastolic)
        return {"reading": _reading_out(store.get_reading(rid)), "status": st,
                "status_text": journal.STATUS_TEXT[st], "target": "dưới 130/80 mmHg",
                "advice": journal.ADVICE["bp_very_high"][1] if st == "very_high" else None}

    @app.post("/patients/{patient_id}/readings/weight", status_code=201, tags=["nhật ký"])
    def add_weight(body: WeightIn, request: Request, patient=Depends(owned_patient),
                   store: Store = Depends(get_store)):
        err = journal.validate_weight(body.kg)
        if err:
            raise HTTPException(422, err)
        when = _when(body.measured_at, now_of(request))
        rid = store.add_reading(patient["id"], "weight", body.kg, when, unit="kg",
                                note=(body.note or "").strip() or None)
        return {"reading": _reading_out(store.get_reading(rid))}

    @app.get("/patients/{patient_id}/readings", tags=["nhật ký"])
    def list_readings(request: Request, kind: Literal["glucose", "bp", "weight"] | None = None,
                      days: int = Query(30, ge=1, le=366), patient=Depends(owned_patient),
                      store: Store = Depends(get_store)):
        start = now_of(request).date() - timedelta(days=days - 1)
        rows = [r for r in store.list_readings(patient["id"], kind) if journal._day(r) >= start]
        targets = _targets_of(store, patient["id"])
        return [_reading_out(r, targets) for r in reversed(rows)]

    @app.delete("/patients/{patient_id}/readings/{reading_id}", status_code=204, tags=["nhật ký"])
    def delete_reading(reading_id: int, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        r = store.get_reading(reading_id)
        if r is None or r["patient_id"] != patient["id"]:
            raise _not_found()
        store.delete_reading(reading_id, patient["id"])
        return Response(status_code=204)

    @app.get("/patients/{patient_id}/today", tags=["nhật ký"])
    def today(request: Request, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        """Màn hình Hôm nay: cảnh báo từ lần đo 24 giờ qua, nhắc nhở, số liệu 14 ngày."""
        now = now_of(request)
        readings = store.list_readings(patient["id"])
        targets = _targets_of(store, patient["id"])
        s = journal.summarize_glucose(readings, 14, now, targets)
        glu = journal.glucose_rows(readings)
        hba1c = [r for r in _labs_out(store, patient["id"]) if r["test"] == "hba1c"]
        appt = store.get_appointment(patient["id"])
        return {"date": now.date().isoformat(), "name": patient["name"],
                "alerts": _messages(journal.alerts(readings, now=now)),
                "reminders": _messages(journal.reminders(readings, appt, now=now, targets=targets)),
                "last_glucose": _reading_out(glu[-1], targets) if glu else None,
                "targets": _targets_out(store, patient["id"]),
                "in_target_pct_14d": s["in_target_pct"],
                "fasting_mean_mmol_14d": round(journal.to_mmol(s["by_context"]["fasting"]["mean_mgdl"]), 1)
                if "fasting" in s["by_context"] else None,
                "latest_hba1c": hba1c[-1] if hba1c else None,
                "appointment": appt,
                "nudge": _nudge_out(request, store, patient["id"], now)}

    @app.post("/patients/{patient_id}/nudge/feedback", tags=["nhật ký"])
    def nudge_feedback(body: FeedbackIn, request: Request, patient=Depends(owned_patient),
                       store: Store = Depends(get_store)):
        """👍/👎 cho lời nhắc hôm nay của agent Q-learning. Là phần thưởng phụ (±0,3) cộng vào phần thưởng tính từ
        nhật ký khi agent học ngày này (sáng hôm sau); chấm lại trong ngày thì lấy lần cuối."""
        day = now_of(request).date()
        if not store.coach_events(patient["id"], day=day):
            raise _not_found("Hôm nay chưa có lời nhắc nào.")
        if not store.rate_coach_event(patient["id"], day, 1 if body.value == "up" else -1):
            raise HTTPException(409, "Lời nhắc này đã được học, không chấm được nữa.")
        return {"day": day.isoformat(), "value": body.value}

    # -- trợ lý chủ động hỏi (cùng logic với Streamlit: diacare.checkin) --
    @app.post("/patients/{patient_id}/checkin/open", tags=["tư vấn"])
    def checkin_open(body: CheckinOpenIn, request: Request, patient=Depends(owned_patient),
                     store: Store = Depends(get_store)):
        """Gọi khi mở trang Tư vấn. Người đã chẩn đoán: mỗi ngày một lần trợ lý mở lời trước (câu soạn sẵn từ nhật
        ký, không qua LLM) trong phiên trả về. `pending`: phiên này đang đợi câu trả lời cho câu hỏi đó."""
        now = now_of(request)
        sid = body.session_id
        if sid is not None:
            _owned_session(store, patient["id"], sid)
        opened = False
        if has_diagnosis(store.list_memories(patient["id"])) and store.get_checkin(patient["id"], now.date()) is None:
            if sid is None:
                last = next((x for x in store.list_sessions(patient["id"]) if x.get("n_messages")), None)
                sid = last["id"] if last else store.start_session(patient["id"])
            nudge = _nudge_out(request, store, patient["id"], now)
            opened = checkin.open_for_day(store, patient, sid, now, nudge["text"] if nudge else None)
        if sid is None:  # đã mở lời hôm nay (tab khác, hoặc lần gọi trước) mà chưa trả lời: quay về đúng phiên đó
            c = store.get_checkin(patient["id"], now.date())
            if c and c["status"] == "open":
                sid = c["session_id"]
        pending = sid is not None and checkin.pending_topic(store, patient["id"], sid, now) is not None
        return {"session_id": sid, "opened": opened, "pending": pending}

    @app.post("/patients/{patient_id}/checkin/reply", tags=["tư vấn"])
    def checkin_reply(body: CheckinReplyIn, request: Request, patient=Depends(owned_patient),
                      store: Store = Depends(get_store)):
        """Câu trả lời cho câu hỏi chủ động. `handled=false`: giao diện gửi câu này cho /chat như mọi câu hỏi.
        Có `card`: số đo đọc được, CHƯA lưu; giao diện hiện thẻ xác nhận rồi gọi /checkin/save."""
        _owned_session(store, patient["id"], body.session_id)
        now = now_of(request)
        r = checkin.handle_reply(store, patient, body.session_id, body.text, now)
        if r.get("card"):
            r["card"] = {"reading": r["card"]["reading"], "measured_at": r["card"]["when"].isoformat(),
                         "contexts": journal.CONTEXTS}
        r["pending"] = checkin.pending_topic(store, patient["id"], body.session_id, now) is not None
        return r

    @app.post("/patients/{patient_id}/checkin/save", status_code=201, tags=["tư vấn"])
    def checkin_save(body: CheckinSaveIn, request: Request, patient=Depends(owned_patient),
                     store: Store = Depends(get_store)):
        _owned_session(store, patient["id"], body.session_id)
        try:
            reply, err = checkin.save_reading(store, patient["id"], body.session_id, body.reading,
                                              _vn(body.measured_at), now_of(request), context=body.context,
                                              use_alternative=body.use_alternative)
        except (KeyError, TypeError, ValueError):
            reply, err = None, "Số đo chưa hợp lệ."
        if err:
            raise HTTPException(422, err)
        return {"reply": reply}

    @app.post("/patients/{patient_id}/checkin/cancel", tags=["tư vấn"])
    def checkin_cancel(body: CheckinCancelIn, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        _owned_session(store, patient["id"], body.session_id)
        return {"reply": checkin.cancel_card(store, body.session_id)}

    # -- bữa ăn (agent bữa ăn: Calo Khay nhận diện món, DiaCare tính khoảng tinh bột) --
    @app.get("/meals/dishes", tags=["bữa ăn"])
    def meal_dishes(user=Depends(current_user)):
        """Các món có trong bảng tinh bột: 45 lớp Calo Khay nhận diện được và các món người dùng tự thêm."""
        return [{"cls": c, "name": r["name"], "carb_per_100g": r["carb"], "carb_high": r["carb_high"],
                 "manual": r["match"].startswith("nhập tay")} for c, r in meal_scan.load_table().items()]

    @app.post("/meals/scan", tags=["bữa ăn"])
    def meal_scan_photo(image: UploadFile = File(..., description="Ảnh khay cơm JPG/PNG, tối đa 10 MB"),
                        user=Depends(current_user)):
        """Gửi ảnh cho dịch vụ Calo Khay (máy chủ gọi, trình duyệt không gọi thẳng). Trả về món và gram để người dùng
        xác nhận; chưa lưu gì. Ảnh không được lưu."""
        data = image.file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "Ảnh lớn hơn 10 MB.")
        try:
            res = meal_scan.scan(data, image.filename or "khay.jpg", image.content_type or "image/jpeg")
            items = meal_scan.items_from_scan(res, meal_scan.load_table())
            try:  # ảnh có vùng từng món tô màu và đánh số (số = "no" của món); lỗi vẽ thì giao diện hiện ảnh gốc
                annotated = base64.b64encode(meal_scan.annotate(data, items, res.get("image"))).decode("ascii")
            except Exception:  # noqa: BLE001
                annotated = None
        except meal_scan.CaloKhayError as exc:
            raise HTTPException(503, str(exc)) from exc
        finally:
            del data
        for it in items:  # toạ độ đa giác đã vẽ vào ảnh, không cần gửi cho trình duyệt
            it.pop("polygons", None)
        return {"items": items, "warnings": res.get("warnings", []), "annotated_png": annotated}

    @app.post("/patients/{patient_id}/meals/estimate", tags=["bữa ăn"])
    def meal_estimate(body: MealItemsIn, patient=Depends(owned_patient)):
        """Khoảng tinh bột của danh sách món (chưa lưu), để giao diện cập nhật khi người dùng sửa món/gram."""
        items, table = _meal_items(body.items)
        return _meal_total(items, table)

    @app.post("/patients/{patient_id}/meals", status_code=201, tags=["bữa ăn"])
    def meal_add(body: MealIn, request: Request, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        items, table = _meal_items(body.items)
        total = _meal_total(items, table)
        if not total["items"] and not total["uncounted"]:
            raise HTTPException(422, "Chưa có món nào để lưu.")
        eaten = min(_vn(body.eaten_at), now_of(request))
        mid = store.add_meal(patient["id"], eaten, body.slot,
                             total["items"] + [{"name": u, "uncounted": True} for u in total["uncounted"]],
                             total["carb_g"], total["carb_low"], total["carb_high"], total["kcal"])
        return {"id": mid, **total}

    @app.get("/patients/{patient_id}/meals", tags=["bữa ăn"])
    def meal_list(request: Request, days: int = Query(7, ge=1, le=90), patient=Depends(owned_patient),
                  store: Store = Depends(get_store)):
        """Bữa đã ghi, mới nhất trước, kèm lần đo đường huyết 45 phút – 3 giờ sau bữa."""
        now = now_of(request)
        meals = [m for m in store.list_meals(patient["id"])
                 if journal.to_vn(m["eaten_at"]) >= now - timedelta(days=days)]
        targets = _targets_of(store, patient["id"])
        pairs = meal_scan.pair_after_meal(meals, store.list_readings(patient["id"]), targets)
        out = []
        for p in reversed(pairs):
            m = p["meal"]
            since = now - journal.to_vn(m["eaten_at"])
            waiting = (p["reading"] is None and timedelta(minutes=meal_scan.AFTER_MIN) <= since
                       <= timedelta(minutes=meal_scan.AFTER_MAX))
            out.append({"id": m["id"], "eaten_at": journal.to_vn(m["eaten_at"]).isoformat(), "slot": m["slot"],
                        "items": m["items"], "carb_g": m["carb_g"], "carb_low": m["carb_low"],
                        "carb_high": m["carb_high"], "kcal": m["kcal"],
                        "after_meal": meal_scan.after_meal_text(p, targets), "after_meal_status": p["status"],
                        "measure_now": waiting})
        return out

    @app.get("/patients/{patient_id}/meals/advice", tags=["bữa ăn"])
    def meal_advice(request: Request, days: int = Query(14, ge=1, le=90), patient=Depends(owned_patient),
                    store: Store = Depends(get_store)):
        """Gợi ý ăn uống từ đường huyết sau ăn: món nên hạn chế (góp nhiều tinh bột trong các bữa cao sau ăn), món ít
        tinh bột có thể ăn thêm. Tính bằng code (meal_scan.meal_advice), không qua LLM; có hạ đường huyết trong 24 giờ
        qua thì không khuyên ăn bớt (status "hypo")."""
        return meal_scan.meal_advice(store.list_meals(patient["id"]), store.list_readings(patient["id"]),
                                     now=now_of(request), targets=_targets_of(store, patient["id"]), days=days)

    @app.delete("/patients/{patient_id}/meals/{meal_id}", status_code=204, tags=["bữa ăn"])
    def meal_delete(meal_id: int, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        store.delete_meal(meal_id, patient["id"])
        return Response(status_code=204)

    @app.get("/patients/{patient_id}/summary", tags=["nhật ký"])
    def summary(request: Request, days: int = Query(14, ge=1, le=366), patient=Depends(owned_patient),
                store: Store = Depends(get_store)):
        now = now_of(request)
        readings = store.list_readings(patient["id"])
        g = journal.summarize_glucose(readings, days, now, _targets_of(store, patient["id"]))
        to_mmol = (lambda v: None if v is None else round(journal.to_mmol(v), 1))
        return {
            "days": days,
            "glucose": {**{k: g[k] for k in ("n", "days_measured", "hypo", "very_high", "in_target_pct")},
                        "mean_mmol": to_mmol(g["mean_mgdl"]),
                        "by_context": {c: {"n": v["n"], "mean_mmol": to_mmol(v["mean_mgdl"]),
                                           "min_mmol": to_mmol(v["min_mgdl"]), "max_mmol": to_mmol(v["max_mgdl"]),
                                           "in_target_pct": v["in_target_pct"]} for c, v in g["by_context"].items()}},
            "compare_previous": journal.compare_periods(readings, days, now),
            "bp": journal.summarize_bp(readings, days, now),
            "weight": journal.weight_change(readings, days, now),
            "series": [{"t": t.isoformat(), "mmol": round(journal.to_mmol(v), 1), "context": c}
                       for t, v, c in journal.daily_series(readings, days, now)],
            "targets": _targets_out(store, patient["id"]),
        }

    # -- mục tiêu riêng --
    @app.get("/patients/{patient_id}/targets", tags=["nhật ký"])
    def get_targets(patient=Depends(owned_patient), store: Store = Depends(get_store)):
        """Mục tiêu đường huyết đang áp dụng: mục tiêu riêng nếu đã đặt, không thì mục tiêu chung ADA 2024."""
        return _targets_out(store, patient["id"])

    @app.put("/patients/{patient_id}/targets", tags=["nhật ký"])
    def set_targets(body: TargetsIn, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        """Đặt mục tiêu riêng theo lời bác sĩ. Ngưỡng hạ đường huyết (3,9) và rất cao (13,9) không đổi."""
        lo, hi, post = (round(journal.to_mgdl(v, body.unit), 1)
                        for v in (body.pre_meal_low, body.pre_meal_high, body.post_meal_max))
        err = journal.validate_targets(lo, hi, post)
        if err:
            raise HTTPException(422, err)
        store.set_targets(patient["id"], lo, hi, post, (body.note or "").strip() or None)
        return _targets_out(store, patient["id"])

    @app.delete("/patients/{patient_id}/targets", tags=["nhật ký"])
    def clear_targets(patient=Depends(owned_patient), store: Store = Depends(get_store)):
        """Bỏ mục tiêu riêng, quay về mục tiêu chung."""
        store.clear_targets(patient["id"])
        return _targets_out(store, patient["id"])

    # -- xét nghiệm --
    @app.get("/patients/{patient_id}/labs", tags=["xét nghiệm"])
    def labs(patient=Depends(owned_patient), store: Store = Depends(get_store)):
        return _labs_out(store, patient["id"])

    @app.post("/patients/{patient_id}/labs", status_code=201, tags=["xét nghiệm"])
    def labs_from_text(body: LabTextIn, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        return _import_labs(store, patient["id"], parse_lab_text(body.text))

    @app.post("/patients/{patient_id}/labs/file", status_code=201, tags=["xét nghiệm"])
    def labs_from_file(file: UploadFile = File(...), patient=Depends(owned_patient),
                       store: Store = Depends(get_store)):
        """Ảnh chụp hoặc file phiếu xét nghiệm (.png, .jpg, .pdf, .txt, .csv, .json), tối đa 10 MB."""
        data = file.file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "File lớn hơn 10 MB.")
        try:
            results = parse_lab_file(file.filename or "upload.txt", data)
        except UploadRejected as exc:  # quá nhiều trang, ảnh quá nhiều điểm ảnh
            raise HTTPException(413, str(exc)) from exc
        except Exception as exc:  # file hỏng, định dạng lạ, OCR lỗi
            raise HTTPException(422, f"Không đọc được file ({type(exc).__name__}).") from exc
        return _import_labs(store, patient["id"], results)

    @app.post("/patients/{patient_id}/photo", tags=["xét nghiệm", "bữa ăn"])
    def chat_photo(image: UploadFile = File(..., description="Ảnh gửi ở ô chat, JPG/PNG/WEBP, tối đa 10 MB"),
                   patient=Depends(owned_patient), store: Store = Depends(get_store)):
        """Ảnh gửi ở ô chat: đọc ra chỉ số xét nghiệm thì lưu như phiếu xét nghiệm (kind "labs"), không thì gửi Calo
        Khay nhận diện món (kind "meal", chưa lưu gì; giao diện mở trang Bữa ăn để xác nhận). Ảnh không được lưu."""
        data = image.file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "Ảnh lớn hơn 10 MB.")
        name = image.filename or "anh.jpg"
        saved = import_photo(store, patient["id"], name, data)
        if saved:
            return {"kind": "labs",
                    "imported": [{"test": r["test"], "label": LAB_LABELS[r["test"]], "value": r["value"],
                                  "unit": unit_text(r.get("unit"))} for r in saved],
                    "labs": _labs_out(store, patient["id"])}
        try:
            res = meal_scan.scan(data, name, image.content_type or "image/jpeg")
        except meal_scan.CaloKhayError as exc:
            raise HTTPException(503, str(exc)) from exc
        items = meal_scan.items_from_scan(res, meal_scan.load_table())
        try:
            annotated = base64.b64encode(meal_scan.annotate(data, items, res.get("image"))).decode("ascii")
        except Exception:  # noqa: BLE001
            annotated = None
        for it in items:
            it.pop("polygons", None)
        return {"kind": "meal", "items": items, "warnings": res.get("warnings", []), "annotated_png": annotated}

    # -- tái khám --
    @app.get("/patients/{patient_id}/appointment", tags=["tái khám"])
    def get_appointment(patient=Depends(owned_patient), store: Store = Depends(get_store)):
        return store.get_appointment(patient["id"])

    @app.put("/patients/{patient_id}/appointment", tags=["tái khám"])
    def set_appointment(body: AppointmentIn, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        store.set_appointment(patient["id"], body.date.isoformat(), (body.place or "").strip() or None,
                              (body.note or "").strip() or None)
        return store.get_appointment(patient["id"])

    @app.get("/patients/{patient_id}/questions", tags=["tái khám"])
    def questions(include_done: bool = False, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        return [{"id": q["id"], "text": q["text"], "done": bool(q["done"]), "created_at": q["created_at"]}
                for q in store.list_doctor_questions(patient["id"], include_done)]

    @app.post("/patients/{patient_id}/questions", status_code=201, tags=["tái khám"])
    def add_question(body: QuestionIn, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        if not body.text.strip():
            raise HTTPException(422, "Câu hỏi trống.")
        qid = store.add_doctor_question(patient["id"], body.text)
        q = store.get_doctor_question(qid)
        return {"id": q["id"], "text": q["text"], "done": False, "created_at": q["created_at"]}

    @app.post("/patients/{patient_id}/questions/{question_id}/done", tags=["tái khám"])
    def question_done(question_id: int, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        q = store.get_doctor_question(question_id)
        if q is None or q["patient_id"] != patient["id"]:
            raise _not_found()
        store.mark_doctor_question(question_id)
        return {"id": question_id, "done": True}

    @app.get("/patients/{patient_id}/visit-report.pdf", tags=["tái khám"],
             response_class=Response, responses={200: {"content": {"application/pdf": {}}}})
    def visit_report(request: Request, days: int = Query(28, ge=7, le=180), patient=Depends(owned_patient),
                     store: Store = Depends(get_store)):
        now = now_of(request)
        pdf = build_visit_pdf(store, patient["id"], days=days, now=now)
        return Response(pdf, media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="tom_tat_tai_kham_{now:%Y%m%d}.pdf"'})

    # -- tư vấn --
    @app.get("/patients/{patient_id}/sessions", tags=["tư vấn"])
    def sessions(patient=Depends(owned_patient), store: Store = Depends(get_store)):
        return store.list_sessions(patient["id"])

    @app.get("/patients/{patient_id}/sessions/{session_id}/messages", tags=["tư vấn"])
    def session_messages(session_id: int, patient=Depends(owned_patient), store: Store = Depends(get_store)):
        s = store.get_session(session_id)
        if s is None or s["patient_id"] != patient["id"]:
            raise _not_found("Không tìm thấy phiên.")
        out = []
        for m in store.get_history(session_id, limit=500):
            item = {"role": m["role"], "content": m["content"]}
            if m.get("rl_event_id"):
                ev = store.get_rl_event(m["rl_event_id"])
                item["focus"] = {"event_id": m["rl_event_id"], "action": m["rl_action"],
                                 "label": ACTION_LABELS.get(m["rl_action"]),
                                 "rated": None if ev is None or ev["reward"] is None
                                 else ("up" if ev["reward"] > 0 else "down")}
            out.append(item)
        return out

    @app.post("/patients/{patient_id}/chat", tags=["tư vấn"])
    def chat(body: ChatIn, request: Request, user=Depends(current_user), patient=Depends(owned_patient),
             store: Store = Depends(get_store)):
        """Hỏi trợ lý. `stream=false`: trả JSON khi xong. `stream=true`: luồng SSE với các sự kiện
        `session`, `step` (từng agent), `token` (phần chữ mới, đã qua bộ lọc an toàn), `done` (kết quả cuối,
        giống JSON ở chế độ thường; giao diện phải thay phần chữ đã hiện bằng `answer`), `error`."""
        if body.session_id is not None:
            s = store.get_session(body.session_id)
            if s is None or s["patient_id"] != patient["id"]:
                raise _not_found("Không tìm thấy phiên.")
        app_ = request.app
        _chat_slot(app_)  # _run_chat trả suất khi xong
        if not body.stream:
            return _run_chat(app_, user["id"], patient["id"], body.question, body.session_id, voice=body.voice)

        events = queue.Queue()

        def worker():
            try:
                result = _run_chat(app_, user["id"], patient["id"], body.question, body.session_id,
                                   emit=lambda ev, data: events.put((ev, data)), voice=body.voice)
                events.put(("done", result))
            except Exception as exc:  # lỗi trong pipeline: báo cho giao diện, không treo luồng
                events.put(("error", {"message": f"Lỗi hệ thống ({type(exc).__name__}). Vui lòng thử lại."}))
            finally:
                events.put(None)

        # Luồng phụ chạy đến hết và lưu tin nhắn kể cả khi người dùng đóng trang giữa chừng.
        threading.Thread(target=worker, daemon=True).start()

        def gen():
            while (item := events.get()) is not None:
                yield _sse(*item)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/transcribe", tags=["giọng nói"])
    def transcribe(request: Request, audio: UploadFile = File(..., description="WAV PCM 16 bit, tối đa 60 giây"),
                   voice: bool = Query(False, description="chế độ trò chuyện bằng giọng nói: bỏ đoạn chỉ có tiếng "
                                                          "ồn (trả text rỗng), đổi số thập phân đọc bằng chữ"),
                   user=Depends(current_user)):
        """Chuyển lời nói tiếng Việt thành chữ. Âm thanh không được lưu lại.
        `reading` là số đo nghe được trong câu (nếu có), chỉ để giao diện hỏi lại người dùng trước khi lưu."""
        data = audio.file.read(MAX_AUDIO_BYTES + 1)
        if len(data) > MAX_AUDIO_BYTES:
            raise HTTPException(413, "Đoạn ghi âm quá dài.")
        try:
            samples = decode_wav(data)
        except AudioError as exc:
            raise HTTPException(422, str(exc)) from exc
        finally:
            del data
        if voice and not has_speech(samples):  # Whisper "bịa" ra câu khi gặp im lặng: không gửi đi
            return {"text": "", "reading": None, "seconds": 0.0, "audio_seconds": round(len(samples) / 16000, 1)}
        if request.app.state.transcriber is None:
            request.app.state.transcriber = make_transcriber()
        t0 = time.perf_counter()
        text = request.app.state.transcriber(samples)
        if voice and text:
            text = spoken_decimals(text)
        return {"text": text, "reading": parse_spoken_reading(text) if text else None,
                "seconds": round(time.perf_counter() - t0, 2), "audio_seconds": round(len(samples) / 16000, 1)}

    @app.post("/tts", tags=["giọng nói"])
    def speak(body: SpeakIn, request: Request, user=Depends(current_user)):
        """Đọc to câu trả lời bằng giọng tiếng Việt Piper chạy trên máy chủ (offline), trả về WAV. Chữ được chuẩn hoá
        trước (bỏ nhãn nguồn, đọc đơn vị, "6,8" thành "6 phẩy 8"). Không dùng giọng của trình duyệt: Windows không có
        giọng tiếng Việt cục bộ, còn giọng trực tuyến của Edge gửi câu trả lời ra ngoài."""
        if request.app.state.speaker is None:
            request.app.state.speaker = tts.Speaker()
        speaker = request.app.state.speaker
        if not speaker.available:
            raise HTTPException(503, "Máy chủ chưa có giọng đọc tiếng Việt (Piper). Xem hướng dẫn tải trong "
                                     "src/diacare/tts.py.")
        try:
            wav = speaker.wav(body.text)
        except tts.TTSUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc
        if not wav:
            return Response(status_code=204)
        return Response(content=wav, media_type="audio/wav", headers={"Cache-Control": "no-store"})

    @app.post("/feedback/{event_id}", tags=["tư vấn"])
    def feedback(event_id: int, body: FeedbackIn, request: Request, user=Depends(current_user),
                 store: Store = Depends(get_store)):
        """👍/👎 cho trọng tâm tư vấn mà agent học tăng cường đã chọn; agent học ngay từ phản hồi này."""
        ev = store.get_rl_event(event_id)
        s = store.get_session(ev["session_id"]) if ev and ev["session_id"] is not None else None
        if s is None or s["patient_id"] is None or store.patient_owner(s["patient_id"]) != user["id"]:
            raise _not_found("Không tìm thấy lượt tư vấn.")
        parts = request.app.state.parts
        if parts.rl_prior is None:
            raise HTTPException(409, "Agent học tăng cường đang tắt.")
        with store.exclusive("rl-model"):  # đọc mô hình mới nhất, cập nhật, ghi lại: không để hai phản hồi đè nhau
            res = RLAgent(prior=parts.rl_prior, store=store, epsilon=0).feedback(event_id, body.value)
        if res is None:
            raise HTTPException(409, "Lượt này đã được chấm rồi.")
        return res

    _admin_routes(app)


class PageViewIn(BaseModel):
    """Thời gian mở một trang do trình duyệt đo. Chỉ số và tên trang: không có nội dung."""
    page: str = Field(min_length=1, max_length=80)
    nav_ms: float | None = Field(None, ge=0, le=600000)
    data_ms: float | None = Field(None, ge=0, le=600000)
    total_ms: float = Field(ge=0, le=600000)
    api_calls: int | None = Field(None, ge=0, le=1000)
    slowest_api: str | None = Field(None, max_length=120)
    slowest_ms: float | None = Field(None, ge=0, le=600000)
    patient_id: int | None = None


def _admin_routes(app):
    """Trang quản trị: ai vào hồ sơ của ai, request nào chậm, trang nào chậm, agent nào chậm. Chỉ siêu dữ liệu."""

    @app.post("/telemetry/page", status_code=204, tags=["quản trị"])
    def telemetry_page(body: PageViewIn, user=Depends(current_user), store: Store = Depends(get_store)):
        pid = body.patient_id if body.patient_id is not None and store.patient_owner(body.patient_id) == user["id"]             else None  # chỉ nhận hồ sơ của chính tài khoản này
        store.add_page_view(user["id"], pid, body.page, body.nav_ms, body.data_ms, body.total_ms, body.api_calls,
                            body.slowest_api, body.slowest_ms)
        return Response(status_code=204)

    @app.post("/kg/ingest", tags=["đồ thị tri thức"])
    def kg_ingest(body: KgIngestIn, request: Request, _=Depends(admin_user)):
        """Nạp tri thức từ một đường link (hoặc nội dung dán) vào đồ thị tri thức. Chỉ quản trị viên: đồ thị dùng chung
        cho mọi người dùng. commit=false trả các bộ ba để duyệt; commit=true mới lưu và nạp vào đồ thị đang chạy."""
        parts = request.app.state.parts
        if not body.url and not body.text:
            raise HTTPException(422, "Cần url hoặc text.")
        llm = None if body.extractor == "rules" else parts.llm
        try:
            if body.text:
                rec = web_ingest.ingest_text(body.text, body.url or "dan-noi-dung", body.title or "", llm=llm,
                                             foods=web_ingest.load_foods(), extractor=body.extractor)
            else:
                rec = web_ingest.ingest_url(body.url, llm=llm, foods=web_ingest.load_foods(),
                                            extractor=body.extractor)
        except web_ingest.IngestError as e:
            raise HTTPException(422, str(e)) from e
        out = web_ingest.preview(rec)
        if body.commit:
            if parts.graph_agent is None:
                raise HTTPException(409, "Đồ thị tri thức đang tắt (DIACARE_FEATURES không có kg).")
            kb_dir = Path(os.environ.get("DIACARE_KB") or ROOT / "kb")
            out["commit"] = web_ingest.commit_record(rec, parts.graph_agent, kb_dir)
        return out

    @app.get("/kg/web-sources", tags=["đồ thị tri thức"])
    def kg_web_sources(_=Depends(current_user)):
        """Các trang đã nạp vào đồ thị: link, tiêu đề, ngày tải, số bộ ba."""
        kb_dir = Path(os.environ.get("DIACARE_KB") or ROOT / "kb")
        return [{"id": r["id"], "url": r["url"], "domain": r["domain"], "title": r.get("title", ""),
                 "fetched": r.get("fetched"), "extractor": r.get("extractor"), "triples": len(r.get("triples", []))}
                for r in web_ingest.load_records(kb_dir)]

    @app.get("/admin/overview", tags=["quản trị"])
    def admin_overview(request: Request, hours: int = Query(24, ge=1, le=720), _=Depends(admin_user),
                       store: Store = Depends(get_store)):
        request.app.state.audit.flush(2.0)
        since = audit.since_iso(hours)
        return {"hours": hours, "dropped_logs": request.app.state.audit.dropped,
                **audit.overview(store.access_samples(since), store.page_samples(since))}

    @app.get("/admin/routes", tags=["quản trị"])
    def admin_routes_stats(request: Request, hours: int = Query(24, ge=1, le=720), _=Depends(admin_user),
                           store: Store = Depends(get_store)):
        request.app.state.audit.flush(2.0)
        return audit.route_stats(store.access_samples(audit.since_iso(hours)))

    @app.get("/admin/pages", tags=["quản trị"])
    def admin_pages(hours: int = Query(24, ge=1, le=720), _=Depends(admin_user), store: Store = Depends(get_store)):
        return audit.page_stats(store.page_samples(audit.since_iso(hours)))

    @app.get("/admin/agents", tags=["quản trị"])
    def admin_agents(limit: int = Query(200, ge=1, le=2000), _=Depends(admin_user), store: Store = Depends(get_store)):
        return audit.agent_stats(store.run_traces(limit))

    @app.get("/admin/access", tags=["quản trị"])
    def admin_access(request: Request, hours: int = Query(24, ge=1, le=720), user_id: int | None = None,
                     patient_id: int | None = None, route: str | None = Query(None, max_length=80),
                     min_ms: float | None = Query(None, ge=0), errors_only: bool = False,
                     limit: int = Query(200, ge=1, le=1000), _=Depends(admin_user),
                     store: Store = Depends(get_store)):
        request.app.state.audit.flush(2.0)
        rows = store.access_rows(audit.since_iso(hours), user_id, patient_id, route, min_ms,
                                 400 if errors_only else None, limit)
        owners = {}
        for r in rows:  # chủ sở hữu hồ sơ được mở: để thấy "ai vào hồ sơ của ai"
            pid = r["patient_id"]
            if pid is not None and pid not in owners:
                oid = store.patient_owner(pid)
                owner = store.get_user(oid) if oid is not None else None
                owners[pid] = owner["email"] if owner else None
            r["patient_owner"] = owners.get(pid)
        return rows

    @app.get("/admin/logins", tags=["quản trị"])
    def admin_logins(request: Request, hours: int = Query(24, ge=1, le=720), limit: int = Query(200, ge=1, le=1000),
                     _=Depends(admin_user), store: Store = Depends(get_store)):
        request.app.state.audit.flush(2.0)
        rows = store.access_rows(audit.since_iso(hours), route="/auth/", limit=limit)
        return [{"ts": r["ts"], "route": r["route"], "ok": r["status"] in (200, 201), "status": r["status"],
                 "email": r["actor"], "ip": r["ip"]} for r in rows]

    @app.get("/admin/users", tags=["quản trị"])
    def admin_users(_=Depends(admin_user), store: Store = Depends(get_store)):
        return store.user_overview()


app = create_app()
