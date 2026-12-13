"""Dated, qualified NBS releases. Current-value feeds cannot certify vintages."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .db import PgStoreMixin, execute
from .market_readiness import _hash, _research_date


MACRO_KIND = "cn_macro_release_research"
MACRO_TOOL = "byq_market_macro_releases"
MACRO_SYMBOL = "CN_MACRO"
_PERIOD = ("20241231", "20260331")
_NBS = "https://www.stats.gov.cn/sj/"
# Structured facts checked against the contemporaneous national releases.
_RELEASES = (
    ("gdp_annual", "2024", "2025-01-17T10:00:00+08:00", "preliminary",
     {"nominal_cny_100m": 1349084, "real_yoy_pct": 5.0}, "zxfb/202501/t20250117_1958332.html"),
    ("gdp_annual", "2024", "2025-12-26T09:30:00+08:00", "final_verification",
     {"nominal_cny_100m": 1348066, "real_yoy_pct": 5.0}, "zxfb/202512/t20251226_1962144.html"),
    ("manufacturing_pmi", "2026-03", "2026-03-31T09:30:00+08:00", "first_release",
     {"index_points": 50.4}, "zxfb/202603/t20260331_1962889.html"),
    ("cpi", "2026-03", "2026-04-10T09:30:00+08:00", "first_release",
     {"yoy_pct": 1.0, "mom_pct": -0.7}, "zxfb/202604/t20260410_1963264.html"),
    ("ppi", "2026-03", "2026-04-10T09:30:00+08:00", "first_release",
     {"yoy_pct": 0.5, "mom_pct": 1.0}, "zxfb/202604/t20260410_1963263.html"),
    ("gdp_quarter", "2026Q1", "2026-04-16T10:00:00+08:00", "preliminary",
     {"nominal_cny_100m": 334193, "real_yoy_pct": 5.0}, "zxfbhjd/202604/t20260416_1963330.html"),
)
_SERIES = sorted({entry[0] for entry in _RELEASES})


def macro_scope(payload: dict) -> tuple[dict, dict]:
    if set(payload) != {"symbols", "as_of_date"} or payload["symbols"] != [MACRO_SYMBOL]:
        raise ValueError("macro preparation requires only CN_MACRO and its original as_of_date")
    cutoff = _research_date(payload["as_of_date"], "as_of_date")
    today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
    if cutoff >= today:
        raise ValueError("macro as_of_date must be a completed Shanghai date")
    physical = {"kind": MACRO_KIND, "schema_version": "cn-macro-nbs-samples.v1",
                "start_date": _PERIOD[0], "end_date": _PERIOD[1], "evidence_sha256": macro_evidence_digest()}
    scope = {"asset_type": "macro", "capability_id": MACRO_KIND, "symbols": [MACRO_SYMBOL],
             "use_case": "research", "as_of_date": cutoff, "start_date": _PERIOD[0], "end_date": _PERIOD[1]}
    return scope, {**physical, "requirement_sha256": _hash(physical)}


def _evidence():
    return [{
        "series": series, "period": period, "published_at": stamp, "stage": stage,
        "values": values, "source_url": _NBS + link,
    } for series, period, stamp, stage, values, link in _RELEASES]


def macro_evidence_digest() -> str:
    return _hash(_evidence())


class MacroReleaseStore(PgStoreMixin):
    SCHEMA_DDL = [
        """CREATE TABLE IF NOT EXISTS market_macro_release_snapshots (
            data_version TEXT PRIMARY KEY, snapshot_json JSONB NOT NULL,
            imported_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""",
    ]

    def prepare(self, requirement: dict) -> None:
        _, expected = macro_scope({"symbols": [MACRO_SYMBOL], "as_of_date": "20250117"})
        if requirement != expected:
            raise ValueError("unqualified macro preparation")
        document = _evidence()
        with self._transaction() as connection:
            execute(connection, """INSERT INTO market_macro_release_snapshots(data_version,snapshot_json)
                VALUES (:digest,:document) ON CONFLICT DO NOTHING""",
                {"digest": _hash(document), "document": document})

    def read(self, cutoff: str, *, data_version: str | None = None) -> dict:
        scope, _ = macro_scope({"symbols": [MACRO_SYMBOL], "as_of_date": cutoff})
        cutoff = datetime.strptime(scope["as_of_date"], "%Y%m%d").date()
        if not any(date.fromisoformat(entry[2][:10]) <= cutoff for entry in _RELEASES):
            return {"state": "not_published", "as_of_date": cutoff.isoformat(), "data_version": None}
        expected = _evidence()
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
