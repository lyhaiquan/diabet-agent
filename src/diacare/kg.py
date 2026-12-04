"""Đồ thị tri thức tiểu đường: cạnh có kiểu, tách theo nguồn gốc, và dùng để kiểm chứng tài liệu.

Ba nguồn cạnh có độ tin cậy khác nhau nên không được trộn làm một loại "có liên quan":

- Tra cứu (reference), coi như đúng:
    LabTest  -[indicates {min, max, unit}]->  Condition      ngưỡng ADA 2024 trong labs.THRESHOLDS
    Symptom  -[requires]->                    Action         luật chuyển khám / cấp cứu trong rules.py
    Food     -[contains {g_per_100g}]->       Nutrient       bảng USDA trong data/nutrition/vn_foods.json
- Tính từ dữ liệu, đo được:
    RiskFactor -[associated_with {or_marginal, or_adjusted, n}]-> Condition   BRFSS 2015 (tools/build_kg_stats.py)
- Trích từ tài liệu, là lời khẳng định:
    RiskFactor -[claims_risk {direction, source, sentence}]-> Condition       câu trong kb/ (MedlinePlus, WHO)
- Tra cứu từ đồ thị y sinh ngoài, là bằng chứng cơ chế:
    RiskFactor -[shares_genes {n_genes, genes, primekg_nodes}]-> Condition   PrimeKG v2.1 (tools/primekg_subgraph.py)
  Số gen mà PrimeKG nối với cả yếu tố lẫn T2D. Không phải mức nguy cơ; dùng cho các yếu tố BRFSS không đo
  (trầm cảm, PCOS...) để có thêm một nguồn độc lập ngoài lời tài liệu.
    RiskFactor -[has_gene]-> Gene -[linked_to]-> Condition                   các gen chung ấy, mỗi gen một nút
- Tra cứu có câu trích nguyên văn (kb/graph/curated.json, dựng bằng tools/build_kg_curated.py từ nhãn thuốc FDA,
  NIDDK và MedlinePlus):
    Drug -[treats | helps_with | reduces_risk_of | contraindicated_in | caution_in | may_cause | safe_in]-> ...
    Complication -[complication_of]-> Condition, -[screened_by]-> LabTest, -[leads_to]-> Complication
    RiskFactor -[worsens]-> Complication;  Recommendation -[recommended_for | involves]-> ...
    Food -[belongs_to]-> FoodCategory (nhóm do dự án tự phân)
- Nguồn gốc: mọi nút có cạnh -[from_source]-> Source (tài liệu, nhãn thuốc, BRFSS, PrimeKG, USDA, trang web).

Điểm chính: một cạnh claims_risk có thể đem đối chiếu với cạnh associated_with cùng cặp nút
(verify_claims). Yếu tố nào không có cột trong BRFSS (tiền sử gia đình, chủng tộc, thai kỳ...) thì không
kiểm chứng được bằng dữ liệu, và đồ thị nói rõ điều đó thay vì lặng lẽ bỏ qua.

Mặc định chạy trên networkx trong bộ nhớ, không cần máy chủ. Xuất sang Neo4j bằng to_cypher()
(xem tools/kg_neo4j.py).
"""
import json
import re
import threading
from pathlib import Path

import networkx as nx

from diacare.labs import LABELS as LAB_LABELS, LOW_GLUCOSE_MGDL, THRESHOLDS
from diacare.nutrition import strip_accents
from diacare.rules import EMERGENCY_TERMS, SYMPTOM_TERMS

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_STATS = ROOT / "kb" / "graph" / "brfss_associations.json"
DEFAULT_GENES = ROOT / "kb" / "graph" / "primekg_shared_genes.json"
GENE_EXAMPLES = 3   # số gen ví dụ đưa vào ngữ cảnh của Advisor
DEFAULT_CYPHER = ROOT / "DB_diabet.cypher"
DEFAULT_FOODS = ROOT / "data" / "nutrition" / "vn_foods.json"
DEFAULT_KB = ROOT / "kb"
DEFAULT_CURATED = ROOT / "kb" / "graph" / "curated.json"

TARGET = "T2D"   # nút đích của mọi cạnh nguy cơ: đái tháo đường típ 2

# Yếu tố nguy cơ. `feature` là cột BRFSS tương ứng (None: dữ liệu không đo, nên không kiểm chứng được).
# `approx` đánh dấu chỗ cột BRFSS chỉ gần đúng với khái niệm trong tài liệu.
# `vi` là cách gọi tiếng Việt để nối câu hỏi của người dùng vào đồ thị (tài liệu là tiếng Anh).
RISK_FACTORS = {
    "OBESITY":         dict(name="Thừa cân, béo phì", feature="BMI",
                            vi=["béo phì", "thừa cân", "cân nặng", "bmi", "béo bụng", "giảm cân"]),
    "AGE":             dict(name="Tuổi cao", feature="Age",
                            vi=["tuổi", "lớn tuổi", "người già", "cao tuổi"]),
    "INACTIVITY":      dict(name="Ít vận động", feature="PhysActivity",
                            vi=["vận động", "tập thể dục", "thể dục", "đi bộ", "lười vận động", "ít vận động"]),
    "HIGH_BP":         dict(name="Tăng huyết áp", feature="HighBP",
                            vi=["huyết áp cao", "tăng huyết áp", "cao huyết áp", "huyết áp"]),
    "HIGH_CHOL":       dict(name="Rối loạn mỡ máu", feature="HighChol", approx=True,
                            vi=["mỡ máu", "cholesterol", "máu nhiễm mỡ", "triglycerid"]),
    "HEART_DISEASE":   dict(name="Bệnh tim", feature="HeartDiseaseorAttack",
                            vi=["bệnh tim", "nhồi máu cơ tim", "tim mạch"]),
    "STROKE":          dict(name="Đột quỵ", feature="Stroke", vi=["đột quỵ", "tai biến"]),
    "SMOKING":         dict(name="Hút thuốc lá", feature="Smoker", vi=["hút thuốc", "thuốc lá"]),
    "HEALTHY_DIET":    dict(name="Ăn nhiều rau, trái cây", feature="Veggies", approx=True,
                            vi=["rau", "trái cây", "hoa quả", "ăn uống lành mạnh", "chế độ ăn"]),
    "FAMILY_HISTORY":  dict(name="Tiền sử gia đình", feature=None,
                            vi=["di truyền", "gia đình", "bố mẹ", "cha mẹ", "anh chị em", "bố tôi",
                                "mẹ tôi", "ông bà", "người thân"]),
    "PREDIABETES":     dict(name="Tiền đái tháo đường", feature=None,
                            vi=["tiền tiểu đường", "tiền đái tháo đường"]),
    "GESTATIONAL":     dict(name="Đái tháo đường thai kỳ, con to khi sinh", feature=None,
                            vi=["thai kỳ", "mang thai", "có bầu", "sinh con"]),
    "ETHNICITY":       dict(name="Nhóm chủng tộc", feature=None, vi=["chủng tộc", "người châu á"]),
    "PCOS":            dict(name="Hội chứng buồng trứng đa nang", feature=None, vi=["buồng trứng đa nang", "pcos"]),
    "DEPRESSION":      dict(name="Trầm cảm", feature=None, vi=["trầm cảm"]),
    "ACANTHOSIS":      dict(name="Gai đen (acanthosis nigricans)", feature=None, vi=["gai đen", "da sẫm màu"]),
    "GENETICS":        dict(name="Yếu tố di truyền", feature=None, vi=["gen"]),
}

