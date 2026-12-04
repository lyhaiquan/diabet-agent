"""Dự đoán nguy cơ tiểu đường từ 21 chỉ số hồ sơ BRFSS.

Ba phiên bản, cùng giao diện `predict(profile) -> xác suất`, chọn bằng DIACARE_PREDICTOR:
- "dl" (mặc định khi có models/predictor_dl.joblib): mạng nơ-ron học sâu MLP 42-64-32-1 (PyTorch) học trên
  BRFSS 2015, BRFSS 2023 và NHANES 2013-2020, đã hiệu chỉnh isotonic nên xác suất gần với tỉ lệ thật
  (tools/build_multisource.py, tools/train_dl.py).
- "multisource": HistGradientBoosting cùng dữ liệu, cùng hiệu chỉnh (tools/train_multisource.py). Mốc so sánh.
- "v1": MLP chỉ học trên BRFSS 2015 (src/train_predictor.py), xác suất chưa hiệu chỉnh. Mốc so sánh.
"""
import os
from pathlib import Path

import joblib
import numpy as np
import torch

from diacare.model import MLP

PROB_FLOOR, PROB_CEIL = 0.001, 0.999   # isotonic có thể trả 0 tuyệt đối; giữ trong (0, 1) cho dễ đọc


class Predictor:
    def __init__(self, model_dir, kind=None):
        model_dir = Path(model_dir)
        bundle_path = model_dir / "predictor_ms.joblib"
        default = ("dl" if (model_dir / "predictor_dl.joblib").exists()
                   else "multisource" if bundle_path.exists() else "v1")
        kind = kind or os.environ.get("DIACARE_PREDICTOR") or default
        self.kind = kind.lower()
        if self.kind == "dl":
            bundle = joblib.load(model_dir / "predictor_dl.joblib")
            self.features = list(bundle["features"])
            self.median = np.array([bundle["imputer_median"][f] for f in self.features], dtype="float32")
            self.mu, self.sd = bundle["mu"].astype("float32"), bundle["sd"].astype("float32")
            self.model = MLP(2 * len(self.features))
            self.model.load_state_dict(bundle["state"])
            self.model.eval()
            self.calibrator = bundle["calibrator"]
            self.trained_on = bundle.get("trained_on", {})
        elif self.kind == "multisource":
            bundle = joblib.load(bundle_path)
            self.features = list(bundle["features"])
            self.model, self.calibrator = bundle["model"], bundle["calibrator"]
            self.trained_on = bundle.get("trained_on", {})
        elif self.kind == "v1":
            ckpt = torch.load(model_dir / "predictor.pt", map_location="cpu")
            self.features = ckpt["features"]
            self.model = MLP(len(self.features))
            self.model.load_state_dict(ckpt["state"])
            self.model.eval()
            self.scaler = joblib.load(model_dir / "scaler.joblib")
        else:
            raise ValueError(f"DIACARE_PREDICTOR không biết: {kind!r} (dl, multisource hoặc v1)")

    def _dl_proba(self, x):
        """x: mảng (n, 21) có thể chứa NaN -> xác suất đã hiệu chỉnh, như lúc huấn luyện (tools/train_dl.py)."""
        miss = np.isnan(x).astype("float32")
        filled = np.where(np.isnan(x), self.median, x)
        z = (np.hstack([filled, miss]) - self.mu) / self.sd
        with torch.no_grad():
            raw = torch.sigmoid(self.model(torch.from_numpy(z.astype("float32")))).numpy()
        return np.clip(self.calibrator.predict(raw), PROB_FLOOR, PROB_CEIL)

    def predict_many(self, rows):
        """rows: DataFrame có đủ 21 cột. Trả về mảng xác suất (dùng khi tính trên cả bộ dữ liệu)."""
        x = rows[self.features].to_numpy(dtype="float32")
        if self.kind == "dl":
            return self._dl_proba(x)
        if self.kind == "multisource":
            return np.clip(self.calibrator.predict(self.model.predict_proba(x)[:, 1]), PROB_FLOOR, PROB_CEIL)
        x = self.scaler.transform(x).astype("float32")
        with torch.no_grad():
            return torch.sigmoid(self.model(torch.from_numpy(x))).numpy().ravel()

    def predict(self, profile):
        missing = [f for f in self.features if f not in profile]
        if missing:
            raise ValueError(f"missing features: {missing}")
        x = np.array([[profile[f] for f in self.features]], dtype="float32")
        if self.kind == "dl":
            return float(self._dl_proba(x)[0])
        if self.kind == "multisource":
            p = self.calibrator.predict(self.model.predict_proba(x)[:, 1])[0]
            return float(np.clip(p, PROB_FLOOR, PROB_CEIL))
        x = self.scaler.transform(x).astype("float32")
        with torch.no_grad():
            return float(torch.sigmoid(self.model(torch.from_numpy(x))).item())


# Ngưỡng mức nguy cơ của bản V1 (xác suất MLP chưa hiệu chỉnh); bản đa nguồn dùng 0,10 / 0,30 trong rules.py.
V1_BANDS = (0.20, 0.50)
_COMPARE_CACHE = {}


def _v1_band(p):
    return "thấp" if p < V1_BANDS[0] else ("trung bình" if p < V1_BANDS[1] else "cao")


def compare_models(model_dir, profile):
    """Chạy cùng một hồ sơ qua ba mô hình: MLP đa nguồn đã hiệu chỉnh (mặc định), HGB đa nguồn và MLP V1.

    Dùng để trình diễn: ba mô hình xếp hạng gần như nhau (AUC khoảng 0,83), nhưng xác suất MLP V1 bị đẩy cao do
    pos_weight và chưa hiệu chỉnh nên phải dùng ngưỡng khác. Thiếu tệp mô hình nào thì bỏ mô hình đó.
    """
    from diacare.rules import risk_band

    model_dir = Path(model_dir)
    out = []
    specs = (
        ("dl", "predictor_dl.joblib", "MLP 42-64-32-1 (PyTorch, học sâu) + hiệu chỉnh isotonic",
         "BRFSS 2015, BRFSS 2023, NHANES 2013-2020", True, risk_band),
        ("v1", "predictor.pt", "MLP 21-64-32-1 (PyTorch, V1, chưa hiệu chỉnh)", "BRFSS 2015", False, _v1_band),
        ("multisource", "predictor_ms.joblib", "HistGradientBoosting + hiệu chỉnh isotonic",
         "BRFSS 2015, BRFSS 2023, NHANES 2013-2020", True, risk_band),
    )
    for kind, fname, name, data, calibrated, band in specs:
        if not (model_dir / fname).exists():
            continue
        key = (str(model_dir), kind)
        if key not in _COMPARE_CACHE:
            _COMPARE_CACHE[key] = Predictor(model_dir, kind=kind)
        p = _COMPARE_CACHE[key].predict(profile)
        out.append({"kind": kind, "name": name, "trained_on": data, "calibrated": calibrated,
                    "probability": round(float(p), 4), "band": band(p)})
    return out
