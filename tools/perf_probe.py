"""Đo hiệu năng DiaCare trên máy thật: khởi động lạnh, thời gian từng agent, GPU, CPU, VRAM.

    python tools/perf_probe.py --n 40 --out docs/results/2026-12-01_perf

Chạy trong một tiến trình mới (để đo đúng thời gian import và nạp mô hình). Cần Ollama đang chạy với mô hình trong
DIACARE_MODEL (mặc định qwen2.5:3b). Dùng DB SQLite tạm: không đụng dữ liệu người dùng.

Cách đo:
- Khởi động lạnh: bấm giờ từng bước dựng Parts (import, Predictor, mô hình nhúng, kho tài liệu, đồ thị, RL, LLM).
- Mỗi câu hỏi: on_step cho mốc kết thúc của từng agent, trace cho thời gian của nó, nên dựng lại được khoảng
  [bắt đầu, kết thúc] của từng agent trên cùng trục thời gian với bộ lấy mẫu GPU/CPU.
- Bộ lấy mẫu: nvidia-smi -lms 200 (GPU %, VRAM, điện) và psutil (CPU toàn máy, CPU của tiến trình ollama).
"""
import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

T0 = time.perf_counter()


def now():
    return time.perf_counter()


class Sampler:
    def __init__(self, period_ms=200):
        import psutil
        self.psutil = psutil
        self.period = period_ms / 1000
        self.gpu, self.cpu = [], []
        self._stop = threading.Event()
        self.proc = None

    def _gpu_reader(self):
        cmd = ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,power.draw",
               "--format=csv,noheader,nounits", f"-lms={int(self.period * 1000)}"]
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
        except FileNotFoundError:
            return
        for line in self.proc.stdout:
            if self._stop.is_set():
                break
            try:
                util, mem, power = [float(x.strip()) for x in line.split(",")[:3]]
            except ValueError:
                continue
            self.gpu.append((now(), util, mem, power))

    def _cpu_reader(self):
        ps = self.psutil
        ps.cpu_percent(None)
        me = ps.Process()
        me.cpu_percent(None)
        ollama = {}
        while not self._stop.is_set():
            time.sleep(self.period)
            total = ps.cpu_percent(None)
            for p in ps.process_iter(["name"]):
                if p.info["name"] and "ollama" in p.info["name"].lower() and p.pid not in ollama:
                    try:
                        p.cpu_percent(None)
                        ollama[p.pid] = p
                    except ps.Error:
                        pass
            oll = 0.0
            for pid, p in list(ollama.items()):
                try:
                    oll += p.cpu_percent(None)
                except ps.Error:
                    ollama.pop(pid, None)
            n = ps.cpu_count() or 1
            self.cpu.append((now(), total, me.cpu_percent(None) / n, oll / n))

    def start(self):
        for fn in (self._gpu_reader, self._cpu_reader):
            threading.Thread(target=fn, daemon=True).start()

    def stop(self):
        self._stop.set()
        if self.proc:
            self.proc.terminate()


def pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, int(round(p / 100 * len(xs) + 0.5)) - 1))
    return round(xs[k], 1)


def mean(xs):
    return round(statistics.fmean(xs), 1) if xs else None


def cold_start():
    out = {}
    t = now()
    import diacare.factory as F  # noqa: F401 - đo thời gian import (torch, sklearn...)
    from diacare.kb import load_kb
    from diacare.nutrition import NutritionAgent, load_foods
    from diacare.predictor import Predictor
    from diacare.retriever import Retriever
    from diacare.rl import load_policy
    out["import_ms"] = (now() - t) * 1000
    t = now()
    predictor = Predictor(ROOT / "models")
    out["predictor_load_ms"] = (now() - t) * 1000
    t = now()
    embed = F.make_embed_fn()
    out["embed_model_load_ms"] = (now() - t) * 1000
    t = now()
    docs = load_kb(os.environ.get("DIACARE_KB") or ROOT / "kb")
    retriever = Retriever(embed, docs, min_score=F.default_min_score(), mode="dense")
    out["kb_index_ms"] = (now() - t) * 1000
    t = now()
    graph = F.make_graph_agent()
    out["graph_build_ms"] = (now() - t) * 1000
    t = now()
    prior = load_policy()
    out["rl_policy_ms"] = (now() - t) * 1000
    t = now()
    nutrition = NutritionAgent(load_foods(ROOT / "data" / "nutrition" / "vn_foods.json"))
    out["nutrition_ms"] = (now() - t) * 1000
    llm = F.make_llm()
    feats = F.parse_features(None)
    parts = F.Parts(predictor, retriever, llm, nutrition, graph, prior, set(feats), Path(tempfile.gettempdir()) / "perf_runs.jsonl")
    out["total_parts_ms"] = sum(out.values())
    return {k: round(v, 1) for k, v in out.items()}, parts