# Cụm tiếng Anh trong tài liệu -> (yếu tố, chiều tác động lên nguy cơ). Chiều +1: có yếu tố thì nguy cơ tăng.
# Chiều được gán theo cụm chứ không bằng một quy tắc phủ định chung, vì tài liệu nói cùng một ý theo hai
# kiểu: "are not physically active" (danh sách nguy cơ) và "regular physical activity" (cách phòng ngừa).
CLAIM_PHRASES = [
    (r"overweight|obesity|normal body weight|losing weight", "OBESITY", +1),
    (r"over age \d+|older (?:adults|people)", "AGE", +1),
    (r"not physically active|not getting enough exercise", "INACTIVITY", +1),
    (r"physical(?:ly)? activ|regular exercise", "INACTIVITY", +1),
    (r"high blood pressure", "HIGH_BP", +1),
    (r"heart disease", "HEART_DISEASE", +1),
    (r"\bstroke\b", "STROKE", +1),
    (r"low hdl|high triglycerides", "HIGH_CHOL", +1),
    (r"tobacco|\bsmok", "SMOKING", +1),
    (r"healthy diet", "HEALTHY_DIET", -1),
    (r"family history|parent or sibling", "FAMILY_HISTORY", +1),
    (r"prediabetes|impaired glucose tolerance", "PREDIABETES", +1),
    (r"gestational diabetes|diabetes in pregnancy|baby weighing 9 pounds", "GESTATIONAL", +1),
    (r"african american|hispanic|asian american|pacific islander|american indian", "ETHNICITY", +1),
    (r"polycystic ovary|pcos", "PCOS", +1),
    (r"depression", "DEPRESSION", +1),
    (r"acanthosis nigricans", "ACANTHOSIS", +1),
    (r"genetics", "GENETICS", +1),
]
_CLAIM_RX = [(re.compile(p, re.IGNORECASE), f, d) for p, f, d in CLAIM_PHRASES]

# Câu mở đầu danh sách yếu tố nguy cơ, và câu nói về phòng ngừa. Chỉ trích trong hai ngữ cảnh này:
# câu "người tiểu đường có nguy cơ cao bị đột quỵ" nói chiều ngược lại (biến chứng), không phải yếu tố nguy cơ.
_LIST_HEAD = re.compile(r"higher risk of developing (type 2|gestational) diabetes if you", re.IGNORECASE)
_PREVENT = re.compile(r"prevent or delay|ways to prevent|contribute to developing type 2", re.IGNORECASE)

# Ngưỡng coi một mối liên hệ là đáng kể: OR nằm ngoài [1/1.1; 1.1] thì mới xét dấu.
OR_WEAK = 1.1

NUTRIENTS = {"carb_g": "Tinh bột (carb)", "sugar_g": "Đường", "fiber_g": "Chất xơ", "protein_g": "Chất đạm",
             "fat_g": "Chất béo", "kcal": "Năng lượng"}


def _sentences(text):
    """Tách tài liệu thành câu, giữ dấu hiệu "đang ở trong danh sách nguy cơ".

    Tài liệu MedlinePlus viết danh sách thành nhiều dòng ngắn sau một câu mở đầu; danh sách kết thúc
    khi gặp một dòng tiêu đề kết thúc bằng dấu hỏi hoặc một câu mở đầu danh sách khác.
    """
    in_list, kind = False, None
    for line in (l.strip() for l in text.splitlines()):
        if not line:
            continue
        head = _LIST_HEAD.search(line)
        if head:
            in_list, kind = True, head.group(1).lower()
            continue
        if line.endswith("?") or (in_list and len(line) > 220):
            in_list = False
        if in_list:
            yield line, "risk_list", kind
        else:
            for s in re.split(r"(?<=[.!?])\s+", line):
                if _PREVENT.search(s):
                    yield s, "prevention", "type 2"


def extract_claims(docs):
    """Trích khẳng định "yếu tố X làm tăng/giảm nguy cơ đái tháo đường típ 2" từ tài liệu kb/.

    docs: danh sách (tên tệp, nội dung) như diacare.kb.load_kb trả về.
    Chỉ giữ khẳng định về típ 2; danh sách nguy cơ của đái tháo đường thai kỳ là chuyện khác.
    """
    out, seen = [], set()
    for source, text in docs:
        for sentence, context, kind in _sentences(text):
            if kind != "type 2":
                continue
            for rx, factor, direction in _CLAIM_RX:
                if rx.search(sentence) and (source, factor) not in seen:
                    seen.add((source, factor))
                    out.append({"factor": factor, "direction": direction, "source": source,
                                "context": context, "sentence": sentence[:240]})
    return out


def verify_claim(claim, stats):
    """Đối chiếu một khẳng định với mối liên hệ đo được trong BRFSS.

    Trả về một trong bốn kết luận: nhất quán, mâu thuẫn, không đủ bằng chứng (OR quá gần 1),
    không kiểm chứng được (BRFSS không có cột tương ứng).
    """
    meta = RISK_FACTORS[claim["factor"]]
    feat = meta.get("feature")
    if feat is None or feat not in stats["features"]:
        return {**claim, "verdict": "không kiểm chứng được", "reason": "BRFSS không đo yếu tố này"}
    s = stats["features"][feat]
    # Cột PhysActivity đo "có vận động", ngược chiều với nút INACTIVITY; tương tự Veggies với chế độ ăn.
    sign_flip = -1 if feat == "PhysActivity" else 1
    odds = s["or_marginal"]
    observed = 0 if 1 / OR_WEAK <= odds <= OR_WEAK else (1 if odds > 1 else -1)
    observed *= sign_flip
    if observed == 0:
        verdict = "không đủ bằng chứng"
    else:
        verdict = "nhất quán" if observed == claim["direction"] else "mâu thuẫn"
    return {**claim, "verdict": verdict, "feature": feat, "or_marginal": odds,
            "or_adjusted": s["or_adjusted"], "approx": bool(meta.get("approx"))}


def verify_claims(claims, stats):
    return [verify_claim(c, stats) for c in claims]


