"""Audited imports of PBOC financial statistics and NBS national economy releases.

Import the dated agency release itself. For NBS supply the four numeric columns
(month amount, month YoY, YTD amount, YTD YoY) as printed in 主要指标数据.
For PBOC supply the original HTML. Preserve the source link, publication time
and the digest of the reviewed agency HTML or selected NBS observations.
Append the result to the reviewed JSON manifest and re-pin the digest.
"""
from datetime import datetime
from hashlib import sha256
from html import unescape
import json
from math import isfinite
from pathlib import Path
import re

_PATH = Path(__file__).with_name("evidence") / "macro-cn-v1.json"
_PIN = "31587350093b73cd9a29715f6c45a6c75a7c028f240830b574f7ea355ee58d82"
_PBC = r"https://www\.pbc\.gov\.cn/diaochatongjisi/116219/116225/[a-z0-9]+/index\.html"
_NBS = r"https://www\.stats\.gov\.cn/(?:sj/(?:zxfb|zxfbhjd|xwfbh/fbhwd)|xxgk/sjfb/zxfb2020|zwfwck/sjfb)/\d{6}/t\d{8}_\d+\.html"


def import_pbc(url, raw):
    if not re.fullmatch(_PBC, url):
        raise ValueError("unexpected central bank release")
    page = raw.decode()
    stamp = datetime.strptime(re.search('id="shijian">([0-9: -]+)', page)[1].strip(), "%Y-%m-%d %H:%M:%S")
    text = re.sub(r"\s+", "", unescape(re.sub("<[^>]+>", "", page)))
    match = re.search(r"([0-9]{4})年(\d+月|一季度|上半年|前三季度|)金融统计数据报告", text)
    which = match[2]
    month = int(which[:-1]) if which.endswith("月") else {"一季度": 3, "上半年": 6, "前三季度": 9, "": 12}[which]
    found = re.findall(r"(?:月末|[。；])人民币贷款余额([0-9.]+)万亿元，同比增长([0-9.]+)%", text)
    if len(found) != 1:
        raise ValueError("ambiguous CNY loan observation")
    return dict(month=f"{match[1]}{month:02}", published_at=stamp.isoformat()+"+08:00", source_url=url,
                html_sha256=sha256(raw).hexdigest(), loan_balance_trillion=float(found[0][0]),
                loan_balance_yoy_pct=float(found[0][1]))


def import_activity(url, published_at, month, values):
    if not re.fullmatch(_NBS, url) or published_at[:10].replace("-", "") not in url:
        raise ValueError("unexpected NBS release")
    if any(v is not None and (type(v) not in (float, int) or not isfinite(v)) for row in values for v in row):
        raise ValueError("invalid activity measurement")
    if len(values) != 6 or any(len(row) != 4 for row in values):
        raise ValueError("expected six observation rows")
    digest = sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()
    row = dict(month=month, published_at=published_at, source_url=url, observations_sha256=digest)
    for key, (amount, yoy, ytd, ytd_yoy) in zip(("industry", "investment", "retail", "trade", "exports", "imports"), values):
        if key != "investment":
            row[key + "_yoy_pct"] = yoy
        if key != "industry":
            if key != "investment":
                row[key + "_100m"] = amount
            row[key + "_ytd_100m"] = ytd
        row[key + "_ytd_yoy_pct"] = ytd_yoy
    if abs(row["trade_ytd_100m"] - row["exports_ytd_100m"] - row["imports_ytd_100m"]) > 1:
        raise ValueError("unreconciled trade total")
    return row


def releases(endpoint):
    raw = _PATH.read_bytes()
    if sha256(raw).hexdigest() != _PIN:
        raise ValueError("unverified official macro release")
    observations = json.loads(raw)[endpoint]
    for row in observations:
        if (not re.fullmatch(_PBC if endpoint == "pbc_credit" else _NBS, row["source_url"])
                or not (row["published_at"].endswith("+08:00") or endpoint == "nbs_activity" and len(row["published_at"]) == 10)
                or datetime.fromisoformat(row["published_at"]).strftime("%Y%m") <= row["month"]):
            raise ValueError("invalid release date or source")
    return observations
