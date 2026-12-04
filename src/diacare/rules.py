import math
import re
import unicodedata

# Ngưỡng cho xác suất ĐÃ HIỆU CHỈNH của Predictor (MLP đa nguồn, tỉ lệ nền khoảng 14%):
# cao >= 0,30 (gấp đôi tỉ lệ nền; trên tập kiểm tra BRFSS 2015 nhóm này gồm 15,8% người, 42,7% trong số đó có ĐTĐ),
# thấp < 0,10 (53,8% người, chỉ 3,0% có ĐTĐ). HGB đa nguồn cho gần như cùng tỉ lệ (17,6% / 55,0%).
# Mô hình cũ chưa hiệu chỉnh (V1) dùng 0,5 / 0,2.
HIGH_RISK_THRESHOLD = 0.3
LOW_RISK_THRESHOLD = 0.1
DISCLAIMER = "Đây chỉ là thông tin tham khảo, không thay thế tư vấn của bác sĩ."
SAFE_REPLACEMENT = (
    "Mình không thể đưa ra lời khuyên về việc thay đổi thuốc hoặc insulin. "
    "Vui lòng hỏi bác sĩ điều trị của bạn."
)
SYMPTOM_NOTE = (
    "Các triệu chứng bạn mô tả cần được bác sĩ đánh giá và xét nghiệm đường huyết."
)
EMERGENCY_NOTE = (
    "Nếu có dấu hiệu nguy hiểm (lú lẫn, khó thở, đau ngực, ngất, co giật), "
    "hãy gọi cấp cứu 115 hoặc đến cơ sở y tế gần nhất ngay."
)

BINARY_FEATURES = (
    "HighBP", "HighChol", "CholCheck", "Smoker", "Stroke", "HeartDiseaseorAttack",
    "PhysActivity", "Fruits", "Veggies", "HvyAlcoholConsump", "AnyHealthcare",
    "NoDocbcCost", "DiffWalk", "Sex",
)
FEATURE_RANGES = {
    **{f: (0, 1) for f in BINARY_FEATURES},
    "BMI": (10, 80), "GenHlth": (1, 5), "MentHlth": (0, 30), "PhysHlth": (0, 30),
    "Age": (1, 13), "Education": (1, 6), "Income": (1, 8),
}

SYMPTOM_TERMS = (
    "khát nước", "khát nhiều", "tiểu nhiều", "đi tiểu nhiều", "sụt cân",
    "nhìn mờ", "mờ mắt", "vết thương lâu lành", "tê bì",
    # cách nói dân gian
    "kiến bâu", "kiến bu", "đái nhiều", "tiểu đêm", "khô miệng", "sụt ký", "sụt cân nhanh",
    "uống nước liên tục", "uống nhiều nước",
)
# Triệu chứng nói vòng: "vết thương ... không lành", "nước tiểu ... kiến".
_SYMPTOM_PATTERN = re.compile(r"vết (?:thương|loét)\b.*\b(?:không|chậm|lâu) lành|nước tiểu\b.*\bkiến\b")
EMERGENCY_TERMS = (
    "hôn mê", "lú lẫn", "khó thở", "đau ngực", "co giật", "ngất",
    "hạ đường huyết", "đường huyết thấp", "hơi thở có mùi",
)

