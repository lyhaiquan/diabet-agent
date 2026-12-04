"""Nạp tri thức từ một đường link vào đồ thị tri thức.

    python tools/ingest_url.py <url>                       # xem trước các bộ ba trích được, chưa ghi gì
    python tools/ingest_url.py <url> --commit              # ghi kb/web_graph/<id>.json và kb/web_<id>.txt
    python tools/ingest_url.py <url> --commit --neo4j      # ghi thêm vào Neo4j (neo4j.local.json / NEO4J_*)
    python tools/ingest_url.py --file trang.html --url <url>   # trang chặn tải tự động: dùng tệp HTML đã lưu

--extractor rules | llm | both (mặc định both nếu Ollama chạy, rules nếu không). LLM theo DIACARE_MODEL.
"""
import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from diacare import web_ingest as w  # noqa: E402
from diacare.kg import GraphAgent, MemoryKG  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url", nargs="?")
    ap.add_argument("--file", help="tệp HTML hoặc .txt đã lưu (khi trang chặn tải tự động)")
    ap.add_argument("--url", dest="url_opt", help="đường link gốc của --file, để ghi nguồn")
    ap.add_argument("--extractor", choices=("rules", "llm", "both"))
    ap.add_argument("--commit", action="store_true")
    ap.add_argument("--neo4j", action="store_true")
    a = ap.parse_args()
    url = a.url or a.url_opt
    if not url and not a.file:
        ap.error("cần url hoặc --file")

    llm = None
    if a.extractor != "rules":
        from diacare.llm import OllamaLLM
        llm = OllamaLLM(model=os.environ.get("DIACARE_MODEL", "qwen2.5:3b"))
        try:
            llm.warm()
        except Exception as e:  # noqa: BLE001
            if a.extractor in ("llm", "both"):
                sys.exit(f"Không gọi được Ollama ({type(e).__name__}).")
            print("[ingest] Ollama không chạy, chỉ trích bằng luật.")
            llm = None
    foods = w.load_foods()
    try:
        if a.file:
            rec = w.ingest_text(Path(a.file).read_text(encoding="utf-8", errors="replace"), url or Path(a.file).name,
                                llm=llm, foods=foods, extractor=a.extractor)
        else:
            rec = w.ingest_url(url, llm=llm, foods=foods, extractor=a.extractor)
    except w.IngestError as e:
        sys.exit(f"[ingest] {e}")

    print(f"{rec['title']}\n{rec['url']}\nbộ trích: {rec['extractor']} · {rec['chars']} ký tự · "
          f"{rec['n_raw']} bộ ba thô -> giữ {len(rec['triples'])}, loại {len(rec['rejected'])}")
    for t in rec["triples"]:
        print(f"  + {t['s_name']} --{t['relation']}--> {t['o_name']}   [{t['s_id']} -> {t['o_id']}]")
        print(f"      “{t['evidence'][:150]}”")
    for t in rec["rejected"][:10]:
        print(f"  - {t.get('subject')} --{t.get('relation')}--> {t.get('object')}: {t['reason']}")
    if not a.commit:
        print("\nChưa ghi gì. Thêm --commit để nạp vào đồ thị.")
        return
    kb_dir = Path(os.environ.get("DIACARE_KB") or ROOT / "kb")
    if a.neo4j:
        from diacare.factory import neo4j_config
        from diacare.kg import Neo4jKG
        agent = GraphAgent(Neo4jKG(*neo4j_config()))
    else:
        agent = GraphAgent(MemoryKG())
    res = w.commit_record(rec, agent, kb_dir)
    print(f"\nĐã lưu {res['saved']}; thêm {res['edges_added']} cạnh vào {res['backend']}.")


if __name__ == "__main__":
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8")
    main()
