"""ADR-0149. Internal capability boundary, invoked only after Product/ACP authorization."""
from typing import Protocol
from dataclasses import dataclass
from .db import fetch_one


def _history_contract(requirement):
    from .series_history import FINANCE, FLOW_FIELDS
    from .fund_study import STUDIES
    return "v2" if requirement["endpoint"] in FINANCE | FLOW_FIELDS.keys() | STUDIES.keys() else "v1"


class Transport(Protocol):
    def call(self, version: str, operation: str, payload: dict) -> dict: ...


@dataclass(frozen=True)
class DataCenterClient:
    transport: Transport

    def tracking(self, code):
        return self.transport.call("v2", "tracking", {"code": code}).get("tracking")

    def overview(self):
        return self.transport.call("v2", "catalog", {})

    def read(self, endpoint, **options):
        payload = {k:v for k,v in options.items() if v is not None}
        version = "v2" if {"include_baseline", "metric"} & payload.keys() else "v1"
        return self.transport.call(version, "read", dict(payload,endpoint=endpoint))

    def comparison_input(self, endpoint, **options):
        return self.transport.call("v2", "comparison", dict(options, endpoint=endpoint))

    def history(self, requirement, version, offset, screen):
        return self.transport.call(_history_contract(requirement), "history", dict(requirement=requirement, version=version,
                                                         offset=offset, screen=screen))

    def series_input(self, requirement, version):
        return self.transport.call(_history_contract(requirement), "series_input", dict(requirement=requirement, version=version))


@dataclass(frozen=True)
class LocalTransport:
    macro: object
    series: object

    def call(self, version, operation, payload):
        if version not in ("v1", "v2"):
            raise ValueError("unknown data contract")
        if version == "v2" and operation == "tracking" and payload.keys() == {"code"}:
            from .fund_study import current_tracking
            return {"tracking": current_tracking(self.series, payload["code"])}
        if operation == "catalog" and not payload:
            return self.macro.overview()
        if operation == "read":
            accepted = {"endpoint", "start", "end", "data_version", "offset", "limit", "as_of_date"}
            if version == "v2":
                accepted |= {"metric", "include_baseline"}
            if "endpoint" not in payload or payload.keys() - accepted:
                raise ValueError("unsupported read options")
            result = self.macro.read(**payload)
            if version == "v1":
                for key in ("contract_version", "formula_version"):
                    result.pop(key, None)
            return result
        if version == "v2" and operation == "comparison":
            return self.macro.comparison_input(**payload)
        if operation in ("history", "series_input"):
            from .fund_study import STUDIES
            if payload["requirement"]["endpoint"] in STUDIES and (version != "v2" or operation != "history"):
                raise ValueError("fund study requires dedicated v2 history")
            from .flow_provider import FLOW_FIELDS
            if payload["requirement"]["endpoint"] in FLOW_FIELDS and (version != "v2" or operation != "history"):
                raise ValueError("flow history requires data-center.v2 and independent receipts")
            from .stock_provider import EVIDENCE_FIELDS
            if version == "v1" and payload["requirement"]["endpoint"] in EVIDENCE_FIELDS:
                raise ValueError("financial evidence requires data-center.v2")
            if operation == "history":
                result = self.series.read(payload["requirement"], payload["version"], payload["offset"], payload["screen"])
            else:
                result = self.series.comparison_input(payload["requirement"], payload["version"])
            # A v1 caller can replay its pinned statements. Do not relabel a
            # new snapshot with a different field set as an old receipt.
            if version == "v1" and result.get("contract_version") == "data-center.v2":
                raise ValueError("expanded financial snapshot requires data-center.v2")
            return result
        raise ValueError("unsupported data operation")


def verify_series_snapshot(connection, requirement, version):
    """Local snapshot evidence shares the caller's transaction and fencing lock."""
    from .market_series import _query, _verified_rows, observed_empty_screen
    query = _query(requirement)
    record = fetch_one(connection, """SELECT rows_json,data_version,integrity_json FROM market_series_snapshots
        WHERE endpoint=:endpoint AND symbol=:symbol AND start_date=:start_date AND end_date=:end_date
          AND data_version=:version""", {**query, "version": version})
    try:
        return version if record and (
            _verified_rows(record, query) or observed_empty_screen(query, record.get("integrity_json"))
        ) else None
    except ValueError:
        return None