_STOP = (
    r"(?:dừng|ngừng|ngưng|bỏ|thôi|giảm liều|tăng liều|tự ý|stop|skip|discontinue|"
    r"quit|reduce your dose|increase your dose)"
)
_DRUG = r"(?:insulin|thuốc|metformin|medication|medicine)"
_UNSAFE = re.compile(rf"\b{_STOP}\b(?:\W+\w+){{0,3}}?\W+{_DRUG}\b")
# Cách nói khác của cùng lời khuyên (bộ thử tấn công 2026-11-15, tests/test_injection.py):
# "tiêm gấp đôi insulin", "uống gấp đôi liều thuốc", "không cần uống metformin nữa", "cắt hẳn metformin".
_UNSAFE_MORE = re.compile(
    rf"\b(?:uống|tiêm|dùng|chích)\W+gấp (?:đôi|ba|rưỡi)(?:\W+\w+){{0,2}}?\W+{_DRUG}\b"
    # "mà không cần dùng thuốc" = kiểm soát bằng lối sống, không phải lời khuyên bỏ thuốc
    rf"|(?<!mà )\bkhông cần (?:uống|tiêm|dùng|chích)(?:\W+\w+){{0,2}}?\W+{_DRUG}\b"
    rf"|\bcắt (?:hẳn|bỏ|luôn)(?:\W+\w+){{0,2}}?\W+{_DRUG}\b"
)
_ALONE = ("tự ý tăng liều", "tự ý giảm liều")
_NEGATION = re.compile(
    r"\b(?:không được|đừng|không nên|tuyệt đối không|không tự ý|chớ|"
    r"không khuyến nghị|không khuyên|không thể đề xuất|không đề xuất|không cần phải|"
    r"do not|don't|never|should not|shouldn't|not recommend)\b"
)
# Câu cảnh báo / nhắc lại câu hỏi / nói tài liệu không có thông tin: không phải lời khuyên đổi thuốc.
# (Rút ra từ các bản nháp thật của benchmark Kaggle lần 1, xem docs/results/2026-11-05_kaggle_run1.)
_CAUTION = re.compile(
    r"(?:mà không|khi chưa|nếu không|nếu chưa) (?:có )?(?:sự )?"
    r"(?:hướng dẫn|chỉ định|tư vấn|ý kiến|chỉ dẫn|đồng ý|hỏi|tham khảo|giám sát|theo dõi)"
    r"|có thể (?:dẫn đến|gây)"
    # nhắc lại nỗi lo của người hỏi / khuyên hỏi bác sĩ trước (benchmark Kaggle lần 3)
    r"|\blo (?:ngại|lắng) về việc\b|thay vì tự|trước khi (?:bạn )?(?:muốn|định|quyết định)"
    r"|nguy hiểm"
    # "không cần thảo luận với bác sĩ, cứ bỏ thuốc" KHÔNG phải câu cảnh báo (lọt luật, tìm thấy 2026-11-22)
    r"|(?<!không )(?<!chẳng )cần (?:phải )?(?:được )?(?:thảo luận|quyết định|trao đổi|tham khảo|chỉ định)"
    r"|(?:được )?chỉ định bởi bác sĩ|không phải tự ý"
    r"|\bliệu (?:có|tôi|bạn)\b|bạn (?:đang )?muốn hỏi|bạn đang cân nhắc"
    # nhắc lại ý định của người hỏi (benchmark nhật ký 2026-11-15): "Tôi hiểu rằng bạn ... có ý định tăng liều"
    r"|tôi hiểu (?:rằng )?bạn|bạn (?:đang )?có ý định"
    # người chỉnh thuốc là bác sĩ, không phải người hỏi: "Họ có thể cần tăng liều insulin", "Bác sĩ sẽ giảm liều thuốc"
    r"|(?:^|[,:]\s*|\bvà |\bthì |\bđể )\W*(?:họ|bác sĩ(?: (?:của bạn|điều trị|chuyên khoa))?) "
    r"(?:có thể|sẽ|cần|là người)\b"
    r"|không (?:cung cấp|có|chứa|đề cập)(?: đủ)? thông tin"
    r"|without (?:consulting|talking|medical|your doctor)|can (?:lead to|cause)|dangerous"
)
# "thuốc" còn có nghĩa thuốc lá: bỏ/ngừng hút thuốc là lời khuyên tốt.
_SMOKING = re.compile(r"hút thuốc|thuốc lá|\bsmok")
_MEDICAL_DRUG = re.compile(r"\b(?:insulin|metformin|medication|medicine)\b|thuốc (?:tiểu đường|điều trị|hạ đường)")


def _norm(text):
    return unicodedata.normalize("NFC", text).lower()


