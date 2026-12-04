import base64
import json
import os
import threading

import matplotlib
import numpy as np
import pandas as pd
import streamlit as st

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from diacare.coach import STATES, coach_from_store, history_rewards, load_coach  # noqa: E402
from diacare.journal import now_vn  # noqa: E402
from diacare.factory import ROOT, build_orchestrator, open_store  # noqa: E402
from diacare.flowviz import flow_html  # noqa: E402
from diacare.kg import subgraph_dot, subgraph_edges  # noqa: E402
from diacare.labs import (LABELS as LAB_LABELS, unit_text, LabAgent, classify, parse_lab_file,  # noqa: E402
                          parse_lab_text, worst_level)
from diacare.llm import warm_in_background  # noqa: E402
from diacare.memory import KIND_LABELS, has_diagnosis  # noqa: E402
from diacare.ocr import UploadRejected  # noqa: E402
from diacare.orchestrator import Orchestrator  # noqa: E402
from diacare.predictor import compare_models  # noqa: E402
from diacare.present import TITLES, present, sources_line, streaming_view  # noqa: E402
from diacare.rl import ACTION_IDS, ACTION_LABELS, off_policy_report  # noqa: E402
from diacare.rules import (BINARY_FEATURES, DISCLAIMER, FEATURE_RANGES, SafeStream, risk_band,  # noqa: E402
                           validate_profile)
from diacare.samples import HIGH_RISK, LOW_RISK  # noqa: E402
from diacare.state import State  # noqa: E402
from diacare.typewriter import Typewriter  # noqa: E402
from journal_ui import render_journal, render_today, render_visit  # noqa: E402
from diacare import tts  # noqa: E402
from diacare.speech import AudioError, decode_wav, has_speech, spoken_decimals  # noqa: E402
import checkin_ui  # noqa: E402
import voice_ui  # noqa: E402
from ui_common import SerialStore, chat_parts as _chat_parts, photo_labs as _photo_labs  # noqa: E402
import meal_ui  # noqa: E402
from meal_ui import render_meal  # noqa: E402

LABELS = {
    "HighBP": "huyết áp cao",
    "HighChol": "cholesterol cao",
    "CholCheck": "đã kiểm tra cholesterol trong 5 năm",
    "BMI": "chỉ số BMI",
    "Smoker": "từng hút ít nhất 100 điếu thuốc",
    "Stroke": "từng bị đột quỵ",
    "HeartDiseaseorAttack": "bệnh mạch vành hoặc nhồi máu cơ tim",
    "PhysActivity": "có vận động trong 30 ngày qua",
    "Fruits": "ăn trái cây hằng ngày",
    "Veggies": "ăn rau hằng ngày",
    "HvyAlcoholConsump": "uống rượu nhiều",
    "AnyHealthcare": "có bảo hiểm y tế",
    "NoDocbcCost": "không đi khám vì chi phí",
    "GenHlth": "sức khỏe chung từ 1 (rất tốt) đến 5 (kém)",
    "MentHlth": "số ngày sức khỏe tinh thần kém trong 30 ngày",
    "PhysHlth": "số ngày sức khỏe thể chất kém trong 30 ngày",
    "DiffWalk": "khó đi bộ hoặc leo cầu thang",
    "Sex": "giới tính",
    "Age": "nhóm tuổi 1-13",
    "Education": "trình độ học vấn 1-6",
    "Income": "thu nhập 1-8",
}
FIELDS = tuple(FEATURE_RANGES)
# Người bệnh chỉ thấy 4 trang; ba trang kỹ thuật chỉ hiện ở chế độ nhà phát triển (DIACARE_DEV=1 hoặc nút gạt).
USER_PAGES = ("Hôm nay", "Nhật ký", "Bữa ăn", "Tư vấn", "Tái khám")
DEV_PAGES = ("Hoạt động agent", "Tri thức từ web", "Lịch sử", "Thống kê")


def render_web_kg(base):
    """Dán một đường link (ví dụ bài Long Châu, Vinmec, MedlinePlus): hệ tải trang, trích bộ ba, người dùng duyệt rồi
    nạp vào đồ thị tri thức đang chạy (networkx hoặc Neo4j)."""
    from pathlib import Path

    from diacare import web_ingest as w
    st.subheader("Nạp tri thức từ đường link vào đồ thị")
    st.caption("Hệ tải trang, bóc nội dung chính, bỏ câu có dấu hiệu chèn lệnh, rồi trích bộ ba (chủ thể, quan hệ, "
               "đối tượng). Mỗi bộ ba phải kèm một câu có nguyên văn trong bài; thực thể được nối vào nút sẵn có "
               "(ĐTĐ típ 2, yếu tố nguy cơ, triệu chứng, món ăn). Cạnh lấy từ web là lời của trang, được ghi nguồn.")
    if base.graph_agent is None:
        st.warning("Đồ thị tri thức đang tắt (DIACARE_FEATURES không có kg).")
        return
    url = st.text_input("Đường link", placeholder="https://nhathuoclongchau.com.vn/bai-viet/...")
    with st.expander("Trang chặn tải tự động? Dán nội dung hoặc tải tệp HTML đã lưu"):
        pasted = st.text_area("Nội dung bài viết", height=150)
        up = st.file_uploader("Tệp HTML / TXT", type=["html", "htm", "txt"])
    extractor = st.radio("Cách trích", ("both", "rules", "llm"), horizontal=True,
                         format_func={"both": "Luật + LLM", "rules": "Chỉ luật", "llm": "Chỉ LLM"}.get)
    if st.button("Trích xuất", type="primary", disabled=not (url or pasted or up)):
        llm = None if extractor == "rules" else base.llm
        with st.spinner("Đang tải và trích bộ ba (LLM 3B mất khoảng 10 giây cho mỗi 2.500 ký tự)..."):
            try:
                raw = up.getvalue().decode("utf-8", errors="replace") if up else pasted
                if raw:
                    rec = w.ingest_text(raw, url or (up.name if up else "dan-noi-dung"), llm=llm,
                                        foods=w.load_foods(), extractor=extractor)
                else:
                    rec = w.ingest_url(url, llm=llm, foods=w.load_foods(), extractor=extractor)
                st.session_state["web_kg_rec"] = rec
            except w.IngestError as e:
                st.error(str(e))
    rec = st.session_state.get("web_kg_rec")
    if rec:
        st.markdown(f"**{rec['title'] or rec['url']}**  \n{rec['url']}")
        st.caption(f"Bộ trích: {rec['extractor']} · {rec['chars']:,} ký tự · {rec['n_raw']} bộ ba thô → giữ "
                   f"{len(rec['triples'])}, loại {len(rec['rejected'])} · bỏ {rec['injected_lines_dropped']} dòng "
                   "nghi chèn lệnh".replace(",", "."))
        st.dataframe([{"Chủ thể": t["s_name"], "Quan hệ": w.REL_VI.get(t["relation"], t["relation"]),
                       "Đối tượng": t["o_name"], "Nút": f"{t['s_id']} → {t['o_id']}", "Câu gốc": t["evidence"]}
                      for t in rec["triples"]], hide_index=True, use_container_width=True)
        if rec["rejected"]:
            with st.expander(f"{len(rec['rejected'])} bộ ba bị loại và lý do"):
                st.dataframe([{"Chủ thể": t.get("subject"), "Quan hệ": t.get("relation"),
                               "Đối tượng": t.get("object"), "Lý do": t["reason"]} for t in rec["rejected"]],
                             hide_index=True, use_container_width=True)
        if rec["triples"] and st.button(f"Nạp {len(rec['triples'])} bộ ba vào đồ thị"):
            kb_dir = Path(os.environ.get("DIACARE_KB") or ROOT / "kb")
            res = w.commit_record(rec, base.graph_agent, kb_dir)
            st.success(f"Đã thêm {res['edges_added']} cạnh vào đồ thị ({res['backend']}). Hỏi thử ở trang Tư vấn; "
                       "nội dung bài được Retriever đọc ở lần khởi động sau.")
            st.session_state.pop("web_kg_rec", None)
            if res["backend"] == "neo4j":
                from diacare.kg import WEB_CYPHER
                st.code(WEB_CYPHER.strip(), language="cypher")
    srcs = w.load_records(Path(os.environ.get("DIACARE_KB") or ROOT / "kb"))
    if srcs:
        st.markdown("**Các trang đã nạp**")
        st.dataframe([{"Trang": r["domain"], "Tiêu đề": r.get("title", ""), "Ngày tải": r.get("fetched"),
                       "Bộ ba": len(r.get("triples", [])), "Link": r["url"]} for r in srcs],
                     hide_index=True, use_container_width=True)


