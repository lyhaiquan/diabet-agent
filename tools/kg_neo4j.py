"""Nạp đồ thị tri thức DiaCare vào Neo4j chạy trong Docker và chạy các truy vấn Cypher minh hoạ.

Dùng container riêng `diacare-neo4j` trên cổng 7475 (Browser) và 7688 (bolt), để không đụng tới
Neo4j của dự án khác trên 7474/7687: script xoá sạch cơ sở dữ liệu trước khi nạp.
Mật khẩu sinh ngẫu nhiên, lưu trong neo4j.local.json ở gốc repo (đã gitignore).

Dữ liệu của Neo4j được gắn ra thư mục neo4j_data/ ở gốc repo (đã gitignore), giống thư mục data của MySQL:
  neo4j_data/data/databases/neo4j/      tệp lưu nút, cạnh, thuộc tính (neostore.*.db)
  neo4j_data/data/transactions/neo4j/   nhật ký giao dịch, ghi trước rồi mới chép vào neostore
Xoá container không mất dữ liệu; xoá thư mục này thì mất.

Chạy:  python tools/kg_neo4j.py
Rồi mở http://localhost:7475, kết nối bolt://localhost:7688, user neo4j, mật khẩu trong neo4j.local.json.
Kết quả truy vấn ghi ra docs/results/kg_neo4j_queries.json.
"""
import json
import secrets
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from diacare.kg import load_default_graph, structure, to_cypher  # noqa: E402

NAME = "diacare-neo4j"
CFG = ROOT / "neo4j.local.json"
OUT = ROOT / "docs" / "results" / "kg_neo4j_queries.json"

QUERIES = [
    ("Yếu tố nào tài liệu nêu là nguy cơ nhưng dữ liệu BRFSS không đo được?",
     """MATCH (f:RiskFactor)-[c:claims_risk]->(:Condition {id: 'T2D'})
        WHERE NOT f.measurable
        RETURN f.name AS yeu_to, collect(DISTINCT c.source) AS nguon ORDER BY yeu_to"""),
    ("Với yếu tố đo được: tài liệu nói gì, dữ liệu đo được bao nhiêu?",
     """MATCH (f:RiskFactor)-[a:associated_with]->(t:Condition {id: 'T2D'})
        OPTIONAL MATCH (f)-[c:claims_risk]->(t)
        RETURN f.name AS yeu_to, a.or_marginal AS or_rieng, a.or_adjusted AS or_hieu_chinh,
               count(c) AS so_tai_lieu_neu, collect(DISTINCT c.verdict) AS ket_luan
        ORDER BY or_rieng DESC"""),
    ("HbA1c bao nhiêu thì ở mức nào (ngưỡng ADA 2024)?",
     """MATCH (:LabTest {id: 'hba1c'})-[r:indicates]->(c:Condition)
        RETURN c.name AS muc, r.min AS tu, r.max AS duoi, r.unit AS don_vi ORDER BY coalesce(r.min, 0)"""),
    ("Triệu chứng nào phải gọi cấp cứu?",
     """MATCH (s:Symptom)-[:requires]->(:Action {id: 'EMERGENCY'}) RETURN s.name AS trieu_chung ORDER BY trieu_chung"""),
    ("Năm món nhiều tinh bột nhất trên 100 g",
     """MATCH (f:Food)-[r:contains]->(:Nutrient {id: 'carb_g'})
        RETURN f.name AS mon, r.g_per_100g AS carb_g ORDER BY carb_g DESC LIMIT 5"""),
    ("Thuốc nào chống chỉ định hoặc cần thận trọng khi có bệnh thận do đái tháo đường?",
     """MATCH (d:Drug)-[r:contraindicated_in|caution_in]->(:Complication {id: 'COMP_KIDNEY'})
        RETURN d.name AS thuoc, type(r) AS quan_he, r.note AS ghi_chu, r.sentence AS cau_trich, r.source AS nguon"""),
    ("Biến chứng thận: kiểm tra bằng gì, nên làm gì, nguồn nào?",
     """MATCH (c:Complication {id: 'COMP_KIDNEY'})
        OPTIONAL MATCH (c)-[:screened_by]->(t:LabTest)
        OPTIONAL MATCH (r:Recommendation)-[:recommended_for]->(c)
        OPTIONAL MATCH (c)-[:from_source]->(s:Source)
        RETURN collect(DISTINCT t.name) AS xet_nghiem, collect(DISTINCT r.name) AS khuyen_nghi,
               collect(DISTINCT s.name) AS nguon"""),
    ("Nhiều bước: yếu tố nguy cơ -> gen chung -> ĐTĐ típ 2 (PrimeKG)",
     """MATCH (f:RiskFactor)-[:has_gene]->(g:Gene)-[:linked_to]->(:Condition {id: 'T2D'})
        RETURN f.name AS yeu_to, count(g) AS so_gen, collect(g.name)[..5] AS vi_du ORDER BY so_gen DESC"""),
    ("Đếm nút theo nhãn",
     """MATCH (n:Entity) RETURN [l IN labels(n) WHERE l <> 'Entity'][0] AS nhan, count(*) AS so_nut
        ORDER BY so_nut DESC"""),
    ("Đếm cạnh theo loại",
     """MATCH ()-[r]->() RETURN type(r) AS loai_canh, count(*) AS so_canh ORDER BY so_canh DESC"""),
]