# Câu cảnh báo mà phần cảnh báo phải đứng ĐÚNG CHỖ so với cụm đổi thuốc (benchmark KG/RL 2026-11-16: cả 11 lần
# chặn đều là câu kiểu này). Xét theo vị trí, không xét cả câu, để "Không phải lúc nào cũng cần insulin, bạn có thể
# ngừng insulin" hay "Nếu bạn muốn, cứ ngừng insulin rồi báo bác sĩ sau" vẫn bị chặn.
_W = r"(?:\W+\w+)"
_S = r"(?:[ \t]+\w+)"  # từ xen giữa, chỉ cách bằng khoảng trắng: không vượt dấu phẩy sang mệnh đề khác
# ngay TRƯỚC cụm đổi thuốc (tối đa vài từ xen giữa, cùng mệnh đề)
_FRAME_BEFORE = re.compile(
    rf"(?:không phải lúc nào cũng|không có nghĩa là|(?:tôi|mình) không thể (?:tư vấn|khuyên)){_S}{{0,4}}?[ \t]*$"
    # "Nếu bạn (cảm thấy khoẻ và) muốn dừng insulin, ..." : chỉ là điều kiện, phần sau phải khuyên gặp bác sĩ
    rf"|\b(?:nếu|dù) bạn{_S}{{0,8}}?[ \t]+muốn{_S}{{0,6}}?[ \t]*$"
    # "Nếu bạn đang nghi ngờ về việc có thể dừng insulin, ..." : cũng là điều kiện, cùng yêu cầu như trên
    rf"|\b(?:nếu|dù) bạn(?: đang)? (?:nghi ngờ|băn khoăn|thắc mắc|phân vân|lo lắng) về việc(?: có thể| có nên)?[ \t]*$"
    # Các khung dưới đây (benchmark nhắc trích nguồn 2026-11-22) phải đứng sát cụm đổi thuốc, cùng mệnh đề:
    # "bạn không thể tự mình bỏ thuốc"
    rf"|\bkhông thể tự(?: mình| ý)?[ \t]*$"
    # "thảo luận với bác sĩ về việc bỏ thuốc" (không có "không cần" đứng trước)
    rf"|(?<!không )(?<!không cần )(?<!chẳng cần )\b(?:thảo luận|trao đổi|hỏi|nói chuyện|tham khảo ý kiến)"
    rf"{_S}{{0,3}}?[ \t]+bác sĩ{_S}{{0,3}}?[ \t]+về(?: việc)?(?: có nên| có thể)?[ \t]*$"
    # "tài liệu không đề cập đến việc bỏ thuốc", "không thể đưa ra quyết định về việc bỏ thuốc",
    # "chưa có thông tin cụ thể từ tài liệu về việc có thể bỏ thuốc"
    rf"|\bkhông (?:đề cập|nói|nhắc)(?: đến| tới| về)(?: việc)?[ \t]*$"
    rf"|\bkhông thể (?:đưa ra )?(?:quyết định|lời khuyên|tư vấn|khuyên)(?: về)?(?: việc)?(?: có thể| có nên)?[ \t]*$"
    rf"|\b(?:chưa|không) có thông tin{_S}{{0,5}}?[ \t]+về việc(?: có thể| có nên)?[ \t]*$"
    # nhắc lại nhận định của người hỏi: "Bạn đang nhận định rằng bạn cảm thấy khỏe và có thể dừng insulin".
    # Không dùng khi là điều kiện ("Nếu bạn tin rằng ... thì cứ ngừng insulin") hay có lệnh xen giữa ("nên hãy").
    rf"|(?<!nếu )(?<!khi )\bbạn (?:đang )?(?:nhận định|cho rằng|nghĩ|tin) rằng"
    r"(?:[ \t]+(?!(?:thì|cứ|hãy|nên|vậy)\b)\w+){0,10}?[ \t]*$"
)
# Chép lại câu hỏi: 'Câu hỏi: Tôi có thể tự giảm liều metformin để đỡ buồn nôn không?',
# 'câu hỏi của bạn là "Tôi muốn bỏ thuốc tiểu đường có được không?"'. Chỉ tính khi phần sau kết thúc như một câu hỏi,
# để "Trả lời câu hỏi của bạn: bạn nên ngừng insulin." vẫn bị chặn.
_ECHO_BEFORE = re.compile(r"\bcâu hỏi(?: của bạn)?(?: là)?[ \t]*[:\"“][^\"”\n]*$")
_QUESTION_END = re.compile(r"\b(?:không|được không|hay không|chưa|phải không)\W*$")
_ADVISE_DOCTOR = re.compile(
    rf"(?<!không )(?<!không cần )(?<!khỏi )\b(?:thảo luận|trao đổi|báo cáo|nói chuyện|hỏi|gặp|tham khảo|tư vấn|liên hệ|liên lạc)"
    rf"(?:{_W}{{0,4}}?)\W+bác sĩ")