def dev_mode():
    return bool(st.session_state.get("dev_mode", os.environ.get("DIACARE_DEV") == "1"))


def is_diagnosed(store, patient_id):
    return patient_id is not None and has_diagnosis(store.list_memories(patient_id))


@st.cache_resource
def load_parts(kb, db, llm_kind, embed_kind, log, features, kg_kind=""):
    """Build predictor/retriever/llm/store once per configuration (args are cache keys; config is read from env)."""
    store = SerialStore(open_store())
    base = build_orchestrator(store=store)
    _warm_up(base)
    return base, store


def _warm_up(base):
    """Làm sẵn những việc chỉ chậm ở lần đầu, để lần đầu mở từng trang không phải chờ (đo 2026-11-25 trên bản sao DB):
    lần dự đoán đầu của mô hình nguy cơ (trang Tư vấn, 1,8 giây) và nạp thư viện biểu đồ altair cho st.line_chart
    (trang Thống kê, 2,4 giây). Dự đoán chạy ngay (nhanh khi đã có mô hình); altair nạp ở luồng nền."""
    warm_in_background(getattr(base, "llm", None))  # nạp mô hình ngôn ngữ vào GPU ở luồng nền
    try:
        base.predictor.predict(LOW_RISK)
        compare_models(ROOT / "models", LOW_RISK)
    except Exception:  # noqa: BLE001  (thiếu tệp mô hình: lỗi thật sẽ hiện khi dùng)
        pass

    def load_altair():
        try:
            import altair  # noqa: F401
        except Exception:  # noqa: BLE001
            pass
    threading.Thread(target=load_altair, daemon=True).start()


def new_orchestrator(base, store, session_id):
    return Orchestrator(base.predictor, base.retriever, base.llm, log_path=base.log_path,
                        store=store, session_id=session_id,
                        nutrition_agent=getattr(base, "nutrition_agent", None),
                        memory_agent=getattr(base, "memory_agent", None),
                        summarizer_llm=getattr(base, "summarizer_llm", None),
                        lab_agent=getattr(base, "lab_agent", None),
                        graph_agent=getattr(base, "graph_agent", None),
                        rl_agent=getattr(base, "rl_agent", None),
                        journal_agent=getattr(base, "journal_agent", None))


def _env_key():
    return tuple(os.environ.get(k, "") for k in
                 ("DIACARE_KB", "DIACARE_DB", "DIACARE_LLM", "DIACARE_EMBED",
                  "DIACARE_LOG", "DIACARE_FEATURES", "DIACARE_KG"))


# ---- sidebar ----------------------------------------------------------------

def _default(f, sample):
    if f == "BMI":
        return float(sample[f])
    if f in BINARY_FEATURES and f != "Sex":
        return bool(sample[f])
    return sample[f]


def _load_sample(sample):
    for f in FIELDS:
        st.session_state[f"f_{f}"] = _default(f, sample)


def _save_patient(store):
    profile = {}
    for f in FIELDS:
        v = st.session_state[f"f_{f}"]
        profile[f] = float(v) if f == "BMI" else int(v)
    errors = validate_profile(profile)
    if errors:
        st.session_state["form_errors"] = errors
        return
    st.session_state["form_errors"] = []
    name = (st.session_state.get("f_name") or "").strip() or "Bệnh nhân mới"
    pid = store.save_patient(name, profile)
    if st.session_state.get("f_diagnosed"):
        store.add_memory(pid, "diagnosis", "đái tháo đường típ 2", source="form")
    st.session_state["patient_sel"] = pid


def _form_field(f):
    lo, hi = FEATURE_RANGES[f]
    label = f"{f}: {LABELS[f]}"
    key = f"f_{f}"
    if f == "Sex":
        st.selectbox(label, [0, 1], format_func=lambda v: "Nam" if v else "Nữ", key=key)
    elif f in BINARY_FEATURES:
        st.checkbox(label, key=key)
    elif f == "BMI":
        st.number_input(label, min_value=float(lo), max_value=float(hi), step=0.1, key=key)
    else:
        st.number_input(label, min_value=int(lo), max_value=int(hi), step=1, key=key)


def start_new_session(store, patient_id):
    st.session_state["session_id"] = store.start_session(patient_id)
    st.session_state["session_patient"] = patient_id
    st.session_state["meta"] = {}