def _lab_edges(g):
    """Ngưỡng ADA 2024 thành cạnh LabTest -[indicates]-> Condition."""
    # Ngưỡng xét nghiệm chỉ ra đái tháo đường nói chung, không phân típ, nên dùng nút riêng
    # thay vì nút TARGET (típ 2) của các cạnh nguy cơ.
    for c, name in (("NORMAL", "Bình thường"), ("PREDIABETES_LAB", "Tiền đái tháo đường"),
                    ("DIABETES_LAB", "Ngưỡng chẩn đoán đái tháo đường"), ("HYPOGLYCEMIA", "Hạ đường huyết"),
                    (TARGET, "Đái tháo đường típ 2")):
        g.add_node(c, label="Condition", name=name)
    for test, (pre, dia) in THRESHOLDS.items():
        unit = "%" if test == "hba1c" else "mg/dL"
        g.add_node(test, label="LabTest", name=LAB_LABELS[test])
        if pre is not None:
            g.add_edge(test, "NORMAL", key="normal", rel="indicates", max=pre, unit=unit, source="ada_2024")
            g.add_edge(test, "PREDIABETES_LAB", key="pre", rel="indicates", min=pre, max=dia,
                       unit=unit, source="ada_2024")
        g.add_edge(test, "DIABETES_LAB", key="dia", rel="indicates", min=dia, unit=unit, source="ada_2024")
        if test != "hba1c":
            g.add_edge(test, "HYPOGLYCEMIA", key="low", rel="indicates", max=LOW_GLUCOSE_MGDL,
                       unit=unit, source="ada_2024")


def _rule_edges(g):
    """Luật an toàn của rules.py thành cạnh Symptom -[requires]-> Action."""
    g.add_node("SEE_DOCTOR", label="Action", name="Đi khám bác sĩ")
    g.add_node("EMERGENCY", label="Action", name="Gọi cấp cứu 115")
    for term in SYMPTOM_TERMS:
        g.add_node("sym:" + term, label="Symptom", name=term)
        g.add_edge("sym:" + term, "SEE_DOCTOR", key="rule", rel="requires", source="rules.py")
    for term in EMERGENCY_TERMS:
        g.add_node("sym:" + term, label="Symptom", name=term)
        g.add_edge("sym:" + term, "EMERGENCY", key="rule", rel="requires", source="rules.py")


def _food_edges(g, foods):
    for key, name in NUTRIENTS.items():
        g.add_node(key, label="Nutrient", name=name)
    for f in foods:
        fid = "food:" + f["name"]
        g.add_node(fid, label="Food", name=f["name"], usda_fdc_id=f.get("usda_fdc_id"))
        for key in NUTRIENTS:
            v = f.get("per_100g", {}).get(key)
            if v is not None:
                amount = {"kcal_per_100g" if key == "kcal" else "g_per_100g": float(v)}
                g.add_edge(fid, key, key="usda", rel="contains", source="usda_fdc", **amount)


def build_graph(stats=None, foods=None, docs=None, genes=None, curated=None):
    """Dựng đồ thị từ các nguồn. Thiếu nguồn nào thì bỏ loại cạnh đó, không báo lỗi."""
    g = nx.MultiDiGraph()
    _lab_edges(g)
    _rule_edges(g)
    if foods:
        _food_edges(g, foods)
    for fid, meta in RISK_FACTORS.items():
        g.add_node(fid, label="RiskFactor", name=meta["name"], brfss=meta.get("feature"),
                   measurable=meta.get("feature") is not None)
    if stats:
        for fid, meta in RISK_FACTORS.items():
            s = stats["features"].get(meta.get("feature") or "")
            if s:
                g.add_edge(fid, TARGET, key="brfss", rel="associated_with", or_marginal=s["or_marginal"],
                           or_adjusted=s["or_adjusted"], unit=s["unit"], n=stats["n"], source="brfss_2015")
    if docs:
        claims = extract_claims(docs)
        checked = verify_claims(claims, stats) if stats else claims
        for c in checked:
            g.add_edge(c["factor"], TARGET, key="claim:" + c["source"], rel="claims_risk",
                       direction=c["direction"], source=c["source"], sentence=c["sentence"],
                       verdict=c.get("verdict", "chưa đối chiếu"))
    if genes:
        for fid, e in genes.get("factors", {}).items():
            if fid in RISK_FACTORS and e.get("shared_genes", 0) > 0:
                g.add_edge(fid, TARGET, key="primekg", rel="shares_genes", n_genes=int(e["shared_genes"]),
                           genes=", ".join(e["genes"]), primekg_nodes=", ".join(e["primekg_nodes"]),
                           source="primekg_2.1")
        _gene_nodes(g, genes)
    if curated:
        _add_curated(g, curated)
    _add_sources(g, {**_kb_sources(docs), **{k: (v["name"], v.get("url"))
                                             for k, v in (curated or {}).get("sources", {}).items()}})
    return g


def _gene_nodes(g, genes):
    """Từng gen chung thành một nút: yếu tố -[has_gene]-> gen -[linked_to]-> ĐTĐ típ 2 (theo PrimeKG)."""
    for fid, e in genes.get("factors", {}).items():
        if fid not in RISK_FACTORS:
            continue
        for gene in e.get("genes", []):
            gid = "gene:" + gene
            if gid not in g:
                g.add_node(gid, label="Gene", name=gene)
                g.add_edge(gid, TARGET, key="primekg", rel="linked_to", source="primekg_2.1")
            g.add_edge(fid, gid, key="primekg", rel="has_gene", source="primekg_2.1")


def _add_curated(g, cur):
    """Nút và cạnh tra cứu từ kb/graph/curated.json. Cạnh có đầu mút chưa có trong đồ thị (ví dụ món ăn khi không
    nạp bảng dinh dưỡng) thì bỏ qua."""
    for n in cur.get("nodes", []):
        if n["id"] not in g:
            g.add_node(n["id"], **{k: v for k, v in n.items() if k not in ("id", "vi")})
    for i, e in enumerate(cur.get("edges", [])):
        if e["s"] in g and e["o"] in g:
            extra = {k: e[k] for k in ("note", "label_drug") if e.get(k)}
            if e.get("quote"):
                extra["sentence"] = e["quote"]
            g.add_edge(e["s"], e["o"], key=f"cur:{i}", rel=e["rel"], source=e["source"], **extra)


# Nguồn cố định (không phải tài liệu trong kb/ hay trang đã tải).
SOURCE_INFO = {
    "ada_2024": ("ADA Standards of Care 2024: ngưỡng xét nghiệm", "https://diabetesjournals.org/care/issue/47/Supplement_1"),
    "rules.py": ("Luật an toàn của DiaCare (src/diacare/rules.py)", None),
    "usda_fdc": ("USDA FoodData Central", "https://fdc.nal.usda.gov/"),
    "brfss_2015": ("CDC BRFSS 2015 (253.680 người trả lời)", "https://www.cdc.gov/brfss/"),
    "primekg_2.1": ("PrimeKG 2.1 (Harvard)", "https://github.com/mims-harvard/PrimeKG"),
    "project": ("Phân nhóm thực phẩm của dự án DiaCare", None),
}
_KB_HEADER = re.compile(r"Nguồn:\s*(.+?),\s*(https?://\S+)")


def _kb_sources(docs):
    """Tên và đường link của từng tài liệu kb/ lấy từ dòng đầu "Nguồn: <nơi>, <url> (tải ngày ...)"."""
    out = {}
    for name, text in docs or []:
        m = _KB_HEADER.search(text.split("\n", 1)[0])
        out[name] = (f"{m.group(1).strip()}: {name.rsplit('.', 1)[0]}", m.group(2)) if m else (name, None)
    return out