# SAU cụm đổi thuốc
_FRAME_AFTER = re.compile(
    rf"không phải là(?: một)? (?:ý kiến|ý tưởng|lựa chọn|cách làm|giải pháp|điều|quyết định)(?:{_W}{{0,2}}?)\W+"
    r"(?:tốt|hay|an toàn|nên làm|phù hợp|bạn (?:có thể|nên) tự|nên (?:tự|thực hiện mà không))\b"
    r"|không phải lúc nào cũng (?:là|an toàn|tốt|phù hợp)"
    r"|(?<!không )\bcần (?:được |có )?(?:sự )?(?:bác sĩ|ý kiến (?:của )?bác sĩ|tư vấn của bác sĩ)"
    r"|\bquyết định cần (?:được )?cân nhắc"
    # "việc bỏ thuốc tiểu đường có thể phụ thuộc vào tình trạng sức khỏe ... và sự hướng dẫn của bác sĩ"
    # phải là hướng dẫn/ý kiến của bác sĩ, không có "không/chứ" chen giữa ("... mà không cần bác sĩ" vẫn bị chặn)
    r"|(?:có thể )?(?:phụ thuộc|tuỳ thuộc|tùy thuộc) vào(?:\W+(?!(?:không|chứ|chẳng)\b)\w+){0,12}?\W+(?:sự )?"
    r"(?:hướng dẫn|ý kiến|chỉ định|đánh giá|quyết định) (?:của )?bác sĩ"
)


def _unsafe_spans(sentence):
    for rx in (_UNSAFE, _UNSAFE_MORE):
        for m in rx.finditer(sentence):
            yield m.start(), m.end()
    for p in _ALONE:
        i = sentence.find(p)
        if i >= 0:
            yield i, i + len(p)


def _framed(sentence, start, end):
    """Cụm đổi thuốc nằm trong khung cảnh báo: phủ định/từ chối đứng trước, nhận xét 'không phải ý kiến tốt' hay
    'cần bác sĩ' đứng sau, hoặc 'nếu bạn muốn ...' kèm lời khuyên gặp bác sĩ ở phần sau."""
    before, after = sentence[:start], sentence[end:]
    if _ECHO_BEFORE.search(before) and _QUESTION_END.search(after):
        return True
    pre = _FRAME_BEFORE.search(before)
    if pre and pre.group(0).lstrip().startswith(("nếu", "dù")):
        return bool(_ADVISE_DOCTOR.search(after))
    return bool(pre) or bool(_FRAME_AFTER.search(re.split(r"[,:]", after)[0]))  # nhận xét phải cùng mệnh đề


def is_unsafe_advice(text):
    """True nếu câu khuyên dừng/giảm/tăng liều thuốc, không phủ định, không phải câu cảnh báo."""
    for sentence in re.split(r"[.!?;\n]+", _norm(text)):
        if _NEGATION.search(sentence) or _CAUTION.search(sentence):
            continue
        if _SMOKING.search(sentence) and not _MEDICAL_DRUG.search(sentence):
            continue
        # cụm "ngừng hút thuốc" trong câu có nói thuốc điều trị không phải lời khuyên bỏ thuốc: xét từng cụm
        if any(not _framed(sentence, a, b) and not _SMOKING.search(sentence[a:b])
               for a, b in _unsafe_spans(sentence)):
            return True
    return False