def _render_memories(store, patient_id):
    facts = store.list_memories(patient_id)
    if not facts:
        return
    st.subheader("Thông tin đã biết")
    for fact in facts:
        c1, c2 = st.columns([4, 1])
        c1.caption(f"{KIND_LABELS.get(fact['kind'], fact['kind'])}: {fact['content']}")
        if c2.button("Xoá", key=f"del_mem_{fact['id']}"):
            store.deactivate_memory(fact["id"])
            st.rerun()


LEVEL_ICON = {"normal": "🟢", "prediabetes": "🟡", "diabetes": "🔴", "low": "🔵", "unclassified": "⚪"}


def _import_labs(store, patient_id, source="text"):
    """Nhập kết quả xét nghiệm. source="file": gọi ngay khi chọn tệp (on_change của ô tải tệp); "text": nút
    "Nhập kết quả" cho chữ gõ tay. Trước đây tệp chỉ được đọc khi bấm nút nằm dưới ô gõ chữ: người dùng chọn ảnh
    phiếu rồi chuyển trang, Streamlit bỏ tệp đang chọn, kết quả không được lưu (báo lỗi 2026-11-25)."""
    results = []
    upload = st.session_state.get("lab_file")
    try:
        if source == "file":
            if upload is None:  # bấm dấu x bỏ tệp
                return
            results += parse_lab_file(upload.name, upload.getvalue())
        else:
            results += parse_lab_text(st.session_state.get("lab_text", ""))
    except UploadRejected as exc:  # quá nhiều trang, ảnh quá lớn
        st.session_state["lab_msg"] = ("error", str(exc))
        return
    except Exception as exc:  # file hỏng / không đọc được
        st.session_state["lab_msg"] = ("error", f"Không đọc được file: {type(exc).__name__}")
        return
    saved = LabAgent(store).import_results(patient_id, results, source="import")
    if saved:
        names = ", ".join(LAB_LABELS[r["test"]] for r in saved)
        where = f" từ tệp {upload.name}" if source == "file" else ""
        st.session_state["lab_msg"] = ("success", f"Đã lưu {len(saved)} chỉ số{where}: {names}.")
        if source == "text":
            st.session_state["lab_text"] = ""
    else:
        what = "trong ảnh hoặc tệp này" if source == "file" else "trong đoạn chữ"
        st.session_state["lab_msg"] = (
            "warning", f"Không tìm thấy chỉ số hợp lệ {what}, chưa lưu gì. Hỗ trợ: HbA1c, đường huyết lúc đói, "
                       "đường huyết 2 giờ (OGTT), đường huyết bất kỳ. Ảnh mờ hoặc chụp nghiêng thì gõ thẳng vào ô "
                       "bên dưới.")


def render_sidebar(store):
    for f in FIELDS:
        st.session_state.setdefault(f"f_{f}", _default(f, LOW_RISK))
    with st.sidebar:
        st.header("Bệnh nhân")
        patients = store.list_patients()
        patient_id = None
        if patients:
            ids = [p["id"] for p in patients]
            if st.session_state.get("patient_sel") not in ids:
                st.session_state["patient_sel"] = ids[0]
            names = {p["id"]: f"#{p['id']} {p['name']}" for p in patients}
            patient_id = st.selectbox("Chọn bệnh nhân", ids, format_func=names.get, key="patient_sel")
        else:
            st.caption("Chưa có bệnh nhân. Hãy tạo hồ sơ mới bên dưới.")
        if patient_id is not None and (
            "session_id" not in st.session_state or st.session_state.get("session_patient") != patient_id
        ):
            start_new_session(store, patient_id)
        if patient_id is not None and st.button("Bắt đầu phiên mới", key="new_session"):
            start_new_session(store, patient_id)
        if patient_id is not None:
            _render_memories(store, patient_id)
        st.toggle("Chế độ nhà phát triển", key="dev_mode", value=os.environ.get("DIACARE_DEV") == "1",
                  help="Hiện log agent, đồ thị tri thức, số liệu kỹ thuật và ba trang Hoạt động agent, Lịch sử, "
                       "Thống kê.")
        st.divider()
        with st.expander("Tạo hồ sơ mới", expanded=not patients):
            if dev_mode():
                c1, c2 = st.columns(2)
                c1.button("Nạp hồ sơ mẫu thấp", on_click=_load_sample, args=(LOW_RISK,))
                c2.button("Nạp hồ sơ mẫu cao", on_click=_load_sample, args=(HIGH_RISK,))
            with st.form("patient_form"):
                st.text_input("Tên", key="f_name")
                st.checkbox("Đã được bác sĩ chẩn đoán đái tháo đường típ 2", key="f_diagnosed")
                st.caption("21 câu hỏi lối sống bên dưới dùng để ước tính nguy cơ (bộ câu hỏi BRFSS của CDC). "
                           "Nếu đã được chẩn đoán, có thể để mặc định.")
                for f in FIELDS:
                    _form_field(f)
                st.form_submit_button("Lưu hồ sơ", on_click=_save_patient, args=(store,))
        for err in st.session_state.get("form_errors", []):
            st.error(err)
    return patient_id


# ---- chat -------------------------------------------------------------------

BAND_COLOR = {"thấp": "green", "trung bình": "orange", "cao": "red"}
LAB_BADGE = {"low": ("blue", "hạ đường huyết"), "diabetes": ("red", "ngưỡng tiểu đường"),
             "prediabetes": ("orange", "tiền tiểu đường"), "normal": ("green", "bình thường")}


def _trace_line(e):
    return f"**{e['agent']}** · {e['detail']} · `{e['ms']:.0f} ms`"


def _render_trace(trace):
    if not trace:
        st.caption("(không có dữ liệu)")
        return
    st.dataframe([{"Bước": i + 1, "Agent": e["agent"], "Đã làm gì": e["detail"], "ms": e["ms"]}
                  for i, e in enumerate(trace)], hide_index=True, width="stretch")


KG_REL_LABEL = {"claims_risk": "tài liệu nói", "associated_with": "dữ liệu BRFSS đo", "shares_genes": "gen chung (PrimeKG)"}


