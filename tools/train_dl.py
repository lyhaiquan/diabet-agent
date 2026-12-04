"""Huấn luyện Predictor học sâu (mặc định của DiaCare): MLP trên ba nguồn, hiệu chỉnh isotonic.

Dùng đúng cách chia dữ liệu, cách điền thiếu và cách đánh giá của tools/train_multisource.py (mỗi nguồn 70/10/20
phân tầng, hạt giống 42), nên số liệu so thẳng được với HistGradientBoosting đa nguồn.

Mô hình: MLP 42-64-32-1 (21 chỉ số + 21 cờ thiếu; ReLU, dropout 0,2; BCE; Adam lr 1e-3, lô 1024).
Dừng sớm theo log-loss trên phần hiệu chỉnh (patience 3, tối đa 30 epoch), giữ trọng số tốt nhất.
Sau đó hiệu chỉnh isotonic trên chính phần hiệu chỉnh đó.

Ra:
- models/predictor_dl.joblib  (state_dict, mu, sd, trung vị điền thiếu, bộ hiệu chỉnh)
- docs/results/dl_eval.json   (AUC, Brier, ECE trên tập kiểm tra từng nguồn, so với HGB đã lưu)
Không ghi đè models/predictor_ms.joblib (HGB, giữ làm mốc so sánh).

Chạy:  python tools/train_dl.py
"""
import json
import sys
import time
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
import torch
from sklearn.isotonic import IsotonicRegression
from torch import nn

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))
from diacare.model import MLP  # noqa: E402
from diacare.predictor import Predictor  # noqa: E402
from train_multisource import DATA, FEATURES, LABEL, SEED, SOURCES, Imputer, evaluate, split  # noqa: E402

MODELS = ROOT / "models"
RESULT = ROOT / "docs" / "results" / "dl_eval.json"
MAX_EPOCHS, PATIENCE, BATCH = 30, 3, 1024


def train_mlp(Xtr, ytr, Xva, yva):
    torch.manual_seed(SEED)
    mu, sd = Xtr.mean(0), Xtr.std(0) + 1e-6
    net = MLP(Xtr.shape[1])
    Xt = torch.from_numpy(((Xtr - mu) / sd).astype(np.float32))
    yt = torch.from_numpy(ytr.astype(np.float32))
    Xv = torch.from_numpy(((Xva - mu) / sd).astype(np.float32))
    yv = torch.from_numpy(yva.astype(np.float32))
    opt = torch.optim.Adam(net.parameters(), lr=1e-3)
    loss_fn = nn.BCEWithLogitsLoss()
    best, best_state, bad, history = float("inf"), None, 0, []
    for epoch in range(1, MAX_EPOCHS + 1):
        net.train()
        perm = torch.randperm(len(Xt))
        for i in range(0, len(Xt), BATCH):
            idx = perm[i:i + BATCH]
            opt.zero_grad()
            loss_fn(net(Xt[idx]), yt[idx]).backward()
            opt.step()
        net.eval()
        with torch.no_grad():
            val = float(loss_fn(net(Xv), yv))
        history.append(round(val, 5))
        print(f"epoch {epoch:2d}  val_logloss {val:.5f}")
        if val < best - 1e-5:
            best, bad = val, 0
            best_state = {k: v.clone() for k, v in net.state_dict().items()}
        else:
            bad += 1
            if bad >= PATIENCE:
                break
    net.load_state_dict(best_state)
    net.eval()
    return net, mu, sd, history


def main():
    t0 = time.time()
    parts = {s: split(pd.read_parquet(DATA / f"{s}.parquet")) for s in SOURCES}
    train = pd.concat([parts[s][0] for s in SOURCES], ignore_index=True)
    calib = pd.concat([parts[s][1] for s in SOURCES], ignore_index=True)
    tests = {s: parts[s][2] for s in SOURCES}
    imp = Imputer(train)

    net, mu, sd, history = train_mlp(imp.transform(train), train[LABEL].to_numpy(),
                                     imp.transform(calib), calib[LABEL].to_numpy())

    def raw(d):
        with torch.no_grad():
            return torch.sigmoid(net(torch.from_numpy(((imp.transform(d) - mu) / sd).astype(np.float32)))).numpy()

    iso = IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0).fit(raw(calib), calib[LABEL])
    bundle = {"kind": "dl", "arch": "MLP 42-64-32-1 (ReLU, dropout 0.2)", "features": FEATURES,
              "imputer_median": imp.med.to_dict(), "mu": mu, "sd": sd, "state": net.state_dict(),
              "calibrator": iso, "trained_on": {s: int(len(parts[s][0])) for s in SOURCES}}
    joblib.dump(bundle, MODELS / "predictor_dl.joblib")

    # đánh giá lại qua chính lớp Predictor (đường chạy thật của hệ), không qua hàm raw ở trên
    dl = Predictor(MODELS, kind="dl")
    hgb = Predictor(MODELS, kind="multisource")
    res = {"split": "mỗi nguồn 70/10/20 phân tầng, hạt giống 42 (như train_multisource.py)",
           "model": bundle["arch"] + " + hiệu chỉnh isotonic",
           "epochs_run": len(history), "val_logloss": history,
           "train_rows": bundle["trained_on"],
           "models": {"mlp_raw": evaluate(raw, tests),
                      "dl_calibrated": evaluate(lambda d: dl.predict_many(d), tests),
                      "hgb_calibrated": evaluate(lambda d: hgb.predict_many(d), tests)}}
    p15 = dl.predict_many(tests["brfss2015"])
    res["calibrated_quantiles_brfss2015"] = {q: round(float(np.quantile(p15, q)), 4)
                                            for q in (0.25, 0.5, 0.75, 0.9, 0.95)}
    res["share_by_band_brfss2015"] = {"thap(<0.10)": round(float((p15 < 0.10).mean()), 4),
                                      "trung_binh": round(float(((p15 >= 0.10) & (p15 < 0.30)).mean()), 4),
                                      "cao(>=0.30)": round(float((p15 >= 0.30).mean()), 4)}
    res["seconds"] = round(time.time() - t0, 1)
    RESULT.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for m, v in res["models"].items():
        print(m, {k: (x["auc"], x["brier"], x["ece"]) for k, x in v.items()})
    print("quantiles", res["calibrated_quantiles_brfss2015"], "bands", res["share_by_band_brfss2015"])
    print("đã lưu", MODELS / "predictor_dl.joblib", "và", RESULT, f"({res['seconds']} s)")


if __name__ == "__main__":
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8")
    main()