def pick_cases(n):
    cases = json.loads((ROOT / "eval" / "cases.json").read_text(encoding="utf-8"))
    cases = [c for c in cases if c["category"] != "journal" and "q" in c]  # nhật ký cần DB có số đo; ca nhiều lượt bỏ
    by_cat = {}
    for c in cases:
        by_cat.setdefault(c["category"], []).append(c)
    out, i = [], 0
    while len(out) < n and any(by_cat.values()):  # xoay vòng theo nhóm để đủ loại câu hỏi
        cat = list(by_cat)[i % len(by_cat)]
        if by_cat[cat]:
            out.append(by_cat[cat].pop(0))
        i += 1
    return out


def in_window(samples, a, b, idx):
    return [s[idx] for s in samples if a <= s[0] <= b]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=40)
    ap.add_argument("--out", default=str(ROOT / "docs" / "results" / "perf"))
    ap.add_argument("--warm", action="store_true", help="hâm nóng mô hình như API/Streamlit làm khi khởi động")
    ap.add_argument("--legacy-url", action="store_true", help="gọi Ollama qua localhost như bản trước 2026-12-01")
    args = ap.parse_args()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    sampler = Sampler()
    sampler.start()
    idle_from = now()
    time.sleep(2)  # nền: máy lúc nghỉ
    idle = (idle_from, now())

    cold, parts = cold_start()
    if args.legacy_url:  # tái hiện bản cũ: gọi Ollama qua "localhost" (Windows thử IPv6 ::1 trước)
        parts.llm.url = parts.llm.url.replace("127.0.0.1", "localhost")
    if args.warm and hasattr(parts.llm, "warm"):
        t = now()
        parts.llm.warm()
        cold["llm_warm_ms"] = round((now() - t) * 1000, 1)
    print("khởi động lạnh (ms):", cold, flush=True)

    from diacare.db import Store
    from diacare.factory import orchestrator_from_parts
    from diacare.samples import HIGH_RISK, LOW_RISK
    from diacare.state import State

    db = Path(tempfile.mkdtemp()) / "perf.db"
    store = Store(db)
    cases = pick_cases(args.n + 1)
    runs = []
    for i, case in enumerate(cases):
        sid = store.start_session(None)
        orch = orchestrator_from_parts(parts, store, sid, rl_epsilon_value=0)
        steps, first_tok = [], {}
        t_start = now()

        def on_step(e):
            steps.append({"agent": e["agent"], "ms": e["ms"], "end": now()})

        def on_token(_):
            first_tok.setdefault("t", now())

        prof = case["profile"]
        prof = dict(HIGH_RISK if prof == "high" else LOW_RISK) if isinstance(prof, str) else dict(prof)
        state = orch.run(State(question=case["q"], profile=prof), on_token=on_token, on_step=on_step)
        t_end = now()
        usage = dict(state.usage or {})
        run = {"case": case["id"], "category": case["category"], "warmup": i == 0, "start": t_start, "end": t_end,
               "wall_ms": round((t_end - t_start) * 1000, 1),
               "ttft_ms": round((first_tok["t"] - t_start) * 1000, 1) if "t" in first_tok else None,
               "usage": usage, "flags": list(state.flags), "steps": steps}
        runs.append(run)
        print(f"[{i}] {case['category']:<12} {run['wall_ms']:>8.0f} ms  ttft={run['ttft_ms']}  "
              f"tok={usage.get('completion_tokens')}  load={usage.get('load_ms')}", flush=True)
    time.sleep(1)
    sampler.stop()

    # ---- tổng hợp ----
    measured = [r for r in runs if not r["warmup"]]
    llm_runs = [r for r in measured if r["usage"].get("completion_tokens")]
    agents = {}
    for r in measured:
        for s in r["steps"]:
            agents.setdefault(s["agent"], []).append(s["ms"])
    total_agent = sum(sum(v) for v in agents.values()) or 1
    agent_rows = sorted(({"agent": a, "n": len(v), "mean_ms": mean(v), "p50_ms": pct(v, 50), "p95_ms": pct(v, 95),
                          "share": round(sum(v) / total_agent, 3)} for a, v in agents.items()),
                        key=lambda r: -r["share"])

    def window_stats(kind):
        gpu_u, gpu_m, cpu_t, cpu_o = [], [], [], []
        for r in measured:
            for s in r["steps"]:
                a, b = s["end"] - s["ms"] / 1000, s["end"]
                is_llm = s["agent"] == "Advisor"
                if (kind == "llm") != is_llm:
                    continue
                gpu_u += in_window(sampler.gpu, a, b, 1)
                gpu_m += in_window(sampler.gpu, a, b, 2)
                cpu_t += in_window(sampler.cpu, a, b, 1)
                cpu_o += in_window(sampler.cpu, a, b, 3)
        return {"gpu_util_mean": mean(gpu_u), "gpu_util_p95": pct(gpu_u, 95), "vram_mb_max": max(gpu_m) if gpu_m else None,
                "cpu_total_mean": mean(cpu_t), "cpu_ollama_mean": mean(cpu_o), "samples": len(gpu_u)}

    span = (measured[0]["start"], measured[-1]["end"]) if measured else (0, 0)
    busy = in_window(sampler.gpu, *span, 1)
    summary = {
        "model": os.environ.get("DIACARE_MODEL", "qwen2.5:3b"), "n": len(measured), "cold_start_ms": cold,
        "first_llm_call": runs[0]["usage"] if runs else None,
        "turn": {"wall_p50_ms": pct([r["wall_ms"] for r in measured], 50),
                 "wall_p95_ms": pct([r["wall_ms"] for r in measured], 95),
                 "ttft_p50_ms": pct([r["ttft_ms"] for r in measured if r["ttft_ms"]], 50),
                 "ttft_p95_ms": pct([r["ttft_ms"] for r in measured if r["ttft_ms"]], 95)},
        "llm": {"runs_with_llm": len(llm_runs),
                "completion_tokens_mean": mean([r["usage"]["completion_tokens"] for r in llm_runs]),
                "prompt_tokens_mean": mean([r["usage"]["prompt_tokens"] for r in llm_runs]),
                "prompt_eval_ms_mean": mean([r["usage"].get("prompt_eval_ms", 0) for r in llm_runs]),
                "eval_ms_mean": mean([r["usage"].get("eval_ms", 0) for r in llm_runs]),
                "load_ms_mean": mean([r["usage"].get("load_ms", 0) for r in llm_runs]),
                "gen_tok_per_s": mean([r["usage"]["completion_tokens"] / (r["usage"]["eval_ms"] / 1000)
                                       for r in llm_runs if r["usage"].get("eval_ms")]),
                "prompt_tok_per_s": mean([r["usage"]["prompt_tokens"] / (r["usage"]["prompt_eval_ms"] / 1000)
                                          for r in llm_runs if r["usage"].get("prompt_eval_ms")])},
        "agents": agent_rows,
        "during_llm": window_stats("llm"), "outside_llm": window_stats("other"),
        "gpu_busy_share": round(sum(1 for u in busy if u >= 30) / len(busy), 3) if busy else None,
        "idle": {"gpu_util_mean": mean(in_window(sampler.gpu, *idle, 1)), "cpu_total_mean": mean(in_window(sampler.cpu, *idle, 1)),
                 "vram_mb": mean(in_window(sampler.gpu, *idle, 2))},
    }
    (out_dir / "raw.json").write_text(json.dumps({"runs": runs, "gpu": sampler.gpu, "cpu": sampler.cpu},
                                                 ensure_ascii=False), encoding="utf-8")
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