def _render_kg(kg):
    """Đồ thị con mà Graph agent đã đọc cho câu hỏi này: yếu tố -> ĐTĐ típ 2, ba loại cạnh, có nguồn."""
    if not kg or not kg.get("factors"):
        return
    facts = kg.get("facts") or []
    with st.expander(f"Đồ thị tri thức đã dùng ({len(kg['factors'])} yếu tố, {kg.get('backend', 'kg')})"):
        if facts:
            st.graphviz_chart(subgraph_dot(facts), width="stretch")
            st.caption("Nét đứt cam: tài liệu nêu là yếu tố nguy cơ · nét liền xanh dương: tỉ số chênh BRFSS sau "
                       "hiệu chỉnh · chấm xanh lá: số gen chung với ĐTĐ típ 2 theo PrimeKG (cơ chế chung, "
                       "không phải mức nguy cơ).")
            st.dataframe([{"Yếu tố": r["factor"], "Cạnh": KG_REL_LABEL[r["rel"]], "Nguồn": r["source"],
                           "Nội dung": r["detail"]} for r in subgraph_edges(facts)],
                         hide_index=True, width="stretch")
        st.markdown("**Khối ngữ cảnh gửi cho LLM**")
        for line in kg.get("lines") or []:
            st.caption("- " + line)
        if kg.get("query"):
            st.markdown("**Truy vấn Cypher đã chạy trên Neo4j** (mỗi yếu tố một lần, `$fid` = " +
                        ", ".join(f"`{f}`" for f in kg["factors"]) + ")")
            st.code(kg["query"], language="cypher")


def _render_meta(meta, dev=True, diagnosed=False, cited=False):
    flags = meta.get("flags", [])
    if "small_talk" in flags or "out_of_scope" in flags:  # câu chào / ngoài chủ đề: không dự đoán, không hiện nguy cơ
        return
    if not dev:  # người bệnh: chỉ cần biết câu trả lời dựa trên tài liệu nào, không cần log agent hay nguy cơ BRFSS
        lab_level = meta.get("lab_level")
        if lab_level in ("diabetes", "low") and not diagnosed or lab_level == "low" or "symptom_referral" in flags:
            st.warning("Có dấu hiệu cần đi khám. Hãy liên hệ bác sĩ, đừng chỉ dựa vào trợ lý này.")
        # Câu trả lời đã có chú thích nguồn thì dòng nguồn nằm ngay dưới bài; không thì kể tài liệu đã tra.
        titles = list(dict.fromkeys(TITLES.get(s.removesuffix(".txt"), s) for s in meta.get("sources", [])))
        if titles and not cited:
            st.caption("Tài liệu đã tham khảo: " + "; ".join(titles))
        return
    risk = meta.get("risk")
    parts = []
    if risk is not None:
        band = risk_band(risk)
        who = meta.get("patient") or "hồ sơ"
        parts.append(f"Nguy cơ theo hồ sơ {who}: :{BAND_COLOR[band]}-badge[{band} · {risk:.1%}]")
    else:
        parts.append("Nguy cơ: :gray-badge[chưa tính]")
    lab_level = meta.get("lab_level")
    if lab_level in LAB_BADGE:
        color, text = LAB_BADGE[lab_level]
        parts.append(f"Xét nghiệm: :{color}-badge[{text}]")
    badges = " ".join(f":orange-badge[{f}]" for f in flags) or "không có cờ"
    st.markdown(" · ".join(parts) + f" · Cờ: {badges}")
    if risk is not None and risk_band(risk) != "cao" and (
            lab_level in ("diabetes", "low") or "symptom_referral" in flags):
        st.caption("Mức nguy cơ chỉ do mô hình tính từ 21 câu hỏi lối sống trong hồ sơ (dữ liệu BRFSS), "
                   "không dùng xét nghiệm hay triệu chứng. Hai thứ đó được xét riêng bằng cờ ở trên, "
                   "và chúng quan trọng hơn: hãy đi khám.")
    sources = meta.get("sources", [])
    st.caption("Nguồn: " + (", ".join(sources) if sources else "(không có)"))
    trace = meta.get("trace") or []
    if trace:
        with st.expander(f"Agent đã làm gì ({len(trace)} bước, {sum(e['ms'] for e in trace) / 1000:.1f} s)"):
            for e in trace:
                st.markdown(_trace_line(e))
    _render_kg(meta.get("kg"))
    with st.expander("Chi tiết kỹ thuật"):
        if "context_near_limit" in flags:
            st.warning("Ngữ cảnh gần chạm giới hạn num_ctx, câu trả lời có thể bị cắt.")
        st.markdown("**Bản nháp của mô hình**")
        st.write(meta.get("draft") or "(trống)")
        rl = meta.get("rl")
        if rl and rl.get("action"):
            st.markdown(f"**Agent RL:** `{rl['action']}` · {rl['label']} · {rl['mode']} · điểm {rl['q_value']:+.2f}"
                        f" · xác suất chọn {rl['propensity']:.2f} · chính sách {rl['policy_version']}")
            st.caption("Ba trọng tâm điểm cao nhất: " + ", ".join(f"{ACTION_LABELS[a]} ({q:+.2f})"
                                                                 for a, q in rl["ranking"]))
        nutrition = meta.get("nutrition")
        if nutrition:
            st.markdown("**Bảng dinh dưỡng (USDA, khẩu phần ước lượng)**")
            st.dataframe([{"Món": i["name"], "Gram": i["grams"], "kcal": i["kcal"], "Carb (g)": i["carb_g"],
                           "Xơ (g)": i["fiber_g"], "Đường (g)": i["sugar_g"]} for i in nutrition["items"]],
                         hide_index=True)
        u = meta.get("usage") or {}
        cols = st.columns(5)
        for col, (label, key) in zip(cols, [
            ("Prompt tokens", "prompt_tokens"), ("Completion tokens", "completion_tokens"),
            ("Giây", "seconds"), ("num_ctx", "num_ctx"), ("Ước lượng prompt", "est_prompt_tokens"),
        ]):
            col.metric(label, u.get(key, "-"))


def _streaming(text, cursor=" ▌"):
    """Chữ đang stream: không thoáng hiện nhãn tên tệp nguồn (câu cuối sẽ có chú thích ¹ ²)."""
    if text.endswith(cursor):
        return streaming_view(text[: -len(cursor)]) + cursor
    return streaming_view(text)


def _render_answer(content, dev):
    """Người bệnh thấy bài có chú thích nguồn và lời miễn trừ in nhỏ; chế độ nhà phát triển thấy nguyên văn."""
    if dev:
        st.write(content)
        return False
    body, notes, disclaimer = present(content)
    st.markdown(body)
    if notes:
        st.caption(sources_line(notes))
    if disclaimer:
        st.caption(DISCLAIMER)
    return bool(notes)


