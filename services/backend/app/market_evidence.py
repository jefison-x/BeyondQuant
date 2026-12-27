"""Reviewed reference documents, distinct from live or persisted provider data."""

from hashlib import sha256
import json
from pathlib import Path

from packages.contracts.market_scopes import FUND_SCOPES, MACRO_STORAGE_WINDOW, check_fund_symbol


FUND_EVIDENCE_SHA256 = "2a126deeefb1ec8d9bb1bd9677d35b91eac58b31ddbe3392cf718eac6b7e0fa0"
MACRO_EVIDENCE_SHA256 = "f026b4032fafdac57d9c6fb8da7d5a53107c76a08a0c519edfd312f44dbd3f32"


def _load_evidence(schema: str, digest: str) -> dict:
    raw = (Path(__file__).with_name("evidence") / f"{schema}.json").read_bytes()
    if sha256(raw).hexdigest() != digest:
        raise ValueError("unverified historical market evidence")
    document = json.loads(raw)
    if document.get("schema_version") != schema:
        raise ValueError("invalid historical market evidence version")
    return document


def _fund_disclosures() -> dict:
    evidence = _load_evidence("fund-disclosures.v1", FUND_EVIDENCE_SHA256)
    holdings = evidence["fund_holdings_research"]
    dividend = evidence["fund_dividend_research"]
    split = evidence["etf_split_research"]
    sessions = split["sessions"]
    for kind, symbol, start, end in (
        ("fund_holdings_research", holdings["symbol"], holdings["report_period"], holdings["report_period"]),
        ("fund_dividend_research", dividend["ts_code"], dividend["ann_date"], dividend["ann_date"]),
        ("etf_split_research", split["event"]["ts_code"], sessions[0], sessions[-1]),
    ):
        check_fund_symbol(kind, symbol)
        spec = FUND_SCOPES[kind]
        if (start, end) != (spec["start_date"], spec["end_date"]):
            raise ValueError("fund evidence disagrees with registered window")
    return evidence


FUND_DISCLOSURES = _fund_disclosures()
MACRO_RELEASES = _load_evidence("macro-releases.v1", MACRO_EVIDENCE_SHA256)["releases"]
MACRO_PERIODS = {
    series: sorted({row["period"] for row in MACRO_RELEASES if row["series"] == series})
    for series in sorted({row["series"] for row in MACRO_RELEASES})
}
_PUBLICATION_DAYS = [row["published_at"][:10].replace("-", "") for row in MACRO_RELEASES]
MACRO_RELEASE_WINDOW = {"start_date": min(_PUBLICATION_DAYS), "end_date": max(_PUBLICATION_DAYS)}
