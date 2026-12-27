"""Synthetic ML startup qualification. No data stores or user jobs are accessed."""

from datetime import date, timedelta
import json
import math

import lightgbm as lgb
import numpy as np

from app.ml_capabilities import STRATEGY_SCHEMA as ML_V2_SCHEMA, content_sha256, validate_registry
from app.ml_strategy import FEATURE_ORDER, RUNTIME_LOCK


def run_probe(*, lightgbm_trainer, lightgbm_predictor, ridge_trainer, qualified_predictor, qualified_trainer) -> int:
    """Exercise the worker's learner factories entirely in memory before taking work."""
    if lgb.__version__ != "4.7.0":
        raise RuntimeError(f"unexpected LightGBM version: {lgb.__version__}")
    if not RUNTIME_LOCK.startswith("python-3.13/lightgbm-4.7.0/"):
        raise RuntimeError("runtime lock mismatch")
    sample_x = np.asarray([[0.0], [1.0], [2.0], [3.0]], dtype=np.float64)
    booster = lgb.train(
        {"objective": "regression", "verbosity": -1, "num_threads": 1,
         "deterministic": True, "force_col_wise": True, "seed": 20260829},
        lgb.Dataset(sample_x, label=np.asarray([0.0, 1.0, 2.0, 3.0])), num_boost_round=2,
    )
    rendered = booster.model_to_string()
    restored = lgb.Booster(model_str=rendered)
    if not np.allclose(booster.predict(sample_x), restored.predict(sample_x)):
        raise RuntimeError("LightGBM native text round-trip failed")
    rows: list[dict[str, object]] = []
    for index in range(30):
        split = "train" if index < 24 else "validation"
        features = {
            name: float(index + feature_index) / 100.0
            for feature_index, name in enumerate(FEATURE_ORDER)
        }
        rows.append({"split": split, "features": features, "target": float(index) / 1000.0})
    trained = lightgbm_trainer().train(
        {"rows": rows},
        {"learner_parameters": {"num_boost_round": 4, "early_stopping_rounds": 2}},
    )
    trained_text = trained.get("model_text")
    if not isinstance(trained_text, str) or not trained_text.startswith("tree"):
        raise RuntimeError("five-feature LightGBM training probe failed")
    if trained.get("runtime_identity") != lightgbm_trainer.runtime_identity:
        raise RuntimeError("LightGBM runtime identity mismatch")
    if not trained.get("image_identity"):
        raise RuntimeError("LightGBM image identity is unavailable")
    prediction_rows = [
        {"features": {name: float(index + offset) / 100.0 for offset, name in enumerate(FEATURE_ORDER)}}
        for index in range(3)
    ]
    scores = lightgbm_predictor().predict(
        str(trained_text), prediction_rows, best_iteration=int(trained["best_iteration"])
    )
    if len(scores) != 3 or not all(math.isfinite(score) for score in scores):
        raise RuntimeError("five-feature LightGBM prediction probe failed")
    registry = validate_registry()
    if registry.get("schema_version") != "ml-capability-registry.v2" or not registry.get("content_sha256"):
        raise RuntimeError("ML capability registry qualification failed")
    ridge_rows = []
    for index in range(30):
        ridge_rows.append({
            "features": {name: float(index + offset) / 100.0 for offset, name in enumerate(FEATURE_ORDER)},
            "target": float(index) / 1000.0,
        })
    ridge_strategy = {
        "schema_version": ML_V2_SCHEMA,
        "learner": {"profile": "byq-ridge-cpu-v1", "parameters": {"alpha": 1.0, "fit_intercept": True}},
    }
    ridge = ridge_trainer().fit_rows(ridge_rows[:24], ridge_rows[24:], ridge_strategy)
    ridge_payload = ridge.get("model_bytes")
    if not isinstance(ridge_payload, bytes) or json.loads(ridge_payload)["schema_version"] != "ridge-linear-json-v1":
        raise RuntimeError("Ridge JSON model qualification failed")
    ridge_scores = qualified_predictor().predict_qualified(
        "ridge-linear-json-v1", ridge_payload, ridge_rows[24:], best_iteration=None,
    )
    if len(ridge_scores) != 6 or not all(math.isfinite(score) for score in ridge_scores):
        raise RuntimeError("Ridge JSON prediction qualification failed")
    walk_rows = []
    for index in range(45):
        session = (date(2026, 1, 1) + timedelta(days=index)).isoformat()
        walk_rows.append({
            "session": session, "split": "development", "label_end_date": session,
            "features": {name: float(index + offset) / 100.0 for offset, name in enumerate(FEATURE_ORDER)},
            "target": float(index) / 1000.0,
        })
    walk_strategy = {
        **ridge_strategy,
        "learner": {"profile": "byq-ridge-cpu-v1", "parameters": {"alpha": 1.0, "fit_intercept": True}},
    }
    walk = qualified_trainer().train({
        "rows": walk_rows,
        "folds": [
            {"fold_id": "fold-01", "content_sha256": "a" * 64,
             "train": {"start": "2026-01-01", "end": "2026-01-20"},
             "validation": {"start": "2026-01-26", "end": "2026-01-30"}},
            {"fold_id": "fold-02", "content_sha256": "b" * 64,
             "train": {"start": "2026-01-01", "end": "2026-01-30"},
             "validation": {"start": "2026-02-05", "end": "2026-02-09"}},
        ],
    }, walk_strategy)
    if walk.get("learner_profile") != "byq-ridge-cpu-v1" or len(walk.get("folds", [])) != 2:
        raise RuntimeError("walk-forward learner dispatch qualification failed")
    regime_snapshot: dict[str, object] = {
        "schema_version": "ml-regime-snapshot.v1",
        "definition": {"id": "hs300-trend-volatility-v1", "parameters": {}},
        "benchmark_symbol": "000300.SH", "lookback_sessions": 60,
        "source": {"ready_input_sha256": "a" * 64, "benchmark_sha256": "b" * 64},
        "rows": [
            {"session": row["session"], "as_of": row["session"], "state": "risk_on",
             "metrics": {"return_20": 0.01, "return_60": 0.02,
                         "volatility_20": 0.01, "ma_distance_60": 0.01}}
            for row in walk_rows
        ],
        "counts": {"neutral": 0, "risk_off": 0, "risk_on": len(walk_rows), "unknown": 0},
    }
    regime_snapshot["content_sha256"] = content_sha256(regime_snapshot)
    experts = [
        {"key": key, "learner": ridge_strategy["learner"], "training_regimes": ["risk_on"]}
        for key in ("neutral", "risk_on")
    ]
    bundled = qualified_trainer().train(
        {"rows": walk_rows, "folds": [
            {"fold_id": "fold-01", "content_sha256": "a" * 64,
             "train": {"start": "2026-01-01", "end": "2026-01-20"},
             "validation": {"start": "2026-01-26", "end": "2026-01-30"}},
            {"fold_id": "fold-02", "content_sha256": "b" * 64,
             "train": {"start": "2026-01-01", "end": "2026-01-30"},
             "validation": {"start": "2026-02-05", "end": "2026-02-09"}},
        ], "regime_snapshot": regime_snapshot},
        {**ridge_strategy, "experts": experts},
    )
    if [item.get("expert_key") for item in bundled.get("expert_results", [])] != ["neutral", "risk_on"]:
        raise RuntimeError("regime expert trainer dispatch qualification failed")
    return 0
