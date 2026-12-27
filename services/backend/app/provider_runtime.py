"""Trusted runtime resolution for the system Tushare provider."""

from __future__ import annotations

import os
from dataclasses import replace

from sqlalchemy.exc import SQLAlchemyError

from .credentials import CredentialPersistenceError, CredentialStore, CredentialUnavailable
from .data_provider import ProviderCredentialsMissing, ProviderUnavailable, TushareConfig, TushareProvider


def resolved_tushare_provider(
    credential_store: CredentialStore, *, source: str = "sync",
) -> tuple[TushareProvider, dict[str, object]]:
    try:
        resolved = credential_store.resolve_tushare()
    except CredentialUnavailable as error:
        raise ProviderCredentialsMissing("Tushare credential resolution is unavailable") from error
    if resolved is not None:
        token = str(resolved["token"])
        metadata: dict[str, object] = {
            "source": "credential_store",
            "credential_id": resolved["credential_id"],
            "version": resolved["version"],
        }
    else:
        token = os.environ.get("TUSHARE_TOKEN", "").strip()
        if not token:
            raise ProviderCredentialsMissing("Tushare credentials are not configured")
        metadata = {"source": "environment", "credential_id": None, "version": None}
    if source not in ("sync", "connection_test"):
        raise ValueError("invalid Tushare access observation source")
    # Bind to the version actually resolved. A concurrent rotation must not inherit a prior success.
    credential_id, version = metadata["credential_id"], metadata["version"]

    def record(endpoint: str, status: str, row_count: int | None) -> None:
        try:
            credential_store._execute("""INSERT INTO provider_access_observations
                (endpoint, status, source, row_count, credential_id, credential_version)
                VALUES (:endpoint, :status, :source, :rows, :credential, :version)
                ON CONFLICT (endpoint, status, credential_id, credential_version) WHERE source='sync'
                DO UPDATE SET checked_at=EXCLUDED.checked_at, row_count=EXCLUDED.row_count
                WHERE provider_access_observations.checked_at <= EXCLUDED.checked_at""",
                {"endpoint": endpoint, "status": status, "source": source, "rows": row_count,
                 "credential": credential_id, "version": version})
        except (SQLAlchemyError, CredentialPersistenceError):
            raise ProviderUnavailable("Tushare observation storage is unavailable") from None

    return TushareProvider(replace(TushareConfig.from_env(), token=token), access_observer=record), metadata
