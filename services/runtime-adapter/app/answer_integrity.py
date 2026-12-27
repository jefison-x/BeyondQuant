"""Final root-answer safeguards. Keep only typed, per-turn receipt metadata."""
from dataclasses import dataclass
from datetime import datetime
import re

_NAMES = {"cashflow": "现金流量表", "income": "利润表", "balancesheet": "资产负债表",
          "fina_indicator": "财务指标", "forecast": "业绩预告", "express": "业绩快报",
          "disclosure_date": "披露日程", "fina_mainbz": "主营构成", "fina_audit": "审计意见"}
FINANCIAL_ENDPOINTS = frozenset(_NAMES)
_BAD = re.compile(r"[\ufffd\ud800-\udfff]")
_SENTENCES = re.compile(r"[^。！？；\n]+[。！？；]?|[。！？；\n]")
_REPORT = re.compile(r"利润表|损益表|资产负债表|现金流(?:量)?表|财务指标|报表|财务表|财报|业绩预告|业绩快报|披露日程|主营构成|审计意见|[两三]张?表|三大表")
_SHARED = re.compile(r"其他|其它|其余|另外|另两|三大|三张|三表|各表|两张?表|多表|所有|全部报表")
_COVERAGE = re.compile(r"覆盖|完整|齐全|缺口|缺失|齐备|已补齐|已同步|到齐|无遗漏|都有数据|均有数据|"
                       r"同一组报告期|报告期(?:数|范围)?(?:也|均|完全)?(?:相同|一致|对齐|一样)|"
                       r"(?:均有|均为|都是|共|有|返回|取得|含|已查到)(?:相同的?)?\s*[0-9]+\s*个?\s*(?:报告)?期")
_LIMITATION = re.compile(r"无法|未核|尚未|未查|没查|未取|不能|不代表|不意味|不等于|不确定|不清楚|"
                         r"不足以|不应|不完整|待核|无法推断|并未|还需|需要另|是否|[？?]")
_DATE = re.compile(r"(?<![0-9])([0-9]{4})[-年/]?([0-9]{2})[-月/]?([0-9]{2})日?(?![0-9])")
_DIGEST = re.compile(r"(?<![a-f0-9])(?:[a-f0-9]{48,80}|(?=[a-f0-9….]{0,67}[a-f])[a-f0-9]{6,32}(?:…+|\.{3})[a-f0-9]{4,32})(?![a-f0-9])", re.I)
_NOTICE = "部分文字受损，相关内容已省略，请勿据此推断原意。"


@dataclass(frozen=True)
class Report:
    symbol: str
    endpoint: str
    start: str
    end: str
    version: str
    count: int
    missing: int | None
    segments: int

    def line(self):
        gap = "完整性未核验" if self.missing is None else f"缺 {self.missing} 期"
        return (f"- {self.symbol} {_NAMES[self.endpoint]}（{self.start} 至 {self.end}）"
                f"实际返回 {self.count} 期，{gap}，分 {self.segments} 段。"
                f"版本 {self.version[:12]}…{self.version[-6:]}。")


def report_receipt(result):
    if not isinstance(result, dict) or (result.get("service"), result.get("status"), result.get("state")) != (
            "beyondquant-mcp", "ok", "ready"):
        return None
    endpoint, symbol, version = (result.get(k) for k in ("endpoint", "symbol", "data_version"))
    if (not isinstance(endpoint, str) or endpoint not in _NAMES or not isinstance(symbol, str)
            or not re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|BJ)", symbol)
            or not isinstance(version, str) or not re.fullmatch("[a-f0-9]{64}", version)):
        return None
    dates = []
    for key in ("start_date", "end_date"):
        raw = result.get(key)
        if not isinstance(raw, str) or not re.fullmatch("[0-9]{8}", raw):
            return None
        try:
            dates.append(datetime.strptime(raw, "%Y%m%d").date().isoformat())
        except ValueError:
            return None
    check = result.get("integrity")
    if not isinstance(check, dict) or dates[0] > dates[1]:
        return None
    count, segments = result.get("total_rows"), check.get("segment_count")
    if (type(count) is not int or not 0 < count <= 40000 or type(segments) is not int
            or not 0 < segments <= 40000 or type(check.get("observed_count")) is not int or check["observed_count"] != count):
        return None
    missing, expected = check.get("missing_count"), check.get("expected_count")
    if (type(missing) is not int or missing < 0 or expected != count + missing
            or check.get("status") != ("partial" if missing else "complete")):
        missing = None
    return Report(symbol, endpoint, *dates, version, count, missing, segments)


