import pytest

from app.agent_research import AgentUnauthorized
from app.db import execute
from app.market_readiness import _hash
from app.domain_call_admission import _require_research_continuation_arguments
from app.macro_releases import MACRO_SYMBOL, MACRO_TOOL, MacroReleaseStore, macro_scope


def test_macro_cutoffs_select_only_dated_official_release_versions(byq_test_engine):
    store = MacroReleaseStore()
    early, requirement = macro_scope({"symbols": [MACRO_SYMBOL], "as_of_date": "2025-12-25"})
    late, same_requirement = macro_scope({"symbols": [MACRO_SYMBOL], "as_of_date": "2026-04-16"})
    assert requirement == same_requirement
    assert store.read("2025-01-16")["state"] == "not_published"
    # A snapshot with its own consistent digest is not qualified evidence.
    injected = [{"series": "unqualified", "published_at": "2025-01-17T10:00:00+08:00"}]
    with byq_test_engine.begin() as connection:
        execute(connection, """INSERT INTO market_macro_release_snapshots(data_version,snapshot_json)
                            VALUES (:digest,:snapshot)""",
                {"digest": _hash(injected), "snapshot": injected})
    assert store.assess(requirement, early)["state"] == "not_prepared"
    store.prepare(requirement)
    store.prepare(requirement)
    assert len(store._execute("SELECT data_version FROM market_macro_release_snapshots")) == 2
    first, later = (store.read(scope["as_of_date"]) for scope in (early, late))
    assert len(first["rows"]) == len(first["published_history"]) == 1
    assert first["rows"][0]["values"]["nominal_cny_100m"] == 1349084
    assert first["rows"][0]["stage"] == "preliminary"
    assert len(later["rows"]) == 5 and len(later["published_history"]) == 6
    final = next(row for row in later["rows"] if row["series"] == "gdp_annual")
    assert final["stage"] == "final_verification" and final["values"]["nominal_cny_100m"] == 1348066
    assert len(store.read("2026-04-09")["rows"]) == 2
    assert len(store.read("2026-04-10")["rows"]) == 4
    assert store.read("2025-12-25", data_version=later["data_version"])["state"] == "version_changed"
    assert store.assess(requirement, early)["ready_input_sha256"] == first["data_version"]
    assert all(row["source_url"].startswith("https://www.stats.gov.cn/sj/") for row in later["rows"])


def test_macro_continuation_is_closed_to_the_original_cutoff():
    scope, _ = macro_scope({"symbols": [MACRO_SYMBOL], "as_of_date": "2026-04-16"})
    v = "e" * 64
    args = {"as_of_date": "2026-04-16", "data_version": v}
    _require_research_continuation_arguments(scope, MACRO_TOOL, args, data_version=v)
    for delta in ({"as_of_date": "2026-04-17"}, {"data_version": "f" * 64}, {"fields": ["cpi"]}):
        with pytest.raises(AgentUnauthorized):
            _require_research_continuation_arguments(scope, MACRO_TOOL, {**args, **delta}, data_version=v)
    with pytest.raises(AgentUnauthorized):
        _require_research_continuation_arguments(scope, "byq_data_demand_create", {}, data_version=v)


def test_versioned_macro_document_preserves_snapshot_digest_and_rejects_tampering():
    from app.macro_releases import macro_evidence_digest
    from app.market_evidence import _load_evidence

    assert macro_evidence_digest() == "74aa88776aae78000f17a423bede43189c6b3ef7e5b3f16244c2e4a464d739b8"
    for name in ("macro-releases.v1", "fund-disclosures.v1"):
        with pytest.raises(ValueError, match="unverified historical market evidence"):
            _load_evidence(name, "0" * 64)
