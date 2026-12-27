"""Pure operations on validated observations. No expression evaluation or data access."""

from decimal import Decimal, localcontext, ROUND_HALF_UP
from itertools import groupby
from math import isfinite


def decimal(value):
    if type(value) in (int, float, Decimal):
        result = Decimal(str(value))
        if result.is_finite():
            return result
    return None


def display(value):
    """Use decimal inputs and round once, at the public result boundary."""
    if value is None or not value.is_finite() or value.adjusted() > 308:
        return None
    with localcontext() as context:
        context.prec = max(28, value.adjusted() + 10)
        output = float(value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))
        return output if isfinite(output) else None


def delta(base, current):
    a, b = decimal(base), decimal(current)
    return display(b - a) if a is not None and b is not None else None


def growth(base, current):
    a, b = decimal(base), decimal(current)
    return display((b - a) * 100 / a) if a is not None and a > 0 and b is not None else None


def field_coverage(rows, fields):
    result = {}
    for field in fields:
        count = sum(decimal(row.get(field)) is not None for row in rows)
        result[field] = {"valid": count, "missing": len(rows) - count}
    return result


def extrema(points):
    """Extrema are earliest ties. Never substitute an interior price for a missing endpoint."""
    initial = points[0][1] if points else None
    final = points[-1][1] if points else None
    result = {}
    for key, fn in (("min", min), ("max", max)):
        value = None
        if points:
            day, value = fn(points, key=lambda pair: pair[1])
            result[key] = {"date": day, "value": value}
        result[f"first_to_{key}_change"] = delta(initial, value)
        result[f"first_to_{key}_pct"] = growth(initial, value)
        result[f"{key}_to_last_pct"] = growth(value, final)
    return result


def latest_disclosures(rows):
    """Keep a single announcement per reporting period, without merging superseded versions."""
    for period, group in groupby(rows, lambda row: row["end_date"]):
        entries = list(group)
        latest = max(item.get("ann_date", "") for item in entries)
        yield period, latest, [item for item in entries if item.get("ann_date", "") == latest]


def compare_holdings(previous, current):
    def positions(disclosure):
        rows = disclosure[2]
        items = {row["symbol"]: row.get("stk_mkv_ratio") for row in rows}
        if len(items) != len(rows):
            raise ValueError("ambiguous duplicate holding")
        return items

    left, right = positions(previous), positions(current)
    common = sorted(left.keys() & right.keys())
    changes = [{"symbol": code, "stock_weight_delta_pp": delta(left[code], right[code])}
               for code in common if decimal(left[code]) is not None and decimal(right[code]) is not None]
    changes.sort(key=lambda item: (-abs(item["stock_weight_delta_pp"]), item["symbol"]))
    union = len(left.keys() | right.keys())
    return dict(previous_period=previous[0], previous_announcement=previous[1],
                latest_period=current[0], latest_announcement=current[1],
                common_count=len(common), previous_count=len(left), latest_count=len(right),
                only_previous=sorted(left.keys() - right.keys())[:10],
                only_latest=sorted(right.keys() - left.keys())[:10],
                only_previous_count=len(left) - len(common), only_latest_count=len(right) - len(common),
                jaccard_pct=display(Decimal(100 * len(common)) / union) if union else None,
                changes=changes[:10], comparable_weights=len(changes),
                note="按两期各自最新公告比较。仅单期披露不证明买卖。重合率按披露代码交集除以并集，"
                     "权重以全部股票市值为分母，差值为后期减前期。各清单最多列十项。")


def return_ranking(details, names):
    """Apply the same participation rule to the entire verified cohort before paging."""
    eligible = [item for item in details if item.get("exclusion_reason") is None
                and decimal(item.get("return")) is not None]
    eligible.sort(key=lambda item: (-item["return"], item["symbol"]))
    return [{"symbol": row["symbol"], "name": names.get(row["symbol"]), "return": row["return"],
             "return_pct": display(decimal(row["return"]) * 100)} for row in eligible[:10]]