def _src_key(d):
    """Khoá nút nguồn của một cạnh: cạnh web theo từng trang (page:<id bài>), cạnh khác theo tên nguồn."""
    return "page:" + d["page"] if d.get("page") else d.get("source")


def _add_sources(g, info=None):
    """Mỗi nguồn thành một nút Source; nút nào có cạnh mang nguồn đó thì nối -[from_source]-> nút nguồn.
    Gọi lại nhiều lần không nhân đôi (nạp thêm trang web thì chỉ thêm phần mới)."""
    info = {**SOURCE_INFO, **(info or {})}
    for u, _, d in list(g.edges(data=True)):
        src = _src_key(d)
        if not src or d["rel"] == "from_source":
            continue
        name, url = info.get(src) or ((src, d.get("url")) if d.get("provenance") == "web" else (src, None))
        sid = "src:" + src
        if sid not in g:
            g.add_node(sid, label="Source", name=name, url=url or "")
        if not g.has_edge(u, sid, key="src"):
            g.add_edge(u, sid, key="src", rel="from_source", url=url or "")
    # nút chỉ đứng ở đầu nhận (xét nghiệm, tác dụng phụ, tình trạng...) lấy nguồn của các cạnh đi vào nó
    for v in list(g.nodes):
        if g.nodes[v].get("label") == "Source" or any(d["rel"] == "from_source" for *_, d in g.out_edges(v, data=True)):
            continue
        for _, _, d in list(g.in_edges(v, data=True)):
            sid = "src:" + _src_key(d) if _src_key(d) else None
            if sid in g and not g.has_edge(v, sid, key="src"):
                g.add_edge(v, sid, key="src", rel="from_source", url=g.nodes[sid].get("url", ""))


def _read_json(path):
    path = Path(path)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def load_default_graph(stats_path=DEFAULT_STATS, foods_path=DEFAULT_FOODS, kb_dir=DEFAULT_KB,
                       genes_path=DEFAULT_GENES, web=True, curated_path=DEFAULT_CURATED):
    from diacare.kb import load_kb
    from diacare.web_ingest import load_records
    stats = _read_json(stats_path)
    foods = (_read_json(foods_path) or {}).get("foods")
    docs = load_kb(kb_dir) if Path(kb_dir).is_dir() else None
    if docs:   # bài nạp từ web đã có bộ ba được kiểm tra riêng (add_web_record), không trích khẳng định lần hai
        docs = [(n, t) for n, t in docs if not n.startswith("web_")]
    g = build_graph(stats, foods, docs, _read_json(genes_path), _read_json(curated_path))
    for rec in (load_records(kb_dir) if web else ()):   # tri thức nạp từ đường link (diacare.web_ingest)
        add_web_record(g, rec, stats)
    return g


# ---------- tri thức nạp từ web ----------

def add_web_record(g, rec, stats=None):
    """Thêm các bộ ba của một trang web vào đồ thị. Nút đã chuẩn hoá (T2D, yếu tố nguy cơ, triệu chứng, món ăn)
    dùng lại nút sẵn có; nút mới mang id web:<loại>:<slug>. Yếu tố nguy cơ -> T2D thành cạnh claims_risk như tài liệu
    kb/, được đối chiếu với BRFSS. Các quan hệ khác giữ tên quan hệ, gắn nguồn và câu gốc. Trả số cạnh đã thêm."""
    from diacare.web_ingest import norm
    added = 0
    for i, t in enumerate(rec.get("triples", [])):
        for nid, lab, name in ((t["s_id"], t["s_label"], t["s_name"]), (t["o_id"], t["o_label"], t["o_name"])):
            if nid not in g:
                g.add_node(nid, label=lab, name=name, provenance="web", source=rec["domain"])
            g.nodes[nid].setdefault("norm", norm(g.nodes[nid].get("name", name)))
        base = dict(source=rec["domain"], page=rec["id"], url=rec["url"], title=rec.get("title", ""),
                    sentence=t["evidence"][:300],
                    provenance="web", extractor=rec.get("extractor", ""))
        if t["relation"] == "risk_factor_of" and t["s_id"] in RISK_FACTORS and t["o_id"] == TARGET:
            claim = {"factor": t["s_id"], "direction": t["direction"], "source": rec["domain"]}
            verdict = verify_claim(claim, stats)["verdict"] if stats else "chưa đối chiếu"
            g.add_edge(t["s_id"], TARGET, key="web:" + rec["id"], rel="claims_risk", direction=t["direction"],
                       verdict=verdict, **base)
        else:
            g.add_edge(t["s_id"], t["o_id"], key=f"web:{rec['id']}:{i}", rel=t["relation"],
                       verdict="chưa đối chiếu", **base)
        added += 1
    _add_sources(g, {"page:" + rec["id"]: (rec.get("title") or rec["domain"], rec["url"])})
    return added


# Gợi ý quan hệ theo từ trong câu hỏi (không dấu): hỏi "triệu chứng" thì lấy cạnh symptom_of...
REL_HINTS = {"symptom_of": r"trieu chung|dau hieu|bieu hien", "complication_of": r"bien chung",
             "treats": r"thuoc|dieu tri|chua", "recommended_for": r"\ban\b|thuc pham|mon|che do an|kieng",
             "avoid_for": r"\ban\b|thuc pham|mon|che do an|kieng", "diagnoses": r"xet nghiem|chan doan"}
_GENERIC = {TARGET, "PREDIABETES_LAB"}
_PRE = re.compile(r"\btien\b")   # câu hỏi có nhắc "tiền (đái tháo đường)"


def _web_line(f):
    from diacare.web_ingest import REL_VI
    title = (f.get("title") or "").strip()[:80]
    page = f"trang \u201c{title}\u201d ({f['url']})" if title and f.get("url") else (f.get("url") or f["source"])
    return (f"Theo {page}: {f['s']} {REL_VI.get(f['rel'], f['rel'])} {f['o']} "
            f"(câu gốc: \u201c{f['sentence'][:160]}\u201d; lời trang web, chưa đối chiếu dữ liệu).")


def web_facts(g, question, limit=4):
    """Cạnh lấy từ web liên quan tới câu hỏi: ưu tiên cạnh có tên thực thể xuất hiện trong câu hỏi, sau đó tới
    cạnh có quan hệ khớp từ gợi ý (\"triệu chứng\", \"biến chứng\", \"thuốc\", \"ăn\")."""
    from diacare.web_ingest import norm
    q = norm(question)
    hint = {rel for rel, rx in REL_HINTS.items() if re.search(rx, q)}
    pre = bool(_PRE.search(q))
    direct, by_rel = [], []
    for u, v, d in g.edges(data=True):
        if d.get("provenance") != "web" or d["rel"] == "claims_risk":
            continue
        su, sv = g.nodes[u], g.nodes[v]
        nu, nv = su.get("norm") or norm(su.get("name", "")), sv.get("norm") or norm(sv.get("name", ""))
        f = {"s": su.get("name", u), "rel": d["rel"], "o": sv.get("name", v), "source": d["source"],
             "url": d.get("url"), "title": d.get("title", ""), "sentence": d.get("sentence", "")}
        if (len(nu) >= 3 and nu in q) or (v not in _GENERIC and len(nv) >= 3 and nv in q):
            direct.append(f)
        elif d["rel"] in hint and (pre or "PREDIABETES_LAB" not in (u, v)):
            by_rel.append(f)
    return (direct + by_rel)[:limit]


