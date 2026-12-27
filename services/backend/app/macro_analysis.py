"""ADR-0148. Compare economic statistics without silently changing periods or vintages.

No network in the read path. To add a release, verify the official publication,
pass its original bytes to parse_gdp_release, append the returned document to
the reviewed manifest, run the checks and update the pinned manifest digest.
Never overwrite a previously ingested edition.
"""
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from html import unescape
import json
from math import isfinite
from pathlib import Path
import re
from zoneinfo import ZoneInfo

_EVIDENCE = Path(__file__).with_name("evidence") / "nbs-gdp-v1.json"
_DIGEST = '021f95f8b191061f0ba958329dcc90346bb77df976dff371cc58320e82bc2e40'
_SOURCE = r"https://www\.stats\.gov\.cn/sj/(?:zxfb|zxfbhjd)/[0-9]{6}/t[0-9]{8}_[0-9]+\.html"
_DISPLAY = 40


def _number(value):
    if type(value) not in (float, int):
        return None
    try:
        return value if isfinite(value) else None
    except OverflowError:
        return None


def _diff(current, base):
    if _number(current) is None or _number(base) is None:
        return None
    return _number(float(Decimal(str(current)) - Decimal(str(base))))


def _verify_table(release):
    period = release["release_quarter"]
    stamp = datetime.fromisoformat(release["published_at"])
    if (not re.fullmatch(_SOURCE, release["source_url"])
            or not re.fullmatch("[0-9a-f]{64}", release["source_sha256"])
            or not re.fullmatch(r"[0-9]{4}Q[1-4]", period)
            or not release["published_at"].endswith("+08:00")
            or (stamp.year, (stamp.month - 1)//3 + 1) <= (int(period[:4]), int(period[-1]))):
        raise ValueError("invalid GDP release identity")
    previous = None
    for quarter, yoy, qoq in release["observations"]:
        if (not re.fullmatch(r"[0-9]{4}Q[1-4]", quarter)
                or _number(yoy) is None or _number(qoq) is None):
            raise ValueError("invalid GDP observation")
        current = int(quarter[:4])*4 + int(quarter[-1])
        if previous is not None and previous + 1 != current:
            raise ValueError("discontinuous GDP report")
        previous = current
    if (not previous or release["observations"][-1][0] != period
            or any(_number(release[key]) is None for key in
                   ("single_quarter_100m_cny", "cumulative_100m_cny", "cumulative_yoy_pct"))):
        raise ValueError("missing current GDP observation")


def parse_gdp_release(source_url: str, raw: bytes) -> dict:
    """Offline importer. Independently verify the report header, units and both tables."""
    if not re.fullmatch(_SOURCE, source_url) or len(raw) > 2_000_000:
        raise ValueError("unexpected NBS document")
    document = raw.decode("utf8")
    title = re.search(r"<title>\s*([0-9]{4})年([一二三四])季度[^<]*国内生产总值[^<]*初步核算结果", document)
    published = re.search(r"([0-9]{4}/[0-9]{2}/[0-9]{2} [0-9]{2}:[0-9]{2})", document)
    if not title or not published:
        raise ValueError("missing NBS GDP metadata")
    period = title[1] + "Q" + str("一二三四".index(title[2]) + 1)
    stamp = datetime.strptime(published[1], "%Y/%m/%d %H:%M").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    tables = []
    for table in re.findall("<table\\b.*?</table>", document, re.I | re.S)[:3]:
        rows = []
        for row in re.findall("<tr\\b.*?</tr>", table, re.I | re.S):
            cells = re.findall("<td\\b.*?</td>", row, re.I | re.S)
            rows.append(["".join(unescape(re.sub("<[^>]+>", "", c)).split()) for c in cells])
        tables.append(rows)
    if (len(tables) != 3 or not {"绝对额（亿元）", "现价总量（亿元）"}.intersection(tables[0][0])
            or "同比增长速度" not in str(tables[1]) or "季节调整" not in str(tables[2])):
        raise ValueError("unexpected NBS GDP layout")
    [headline] = [r[1:] for r in tables[0] if r and r[0] == "GDP"]
    if period.endswith("Q1"):
        amount, growth = map(float, headline)
        cumulative, cumulative_growth = amount, growth
    else:
        amount, cumulative, growth, cumulative_growth = map(float, headline)
    def observations(table):
        points = {}
        for row in table:
            if not row or not re.fullmatch("[0-9]{4}", row[0]):
                continue
            if len(row) != 5:
                raise ValueError("unexpected quarterly layout")
            for index, cell in enumerate(row[1:], start=1):
                key = row[0] + "Q" + str(index)
                if key in points or bool(cell) != (key <= period):
                    raise ValueError("duplicate or missing GDP quarter")
                if cell:
                    points[key] = float(cell.replace("－", "-"))
        return points
    yoy, qoq = observations(tables[1]), observations(tables[2])
    if yoy.keys() != qoq.keys() or yoy.get(period) != growth:
        raise ValueError("conflicting NBS quarter tables")
    result = dict(release_quarter=period, source_url=source_url,
                  source_sha256=sha256(raw).hexdigest(), published_at=stamp.isoformat(),
                  single_quarter_100m_cny=amount, cumulative_100m_cny=cumulative,
                  cumulative_yoy_pct=cumulative_growth, observations=[[q, yoy[q], qoq[q]] for q in yoy])
    _verify_table(result)
    return result


def official_gdp_releases() -> list[dict]:
    """Every row belongs to exactly one NBS publication. No inferred release dates."""
    raw = _EVIDENCE.read_bytes()
    if sha256(raw).hexdigest() != _DIGEST:
        raise ValueError("unverified GDP release manifest")
    releases = json.loads(raw)
    result = []
    prior = ""
    for item in releases:
        _verify_table(item)
        if item["published_at"] <= prior:
            raise ValueError("GDP release ordering conflict")
        prior = item["published_at"]
        version = sha256(json.dumps(item, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        for quarter, yoy, qoq in item["observations"]:
            current = quarter == item["release_quarter"]
            result.append(dict(quarter=quarter, single_quarter_yoy_pct=yoy, seasonally_adjusted_qoq_pct=qoq,
                               version=version, release_quarter=item["release_quarter"], published_at=prior,
                               source_url=item["source_url"], source_sha256=item["source_sha256"],
                               cumulative_yoy_pct=item["cumulative_yoy_pct"] if current else None,
                               cumulative_100m_cny=item["cumulative_100m_cny"] if current else None,
                               single_quarter_100m_cny=item["single_quarter_100m_cny"] if current else None))
    return result


def _ordinal(period, size):
    pattern = r"[0-9]{4}Q[1-4]" if size == 4 else r"[0-9]{4}(?:0[1-9]|1[0-2])"
    if not isinstance(period, str) or not re.fullmatch(pattern, period):
        raise ValueError("invalid statistical period")
    return int(period[:4])*size + int(period[5:] if size == 4 else period[4:])


def _official_tables(periods, cutoff):
    """Pick one latest available single-quarter table. Never splice across revisions."""
    if isinstance(cutoff, str):
        cutoff = datetime.fromisoformat(cutoff)
    if cutoff is not None and cutoff.tzinfo is None:
        raise ValueError("GDP publication cutoff requires time zone")
    official, table, preliminary = None, {}, {}
    for row in official_gdp_releases():
        if cutoff and datetime.fromisoformat(row["published_at"]) > cutoff:
            continue
        if row["quarter"] not in periods:
            continue
        if row["quarter"] == row["release_quarter"]:
            preliminary.setdefault(row["quarter"], row)
        if not official or row["version"] != official["version"]:
            official = {k: row[k] for k in ("version", "published_at", "source_url", "source_sha256", "release_quarter")}
            table.clear()
        table[row["quarter"]] = row
    return official, table, preliminary


def _matches(value, single, cumulative):
    if None in (value, single, cumulative):
        return "unverified"
    if single == cumulative == value:
        return "both"
    if value == single:
        return "single"
    if value == cumulative:
        return "cumulative"
    return "neither"


def _gdp(ordered, metadata, result, cutoff):
    official, table, preliminary = _official_tables({row["quarter"] for row in ordered}, cutoff)
    rows, prior = [], {}
    for row in ordered:
        quarter = row["quarter"]
        n = _ordinal(quarter, 4)
        single = table.get(quarter, {})
        release = preliminary.get(quarter, {})
        value = _number(row.get("gdp_yoy"))
        quarter_yoy = single.get("single_quarter_yoy_pct")
        cumulative = release.get("cumulative_yoy_pct")
        item = dict(quarter=quarter, provider_yoy_pct=value, single_quarter_yoy_pct=quarter_yoy,
                    seasonally_adjusted_qoq_pct=single.get("seasonally_adjusted_qoq_pct"),
                    release_single_quarter_yoy_pct=release.get("single_quarter_yoy_pct"),
                    release_cumulative_yoy_pct=cumulative, release_published_at=release.get("published_at"),
                    release_source_url=release.get("source_url"), release_version=release.get("version"),
                    provider_minus_single_pp=_diff(value, quarter_yoy),
                    provider_minus_release_cumulative_pp=_diff(value, cumulative),
                    value_match=_matches(value, quarter_yoy, cumulative))
        for name in ("provider", "single_quarter", "release_cumulative"):
            key = name + "_yoy_pct"
            item[name + "_same_quarter_delta_pp"] = _diff(item[key], prior.get(n-4, {}).get(key))
            if name != "release_cumulative":
                item[name + "_delta_pp"] = _diff(item[key], prior.get(n-1, {}).get(key))
        prior[n] = item
        rows.append(item)
    comparisons = []
    for period in ["all", "Q1", "Q2", "Q3", "Q4"]:
        samples = rows if period == "all" else [r for r in rows if r["quarter"].endswith(period)]
        if len(samples) < 2:
            continue
        first, last = samples[0], samples[-1]
        for field in ("single_quarter_yoy_pct", "provider_yoy_pct", "release_cumulative_yoy_pct"):
            if period == "all" and field == "release_cumulative_yoy_pct":
                continue
            change = _diff(last[field], first[field])
            if change is not None:
                comparisons.append(dict(field=field, start=first["quarter"], end=last["quarter"],
                                        start_value=first[field], end_value=last[field], delta_pp=change))
    metadata.update(official=official, comparisons=comparisons, single_quarter_count=len(table),
                    cumulative_release_count=len(preliminary),
                    single_quarter_missing=[r["quarter"] for r in rows if r["single_quarter_yoy_pct"] is None][:_DISPLAY],
                    match_counts={key: sum(row["value_match"] == key for row in rows)
                                  for key in ("both", "single", "cumulative", "neither", "unverified")})
    # A generic change between the first and last provider points must never
    # stand in for a single-quarter, same-quarter, or annual comparison.
    result.pop("change", None)
    result.pop("change_unit", None)
    result["label"] = "Tushare gdp_yoy 原始读数（口径待核）"
    for year in result.get("annual", []):
        year["basis"] = "provider_raw"
    result.setdefault("notes", [])[:0] = [
        "GDP 季度同比优先引用 macro.rows.single_quarter_yoy_pct（国家统计局同一发布表）。"
        "seasonally_adjusted_qoq_pct 是季调环比，delta_pp 是同比读数之差，same_quarter_delta_pp 对比上年同季。",
        "release_cumulative_yoy_pct 来自各期初步核算表，Q4 为全年，版本随发布期变化。"
        "原始 gdp_yoy 的口径未证实，数值相符不证明同口径。禁止从现价总量推算实际增速。",
        "仅按 comparisons 中字段和对应起止季度引用差值。表发布时间不是首次公布证明，缺失不拼接。"]
    return rows


def _monthly(endpoint, ordered, metadata, result):
    rows, prior = [], {}
    pmi = endpoint == "cn_pmi"
    prefix = "nt" if endpoint == "cn_cpi" else "ppi"
    for row in ordered:
        period = row["month"]
        n = _ordinal(period, 12)
        previous = prior.get(n-1, {})
        if pmi:
            v = _number(row.get("pmi010000"))
            if v is not None and not 0 <= v <= 100:
                v = None
            state = None if v is None else ("高于" if v > 50 else "低于" if v < 50 else "等于") + "临界点"
            streak = None if not state else 1 + (previous["streak_months"] if previous.get("state") == state else 0)
            item = dict(month=period, pmi=v, change_points=_diff(v, previous.get("pmi")),
                        distance_to_50_points=_diff(v, 50), state=state, streak_months=streak)
        else:
            item = {"month": period}
            for measure in ("yoy", "mom"):
                value = _number(row.get(f"{prefix}_{measure}"))
                item[measure + "_pct"] = value
                item[measure + "_delta_pp"] = _diff(value, previous.get(measure + "_pct"))
                item[measure + "_same_month_delta_pp"] = _diff(value, prior.get(n-12, {}).get(measure + "_pct"))
        prior[n] = item
        rows.append(item)
    if pmi:
        result.setdefault("notes", []).insert(0, "制造业 PMI 以 50 为临界点，变化为指数点。连续月数只计窗口内连续有效月份。")
    else:
        result.setdefault("notes", []).insert(0, "yoy_pct 和 mom_pct 分别为供应商同比、环比。delta_pp 为较上月的读数变化，不能替代环比。")
    return rows


def enrich_macro(endpoint, ordered, result, *, complete=True, official_cutoff=None):
    """Add bounded verified calculations to the legacy observation envelope."""
    fields = {"cn_gdp": ("gdp_yoy", "gdp"), "cn_cpi": ("nt_yoy", "nt_mom"),
              "cn_ppi": ("ppi_yoy", "ppi_mom"), "cn_pmi": ("pmi010000",)}.get(endpoint)
    if not fields:
        return
    size, key = (4, "quarter") if endpoint == "cn_gdp" else (12, "month")
    positions = [_ordinal(row[key], size) for row in ordered]
    if positions != sorted(set(positions)):
        raise ValueError("duplicate or unordered macro observations")
    gaps = positions[-1] - positions[0] + 1 - len(positions) if positions else 0
    counts = {field: sum(_number(r.get(field)) is not None for r in ordered) for field in fields}
    metadata = dict(period_count=len(positions), missing_internal_periods=gaps,
                    period_complete=bool(positions and complete and not gaps), valid_counts=counts,
                    rows_truncated=len(positions) > _DISPLAY, point_in_time_verified=False)
    rows = (_gdp(ordered, metadata, result, official_cutoff) if size == 4
            else _monthly(endpoint, ordered, metadata, result))
    if endpoint == "cn_pmi":
        valid_pmi = sum(r["pmi"] is not None for r in rows)
        if valid_pmi != counts[fields[0]]:
            # Discard generic numeric summaries that included out-of-domain PMI.
            result.update(valid_count=valid_pmi, annual=[])
            for key in ("first", "last", "min", "max", "mean"):
                result.pop(key, None)
            result.setdefault("notes", []).insert(0, "范围外的 PMI 读数已排除，相关汇总不可用。")
        counts[fields[0]] = valid_pmi
    metadata["field_complete"] = {k: metadata["period_complete"] and n == len(positions)
                                  for k, n in counts.items()}
    if gaps or counts[fields[0]] != len(positions):
        result.pop("change", None)
        result.pop("change_unit", None)
        result.setdefault("notes", []).insert(0, "统计期或主指标有缺口，不跨缺口计算相邻变化，不用替代起点推算全期变化。")
    metadata["rows"] = rows[-_DISPLAY:]
    result["macro"] = metadata


def official_gdp_cutoff() -> str:
    """Pin the last reviewed NBS publication alongside a new series snapshot."""
    return official_gdp_releases()[-1]["published_at"]
