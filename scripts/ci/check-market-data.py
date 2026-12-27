#!/usr/bin/env python3
"""Check Product source, prompts and data artifacts without executing repository code."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "scripts/ci/market-data-reviews.json"
SCOPES = ("packages/contracts/qualifiedScopes.json", "apps/frontend/src/qualifiedScopes.json")
SURFACES = ("apps", "services", "workers", "packages", "plugins", "config", "deploy", "infra")
EXTENSIONS = {".py", ".ts", ".tsx", ".js", ".cjs", ".mjs", ".vue", ".sql", ".json",
              ".yml", ".yaml", ".toml", ".md", ".txt", ".csv", ".jsonl", ".sh", ".prompt"}
RULES = {
    "symbol": r"(?<!\d)\d{6}(?:\|\d{6})*\)?\\?\.(?:SH|SZ|BJ|OF|HK|CSI|SI)(?![a-z])",
    "code": r"""(?:股票代码|基金代码|证券代码|symbol|ts_code|ETF|fund|基金|股票)['"]?\s*[:=：]?\s*['"]?\d{6}(?!\d)""",
    "date": r"(?<![\da-f])20[0-9]{2}[-/]?(?:0[1-9]|1[012])[-/]?(?:[012][0-9]|3[01])(?![\da-f])",
    "period": (r"(?<!\d)20\d{2}(?:Q[1-4]|年(?:\d{1,2}月|第?[一二三四1-4]季度|中期)|年?\s*(?:GDP|CPI|PPI|PMI))"
               r"|(?:date|datetime)\(20\d{2},\s*\d{1,2},\s*\d{1,2}\)"),
    "entitlement": (r"(?<![\d,_])\d[\d,_]*\s*(?:积分|points?\b)|(?:最低积分|积分门槛)\s*[:：=]?\s*\d"
                    r"|['\"](?:fund|etf)_\w+['\"]\s*,\s*\d+\s*,\s*\d{3,}"),
    "observation": (r"\b(?:unit_nav|adj_nav|accum_nav|(?:_official_)?nav_cny|market_value_cny|reported_nav_ratio_percent"
                    r"|div_cash(?:_cny_per_share)?|share_ratio|real_yoy_pct|yoy_pct|mom_pct|index_points"
                    r"|nominal_cny_100m|close|open|high|low|amount|volume)['\"]?\s*[:=]\s*[-+]?\d"),
    "fixture": (r"""(?:['"/]|\b(?:from|import)\s+)(?:__)?(?:fixtures?|tests?|mocks?)(?:__)?[./]"""
                r"|\b(?:fake|mock|synthetic|demo)_?(?:bars|prices|quotes|holdings|funds|marketdata)\b"
                r"|(?:from|import|require|open|readFile)\b[^\n]{0,120}[./_-](?:fixture|mock|test)[./_-]"),
}
MATCHERS = {name: re.compile(pattern, re.I) for name, pattern in RULES.items()}


def production(path: Path) -> bool:
    # Historical DSH release-build receipts contain lists of exact test file paths.
    if path.parts[:3] in (("config", "dsh", "builds"), ("config", "dsh", "archive")):
        return False
    if path.name.startswith(("playwright.", "vitest.", "tsconfig.")) and "src" not in path.parts:
        return False
    return (path.parts[0] in SURFACES and path.suffix.lower() in EXTENSIONS
            and not {"tests", "test", "__tests__", "node_modules", "__pycache__"}.intersection(path.parts)
            and not re.search(r"\.(?:test|spec)\.[^.]+$", path.name)
            and path.name != "package-lock.json")


def rules_for(line: str) -> list[str]:
    return [name for name, pattern in MATCHERS.items() if pattern.search(line)]


def inspect(source: Path, relative: Path) -> tuple[str, list[str]]:
    # Include the exact text and multiplicity, but not line numbers, in the review.
    # Evidence files are reviewed in full, including metadata and non-numeric edits.
    full = (str(relative) in SCOPES or "evidence" in relative.parts
            or re.search(r"(?:^|[./_-])(?:fixtures?|mocks?)(?:[./_-]|$)", str(relative), re.I))
    raw = source.read_bytes()
    body = raw.decode("utf-8")
    fingerprint = hashlib.sha256()
    locations = []
    if full:
        fingerprint.update(raw)
        locations.append("file")
    for number, line in enumerate(body.splitlines(), 1):
        if relative.name == "package.json" and re.match(r'^\s*"test(?:[:\w-]+)?"\s*:', line):
            continue  # package-manager test commands, not runtime imports
        names = rules_for(line)
        if names:
            tag = ",".join(names)
            locations.append(f"{number}:{tag}")
            fingerprint.update(f"{tag}:{line.strip()}\n".encode())
    return fingerprint.hexdigest(), locations


def check(root: Path, paths: list[Path], reviews: list[dict], today: dt.date) -> list[str]:
    errors = []
    allowed = {}
    for index, item in enumerate(reviews):
        if (not isinstance(item, dict) or not isinstance(item.get("files"), dict) or not item["files"]
                or not all(isinstance(item.get(k), str) and item[k].strip()
                           for k in ("owner", "basis", "review_by"))):
            errors.append(f"invalid review #{index}")
            continue
        try:
            due = dt.date.fromisoformat(item["review_by"])
        except ValueError:
            errors.append(f"invalid review date #{index}")
            continue
        if due < today:
            errors.append(f"expired review #{index} ({item['owner']})")
        for name, digest in item["files"].items():
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                errors.append(f"invalid fingerprint: {name}")
            if name in allowed:
                errors.append(f"duplicate review: {name}")
            allowed[name] = digest
    for path in paths:
        if not production(path):
            continue
        source = root / path
        if source.is_symlink():
            errors.append(f"unreviewable symlink: {path}")
            continue
        if not source.is_file():
            continue
        digest, locations = inspect(source, path)
        if locations and allowed.pop(str(path), None) != digest:
            # Never print matching source, which can include secrets or prompt contents.
            errors.append(f"{path} ({' '.join(locations[:12])}) requires review sha256={digest}")
    for stale in sorted(allowed):
        errors.append(f"remove stale review: {stale}")
    return errors


def scope_errors(root: Path) -> list[str]:
    files = [root / name for name in SCOPES]
    if not all(path.is_file() and not path.is_symlink() for path in files):
        return ["missing qualified scope contract or frontend copy"]
    if files[0].read_bytes() != files[1].read_bytes():
        return ["qualifiedScopes.json differs between packages/contracts and frontend"]
    return []


def main() -> int:
    listing = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", *SURFACES],
        cwd=ROOT,
    )
    paths = [Path(path) for path in listing.decode().split("\0") if path]
    reviews = json.loads(REGISTRY.read_text(encoding="utf-8"))
    if not isinstance(reviews, list) or not reviews or not paths:
        raise ValueError("empty market data review or source inventory")
    errors = scope_errors(ROOT) + check(ROOT, paths, reviews, dt.datetime.now(dt.timezone.utc).date())
    if errors:
        for message in errors:
            print(f"market-data: {message}", file=sys.stderr)
        return 1
    print(f"Market-data checks passed ({sum(map(production, paths))} files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
