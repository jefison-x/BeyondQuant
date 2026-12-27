"""ADR-0150. Single-security, report-period evidence with no narrative input."""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from . import data_provider as dp


_REPORT = ("ts_code", "end_date", "ann_date")
_FORECAST = ("p_change_min", "p_change_max", "net_profit_min", "net_profit_max", "last_parent_net")
_EXPRESS = ("revenue", "operate_profit", "total_profit", "n_income", "total_assets", "total_hldr_eqy_exc_min_int",
            "diluted_eps", "diluted_roe", "yoy_net_profit", "bps")
_SEGMENT = ("bz_sales", "bz_profit", "bz_cost")
EVIDENCE_FIELDS = {
    "disclosure_date": (*_REPORT, "pre_date", "actual_date"),
    "forecast": (*_REPORT, "first_ann_date", "type", "update_flag", *_FORECAST),
    "express": (*_REPORT, "update_flag", *_EXPRESS),
    "fina_audit": (*_REPORT, "audit_result", "audit_fees"),
    "fina_mainbz": ("ts_code", "end_date", "bz_code", "bz_item", "curr_type", *_SEGMENT),
}
# Never request auditor names, signatures, reasons or free-form report summaries.
_OPINIONS = {
    "标准无保留意见", "无保留意见", "带强调事项段的无保留意见", "非标准无保留意见", "带解释性说明的无保留意见",
    "保留意见", "否定意见", "无法表示意见", "拒绝表示意见", "无保留意见加强调事项段",
}
_OUTLOOK = {"预增", "预减", "预盈", "预亏", "续盈", "续亏", "首亏", "扭亏", "略增", "略减", "不确定", "减亏"}
# Labels must be bounded, single-line display data. No markup, control characters, URLs or instructions.
_LABEL = re.compile(r"[一-鿿A-Za-z0-9（）()：、%％，,·&+_. /-]{1,60}")
_INSTRUCTION = re.compile(r"指令|忽略|提示词|系统消息|调用工具|密钥|ignore|prompt|instructions?|https?[/]|www\.", re.I)


def _optional_date(values, key):
    return dp._provider_date(values[key], key) if values[key] not in (None, "") else None


def _record(ep, raw, period, today):
    ann = dp._provider_date(raw["ann_date"], "ann_date")
    # The schedule and a profit warning may precede the period end.
    if ann > today or ep in ("express", "fina_audit") and ann < period:
        raise dp.ProviderProtocolError("invalid financial announcement date")
    row = {"ann_date": ann}
    if ep == "disclosure_date":
        actual = _optional_date(raw, "actual_date")
        planned = _optional_date(raw, "pre_date")
        if (actual and not period <= actual <= today) or (planned and planned < period) or not (actual or planned):
            raise dp.ProviderProtocolError("invalid disclosure dates")
        return dict(row, actual_date=actual, pre_date=planned)
    if ep == "fina_audit":
        opinion = raw["audit_result"]
        if not isinstance(opinion, str) or not opinion.strip():
            raise dp.ProviderProtocolError("missing audit opinion")
        fees = dp._finite_values(raw, ("audit_fees",))["audit_fees"]
        if fees is not None and fees < 0:
            raise dp.ProviderProtocolError("invalid audit fees")
        return dict(row, audit_result=opinion if opinion in _OPINIONS else "其他未分类意见", audit_fees=fees)
    flag = raw["update_flag"]
    if flag not in (None, "", "1", "0", 0, 1) or isinstance(flag, bool):
        raise dp.ProviderProtocolError("invalid revision flag")
    row["update_flag"] = str(flag) if flag not in (None, "") else None
    numbers = dp._finite_values(raw, _FORECAST if ep == "forecast" else _EXPRESS)
    if ep == "forecast":
        first = _optional_date(raw, "first_ann_date")
        if first and first > ann:
            raise dp.ProviderProtocolError("invalid forecast chronology")
        category = raw["type"]
        if not isinstance(category, str):
            raise dp.ProviderProtocolError("missing forecast type")
        row.update(type=category if category in _OUTLOOK else "其他未分类", first_ann_date=first)
    elif all(value is None for value in numbers.values()):
        raise dp.ProviderProtocolError("missing preliminary results")
    return dict(row, **numbers)


def _item(raw, dimension):
    name = raw["bz_item"]
    currency = raw["curr_type"]
    if (raw["bz_code"] != dimension or not isinstance(name, str) or not _LABEL.fullmatch(name)
            or not name.strip() or _INSTRUCTION.search(name) or not isinstance(currency, str)
            or not re.fullmatch("[A-Z]{3}", currency)):
        raise dp.ProviderProtocolError("invalid business segment")
    return dict(type=dimension, bz_item=name.strip(), curr_type=currency, **dp._finite_values(raw, _SEGMENT))


def fetch_evidence(provider, ep, symbol, period, limit):
    """Fetch by exact reporting period. Do not filter these endpoints by publication date."""
    contract = EVIDENCE_FIELDS[ep]
    key = "end_date" if ep == "disclosure_date" else "period"
    today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")

    @dp._observe_access(ep)
    def verified(client):
        items, versions, proofs = {}, [], []
        for dimension in (("P", "D", "I") if ep == "fina_mainbz" else (None,)):
            params = {"ts_code": symbol, key: period}
            if dimension:
                params["type"] = dimension
            offset = 0
            while True:
                fields, page, proof = client._fetch_bounded_dataset(
                    ep, dict(params, limit=limit, offset=offset), contract, limit)
                proofs.append(proof)
                if not page:
                    break
                if len(fields) != len(contract) or set(fields) != set(contract):
                    raise dp.ProviderProtocolError("unexpected financial evidence schema")
                before = len(items) + len(versions)
                for wire in page:
                    try:
                        raw = dict(zip(fields, wire, strict=True))
                        if raw["ts_code"] != symbol or raw["end_date"] != period:
                            raise dp.ProviderProtocolError("financial scope mismatch")
                        if dimension:
                            item = _item(raw, dimension)
                            identity = dimension, item["bz_item"], item["curr_type"]
                            if items.setdefault(identity, item) != item:
                                raise dp.ProviderProtocolError("conflicting business segment revisions")
                        else:
                            record = _record(ep, raw, period, today)
                            if record not in versions:
                                versions.append(record)
                    except (ValueError, OverflowError, TypeError) as exc:
                        raise dp.ProviderProtocolError("invalid financial evidence") from exc
                if len(items) + len(versions) == before:
                    raise dp.ProviderProtocolError("repeated financial evidence page")
                offset += len(page)
                if len(page) < limit:
                    break
                if offset >= 5000:
                    raise dp.ProviderProtocolError("financial evidence page budget exceeded")
        base = dict(ts_code=symbol, symbol=symbol, end_date=period, date=period)
        if items:
            row = dict(base, ann_date=None, revision_count=0, items=[items[k] for k in sorted(items)])
        elif versions:
            def rank(v):
                return v["ann_date"], v.get("update_flag") == "1"
            versions.sort(key=rank, reverse=True)
            if len(versions) > 1 and rank(versions[0]) == rank(versions[1]):
                raise dp.ProviderProtocolError("ambiguous evidence revisions")
            row = dict(base, revision_count=len(versions)-1, **versions[0])
        else:
            return [], proofs
        return [row], replace(proofs[-1], row_count=1)

    return verified(provider)[0]
