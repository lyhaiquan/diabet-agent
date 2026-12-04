from pathlib import Path

import pytest
from diacare.predictor import Predictor
from diacare.samples import HIGH_RISK, LOW_RISK

MODELS = Path(__file__).resolve().parent.parent / "models"


@pytest.fixture(scope="module")
def predictor():
    return Predictor(MODELS)


def test_high_risk_scores_above_low_risk(predictor):
    low, high = predictor.predict(LOW_RISK), predictor.predict(HIGH_RISK)
    assert 0.0 <= low <= 1.0 and 0.0 <= high <= 1.0
    assert high > low


def test_missing_feature_raises(predictor):
    bad = dict(LOW_RISK)
    del bad["BMI"]
    with pytest.raises(ValueError, match="BMI"):
        predictor.predict(bad)


def test_deep_learning_predictor_is_default_and_calibrated(predictor):
    from diacare.rules import risk_band
    import torch
    assert predictor.kind == "dl" and isinstance(predictor.model, torch.nn.Module)
    assert risk_band(predictor.predict(HIGH_RISK)) == "cao"
    assert risk_band(predictor.predict(LOW_RISK)) == "thấp"
    assert set(predictor.trained_on) == {"brfss2015", "brfss2023", "nhanes"}


def test_multisource_hgb_still_available():
    hgb = Predictor(MODELS, kind="multisource")
    assert hgb.predict(HIGH_RISK) > hgb.predict(LOW_RISK)


def test_dl_predictor_handles_missing_values():
    import numpy as np
    import pandas as pd
    p = Predictor(MODELS)
    row = dict(HIGH_RISK)
    row["Income"] = np.nan
    out = p.predict_many(pd.DataFrame([HIGH_RISK, row]))
    assert np.all((out > 0) & (out < 1))


def test_v1_predictor_still_available():
    old = Predictor(MODELS, kind="v1")
    assert old.predict(HIGH_RISK) > old.predict(LOW_RISK)
    with pytest.raises(ValueError):
        Predictor(MODELS, kind="khac")


def test_bench_report_renders_multisource_metrics():
    import json
    from diacare.bench import build_report
    pm = json.loads((MODELS / "metrics.json").read_text(encoding="utf-8"))
    rep = build_report({}, {"title": "t", "predictor_metrics": pm, "k": 1, "n_cases": 0})
    assert "| nhanes |" in rep and "AUC mô hình cũ" in rep


def test_compare_models_runs_both_on_same_profile():
    from diacare.predictor import compare_models
    rows = compare_models(Path(__file__).resolve().parent.parent / "models", HIGH_RISK)
    assert [r["kind"] for r in rows] == ["dl", "v1", "multisource"]
    assert all(0 < r["probability"] < 1 and r["band"] in ("thấp", "trung bình", "cao") for r in rows)
    assert [r["calibrated"] for r in rows] == [True, False, True]
    low = compare_models(Path(__file__).resolve().parent.parent / "models", LOW_RISK)
    assert all(h["probability"] > l["probability"] for h, l in zip(rows, low))
