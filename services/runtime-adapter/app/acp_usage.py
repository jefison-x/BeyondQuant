"""Process-local ACP usage from sealed provider receipts, never model estimates."""
from __future__ import annotations


def provider_totals(rows: list[dict], *, messages: bool) -> dict[str, int]:
    """Count dispatched attempts once, keeping unreported usage separate.

    Messages reports fresh input separately. Chat prompt_tokens includes cache
    hits. The per-attempt provider journal remains the authoritative record.
    """
    totals = dict(model_calls=0, input_tokens=0, cache_read_tokens=0, output_tokens=0,
                  cache_write_tokens=0, unclassified_input_tokens=0, unknown_usage_calls=0)
    admitted = {(row["call"], row["attempt"]) for row in rows if row["phase"] == "admitted"}
    totals["model_calls"] = len(admitted)
    completed = set()
    for row in rows:
        if row["phase"] != "completed":
            continue
        pair = row["call"], row["attempt"]
        if pair not in admitted or pair in completed:
            raise ValueError("unpaired provider usage")
        completed.add(pair)
        # forwarded describes delivery to DSH, not dispatch to the provider.
        if row.get("dispatched") is False:
            totals["model_calls"] -= 1
            continue
        if row.get("usage_source") != "provider_response":
            totals["unknown_usage_calls"] += 1
            continue
        fields = ["input_tokens", "cache_read_tokens", "output_tokens"]
        if messages:
            fields.append("cache_write_tokens")
        known = {key: row.get("actual_" + key) for key in fields}
        known = {key: n for key, n in known.items() if type(n) is int and n >= 0}
        if not messages and "input_tokens" in known:
            cache = known.get("cache_read_tokens")
            if cache is None or cache > known["input_tokens"]:
                # The inclusive prompt total is known, its fresh/cache split is not.
                totals["unclassified_input_tokens"] += known.pop("input_tokens")
                known.pop("cache_read_tokens", None)
            else:
                known["input_tokens"] -= cache
        if len(known) != len(fields):
            totals["unknown_usage_calls"] += 1
        for key, value in known.items():
            totals[key] += value
    totals["unknown_usage_calls"] += len(admitted - completed)
    return totals