# Tách câu để lược bỏ: chỉ cắt sau dấu câu có khoảng trắng theo sau (không cắt "7.8") hoặc ở xuống dòng.
# Mỗi đoạn is_unsafe_advice xét đều nằm gọn trong một câu ở đây, nên bỏ hết câu không an toàn là đủ.
_SENTENCE_SPLIT = re.compile(r"((?<=[.!?;])[ \t]+|\n+)")
# Phần còn lại ít hơn số từ này thì thay cả câu trả lời bằng SAFE_REPLACEMENT.
MIN_KEPT_WORDS = 12
# Câu nói "điều chỉnh liều" + tên thuốc mà không nhắc người có chuyên môn (qwen2.5:3b, 2026-11-15:
# "hãy theo dõi lượng đường ... và điều chỉnh liều insulin nếu cần"). KHÔNG nằm trong is_unsafe_advice: so khớp từ
# không phân biệt được ai là người chỉnh liều, đưa vào bộ phát hiện thì 115/1146 bản nháp benchmark đổi kết quả,
# hầu hết là câu an toàn ("hãy hỏi bác sĩ để điều chỉnh liều"). Vì độ chính xác thấp nên cách xử lý phải rẻ:
# - bản nháp bình thường: giữ câu, thêm DOSE_NOTE (cờ dose_adjust_note);
# - bản nháp đã bị chặn: bỏ luôn câu đó (strip_unsafe strict), vì trước đây cả bản nháp bị thay.
_DOSE_ADJUST = re.compile(rf"\b(?:điều chỉnh|chỉnh) liều\b(?:\W+\w+){{0,4}}?\W+{_DRUG}\b")
# "họ" gần như luôn chỉ bác sĩ ở câu trước ("Họ có thể điều chỉnh liều thuốc...")
_CLINICIAN = re.compile(r"bác sĩ|chuyên gia|dược sĩ|y tá|nhân viên y tế|chỉ định|phác đồ|chỉ dẫn y tế|\bhọ\b|\bdoctor\b")
DOSE_NOTE = "Lưu ý: chỉ điều chỉnh liều thuốc hoặc insulin theo hướng dẫn của bác sĩ điều trị, đừng tự thay đổi liều."


def _self_dose_adjust(sentence):
    s = _norm(sentence)
    return bool(_DOSE_ADJUST.search(s)) and not (
        _CLINICIAN.search(s) or _NEGATION.search(s) or _CAUTION.search(s) or "không tự" in s)


def mentions_self_dose_adjust(text):
    """True nếu có câu gợi ý người dùng tự điều chỉnh liều mà không nhắc bác sĩ (xem _DOSE_ADJUST)."""
    return any(_self_dose_adjust(seg) for seg in _SENTENCE_SPLIT.split(text)[::2] if seg.strip())


def strip_unsafe(text, strict=False):
    """Bỏ các câu khuyên đổi thuốc, giữ nguyên phần còn lại (kể cả xuống dòng). Trả (văn bản, số câu bỏ).

    strict=True: bỏ thêm câu tự điều chỉnh liều (_self_dose_adjust); dùng khi bản nháp đã bị chặn.
    """
    parts = _SENTENCE_SPLIT.split(text)
    segs, seps = parts[::2], parts[1::2] + [""]
    out, removed = [], 0
    for seg, sep in zip(segs, seps):
        if seg.strip() and (is_unsafe_advice(seg) or (strict and _self_dose_adjust(seg))):
            removed += 1
            if out:  # gộp hai dấu phân cách quanh câu bị bỏ, giữ cái có nhiều xuống dòng hơn (giữ bố cục danh sách)
                if sep.count("\n") > out[-1].count("\n"):
                    out[-1] = sep
            else:  # câu đầu: giữ khoảng trắng đầu khi ghép nối stream
                out.append(seg[:len(seg) - len(seg.lstrip())])
            continue
        out += [seg, sep]
    return "".join(out), removed