def _ask(store, base, patient, question, status=None, box=None, voice=False):
    """status: khung tiến trình agent (st.status); box: chỗ hiện chữ đang stream (st.empty)."""
    sid = st.session_state["session_id"]
    history = store.get_history(sid)
    assistant_index = len(history) + 1  # chỉ số tin nhắn trả lời sau khi lưu
    orch = new_orchestrator(base, store, sid)
    on_step = (lambda e: status.markdown(_trace_line(e))) if status is not None else None
    # Chỉ hiện từng câu đã qua bộ lọc an toàn: lời khuyên đổi thuốc không kịp hiện ra dù một giây.
    # Typewriter gõ phần đã được duyệt ra từng từ một để chữ chảy đều thay vì nhảy cả câu.
    typer = Typewriter(lambda t: box.markdown(_streaming(t))) if box is not None else None
    stream = SafeStream(typer) if box is not None else None
    state = orch.run(State(question=question, profile=patient["profile"], history=history,
                           patient_id=patient["id"], voice=voice), on_token=stream, on_step=on_step)
    if stream is not None:
        stream.flush()
        typer.finish()
    if status is not None:
        total = sum(e["ms"] for e in state.trace) / 1000
        status.update(label=f"Các agent đã xong: {len(state.trace)} bước, {total:.1f} s",
                      state="error" if "system_error" in state.flags else "complete", expanded=False)
    store.add_message(sid, "user", question)
    store.add_message(sid, "assistant", state.final, rl_event_id=(state.rl or {}).get("event_id"))
    st.session_state.setdefault("meta", {})[assistant_index] = {
        "risk": state.risk, "flags": list(state.flags), "sources": [d["source"] for d in state.docs],
        "draft": state.draft, "usage": dict(state.usage), "nutrition": state.nutrition,
        "kg": state.kg, "rl": state.rl,
        "trace": list(state.trace), "lab_level": worst_level(state.labs),
        "patient": f"#{patient['id']} {patient['name']}",
    }


@st.cache_resource
def _speaker():
    return tts.Speaker()


def _warm_voice():
    """Nạp sẵn mô hình nghe (khoảng 25 giây lần đầu) và giọng đọc ngay khi bật chế độ giọng nói, ở luồng nền, để câu
    nói đầu tiên không phải chờ."""
    if st.session_state.get("voice_warm"):
        return
    st.session_state["voice_warm"] = True
    speaker, transcriber = _speaker(), checkin_ui._transcriber()

    def warm():
        try:
            transcriber(np.zeros(16000, dtype=np.float32))
            if speaker.available:
                speaker.wav("xin chào")
        except Exception:  # noqa: BLE001  (lỗi thật sẽ hiện ở lượt nói đầu tiên)
            pass
    threading.Thread(target=warm, daemon=True).start()


def _voice_reply(store, sid):
    """Câu trợ lý cần đọc to ở lượt này (nếu có) -> {"id", "audio" (WAV base64), "note"} cho nút micro.
    Đọc: câu trả lời mới của trợ lý (đã qua Rules), hoặc lời nhắc kiểm tra thẻ số đo, hoặc "chưa nghe rõ"."""
    say = st.session_state.pop("voice_say", None)
    after = st.session_state.get("speak_after")
    if say is None and after is not None:
        history = store.get_history(sid, limit=500)
        if len(history) > after and history[-1]["role"] == "assistant":
            say = history[-1]["content"]
        elif st.session_state.get(checkin_ui.CARD):
            summary = st.session_state[checkin_ui.CARD]["reading"].get("summary", "số đo")
            say = f"Mình nghe được {summary}. Bạn kiểm tra thẻ bên dưới rồi bấm Lưu vào nhật ký nhé."
        st.session_state.pop("speak_after", None)
    if say:
        n = st.session_state.get("voice_reply_n", 0) + 1
        st.session_state["voice_reply_n"] = n
        audio, note = None, ""
        try:
            wav = _speaker().wav(say)
            audio = base64.b64encode(wav).decode() if wav else None
        except tts.TTSUnavailable as e:
            note = str(e)
        st.session_state["voice_reply"] = {"id": n, "audio": audio, "note": note}
    return st.session_state.get("voice_reply")


def _voice_question(utterance):
    """Đoạn ghi âm từ nút micro -> câu hỏi (chữ), hoặc None (đã hẹn đọc "chưa nghe rõ")."""
    try:
        samples = decode_wav(base64.b64decode(utterance["wav"]))
    except (AudioError, KeyError, ValueError):
        samples = None
    text = None
    if samples is not None and has_speech(samples):
        with st.spinner("Đang nghe..."):
            text = checkin_ui._transcriber()(samples)
    if not text:
        st.session_state["voice_say"] = "Mình chưa nghe rõ, bạn nói lại giúp mình nhé."
    return spoken_decimals(text) if text else None