def _config():
    if not CFG.exists():
        CFG.write_text(json.dumps({"uri": "bolt://localhost:7688", "user": "neo4j",
                                   "password": "dc-" + secrets.token_urlsafe(12)}, indent=1), encoding="utf-8")
    return json.loads(CFG.read_text(encoding="utf-8"))


DATA_DIR = ROOT / "neo4j_data"


def _mounted_here():
    """Container hiện có đã gắn /data ra neo4j_data/ chưa (bản cũ dùng volume ẩn danh của Docker)."""
    out = subprocess.run(["docker", "inspect", NAME, "--format", "{{json .Mounts}}"],
                         capture_output=True, text=True).stdout
    try:
        mounts = json.loads(out)
    except ValueError:
        return False
    return any(m.get("Destination") == "/data" and m.get("Type") == "bind" for m in mounts)


# Neo4j trong container tưởng mình ở cổng 7687/7474 và báo địa chỉ đó cho Neo4j Browser; trang Browser sẽ tự
# kết nối nhầm sang 7687 (có thể là Neo4j của dự án khác). Phải báo đúng cổng đã ánh xạ ra ngoài.
ADVERTISED = {"NEO4J_server_bolt_advertised__address": "localhost:7688",
              "NEO4J_server_http_advertised__address": "localhost:7475"}


def _advertised_ok():
    out = subprocess.run(["docker", "inspect", NAME, "--format", "{{json .Config.Env}}"],
                         capture_output=True, text=True).stdout
    try:
        env = set(json.loads(out))
    except ValueError:
        return False
    return all(f"{k}={v}" in env for k, v in ADVERTISED.items())


def _start(cfg):
    have = subprocess.run(["docker", "ps", "-a", "-q", "-f", f"name=^{NAME}$"],
                          capture_output=True, text=True).stdout.strip()
    if have and not (_mounted_here() and _advertised_ok()):
        # Container cũ lưu dữ liệu trong volume ẩn danh, không nhìn thấy từ Windows: dựng lại.
        # Không mất gì vì đồ thị được nạp lại từ tệp ngay sau đó.
        subprocess.run(["docker", "rm", "-f", NAME], check=True, capture_output=True)
        have = ""
    if have:
        subprocess.run(["docker", "start", NAME], check=True, capture_output=True)
        return
    (DATA_DIR / "data").mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "logs").mkdir(parents=True, exist_ok=True)
    subprocess.run(["docker", "run", "-d", "--name", NAME, "-p", "7475:7474", "-p", "7688:7687",
                    "-v", f"{DATA_DIR / 'data'}:/data", "-v", f"{DATA_DIR / 'logs'}:/logs",
                    *[a for k, v in ADVERTISED.items() for a in ("-e", f"{k}={v}")],
                    "-e", f"NEO4J_AUTH={cfg['user']}/{cfg['password']}", "neo4j:5"],
                   check=True, capture_output=True)


def _connect(cfg):
    from neo4j import GraphDatabase
    for _ in range(60):          # Neo4j cần 10-30 giây mới nhận kết nối
        try:
            drv = GraphDatabase.driver(cfg["uri"], auth=(cfg["user"], cfg["password"]))
            drv.verify_connectivity()
            return drv
        except Exception:
            time.sleep(2)
    raise SystemExit(f"Neo4j không lên sau 2 phút; xem: docker logs {NAME}")


def main():
    cfg = _config()
    _start(cfg)
    drv = _connect(cfg)
    g = load_default_graph()
    stmts = [s for s in to_cypher(g).split(";\n") if s.strip()]
    with drv.session() as s:
        s.run("MATCH (n) DETACH DELETE n")
        s.run(stmts[0])                      # ràng buộc id duy nhất, phải chạy ngoài giao dịch dữ liệu
        with s.begin_transaction() as tx:
            for st in stmts[1:]:
                tx.run(st)
            tx.commit()
        nodes = s.run("MATCH (n) RETURN count(n) AS c").single()["c"]
        rels = s.run("MATCH ()-[r]->() RETURN count(r) AS c").single()["c"]
        print(f"Đã nạp {nodes} nút, {rels} cạnh vào {cfg['uri']}")
        res = {"nodes": nodes, "edges": rels, "graph": structure(g), "queries": []}
        for question, cypher in QUERIES:
            rows = [r.data() for r in s.run(cypher)]
            res["queries"].append({"question": question, "cypher": " ".join(cypher.split()), "rows": rows})
            print("\n# " + question)
            for r in rows[:10]:
                print("  ", r)
    drv.close()

    # Khởi động lại container: khi tắt êm, Neo4j chép hết nhật ký giao dịch vào tệp neostore.*.db
    # (bản Community không có thủ tục db.checkpoint). Đếm lại sau khi bật là bằng chứng dữ liệu nằm trên đĩa.
    subprocess.run(["docker", "restart", NAME], check=True, capture_output=True)
    drv = _connect(cfg)
    with drv.session() as s:
        after = s.run("MATCH (n) RETURN count(n) AS c").single()["c"]
    drv.close()
    print(f"\nSau khi khởi động lại Neo4j: còn {after} nút. Dữ liệu nằm ở {DATA_DIR / 'data' / 'databases' / 'neo4j'}")
    res["nodes_after_restart"] = after
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


if __name__ == "__main__":
    main()
