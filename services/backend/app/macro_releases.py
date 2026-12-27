"""Dated, qualified NBS releases. Current-value feeds cannot certify vintages."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .db import PgStoreMixin, execute
from .market_evidence import MACRO_PERIODS, MACRO_RELEASES, MACRO_STORAGE_WINDOW
from .market_readiness import _hash, _research_date


MACRO_KIND = "cn_macro_release_research"
MACRO_TOOL = "byq_market_macro_releases"
MACRO_SYMBOL = "CN_MACRO"
_SERIES = sorted(MACRO_PERIODS)


def _physical_scope() -> dict:
    return {"kind": MACRO_KIND, "schema_version": "cn-macro-nbs-samples.v1",
            **MACRO_STORAGE_WINDOW, "evidence_sha256": macro_evidence_digest()}


def macro_scope(payload: dict) -> tuple[dict, dict]:
    if set(payload) != {"symbols", "as_of_date"} or payload["symbols"] != [MACRO_SYMBOL]:
        raise ValueError("macro preparation requires only CN_MACRO and its original as_of_date")
    cutoff = _research_date(payload["as_of_date"], "as_of_date")
    today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
    if cutoff >= today:
        raise ValueError("macro as_of_date must be a completed Shanghai date")
    physical = _physical_scope()
    scope = {"asset_type": "macro", "capability_id": MACRO_KIND, "symbols": [MACRO_SYMBOL],
             "use_case": "research", "as_of_date": cutoff, **MACRO_STORAGE_WINDOW}
    return scope, {**physical, "requirement_sha256": _hash(physical)}


def macro_evidence_digest() -> str:
    # Preserve the release-row digest used by previous immutable snapshots.
    return _hash(MACRO_RELEASES)


class MacroReleaseStore(PgStoreMixin):
    SCHEMA_DDL = [
        """CREATE TABLE IF NOT EXISTS market_macro_release_snapshots (
            data_version TEXT PRIMARY KEY, snapshot_json JSONB NOT NULL,
            imported_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""",
    ]

    def prepare(self, requirement: dict) -> None:
        physical = _physical_scope()
        expected = {**physical, "requirement_sha256": _hash(physical)}
        if requirement != expected:
            raise ValueError("unqualified macro preparation")
        document = MACRO_RELEASES
        with self._transaction() as connection:
            execute(connection, """INSERT INTO market_macro_release_snapshots(data_version,snapshot_json)
                VALUES (:digest,:document) ON CONFLICT DO NOTHING""",
                {"digest": _hash(document), "document": document})

    def read(self, cutoff: str, *, data_version: str | None = None) -> dict:
        scope, _ = macro_scope({"symbols": [MACRO_SYMBOL], "as_of_date": cutoff})
        cutoff = datetime.strptime(scope["as_of_date"], "%Y%m%d").date()
        if not any(date.fromisoformat(row["published_at"][:10]) <= cutoff for row in MACRO_RELEASES):
            return {"state": "not_published", "as_of_date": cutoff.isoformat(), "data_version": None}
        expected = MACRO_RELEASES
        snapshot = self._fetch_one("""SELECT snapshot_json FROM market_macro_release_snapshots
                                      WHERE data_version=:digest""", {"digest": _hash(expected)})
        if snapshot is None:
            return {"state": "not_prepared", "as_of_date": cutoff.isoformat(), "data_version": None}
        evidence = snapshot["snapshot_json"]
        if evidence != expected:
            raise ValueError("macro release snapshot cannot be verified")
        history = [row for row in evidence if date.fromisoformat(row["published_at"][:10]) <= cutoff]
        available = {row["series"]: row for row in history}
        projection = {
            "state": "ready", "as_of_date": cutoff.isoformat(), "rows": list(available.values()),
            "published_history": history, "unavailable_series": [key for key in _SERIES if key not in available],
            "coverage": "qualified_official_releases_only",
        }
        digest = _hash(projection)
        if data_version is not None and data_version != digest:
            return {"state": "version_changed", "as_of_date": cutoff.isoformat(), "data_version": digest}
        return {**projection, "data_version": digest}

    def assess(self, requirement: dict, scope: dict) -> dict:
        frozen, expected = macro_scope({key: scope.get(key) for key in ("symbols", "as_of_date")})
        if requirement != expected or frozen != {key: value for key, value in scope.items() if key != "kind"}:
            raise ValueError("macro snapshot does not match the original scope")
        read = self.read(scope["as_of_date"])
        return {"state": read["state"], "required_session_count": 1, "required_cell_count": 1,
                "missing_count": int(read["state"] != "ready"), "ready_input_sha256": read["data_version"]}