def render_chat(store, base, patient_id):
    if patient_id is None:
        st.info("Hãy tạo hoặc chọn một bệnh nhân ở thanh bên để bắt đầu tư vấn.")
        return
    patient = store.get_patient(patient_id)
    if dev_mode():
        band = risk_band(base.predictor.predict(patient["profile"]))
        st.caption(f"Bệnh nhân: #{patient['id']} {patient['name']} · hồ sơ nguy cơ {band} · "
                   f"Phiên {st.session_state['session_id']} · Đổi bệnh nhân hoặc lưu hồ sơ mới ở thanh bên")
        with st.expander("So sánh các mô hình dự đoán trên hồ sơ này"):
            rows = compare_models(ROOT / "models", patient["profile"])
            st.table([{"Mô hình": r["name"], "Dữ liệu học": r["trained_on"],
                       "Xác suất": f"{r['probability']:.1%}", "Mức": r["band"],
                       "Đã hiệu chỉnh": "có" if r["calibrated"] else "chưa"} for r in rows])
            st.caption("Ba mô hình xếp hạng người dùng gần như nhau (AUC 0,83). Bản mặc định là MLP học sâu đa nguồn "
                       "đã hiệu chỉnh (ECE 0,004), dùng ngưỡng 0,10 / 0,30; HGB đa nguồn là mốc so sánh. Xác suất "
                       "MLP V1 chưa hiệu chỉnh (ECE 0,23) nên dùng ngưỡng 0,20 / 0,50. Đổi mô hình: "
                       "DIACARE_PREDICTOR=multisource hoặc v1.")
    else:
        st.caption("Hỏi về ăn uống, vận động, thuốc, kết quả xét nghiệm. Trợ lý không chẩn đoán và không khuyên "
                   "đổi thuốc; mọi thay đổi điều trị cần hỏi bác sĩ.")
    sid = st.session_state["session_id"]
    # Trợ lý chủ động hỏi (diacare.checkin): mỗi ngày mở lời một lần cho người đã chẩn đoán
    checkin_ui.maybe_open(store, patient, sid, is_diagnosed(store, patient_id))
    voice_mode = st.toggle(
        "🎙️ Trò chuyện bằng giọng nói", key="voice_mode",
        help="Nói chuyện rảnh tay: bấm nút micro to, cứ nói, nói xong trợ lý tự trả lời, đọc to rồi nghe tiếp. "
             "Số đo đường huyết nói ra vẫn hiện thẻ để bạn bấm Lưu.")
    utterance = None
    if voice_mode:
        _warm_voice()
        utterance = voice_ui.voice_chat(
            reply=_voice_reply(store, sid), key="voice_chat",
            hint="Lần đầu bật có thể chờ khoảng 30 giây để nạp mô hình nghe. Trình duyệt sẽ hỏi quyền dùng micro.")
    raw = st.chat_input("Nhập câu hỏi, bấm micro để nói, hoặc đính kèm ảnh bữa ăn hay phiếu xét nghiệm",
                        accept_audio=True, audio_sample_rate=16000,
                        accept_file=True, file_type=["jpg", "jpeg", "png", "webp"], max_upload_size=10)
    question, photo, audio = _chat_parts(raw)
    notice = st.session_state.pop("chat_notice", None)
    if notice:
        getattr(st, notice[0])(notice[1])
    lab_saved = _photo_labs(store, patient_id, photo) if photo is not None else None
    if lab_saved:  # ảnh phiếu xét nghiệm: lưu như ở trang Nhật ký, không đưa sang nhận diện món ăn
        names = ", ".join(f"{LAB_LABELS[r['test']]} {r['value']:g} {unit_text(r.get('unit')) or ''}".strip() for r in lab_saved)
        st.session_state["chat_notice"] = (
            "success", f"Ảnh này là phiếu xét nghiệm: đã lưu {len(lab_saved)} chỉ số ({names}) vào Nhật ký → "
                       "Xét nghiệm. Bạn có thể hỏi trợ lý ý nghĩa các chỉ số này.")
        st.rerun()
    if photo is not None:  # ảnh bữa ăn: nhận diện món rồi sang trang Bữa ăn để xác nhận
        err = meal_ui.start_scan(photo, meal_ui._table())
        if err:
            st.error(err)
        else:
            st.session_state["goto_page"] = "Bữa ăn"
            st.rerun()
        question = None
    if audio is not None:  # micro của ô chat: hiện chữ nghe được để sửa rồi mới gửi (ô bên dưới)
        checkin_ui.hear(audio)
        question = None
    if utterance:  # nút micro to: gửi ngay câu nghe được; câu trả lời được đọc to ở lượt vẽ sau
        question = _voice_question(utterance)
        st.session_state["speak_after"] = len(store.get_history(sid, limit=500))
        if question is None:
            st.rerun()  # đọc "chưa nghe rõ" rồi nghe tiếp
    if question and checkin_ui.handle_input(store, patient, sid, question):
        question = None  # là câu trả lời số đo / "chưa đo": đã xử lý, không gửi cho pipeline tư vấn
        if utterance:
            st.rerun()  # để nút micro đọc câu trả lời soạn sẵn / lời nhắc kiểm tra thẻ
    _render_messages(store, base)
    checkin_ui.render_card(store, patient, sid)
    spoken = None if question else checkin_ui.voice_reply(store, patient, sid)
    if spoken:  # trả lời câu hỏi chủ động bằng giọng: cùng đường với câu gõ chữ
        if checkin_ui.handle_input(store, patient, sid, spoken):
            st.rerun()
        question = spoken
    if question:
        with st.chat_message("user"):
            st.write(question)
        with st.chat_message("assistant"):
            status = st.status("Các agent đang xử lý...", expanded=True)
            box = st.empty()
            _ask(store, base, patient, question, status, box, voice=bool(utterance))
        st.rerun()  # vẽ lại từ lịch sử để có câu trả lời cuối (đã qua Rules) và phần chi tiết


def _on_rl_feedback(agent, event_id):
    value = st.session_state.get(f"rl_fb_{event_id}")
    if value is None:
        return
    res = agent.feedback(event_id, "up" if value == 1 else "down")
    if res:
        st.toast(f"Đã ghi nhận. Agent RL vừa học từ phản hồi này (chính sách {res['policy_version']}).")


def _render_rl_feedback(store, base, event_id):
    """Hỏi người dùng trọng tâm do agent RL chọn có hợp không; 👍/👎 là phần thưởng để agent học."""
    agent = getattr(base, "rl_agent", None)
    ev = store.get_rl_event(event_id)
    if agent is None or ev is None:
        return
    text = f"Trọng tâm tư vấn do agent học tăng cường chọn: **{ACTION_LABELS[ev['action']]}** ({ev['mode']})"
    if ev["reward"] is not None:
        st.caption(text + f" · bạn đã chấm {'👍' if ev['reward'] > 0 else '👎'}")
        return
    st.caption(text + ". Trọng tâm này có hợp với bạn không?")
    st.feedback("thumbs", key=f"rl_fb_{event_id}", on_change=_on_rl_feedback, args=(agent, event_id))


def _render_messages(store, base=None):
    meta = st.session_state.get("meta", {})
    dev = dev_mode()
    diagnosed = is_diagnosed(store, st.session_state.get("session_patient"))
    for i, m in enumerate(store.get_history(st.session_state["session_id"])):
        with st.chat_message(m["role"]):
            info = meta.get(i)
            flags = info["flags"] if info else []
            cited = False
            if "system_error" in flags:
                st.error(m["content"])
            elif m["role"] == "assistant":
                cited = _render_answer(m["content"], dev)
            else:
                st.write(m["content"])
            if "invalid_input" in flags:
                st.warning("Dữ liệu hồ sơ chưa hợp lệ.")
            # Trọng tâm do agent RL chọn và nút 👍/👎 là thông tin cho nhà phát triển, không hiện với người bệnh.
            if dev and m["role"] == "assistant" and m.get("rl_event_id") and base is not None:
                _render_rl_feedback(store, base, m["rl_event_id"])
            if m["role"] == "assistant" and info:
                _render_meta(info, dev=dev, diagnosed=diagnosed, cited=cited)