# ---------- thuốc, biến chứng, khuyến nghị (nút tra cứu) ----------

_CURATED = None


def curated_nodes():
    """Nút tra cứu kèm cách gọi tiếng Việt (vi), đọc một lần từ kb/graph/curated.json."""
    global _CURATED
    if _CURATED is None:
        _CURATED = {n["id"]: n for n in (_read_json(DEFAULT_CURATED) or {}).get("nodes", [])}
    return _CURATED


def _has_alias(text, aliases):
    """So khớp nguyên từ. Câu hỏi có dấu thì so có dấu ("mắt" khác "mất"); gõ không dấu thì so không dấu."""
    accented = text != strip_accents(text)
    for a in aliases:
        a = a.lower() if accented else strip_accents(a.lower())
        if re.search(r"(?<!\w)" + re.escape(a) + r"(?!\w)", text):
            return True
    return False


def link_entities(question, labels=("Drug", "Complication", "Condition")):
    """Nối câu hỏi vào nút thuốc / biến chứng / tình trạng của bảng tra cứu."""
    import unicodedata
    q = unicodedata.normalize("NFC", question.lower())
    return [nid for nid, n in curated_nodes().items() if n.get("label") in labels and _has_alias(q, n.get("vi", []))]


SKIP_RELS = {"from_source", "contains", "belongs_to", "has_gene", "linked_to"}


def node_facts(g, nid):
    """Các cạnh vào/ra của một nút (bỏ cạnh nguồn, dinh dưỡng, gen), dạng dùng chung với bản Neo4j."""
    if nid not in g:
        return None
    edges = []
    for direction, it in (("out", g.out_edges(nid, data=True)), ("in", g.in_edges(nid, data=True))):
        for u, v, d in it:
            if d["rel"] in SKIP_RELS:
                continue
            o = v if direction == "out" else u
            edges.append(dict(dir=direction, rel=d["rel"], id=o, name=g.nodes[o].get("name", o),
                              label=g.nodes[o].get("label"), note=d.get("note", ""), source=d.get("source", "")))
    return {"id": nid, "name": g.nodes[nid].get("name", nid), "label": g.nodes[nid].get("label"), "edges": edges}


def _src_short(src):
    if src.startswith("fda_"):
        return "nhãn thuốc FDA"
    if src.startswith("niddk_"):
        return "NIDDK"
    if src.startswith("medlineplus"):
        return "MedlinePlus"
    return {"brfss_2015": "BRFSS", "primekg_2.1": "PrimeKG", "ada_2024": "ADA"}.get(src, "")


def _pick(f, rel, direction, limit=5, note=True):
    out = []
    for e in f["edges"]:
        if e["rel"] == rel and e["dir"] == direction:
            x = e["name"] + (f" ({e['note']})" if note and e.get("note") and e["note"] != "cảnh báo đóng khung" else "")
            if x not in out:
                out.append(x)
    return out[:limit]


def _sources_of(f, rels):
    s = sorted({_src_short(e["source"]) for e in f["edges"] if e["rel"] in rels} - {""})
    return ", ".join(s)


DRUG_PARTS = [("treats", "dùng cho"), ("helps_with", "có thể giúp"), ("reduces_risk_of", "nhãn/tài liệu ghi giảm nguy cơ"),
              ("contraindicated_in", "chống chỉ định khi"), ("caution_in", "thận trọng khi"), ("may_cause", "có thể gây"),
              ("safe_in", "an toàn khi")]
TARGET_PARTS = [("worsens", "in", "yếu tố làm nặng"), ("leads_to", "in", "hậu quả của"), ("leads_to", "out", "có thể dẫn tới"),
                ("screened_by", "out", "kiểm tra bằng"), ("recommended_for", "in", "khuyến nghị"),
                ("reduces_risk_of", "in", "thuốc được ghi giảm nguy cơ"), ("contraindicated_in", "in", "chống chỉ định với"),
                ("caution_in", "in", "thận trọng với"), ("may_cause", "in", "có thể do thuốc"), ("safe_in", "in", "thuốc an toàn")]


def describe_entity(f):
    """Một dòng ngữ cảnh cho nút thuốc / biến chứng / tình trạng. Dòng thuốc luôn ghi là thông tin tham khảo."""
    if f["label"] == "Drug":
        parts = [f"{f['name']} (thông tin tham khảo; dùng hay đổi thuốc do bác sĩ quyết định):"]
        parts += [f"{txt} {', '.join(xs)};" for rel, txt in DRUG_PARTS if (xs := _pick(f, rel, "out"))]
    else:
        parts = [f"{f['name']}:"]
        if any(e["rel"] == "complication_of" and e["dir"] == "out" for e in f["edges"]):
            parts.append("biến chứng của đái tháo đường;")
        parts += [f"{txt}: {', '.join(xs)};" for rel, d, txt in TARGET_PARTS
                  if (xs := _pick(f, rel, d, limit=3, note=(rel != "recommended_for")))]
    src = _sources_of(f, {r for r, _ in DRUG_PARTS} | {r for r, _, _ in TARGET_PARTS} | {"complication_of"})
    return " ".join(parts).rstrip(";") + (f" (nguồn: {src})." if src else ".")


_ADVICE = re.compile(r"\bnen\b|lam gi|lam sao|cach nao|phong ngua|phong benh|khuyen|can lam")
_MED = re.compile(r"\bthuoc\b(?! la)")


def curated_lines(backend, question, limit=3):
    """Dòng ngữ cảnh từ phần tra cứu: thuốc/biến chứng nhắc trong câu hỏi, khuyến nghị cho yếu tố nguy cơ khi hỏi
    "nên làm gì", danh sách biến chứng / nhóm thuốc khi hỏi chung. Trả (dòng, các nút đã dùng)."""
    q = strip_accents(question.lower())
    ents = link_entities(question)
    lines, used = [], []
    for nid in ents[:limit]:
        f = backend.node_facts(nid)
        if f and f["edges"]:
            lines.append(describe_entity(f))
            used.append(nid)
    if _ADVICE.search(q):
        for fid in link_factors(question)[:2]:
            f = backend.node_facts(fid)
            recs = _pick(f, "recommended_for", "in", limit=4, note=False) if f else []
            if recs:
                lines.append(f"Khuyến nghị cho {f['name'].lower()} (nguồn: {_sources_of(f, {'recommended_for'})}): "
                             + "; ".join(recs) + ".")
                used.append(fid)
    generic_comp = "bien chung" in q and not any(curated_nodes()[e]["label"] == "Complication" for e in ents)
    generic_drug = _MED.search(q) and not any(curated_nodes()[e]["label"] == "Drug" for e in ents)
    if generic_comp or generic_drug:
        t = backend.node_facts(TARGET) or {"edges": []}
        if generic_comp and (xs := _pick(t, "complication_of", "in", limit=12)):
            lines.append("Biến chứng của đái tháo đường trong đồ thị (nguồn: MedlinePlus): " + ", ".join(xs) + ".")
        if generic_drug and (xs := _pick(t, "treats", "in", limit=12)):
            lines.append("Các nhóm thuốc điều trị đái tháo đường típ 2 trong đồ thị (nguồn: nhãn thuốc FDA, NIDDK; "
                         "chọn và chỉnh thuốc do bác sĩ): " + ", ".join(xs) + ".")
    return lines[:limit], used


