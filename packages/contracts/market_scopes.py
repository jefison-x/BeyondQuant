"""Verified market capabilities shared by producers and answer renderers.

Only public scope identifiers live here. Issuer data belongs to the backend.
Changing this file's input is a qualification change, not a runtime override.
"""

from hashlib import sha256
import json
from pathlib import Path


SCOPES_SHA256 = "b9ac87ae8c895174b4836e6a36f1deff20cc7b2696ce340c584f6f60deebf6a8"


def _read_scopes() -> dict:
    data = Path(__file__).with_name("qualifiedScopes.json").read_bytes()
    if sha256(data).hexdigest() != SCOPES_SHA256:
        raise ValueError("unverified market scope registry")
    scopes = json.loads(data)
    if scopes["schema_version"] != "market-scopes.v1":
        raise ValueError("unsupported market scope version")
    return scopes


_SCOPES = _read_scopes()
FUND_SCOPES: dict[str, dict[str, str]] = _SCOPES["funds"]
MACRO_STORAGE_WINDOW: dict[str, str] = _SCOPES["macro"]
INDEX_HISTORY = tuple(_SCOPES["index_history"])
INDEX_VALUATION = tuple(_SCOPES["index_valuation"])


def check_fund_symbol(kind: str, symbol: object) -> str:
    """Never silently substitute the registry symbol for an explicit request."""
    if not isinstance(kind, str) or kind not in FUND_SCOPES or symbol != FUND_SCOPES[kind]["symbol"]:
        raise ValueError("fund symbol does not match its qualified scope")
    return FUND_SCOPES[kind]["symbol"]
