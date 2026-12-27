import pytest


@pytest.mark.parametrize("reason,provider", [
    ("ProviderRateLimited", True), ("ProviderAuthorizationError", True),
    ("ProviderUnavailable", True), ("ProviderCredentialsMissing", False),
    ("sw2021_coverage_incomplete", False), ("private provider text", False),
])
def test_only_known_provider_failures_have_public_marker(monkeypatch, reason, provider):
    from app import main

    monkeypatch.setattr(main.data_demand_store, "preparation_repair", lambda *_: "repair")
    monkeypatch.setattr(main, "_refresh_conversation_research_demand", lambda *_: {
        "status": "failed", "scope": {"kind": "capability", "asset_type": "industry"},
    })
    monkeypatch.setattr(main.market_automation_store, "get_data_repair", lambda _: {"error_message": reason})
    monkeypatch.setattr(main.research_data_continuation_store, "status_for_demand", lambda *_: None)
    receipt = main._conversation_research_preparation_receipt("request", {})
    assert receipt["status"] == "failed"
    assert receipt.get("failure_kind") == ("provider" if provider else None)
    assert reason not in str(receipt)