# ---------- truy vấn ----------

def _alias_rx():
    out = {}
    for fid, meta in RISK_FACTORS.items():
        al = sorted({strip_accents(a.lower()) for a in meta["vi"]}, key=len, reverse=True)
        out[fid] = re.compile(r"(?<![a-z])(" + "|".join(re.escape(a) for a in al) + r")(?![a-z])")
    return out


_ALIAS = _alias_rx()


def link_factors(question):
    """Nối câu hỏi tiếng Việt vào các nút yếu tố nguy cơ (so khớp không dấu)."""
    q = strip_accents(question.lower())
    return [fid for fid, rx in _ALIAS.items() if rx.search(q)]


def edges_of(g, rel, src=None, dst=None):
    return [(u, v, d) for u, v, d in g.edges(data=True)
            if d["rel"] == rel and (src is None or u == src) and (dst is None or v == dst)]


def factor_facts(g, fid):
    """Gom ba loại cạnh của một yếu tố nguy cơ thành một mục, giữ nguyên nguồn của từng thứ."""
    node = g.nodes[fid]
    assoc = edges_of(g, "associated_with", fid, TARGET)
    claims = edges_of(g, "claims_risk", fid, TARGET)
    genes = edges_of(g, "shares_genes", fid, TARGET)
    return {"factor": fid, "name": node["name"], "measurable": node["measurable"],
            "association": assoc[0][2] if assoc else None,
            "claims": [{"source": d["source"], "direction": d["direction"], "verdict": d["verdict"],
                        "url": d.get("url", ""), "title": d.get("title", "")} for _, _, d in claims],
            "genes": ({k: genes[0][2][k] for k in ("n_genes", "genes", "primekg_nodes")} if genes else None)}


def describe_factor(facts):
    """Một dòng ngữ cảnh cho Advisor, tách rõ "tài liệu nói" và "dữ liệu đo"."""
    parts = [facts["name"] + ":"]
    if facts["claims"]:
        src = ", ".join(sorted({c["source"].split(".")[0] for c in facts["claims"]}))
        protective = all(c["direction"] < 0 for c in facts["claims"])
        parts.append(f"tài liệu ({src}) nêu là "
                     + ("yếu tố bảo vệ, giúp giảm nguy cơ." if protective else "yếu tố nguy cơ."))
    a = facts["association"]
    if a:
        n = f"{a['n']:,}".replace(",", ".")
        vn = lambda x: f"{x:g}".replace(".", ",")   # noqa: E731  số thập phân kiểu Việt
        parts.append(f"BRFSS 2015 (n = {n}): OR {vn(a['or_marginal'])} khi xét riêng, "
                     f"{vn(a['or_adjusted'])} khi hiệu chỉnh 21 chỉ số ({a['unit']}); là liên hệ, không phải nhân quả.")
        far = not 1 / OR_WEAK <= a["or_marginal"] <= OR_WEAK
        near = 1 / OR_WEAK <= a["or_adjusted"] <= OR_WEAK
        if far and near:
            parts.append("Liên hệ gần như biến mất sau hiệu chỉnh, nên phần lớn đến từ các yếu tố đi kèm.")
    elif not facts["measurable"]:
        parts.append("dữ liệu khảo sát không đo yếu tố này nên chưa đối chiếu được.")
    gn = facts.get("genes")
    if gn:
        ex = ", ".join([x.strip() for x in gn["genes"].split(",")][:GENE_EXAMPLES])
        parts.append(f"PrimeKG: chung {gn['n_genes']} gen với ĐTĐ típ 2 ({ex}), "
                     "là cơ chế chung, không phải mức nguy cơ.")
    verdicts = {c["verdict"] for c in facts["claims"]}
    if "mâu thuẫn" in verdicts:
        parts.append("Lưu ý: dữ liệu cho chiều ngược với tài liệu.")
    return " ".join(parts)


def facts_for_question(g, question, limit=3):
    """Các dòng tri thức từ đồ thị liên quan tới câu hỏi, để ghép vào ngữ cảnh của Advisor."""
    return [describe_factor(factor_facts(g, f)) for f in link_factors(question)[:limit]]


def structure(g):
    """Số liệu cấu trúc: đếm nút, cạnh theo loại, và tỉ lệ khẳng định kiểm chứng được."""
    rels, labels = {}, {}
    for _, _, d in g.edges(data=True):
        rels[d["rel"]] = rels.get(d["rel"], 0) + 1
    for _, d in g.nodes(data=True):
        labels[d["label"]] = labels.get(d["label"], 0) + 1
    verdicts = {}
    for _, _, d in edges_of(g, "claims_risk"):
        verdicts[d["verdict"]] = verdicts.get(d["verdict"], 0) + 1
    return {"nodes": g.number_of_nodes(), "edges": g.number_of_edges(),
            "by_relation": rels, "by_label": labels, "claim_verdicts": verdicts}


# ---------- xuất Neo4j ----------

def _cy(v):
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, (int, float)):
        return repr(v)
    if v is None:
        return "null"
    return "'" + str(v).replace("\\", "\\\\").replace("'", "\\'") + "'"


def to_cypher(g):
    """Script Cypher dựng lại đồ thị trong Neo4j. Dùng MERGE nên chạy lại nhiều lần vẫn đúng."""
    lines = ["CREATE CONSTRAINT entity_id IF NOT EXISTS FOR (n:Entity) REQUIRE n.id IS UNIQUE;"]
    for n, d in g.nodes(data=True):
        props = ", ".join(f"n.{k} = {_cy(v)}" for k, v in sorted(d.items()) if k != "label")
        lines.append(f"MERGE (n:Entity:{d['label']} {{id: {_cy(n)}}}) SET {props};")
    for u, v, d in g.edges(data=True):
        props = ", ".join(f"{k}: {_cy(val)}" for k, val in sorted(d.items()) if k != "rel")
        lines.append(f"MATCH (a:Entity {{id: {_cy(u)}}}), (b:Entity {{id: {_cy(v)}}}) "
                     f"MERGE (a)-[:{d['rel']} {{{props}}}]->(b);")
    return "\n".join(lines) + "\n"