def _unsupported(sentence, reports, financial_read):
    table_status = "|" in sentence and re.search(r"\b(?:complete|partial|observed_only)\b", sentence)
    if not _REPORT.search(sentence) or not (_COVERAGE.search(sentence) or table_status):
        return False
    # A limitation on one report cannot excuse a positive claim on another.
    clauses = re.split(r"[，,]|但是|然而|不过", sentence)
    if _LIMITATION.search(sentence) and not any(
        _REPORT.search(part) and _COVERAGE.search(part) and not _LIMITATION.search(part)
        and re.search(r"也|均|都|无缺口|已覆盖|齐全", part) for part in clauses
    ):
        return False
    names = {ep for ep, label in _NAMES.items() if label in sentence}
    if not financial_read:
        # Preserve general descriptions of capabilities and historical summaries.
        if re.search(r"支持|可以查|可以核|可查询|可申请|可检查|如何|怎么", sentence):
            return False
        return bool(_SHARED.search(sentence) or len(names) > 1
                    or re.search(r"也无缺口|也完整|也齐全|本轮已覆盖", sentence))
    if _SHARED.search(sentence):
        return True
    relevant = [r for r in reports if r.endpoint in names]
    if len(names) != 1 or len(relevant) != 1 or relevant[0].missing != 0:
        return True
    receipt = relevant[0]
    symbols = set(re.findall(r"(?<![0-9])[0-9]{6}(?:\.(?:SH|SZ|BJ))?(?![0-9])", sentence))
    dates = ["-".join(m.groups()) for m in _DATE.finditer(sentence)]
    counts = re.findall(r"(?:共|均有|有|覆盖|返回|取得|含)\s*([0-9]{1,8})\s*个?(?:报告)?期", sentence)
    return (not symbols.issubset({receipt.symbol, receipt.symbol[:6]})
            or any(int(n) != receipt.count for n in counts)
            or len(dates) >= 2 and dates[:2] != [receipt.start, receipt.end])


def _blocks(text):
    """Do not return broken fenced code as if it were a runnable program."""
    fence = None
    lines = []
    source = text.splitlines(keepends=True)
    for index, line in enumerate(source):
        stripped = line.lstrip()
        if fence:
            lines.append(line)
            if stripped.startswith(fence) and not stripped[len(fence):].strip():
                yield True, "".join(lines)
                lines, fence = [], None
        elif stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
            lines.append(line)
        elif ("|" in line and index + 1 < len(source)
              and re.fullmatch(r"\s*\|?(?:\s*:?-+:?\s*\|)+\s*:?-*:?[ \t]*", source[index + 1].strip())):
            # Column names such as "报表 | 完整性 | 缺口" are not assertions.
            yield True, line
        else:
            for match in _SENTENCES.finditer(line):
                yield False, match.group()
    if lines:
        yield True, "".join(lines)


def checked_answer(text, reports, *, financial_read=False):
    """Never guess a missing negation or silently join two damaged numbers."""
    if not financial_read and not _BAD.search(text) and not _REPORT.search(text):
        return text
    parts = []
    line = []
    changed = False

    def flush():
        value = "".join(line)
        if changed:
            for marker in ("**", "__"):
                if value.count(marker) % 2:
                    start = value.rfind(marker)
                    value = value[:start] + value[start + len(marker):]
        parts.append(value)
        line.clear()

    withheld = False
    for code, piece in _blocks(text):
        if code or piece == "\n":
            flush()
            changed = False
            parts.append(_NOTICE + "\n" if _BAD.search(piece) else piece)
        elif _BAD.search(piece):
            line.append(_NOTICE)
            changed = True
        elif _unsupported(piece, reports, financial_read):
            withheld = changed = True
        else:
            line.append(piece)
    flush()
    body = "".join(parts)
    if reports:
        # The model can transpose even one digit. Render identifiers from receipts only.
        body = _DIGEST.sub("（版本见下方核验范围）", body)
        scope = "\n".join(r.line() for r in reports)
        body = body.rstrip() + "\n\n**本轮报表核验范围**\n\n" + scope + "\n\n未列出的报表或区间本轮未核验。"
    elif withheld:
        body = body.rstrip() + "\n\n本轮未取得可核验的报表覆盖记录。"
    return body.lstrip() if withheld else body