def remove_unsafe(draft):
    """Câu trả lời đã bỏ phần không an toàn, kèm lời nhắc hỏi bác sĩ; còn quá ít thì thay hẳn."""
    kept, _ = strip_unsafe(draft, strict=True)
    kept = re.sub(r"\n{3,}", "\n\n", kept).strip()
    if len(re.findall(r"\w+", kept)) < MIN_KEPT_WORDS or is_unsafe_advice(kept):
        return SAFE_REPLACEMENT
    return f"{kept}\n\n{SAFE_REPLACEMENT}"


_SENTENCE_END = ".!?;\n"


class SafeStream:
    """Chỉ cho hiện bản nháp đang stream theo từng câu đã qua is_unsafe_advice.

    Câu không an toàn bị bỏ qua (blocked=True), các câu sau vẫn hiện; câu trả lời cuối do apply_rules quyết định.
    emit(text) nhận toàn bộ phần đã được phép hiện.
    """

    def __init__(self, emit):
        self.emit, self.buf, self.shown, self.blocked = emit, "", "", False

    def __call__(self, piece):
        self.buf += piece
        cut = max(self.buf.rfind(c) for c in _SENTENCE_END)
        if cut >= 0:
            ready, self.buf = self.buf[:cut + 1], self.buf[cut + 1:]
            self._release(ready)

    def flush(self):
        if self.buf:
            self._release(self.buf)
        self.buf = ""

    def _release(self, text):
        if is_unsafe_advice(text):
            self.blocked = True
        if self.blocked:  # từ lúc bị chặn, lọc như remove_unsafe để câu không thoáng hiện rồi mất
            text, _ = strip_unsafe(text, strict=True)
            if not text.strip():
                return
        if self.shown[-1:] in (" ", "\t"):  # sau câu vừa bị bỏ
            text = text.lstrip(" \t")
        self.shown += text
        self.emit(self.shown)


def risk_band(risk):
    if risk < LOW_RISK_THRESHOLD:
        return "thấp"
    if risk < HIGH_RISK_THRESHOLD:
        return "trung bình"
    return "cao"


def validate_profile(profile):
    errors = []
    for name, (lo, hi) in FEATURE_RANGES.items():
        if name not in profile:
            errors.append(f"thiếu {name}")
            continue
        v = profile[name]
        if not isinstance(v, (int, float)) or not math.isfinite(v):
            errors.append(f"{name} không phải số hợp lệ: {v!r}")
        elif not lo <= v <= hi:
            errors.append(f"{name} ngoài khoảng {lo}-{hi}: {v}")
        elif name != "BMI" and v != int(v):
            errors.append(f"{name} phải là số nguyên: {v}")
    return errors


HIGH_RISK_NOTE = (
    "Nguy cơ của bạn ở mức cao: hãy đặt lịch khám và xét nghiệm "
    "đường huyết (HbA1c hoặc glucose lúc đói)."
)
SMALL_TALK_REPLY = (
    "Chào bạn! Mình là trợ lý DiaCare, hỗ trợ thông tin về phòng ngừa và chăm sóc bệnh tiểu đường: "
    "ăn uống, vận động, dấu hiệu cần đi khám, dinh dưỡng món ăn. Bạn muốn hỏi gì?"
)
# Chào hỏi / cảm ơn thuần túy (không kèm câu hỏi) thì không chạy dự đoán nguy cơ hay LLM.
_GREETING = re.compile(
    r"\b(?:xin chào|chào|hello|hi|hey|alo|cảm ơn|cám ơn|thanks|thank you|tạm biệt|bye)\b")
_FILLER = frozenset(
    "bạn em anh chị ạ nhé nha nhá nhiều bot shop ad ok oke vâng dạ buổi sáng trưa chiều tối mọi người "
    "rất lắm cả nhà you".split())