def export_cypher_file(g=None, path=DEFAULT_CYPHER):
    """Xuất đồ thị tri thức nền ra tệp kịch bản khởi tạo Neo4j (DB_diabet.cypher).

    Không gồm cạnh nạp từ web: các bản ghi đó nằm ở kb/web_graph/ (gitignore, chứa câu trích bài viết)
    và được nạp riêng bằng Neo4jKG.add_record, nên tệp này giống nhau trên mọi máy."""
    g = g if g is not None else load_default_graph(web=False)
    path = Path(path)
    script = to_cypher(g)
    path.write_text(script, encoding="utf-8")
    return path


# ---------- đọc đồ thị từ Neo4j ----------

# Cùng một câu hỏi như factor_facts() nhưng chạy bằng Cypher trên Neo4j.
FACTOR_CYPHER = """
MATCH (f:RiskFactor {id: $fid})
OPTIONAL MATCH (f)-[a:associated_with]->(:Condition {id: 'T2D'})
OPTIONAL MATCH (f)-[s:shares_genes]->(:Condition {id: 'T2D'})
OPTIONAL MATCH (f)-[c:claims_risk]->(:Condition {id: 'T2D'})
RETURN f.name AS name, f.measurable AS measurable,
       a {.or_marginal, .or_adjusted, .unit, .n} AS association,
       s {.n_genes, .genes, .primekg_nodes} AS genes,
       collect(c {.source, .direction, .verdict, url: coalesce(c.url, ''), title: coalesce(c.title, '')}) AS claims
"""


# Cạnh lấy từ web liên quan tới câu hỏi ($q: câu hỏi đã bỏ dấu, chữ thường; $rels: quan hệ gợi ý từ câu hỏi).
WEB_CYPHER = """
MATCH (a:Entity)-[r]->(b:Entity)
WHERE r.provenance = 'web' AND type(r) <> 'claims_risk'
  AND ((size(a.norm) >= 3 AND $q CONTAINS a.norm)
       OR (NOT b.id IN ['T2D', 'PREDIABETES_LAB'] AND size(b.norm) >= 3 AND $q CONTAINS b.norm)
       OR (type(r) IN $rels AND ($pre OR NOT 'PREDIABETES_LAB' IN [a.id, b.id])))
RETURN a.name AS s, type(r) AS rel, b.name AS o, r.source AS source, r.url AS url, r.title AS title,
       r.sentence AS sentence,
       (size(a.norm) >= 3 AND $q CONTAINS a.norm) AS direct
ORDER BY direct DESC
LIMIT $limit
"""

# Các cạnh vào/ra của một nút thuốc / biến chứng / tình trạng (như node_facts() bản networkx).
NODE_CYPHER = """
MATCH (n:Entity {id: $id})
OPTIONAL MATCH (n)-[r]->(m:Entity) WHERE NOT type(r) IN $skip
WITH n, collect(CASE WHEN m IS NULL THEN NULL ELSE {dir: 'out', rel: type(r), id: m.id, name: m.name,
     label: [l IN labels(m) WHERE l <> 'Entity'][0], note: coalesce(r.note, ''), source: coalesce(r.source, '')} END) AS outs
OPTIONAL MATCH (m2:Entity)-[r2]->(n) WHERE NOT type(r2) IN $skip
RETURN n.name AS name, [l IN labels(n) WHERE l <> 'Entity'][0] AS label, outs,
       collect(CASE WHEN m2 IS NULL THEN NULL ELSE {dir: 'in', rel: type(r2), id: m2.id, name: m2.name,
     label: [l IN labels(m2) WHERE l <> 'Entity'][0], note: coalesce(r2.note, ''), source: coalesce(r2.source, '')} END) AS ins
"""

# Ghi một bộ ba vào Neo4j. Nhãn và kiểu quan hệ không truyền tham số được trong Cypher nên chỉ lấy từ danh sách cố
# định (web_ingest.NODE_TYPES, RELATIONS); mọi giá trị lấy từ trang web đều đi qua tham số, không ghép chuỗi.
WEB_NODE_CYPHER = "MERGE (n:Entity {{id: $id}}) SET n:{label}, n.name = coalesce(n.name, $name), n.norm = $norm, " \
                  "n.provenance = coalesce(n.provenance, 'web'), n.url = coalesce($url, n.url)"
WEB_EDGE_CYPHER = "MATCH (a:Entity {{id: $u}}), (b:Entity {{id: $v}}) MERGE (a)-[r:{rel} {{url: $url, key: $key}}]->(b) " \
                  "SET r += $props"


class Neo4jKG:
    """Đồ thị nằm trong Neo4j; ứng dụng truy vấn qua bolt thay vì dựng lại trong bộ nhớ."""

    name = "neo4j"

    def __init__(self, uri, user, password):
        from neo4j import GraphDatabase   # chỉ cần thư viện neo4j khi thật sự dùng Neo4j
        self.uri = uri
        self.driver = GraphDatabase.driver(uri, auth=(user, password))
        self.driver.verify_connectivity()

    def factor_facts(self, fid):
        with self.driver.session() as s:
            r = s.run(FACTOR_CYPHER, fid=fid).single()
        if r is None:
            return None
        return {"factor": fid, "name": r["name"], "measurable": r["measurable"],
                "association": r["association"], "claims": r["claims"], "genes": r["genes"]}

    def node_facts(self, nid):
        with self.driver.session() as s:
            r = s.run(NODE_CYPHER, id=nid, skip=sorted(SKIP_RELS)).single()
        if r is None:
            return None
        return {"id": nid, "name": r["name"], "label": r["label"], "edges": list(r["outs"]) + list(r["ins"])}

    def web_facts(self, question, limit=4):
        from diacare.web_ingest import norm
        q = norm(question)
        rels = [rel for rel, rx in REL_HINTS.items() if re.search(rx, q)]
        with self.driver.session() as s:
            return [dict(r) for r in s.run(WEB_CYPHER, q=q, rels=rels, pre=bool(_PRE.search(q)), limit=limit)]

    def add_record(self, rec, stats=None):
        """Ghi bản ghi web vào Neo4j bằng MERGE (chạy lại không nhân đôi). Dựng cạnh bằng add_web_record trên một
        đồ thị tạm để dùng chung cách chuẩn hoá và đối chiếu với bản networkx."""
        from diacare.web_ingest import NODE_TYPES, RELATIONS, norm
        tmp = nx.MultiDiGraph()
        for t in rec.get("triples", []):
            for nid in (t["s_id"], t["o_id"]):
                if nid in RISK_FACTORS:
                    tmp.add_node(nid, label="RiskFactor", name=RISK_FACTORS[nid]["name"])
        n = add_web_record(tmp, rec, stats)
        with self.driver.session() as s:
            for nid, d in tmp.nodes(data=True):
                label = d.get("label")
                if label not in NODE_TYPES and label != "Source":
                    continue
                s.run(WEB_NODE_CYPHER.format(label=label), id=nid, name=d.get("name", nid),
                      norm=norm(d.get("name", nid)), url=d.get("url") or None)
            for u, v, k, d in tmp.edges(keys=True, data=True):
                rel = d["rel"]
                if rel not in RELATIONS and rel not in ("claims_risk", "from_source"):
                    continue
                props = {kk: vv for kk, vv in d.items() if kk not in ("rel", "url")}
                s.run(WEB_EDGE_CYPHER.format(rel=rel), u=u, v=v, url=d["url"], key=k, props=props)
        return n

    def close(self):
        self.driver.close()


