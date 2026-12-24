"""Shared backtest admission and snapshot validation without HTTP app startup."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from .backtest import build_manifest, normalize_backtest_name, normalize_backtest_request, snapshot_bars
from .ml_strategy import validate_ml_strategy_version
from .strategy_artifact import validate_version_content


def strategy_payload(payload: object, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("strategy request must be an object")
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ValueError(f"strategy request has unknown fields: {', '.join(unknown)}")
    return payload


def validated_backtest_request(payload: dict[str, Any], *, research_store, signal_job_store) -> dict[str, object]:
    allowed = {
        "name", "task_id", "experiment_id", "strategy_version_artifact_id", "approval_artifact_id",
        "trace_id", "idempotency_key", "universe", "bars", "signals", "execution", "corporate_actions",
        "signal_snapshot_artifact_id",
    }
    request = strategy_payload(payload, allowed)
    snapshot_content: dict[str, Any] | None = None
    snapshot_artifact_id = request.get("signal_snapshot_artifact_id")
    if snapshot_artifact_id is not None:
        # ADR-0017: materialize the frozen input from an immutable,
        # validated signal_snapshot artifact instead of inline bars/signals.
        snapshot = research_store.get_artifact(snapshot_artifact_id)
        if snapshot["kind"] != "signal_snapshot":
            raise ValueError("signal_snapshot_artifact_id must reference a signal_snapshot artifact")
        if snapshot["status"] != "validated":
            raise ValueError("signal snapshot must be validated before backtest")
        if snapshot["task_id"] != request.get("task_id"):
            raise ValueError("signal snapshot artifact does not belong to task_id")
        snapshot_content = snapshot["content"]
        if not isinstance(snapshot_content, dict):
            raise ValueError("signal snapshot content is invalid")
        snapshot_strategy = snapshot_content.get("strategy")
        if not isinstance(snapshot_strategy, dict):
            raise ValueError("signal snapshot strategy reference is invalid")
        if snapshot_strategy.get("strategy_version_artifact_id") != request.get("strategy_version_artifact_id"):
            raise ValueError("signal snapshot does not match the selected strategy version")
        for key in ("universe", "signals", "execution", "corporate_actions"):
            if key not in snapshot_content:
                raise ValueError(f"signal snapshot content is missing {key}")
        snapshot_bars_value = snapshot_bars(snapshot_content)
    version_artifact = research_store.get_artifact(request.get("strategy_version_artifact_id"))
    if version_artifact["kind"] not in {"strategy_version", "ml_strategy_version"}:
        raise ValueError("strategy_version_artifact_id must reference a supported strategy version")
    if version_artifact["status"] != "validated":
        raise ValueError("strategy version must be validated before backtest")
    if version_artifact["task_id"] != request.get("task_id"):
        raise ValueError("strategy version artifact does not belong to task_id")
    is_ml = version_artifact["kind"] == "ml_strategy_version"
    validated_version = (
        validate_ml_strategy_version(version_artifact["content"])
        if is_ml else validate_version_content(version_artifact["content"])
    )
    approval_artifact = research_store.get_artifact(request.get("approval_artifact_id"))
    expected_approval_kind = "ml_strategy_approval" if is_ml else "strategy_approval"
    if approval_artifact["kind"] != expected_approval_kind or approval_artifact["status"] != "validated":
        raise ValueError("approval_artifact_id must reference a validated strategy approval")
    if approval_artifact["task_id"] != request.get("task_id"):
        raise ValueError("approval artifact does not belong to task_id")
    approval = approval_artifact["content"]
    if not isinstance(approval, dict):
        raise ValueError("strategy approval content is invalid")
    approval_strategy_id = (
        approval.get("ml_strategy_artifact_id") if is_ml
        else approval.get("strategy_version_artifact_id")
    )
    if approval_strategy_id != version_artifact["artifact_id"]:
        raise ValueError("approval does not authorize this strategy version")
    if approval.get("decision") != "approved" or approval.get("execution_authorized") is not True:
        raise ValueError("strategy version is not approved for execution")
    if is_ml:
        source = snapshot_content.get("source") if isinstance(snapshot_content, dict) else None
        ml_lineage = source.get("ml_lineage") if isinstance(source, dict) else None
        if not isinstance(ml_lineage, dict):
            raise ValueError("ML backtest requires a frozen ML signal lineage")
        if (
            ml_lineage.get("ml_strategy_artifact_id") != version_artifact["artifact_id"]
            or ml_lineage.get("ml_strategy_approval_artifact_id") != approval_artifact["artifact_id"]
        ):
            raise ValueError("ML signal lineage does not match the selected approval")
    if validated_version.get("version_id") != version_artifact["content"].get("version_id"):
        raise ValueError("strategy version content is inconsistent")
    explicit_name = request.get("name")
    if explicit_name is not None:
        backtest_name = normalize_backtest_name(explicit_name)
    else:
        snapshot = validated_version.get("snapshot")
        strategy_name = (
            validated_version.get("name") if is_ml
            else snapshot.get("name") if isinstance(snapshot, dict) else None
        )
        label = str(strategy_name).strip() if isinstance(strategy_name, str) else "回测任务"
        suffix = f" 回测 · {datetime.now(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')}"
        backtest_name = normalize_backtest_name(f"{label[:120 - len(suffix)]}{suffix}")
    task = research_store.get_task(request.get("task_id"))
    experiment_id = request.get("experiment_id")
    if experiment_id is not None:
        experiment = research_store.get_experiment(experiment_id)
        if experiment["task_id"] != task["task_id"]:
            raise ValueError("experiment does not belong to task_id")
    valuation_proof = None
    valuation = None if is_ml else validated_version["snapshot"].get("data_requirements", {}).get("index_valuation")
    if valuation is not None:
        if snapshot_content is None:
            raise ValueError("指数估值策略需要由数据中心生成并核验的信号快照。")
        completed = signal_job_store.find_completed_result_artifact(
            str(snapshot_artifact_id), trusted_owner=str(task["owner_principal"]),
            trusted_workspace=str(task["workspace_id"]), task_id=str(task["task_id"]),
            strategy_version_artifact_id=version_artifact["artifact_id"],
        )
        source = snapshot_content.get("source")
        valuation_proof = source.get("index_valuation_proof") if isinstance(source, dict) else None
        if (completed is None or not isinstance(valuation_proof, dict)
                or valuation_proof.get("index_symbol") != valuation["index_symbol"]
                or valuation_proof.get("fields") != valuation["fields"]):
            raise ValueError("信号快照没有与已批准策略匹配的指数估值凭证。")
    if snapshot_content is not None:
        manifest, input_manifest_id = build_manifest(
            strategy_version_artifact_id=version_artifact["artifact_id"],
            approval_artifact_id=approval_artifact["artifact_id"],
            universe=snapshot_content["universe"],
            bars=snapshot_bars_value,
            signals=snapshot_content["signals"],
            corporate_actions=snapshot_content["corporate_actions"],
            benchmark=snapshot_content.get("benchmark", []),
            execution=snapshot_content["execution"],
            index_valuation_proof=valuation_proof,
        )
        return {
            "name": backtest_name,
            "task_id": task["task_id"],
            "experiment_id": experiment_id,
            "strategy_version_artifact_id": version_artifact["artifact_id"],
            "approval_artifact_id": approval_artifact["artifact_id"],
            "trace_id": request["trace_id"],
            "idempotency_key": request["idempotency_key"],
            "manifest": manifest,
            "input_manifest_id": input_manifest_id,
            "signal_snapshot_artifact_id": snapshot_artifact_id,
        }
    request["name"] = backtest_name
    return normalize_backtest_request(
        request,
        strategy_version_artifact_id=version_artifact["artifact_id"],
        approval_artifact_id=approval_artifact["artifact_id"],
    )