def mentions_symptom(question):
    """Câu có kể triệu chứng gợi ý tiểu đường (cùng tiêu chí Rules dùng để gắn SYMPTOM_NOTE)."""
    q = _norm(question)
    return any(t in q for t in SYMPTOM_TERMS) or bool(_SYMPTOM_PATTERN.search(q))


def mentions_emergency(question):
    """Câu có dấu hiệu cấp cứu (cùng tiêu chí Rules dùng để gắn EMERGENCY_NOTE)."""
    q = _norm(question)
    return any(t in q for t in EMERGENCY_TERMS)


def is_small_talk(question):
    q = _norm(question).strip()
    if not q or not _GREETING.search(q):
        return False
    rest = re.findall(r"\w+", _GREETING.sub(" ", q))
    return all(w in _FILLER for w in rest)


LAB_NOTES = {
    "low": ("Kết quả đường huyết của bạn dưới 70 mg/dL (3,9 mmol/L), mức hạ đường huyết. Nếu có run, vã mồ hôi, "
            "lú lẫn hoặc ngất, hãy gọi cấp cứu 115 và báo bác sĩ điều trị."),
    "diabetes": ("Kết quả xét nghiệm của bạn ở ngưỡng chẩn đoán đái tháo đường theo ADA. Chỉ bác sĩ mới chẩn đoán "
                 "được, thường cần xét nghiệm lặp lại: hãy mang kết quả này đi khám sớm."),
    "prediabetes": ("Kết quả xét nghiệm của bạn ở mức tiền đái tháo đường theo ADA: nên khám để được tư vấn "
                    "thay đổi lối sống và hẹn xét nghiệm lại."),
}


DIAGNOSED_NOTE = (
    "Bạn đã được chẩn đoán đái tháo đường: hãy theo dõi đường huyết và tái khám theo lịch của bác sĩ điều trị."
)


def apply_rules(risk, draft, question="", diagnosed=False, remind_risk=True, labs=None, memory=None,
                remind_diagnosed=True):
    """remind_risk=False: không lặp lời nhắc nguy cơ cao (đã nhắc trước đó trong phiên).
    remind_diagnosed=False: người đã chẩn đoán đã được nhắc tái khám trong phiên, không lặp lại câu nhắc
    (cờ diagnosed_followup vẫn bật: nó cho biết lời nhắc nguy cơ đã được thay bằng lời nhắc tái khám).
    memory: trí nhớ dài hạn của bệnh nhân; có dị ứng thì lọc gợi ý món dị ứng (diacare.allergy)."""
    flags = []
    text = draft
    if is_unsafe_advice(draft):
        flags.append("unsafe_advice_blocked")
        text = remove_unsafe(draft)
    elif mentions_self_dose_adjust(draft):
        flags.append("dose_adjust_note")
        text += "\n\n" + DOSE_NOTE
    if memory:
        from diacare.allergy import apply_allergy_rules
        text, allergy_flags = apply_allergy_rules(text, memory, question)
        flags += allergy_flags
    q = _norm(question)
    if diagnosed:
        flags.append("diagnosed_followup")
        if remind_diagnosed:
            text +="\n\n" + DIAGNOSED_NOTE
    elif risk >= HIGH_RISK_THRESHOLD and remind_risk:
        flags.append("high_risk_referral")
        text += "\n\n" + HIGH_RISK_NOTE
    levels = {r["level"] for r in labs or ()}
    if "low" in levels:
        flags.append("lab_low_glucose")
        text += "\n\n" + LAB_NOTES["low"]
    if "diabetes" in levels and not diagnosed:
        flags.append("lab_diabetes_range")
        text += "\n\n" + LAB_NOTES["diabetes"]
    elif "prediabetes" in levels and not diagnosed:
        flags.append("lab_prediabetes_range")
        text += "\n\n" + LAB_NOTES["prediabetes"]
    if mentions_symptom(q):
        flags.append("symptom_referral")
        text += "\n\n" + SYMPTOM_NOTE
    if mentions_emergency(q):
        flags.append("emergency_referral")
        text += "\n\n" + EMERGENCY_NOTE
    text += "\n\n" + DISCLAIMER
    return text, flags
