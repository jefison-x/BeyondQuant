"""ADR-0152. Current Tushare ETF/benchmark catalogues and filing observations.

An index association is a provider code, including its original suffix. A filing
has no security identity and may have multiple status observations. Never join
one to an issued fund by a similar name.
"""
from datetime import datetime, timedelta
import re
from zoneinfo import ZoneInfo

from . import data_provider as dp
from .fund_catalog import _provider_fee, _provider_text


REFERENCE_FIELDS = {
    "etf_basic": ("ts_code", "csname", "extname", "cname", "index_code", "index_name", "setup_date",
                  "list_date", "list_status", "exchange", "mgr_name", "mgt_fee", "etf_type", "etflof"),
    "mkt_idx_bmk": ("ts_code", "symbol", "name", "fullname", "bmk_level", "bmk_type", "bmk_src", "idx_type"),
    "csrc_fund_new": ("company", "fund_name", "type", "report_date", "status", "status_date",
                      "report_category", "has_license"),
}
_PAGE = {"etf_basic": 5000, "mkt_idx_bmk": 500, "csrc_fund_new": 3000}
_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}\.[A-Z]{2,8}")


def _record(ep, raw):
    row = {}
    for key, value in raw.items():
        if key.endswith("_date"):
            row[key] = dp._optional_provider_date(value, key)
        elif key == "mgt_fee":
            row[key] = _provider_fee(value, key)
        elif key == "has_license":
            if value is not None and (type(value) is not int or value not in (0, 1)):
                raise dp.ProviderProtocolError("invalid filing flag")
            row[key] = value
        else:
            row[key] = _provider_text(value, key)
    if ep == "etf_basic":
        code, index = row["ts_code"], row["index_code"]
        if (not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", code or "") or code[-2:] != row["exchange"]
                or row["etflof"] not in ("ETF", "LOF") or row["list_status"] != "L" or not row["csname"]
                or (index and not _CODE.fullmatch(index))
                or (row["list_date"] and row["setup_date"] and row["list_date"] < row["setup_date"])):
            raise dp.ProviderProtocolError("invalid listed ETF")
    elif ep == "mkt_idx_bmk":
        code = row["ts_code"]
        if (not _CODE.fullmatch(code or "") or row["symbol"] != code.rsplit(".", 1)[0] or not row["name"]
                or row["bmk_level"] not in ("一类库", "二类库")):
            raise dp.ProviderProtocolError("invalid benchmark")
    else:
        if not all(row[k] for k in ("company", "fund_name", "report_date", "status")):
            raise dp.ProviderProtocolError("incomplete filing")
        row["date_conflict"] = bool(row["status_date"] and row["status_date"] < row["report_date"])
    return row


def _read(client, ep, params, offset):
    contract = REFERENCE_FIELDS[ep]
    fields, records, proof = client._fetch_bounded_dataset(
        ep, {**params, "limit": _PAGE[ep], "offset": offset}, contract, _PAGE[ep])
    if len(fields) != len(contract) or set(fields) != set(contract):
        raise dp.ProviderProtocolError("unexpected fund reference fields")
    try:
        rows = [_record(ep, dict(zip(fields, record, strict=True))) for record in records]
    except (OverflowError, ValueError) as error:
        raise dp.ProviderProtocolError("invalid fund reference row") from error
    return rows, proof


def _catalog(client, ep):
    params = {"list_status": "L"} if ep == "etf_basic" else {}
    result, proofs = {}, []
    for _ in range(100):
        batch, proof = _read(client, ep, params, len(result))
        proofs.append(proof)
        if not batch:
            if not result:
                raise dp.ProviderProtocolError("empty fund reference catalogue")
            return [result[k] for k in sorted(result)], proofs
        for row in batch:
            if row["ts_code"] in result:
                raise dp.ProviderProtocolError("duplicate fund reference or overlapping page")
            result[row["ts_code"]] = row
    raise dp.ProviderProtocolError("incomplete fund reference catalogue")


def _filings(client, first, last):
    # Tushare can reorder events tied on report_date between pages. Split the
    # reporting interval instead of merging offsets and silently dropping rows.
    params = dict(start_date=first.strftime("%Y%m%d"), end_date=last.strftime("%Y%m%d"))
    ep = "csrc_fund_new"
    batch, proof = _read(client, ep, params, 0)
    if any(not params["start_date"] <= r["report_date"] <= params["end_date"] for r in batch):
        raise dp.ProviderProtocolError("filing outside reporting interval")
    if batch:
        tail, _ = _read(client, ep, params, len(batch))
        if tail:
            if first == last:
                raise dp.ProviderProtocolError("ambiguous filing page within a day")
            middle = first + (last - first) // 2
            left, a = _filings(client, first, middle)
            right, b = _filings(client, middle + timedelta(days=1), last)
            if len(left) + len(right) < len(batch) + len(tail):
                raise dp.ProviderProtocolError("incomplete filing partitions")
            return left + right, a + b
    if len({tuple(row.values()) for row in batch}) != len(batch):
        raise dp.ProviderProtocolError("duplicate filing observation")
    return sorted(batch, key=lambda r: tuple(str(r[k]) for k in
                  ("report_date", "company", "fund_name", "status_date", *REFERENCE_FIELDS[ep]))), [proof]


def fetch_reference(provider, endpoint, start=None, end=None):
    """Current reference catalogues or filings by inclusive past reporting dates."""
    if not isinstance(endpoint, str) or endpoint not in REFERENCE_FIELDS:
        raise ValueError("unsupported fund reference")
    if endpoint == "csrc_fund_new":
        if not all(isinstance(d, str) and re.fullmatch("[0-9]{8}", d) for d in (start, end)):
            raise ValueError("expected two reporting dates")
        first, last = (datetime.strptime(d, "%Y%m%d").date() for d in (start, end))
        if first > last or last >= datetime.now(ZoneInfo("Asia/Shanghai")).date():
            raise ValueError("invalid reporting interval")
    elif start is not None or end is not None:
        raise ValueError("current catalogues have no historical cutoff")

    @dp._observe_access(endpoint)
    def verified(client):
        if endpoint == "csrc_fund_new":
            return _filings(client, first, last)
        return _catalog(client, endpoint)

    rows = verified(provider)[0]
    # The provider can ignore etflof as a request parameter. Filter verified
    # output only after checking pagination across the entire mixed universe.
    return [r for r in rows if r["etflof"] == "ETF"] if endpoint == "etf_basic" else rows