class MemoryKG:
    """Đồ thị networkx trong bộ nhớ, dựng từ tệp. Dùng khi không có Neo4j (test, demo, Kaggle)."""

    name = "networkx"

    def __init__(self, g=None, stats=None):
        self.g = g if g is not None else load_default_graph()
        self.stats = stats if stats is not None else _read_json(DEFAULT_STATS)
        self.lock = threading.Lock()   # đồ thị dùng chung giữa các request; nạp link thì sửa nó

    def factor_facts(self, fid):
        with self.lock:
            return factor_facts(self.g, fid) if fid in self.g else None

    def node_facts(self, nid):
        with self.lock:
            return node_facts(self.g, nid)

    def web_facts(self, question, limit=4):
        with self.lock:
            return web_facts(self.g, question, limit)

    def add_record(self, rec, stats=None):
        with self.lock:
            return add_web_record(self.g, rec, stats if stats is not None else self.stats)


def _claim_pages(facts):
    """Bài web đã nạp mà dòng yếu tố nguy cơ có nhắc: ghi đúng trang (tên bài và đường link) một lần."""
    pages = {}
    for f in facts:
        for c in f.get("claims") or []:
            if c.get("url"):
                pages.setdefault(c["url"], (c.get("title") or "").strip()[:80])
    return ["Trang web đã nạp được nhắc ở trên: "
            + "; ".join((f"“{t}” " if t else "") + url for url, t in pages.items()) + "."] if pages else []


class GraphAgent:
    """Agent đồ thị: nối câu hỏi vào nút yếu tố nguy cơ rồi lấy cả ba loại cạnh của từng nút."""

    def __init__(self, backend, limit=3):
        self.backend, self.limit = backend, limit

    def lookup(self, question):
        facts = [f for f in (self.backend.factor_facts(fid) for fid in link_factors(question)[:self.limit]) if f]
        web = self.backend.web_facts(question) if hasattr(self.backend, "web_facts") else []
        cur, used = curated_lines(self.backend, question) if hasattr(self.backend, "node_facts") else ([], [])
        query = None
        if self.backend.name == "neo4j":
            query = "\n\n".join([FACTOR_CYPHER.strip()] + ([NODE_CYPHER.strip()] if used else [])
                                + ([WEB_CYPHER.strip()] if web else []))
        return {"backend": self.backend.name, "factors": [f["factor"] for f in facts],
                "lines": [describe_factor(f) for f in facts] + _claim_pages(facts) + cur + [_web_line(w) for w in web],
                "facts": facts,
                "entities": used, "web": web, "query": query}

    def add_record(self, rec, stats=None):
        """Nạp bản ghi web vào đồ thị đang chạy (networkx hoặc Neo4j). Trả số cạnh đã thêm."""
        return self.backend.add_record(rec, stats)


# ---------- đồ thị con đã dùng, để hiện trên giao diện ----------

def _vn(x):
    return f"{x:g}".replace(".", ",")


def subgraph_edges(facts):
    """Các cạnh yếu tố -> ĐTĐ típ 2 mà Graph agent đã đọc cho một câu hỏi, mỗi cạnh một dòng có nguồn."""
    rows = []
    for f in facts or []:
        for c in f.get("claims") or []:
            rows.append({"factor": f["name"], "rel": "claims_risk", "source": c.get("url") or c["source"],
                         "detail": ("tài liệu nêu là yếu tố bảo vệ" if c["direction"] < 0
                                    else "tài liệu nêu là yếu tố nguy cơ") + f"; kiểm chứng BRFSS: {c['verdict']}"})
        a = f.get("association")
        if a:
            rows.append({"factor": f["name"], "rel": "associated_with", "source": f"BRFSS 2015 (n = {a['n']:,})".replace(",", "."),
                         "detail": f"OR {_vn(a['or_marginal'])} xét riêng, {_vn(a['or_adjusted'])} hiệu chỉnh "
                                   f"({a['unit']})"})
        g = f.get("genes")
        if g:
            rows.append({"factor": f["name"], "rel": "shares_genes", "source": "PrimeKG 2.1",
                         "detail": f"chung {g['n_genes']} gen: {g['genes']}"})
    return rows


EDGE_STYLE = {"claims_risk": ("#b45309", "dashed"), "associated_with": ("#1d4ed8", "solid"),
              "shares_genes": ("#047857", "dotted")}


def subgraph_dot(facts):
    """Đồ thị con dạng Graphviz DOT: nút yếu tố bên trái, nút ĐTĐ típ 2 bên phải, ba kiểu cạnh tô màu riêng."""
    def q(t):
        return '"' + str(t).replace("\\", "\\\\").replace('"', '\\"') + '"'
    out = ["digraph KG {", "  rankdir=LR; bgcolor=transparent;",
           '  node [shape=box, style="rounded,filled", fillcolor="#f1f5f9", fontname="Arial", fontsize=11];',
           '  edge [fontname="Arial", fontsize=9];',
           f'  {q(TARGET)} [label="Đái tháo đường típ 2", fillcolor="#fee2e2"];']
    for f in facts or []:
        out.append(f"  {q(f['factor'])} [label={q(f['name'])}];")
        for c in f.get("claims") or []:
            color, style = EDGE_STYLE["claims_risk"]
            out.append(f"  {q(f['factor'])} -> {q(TARGET)} [label={q('claims_risk: ' + c['source'].split('.')[0])}, "
                       f'color="{color}", fontcolor="{color}", style={style}];')
        a = f.get("association")
        if a:
            color, style = EDGE_STYLE["associated_with"]
            out.append(f"  {q(f['factor'])} -> {q(TARGET)} [label={q('associated_with: OR ' + _vn(a['or_adjusted']))}, "
                       f'color="{color}", fontcolor="{color}", style={style}];')
        g = f.get("genes")
        if g:
            color, style = EDGE_STYLE["shares_genes"]
            label = f"shares_genes: {g['n_genes']} gen"
            out.append(f"  {q(f['factor'])} -> {q(TARGET)} [label={q(label)}, "
                       f'color="{color}", fontcolor="{color}", style={style}];')
    out.append("}")
    return "\n".join(out)


def format_kg(kg):
    """Khối ngữ cảnh gửi cho Advisor."""
    if not kg or not kg["lines"]:
        return ""
    return ("Tri thức từ đồ thị [kg] (tài liệu nói gì, dữ liệu BRFSS đo được gì, gen chung theo PrimeKG; "
            "số liệu là mối liên hệ thống kê, không phải quan hệ nhân quả):\n"
            + "\n".join("- " + line for line in kg["lines"]))