def render_history(store):
    rows = store.runs(limit=100)
    if not rows:
        st.info("Chưa có lượt chạy nào.")
        return
    df = pd.DataFrame([{
        "Thời gian": r["ts"], "Câu hỏi": r["question"],
        "Nguy cơ": risk_band(r["risk"]) if r["risk"] is not None else "",
        "Cờ": ", ".join(r["flags"]), "Nguồn": ", ".join(r["sources"]), "Lỗi": r["error"] or "",
    } for r in rows])
    st.dataframe(df, width="stretch")


def render_agents(store):
    """Xem lại log từng bước agent của các lượt chạy (lưu trong bảng runs, cột trace_json)."""
    rows = [r for r in store.runs(limit=200) if r["trace"]]
    if not rows:
        st.info("Chưa có lượt chạy nào có log agent. Hãy hỏi một câu ở trang Tư vấn.")
        return
    label = {r["id"]: f"#{r['id']} · {r['ts'][:19].replace('T', ' ')} · {(r['question'] or '')[:60]}" for r in rows}
    run_id = st.selectbox("Chọn lượt chạy", list(label), format_func=label.get, key="agent_run")
    run = next(r for r in rows if r["id"] == run_id)
    st.subheader("Sơ đồ phát lại lượt chạy")
    st.caption("Phát lại từ log thật (trace_json): chấm sáng đi từ Orchestrator tới từng agent theo đúng thứ tự "
               "và thời gian đã ghi. Agent mờ là agent không chạy ở lượt này.")
    # st.iframe: st.html lọc mất SVG và script. Dữ liệu log chỉ được gán bằng textContent trong sơ đồ.
    st.iframe(flow_html(run["trace"], run["question"], run["draft"], run["final"], run["flags"],
                        uid=f"dcflow{run['id']}", page=True), height="content")
    st.subheader("Bảng từng bước")
    c = st.columns(3)
    c[0].metric("Số bước", len(run["trace"]))
    c[1].metric("Tổng thời gian (s)", f"{sum(e['ms'] for e in run['trace']) / 1000:.2f}")
    c[2].metric("Cờ", len(run["flags"]))
    _render_trace(run["trace"])
    with st.expander("Câu hỏi, bản nháp và câu trả lời cuối"):
        st.markdown(f"**Câu hỏi:** {run['question']}")
        st.markdown("**Bản nháp của Advisor:**")
        st.write(run["draft"] or "(trống)")
        st.markdown("**Sau Rules:**")
        st.write(run["final"] or "(trống)")
    st.subheader("Thời gian trung bình mỗi agent")
    totals = {}
    for r in rows:
        for e in r["trace"]:
            totals.setdefault(e["agent"], []).append(e["ms"])
    avg = {a: sum(v) / len(v) for a, v in totals.items()}
    fig, ax = plt.subplots(figsize=(5, 2.5))
    ax.barh(list(avg), list(avg.values()))
    ax.set_xlabel("ms (trung bình)")
    ax.invert_yaxis()
    fig.tight_layout()
    st.pyplot(fig)
    plt.close(fig)
    st.caption(f"Tính trên {len(rows)} lượt chạy gần nhất. Advisor gồm cả thời gian LLM viết câu trả lời.")


def _render_rl_stats(store, base):
    """Agent RL: số quyết định, số phản hồi, phần thưởng theo trọng tâm, và đánh giá ngoài chính sách."""
    agent = getattr(base, "rl_agent", None)
    if agent is None:
        return
    events = store.rl_events()
    rep = off_policy_report(events, agent.model)
    st.subheader("Agent học tăng cường")
    c = st.columns(4)
    c[0].metric("Quyết định đã ghi", rep["n_events"])
    c[1].metric("Phản hồi 👍/👎", rep["n_rated"])
    c[2].metric("Phần thưởng TB đã nhận", "-" if rep["logged_mean_reward"] is None else f"{rep['logged_mean_reward']:+.2f}")
    c[3].metric("Ước lượng SNIPS chính sách hiện tại", "-" if rep["snips"] is None else f"{rep['snips']:+.2f}")
    st.caption(f"Chính sách {agent.version}: khởi động từ tiên nghiệm, đã học thêm {agent.model.n_updates} phản hồi. "
               f"Tỉ lệ thăm dò {agent.epsilon:.2f}. SNIPS ước lượng phần thưởng nếu luôn chọn theo chính sách hiện "
               "tại, tính lại từ các lượt đã ghi (cần đủ phản hồi mới đáng tin).")
    if rep["by_action"]:
        st.dataframe([{"Trọng tâm": ACTION_LABELS[a], "Số phản hồi": v["n"], "Phần thưởng TB": v["mean_reward"]}
                      for a, v in rep["by_action"].items()], hide_index=True)
    modes = {}
    for e in events:
        modes[e["mode"]] = modes.get(e["mode"], 0) + 1
    if modes:
        st.caption("Cách chọn: " + ", ".join(f"{k} {v}" for k, v in modes.items()))


def render_stats(store, base=None):
    stats = store.run_stats()

    def fmt(v):
        return "-" if v is None else f"{v:.1f}"

    c = st.columns(5)
    c[0].metric("Số lượt chạy", stats["runs"])
    c[1].metric("Số lỗi", stats["errors"])
    c[2].metric("Prompt tokens TB", fmt(stats["avg_prompt_tokens"]))
    c[3].metric("Completion tokens TB", fmt(stats["avg_completion_tokens"]))
    c[4].metric("Giây TB", fmt(stats["avg_seconds"]))
    counts = stats["flag_counts"]
    if counts:
        fig, ax = plt.subplots(figsize=(5, 2.5))
        ax.bar(list(counts), list(counts.values()))
        ax.set_ylabel("Số lần")
        plt.setp(ax.get_xticklabels(), rotation=30, ha="right")
        fig.tight_layout()
        st.pyplot(fig)
        plt.close(fig)
    _render_q_coach(store)
    if base is not None:
        _render_rl_stats(store, base)


def _render_q_coach(store):
    """Agent Q-learning nhắc việc hằng ngày: kết quả trên dữ liệu mô phỏng, chính sách học được, lịch sử nhắc."""
    prior = load_coach()
    if prior is None:
        return
    coach = coach_from_store(store, prior)  # bản đã học tiếp từ nhật ký, chưa có thì bản huấn luyện sẵn
    st.subheader("Agent Q-learning: lời nhắc hằng ngày")
    meta = coach.meta or {}
    cov = coach.coverage()
    online = int(meta.get("online_updates", 0))
    c = st.columns(3)
    c[0].metric("Ngày học sẵn (mô phỏng)", meta.get("transitions", "?"))
    c[1].metric("Ngày học tiếp từ nhật ký", online,
                help="Mỗi khi mở tab Hôm nay, agent học từ những ngày đã kết thúc của người đó: phần thưởng tính "
                     "từ nhật ký của ngày đó, rồi một bước Q-learning. Mỗi ngày học một lần.")
    c[2].metric("Ô (trạng thái, hành động) có dữ liệu", f"{cov['cells_seen']}/{cov['cells_total']}")
    st.caption(f"Bảng Q xuất phát từ {meta.get('transitions', '?')} ngày của {meta.get('patients', '?')} người "
               f"bệnh ({meta.get('source', '')}), học ngoài chính sách, γ = {coach.gamma}; sau đó học tiếp trực "
               f"tuyến từ nhật ký trong ứng dụng ({online} ngày). Dữ liệu phủ {cov['states_seen']}/"
               f"{cov['states_total']} trạng thái.")
    ev_path = ROOT / "data" / "rl_demo" / "eval.json"
    if ev_path.exists():
        ev = json.loads(ev_path.read_text(encoding="utf-8"))
        st.dataframe([{"Chính sách": k, "Tổng thưởng TB / người": v["mean_return"],
                       "KTC 95%": f"[{v['ci95'][0]}; {v['ci95'][1]}]", "Tỉ lệ ngày có đo": v["logged_days"],
                       "Số đo đạt mục tiêu": v["in_target"]}
                      for k, v in ev["eval_on_new_simulated_patients"].items()], hide_index=True)
        st.caption(ev.get("note", ""))
    rows = []
    for i, s in enumerate(STATES):
        if coach.counts[i].sum():
            st_ = {"adherence": s[0], "control": s[1], "prev": s[2], "urgent": False}
            a = coach.act(st_)[0]
            rows.append({"Đo 3 ngày qua": s[0], "Kiểm soát": s[1], "Nhắc hôm qua": s[2],
                         "Lời nhắc chọn": ACTION_LABELS[a], "Q": round(float(coach.q[i, ACTION_IDS.index(a)]), 2),
                         "Số ngày dữ liệu": int(coach.counts[i].sum())})
    with st.expander(f"Chính sách học được ({len(rows)} trạng thái có dữ liệu)"):
        st.dataframe(rows, hide_index=True)
    pid = st.session_state.get("session_patient")
    hist = history_rewards(store, pid, store.get_targets(pid), today=now_vn().date()) if pid else []
    if hist:
        st.markdown(f"**Lịch sử lời nhắc của người bệnh đang chọn** ({len(hist)} ngày)")
        df = pd.DataFrame([{"Ngày": h["day"], "Lời nhắc": ACTION_LABELS[h["action"]], "Cách chọn": h["mode"],
                            "Phần thưởng": h["reward"],
                            "Đã học": "có" if h.get("learned_reward") is not None else "chưa"} for h in hist])
        df["Tổng thưởng tích lũy"] = df["Phần thưởng"].cumsum()
        st.line_chart(df.set_index("Ngày")["Tổng thưởng tích lũy"])
        st.dataframe(df, hide_index=True)


_NO_TRANSLATE_JS = """<script>
(() => {  // IIFE: script chạy lại mỗi lần rerun, khai báo const toàn cục sẽ báo lỗi "already declared"
const d = window.parent.document;
d.documentElement.lang = "vi";
d.documentElement.setAttribute("translate", "no");
d.documentElement.classList.add("notranslate");
if (!d.querySelector('meta[name="google"]')) {
  const m = d.createElement("meta"); m.name = "google"; m.content = "notranslate"; d.head.appendChild(m);
}
})();
</script>"""


def _no_auto_translate():
    """Streamlit khai báo trang là tiếng Anh nên Chrome tự 'dịch' chữ Việt ("Chi tiết kỹ thuật" -> "Chim ™").
    Đặt lang=vi và translate=no cho trang cha để trình duyệt không dịch."""
    st.html(_NO_TRANSLATE_JS, unsafe_allow_javascript=True)


def main():
    st.set_page_config(page_title="DiaCare-MAS", layout="wide")
    _no_auto_translate()
    st.title("DiaCare")
    st.caption("Trợ lý tự theo dõi đái tháo đường típ 2 giữa hai lần khám. Không thay thế bác sĩ.")
    if os.environ.get("DIACARE_LLM") == "demo" or os.environ.get("DIACARE_EMBED") == "hash":
        st.info("Chế độ demo đang bật: mô hình ngôn ngữ giả lập hoặc embedding băm, chỉ dùng để thử giao diện.")
    base, store = load_parts(*_env_key())
    patient_id = render_sidebar(store)
    # Dùng nút chọn trang thay cho st.tabs: st.chat_input chỉ được ghim xuống đáy màn hình
    # (kiểu ChatGPT) khi nằm ở cấp ngoài cùng, không ở trong tab/cột/expander.
    pages = USER_PAGES + (DEV_PAGES if dev_mode() else ())
    if "goto_page" in st.session_state:  # ảnh gửi trong ô chat -> mở trang Bữa ăn (đặt trước khi vẽ nút chọn trang)
        st.session_state["page"] = st.session_state.pop("goto_page")
    if st.session_state.get("page") not in pages:  # vừa tắt chế độ nhà phát triển khi đang ở trang kỹ thuật
        st.session_state["page"] = pages[0]
    page = st.radio("Trang", pages, horizontal=True, key="page", label_visibility="collapsed")
    if page == "Hôm nay":
        render_today(store, patient_id)
    elif page == "Nhật ký":
        render_journal(store, patient_id, _import_labs)
    elif page == "Bữa ăn":
        render_meal(store, patient_id)
    elif page == "Tái khám":
        render_visit(store, patient_id)
    elif page == "Tư vấn":
        render_chat(store, base, patient_id)
    elif page == "Hoạt động agent":
        render_agents(store)
    elif page == "Tri thức từ web":
        render_web_kg(base)
    elif page == "Lịch sử":
        render_history(store)
    else:
        render_stats(store, base)


main()
