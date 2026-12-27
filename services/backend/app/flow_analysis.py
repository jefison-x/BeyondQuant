"""ADR-0151: bounded descriptive statistics over a single, already pinned series.

No raw narratives or holder identifiers reach these tables. Flow summaries use
all valid observations; balances use actual endpoints and are never summed.
"""
from datetime import datetime
from decimal import Decimal
from itertools import groupby

from .quant_metrics import decimal, display, growth

_MULTI = frozenset({"block_trade", "top_list", "top_inst", "top10_holders", "stk_holdernumber",
                    "stk_holdertrade", "repurchase", "pledge_detail", "share_float"})
_DAILY = frozenset({"moneyflow", "margin", "margin_detail", "moneyflow_hsgt", "hk_hold", "pledge_stat"})
_LIMIT = 12


def _number(row, field):
    return decimal(row.get(field))


def _diff(a, b):
    return a - b if a is not None and b is not None else None


def _sum(values):
    return sum(values, Decimal(0)) if values and None not in values else None


def _ratio(a, b):
    return a / b if a is not None and b is not None and b > 0 else None


def _date(value):
    if not isinstance(value, str) or len(value) != 8 or not value.isascii() or not value.isdigit():
        raise ValueError("invalid flow date")
    datetime.strptime(value, "%Y%m%d")
    return value


def _table(title, headers, rows):
    return dict(title=title, headers=headers.split(), rows=[
        [display(v) if isinstance(v, Decimal) else v for v in line] for line in rows[-_LIMIT:]])


def _series(rows, *fields):
    return [[r["date"], *(_number(r, k) for k in fields)] for r in rows]


def _flow(label, points):
    valid = [(d, x) for d, x in points if x is not None]
    if not valid:
        return [label, 0, len(points)] + [None] * 7
    total = sum(x for _, x in valid)
    return [label, len(valid), len(points) - len(valid), total, total / len(valid),
            sum(x > 0 for _, x in valid), *min(valid, key=lambda p: p[1]), *max(valid, key=lambda p: p[1])]


def _flows(title, series):
    return _table(title, "项目 有效 缺值 观测合计 均值 正值数 最低日 最低 最高日 最高",
                  [_flow(label, points) for label, points in series])


def _balances(title, lines, labels):
    stats = []
    for i, label in enumerate(labels, 1):
        valid = [row[i] for row in lines if row[i] is not None]
        first, last = lines[0][i], lines[-1][i]
        change = _diff(last, first) if len(lines) > 1 else None
        stats.append([label, len(valid), len(lines) - len(valid), first, last, change,
                      lines[0][0], lines[-1][0], min(valid, default=None), max(valid, default=None)])
    return _table(title, "项目 有效 缺值 首值 末值 末减首 首日 末日 最低 最高", stats)


def _moneyflow(rows, notes):
    notes.append("大额净流入为大单和特大单买减卖之和，不证明机构身份。供应商整体净流入与四档成交差是独立口径，不得相加还原或归因。")
    lines = []
    for row in rows:
        parts = [_diff(_number(row, f"buy_{size}_amount"), _number(row, f"sell_{size}_amount"))
                 for size in ("sm", "md", "lg", "elg")]
        lines.append([row["date"], _number(row, "net_mf_amount"), *parts, _sum(parts[2:])])
    labels = ("供应商整体", "小单", "中单", "大单", "特大单", "大单及特大单")
    stats = [(labels[i-1], [(line[0], line[i]) for line in lines]) for i in (1, 6, 2, 3, 4, 5)]
    result = [_flows("净流入统计（万元，按有效观测）", stats),
              _table("最近资金净流入（万元）", "交易日 整体 小单 中单 大单 特大单 大单及特大单", lines)]
    # Standardise within the supplied population only. No future projection.
    peaks = []
    for label, points in stats[:2]:
        valid = [(d, x) for d, x in points if x is not None]
        if len(valid) < 3:
            continue
        mean = sum(x for _, x in valid) / len(valid)
        sd = (sum((x - mean)**2 for _, x in valid) / len(valid)).sqrt()
        if sd:
            d, value = max(valid, key=lambda p: abs(p[1] - mean))
            peaks.append([label, len(valid), d, value, mean, sd, (value - mean) / sd,
                          sum(abs(x - mean) >= 2*sd for _, x in valid)])
    if peaks:
        result.append(_table("净流入偏离（万元，样本内描述，非交易信号）",
                             "项目 有效 最大偏离日 当日值 均值 总体标准差 标准分 绝对偏离达两倍标准差天数", peaks))
    if lines[0][0][:4] != lines[-1][0][:4]:
        years = []
        for _, group in groupby(lines, key=lambda line: line[0][:4]):
            period = list(group)
            net = [p[1] for p in period if p[1] is not None]
            large = [p[-1] for p in period if p[-1] is not None]
            years.append([period[0][0], period[-1][0], len(period), len(net), _sum(net), len(large), _sum(large)])
        result.append(_table("最近年度内有效观测合计（万元，不证明整年）",
                             "首日 末日 实得日数 整体有效 整体净流入 大额有效 大单及特大单净流入", years))
    return result


def _margin(ep, rows, notes):
    notes.append("余额变化按首末观测，融资净买入按当日买入减偿还，不能用余额变化替代。")
    lines = _series(rows, "rzye", "rqye", "rzrqye", "rzmre", "rzche")
    for line in lines:
        line.extend([_diff(line[4], line[5]), _ratio(line[1], line[3])])
        if line[-1] is not None:
            line[-1] *= 100
    result = [_balances("两融余额（元）", lines, ["融资", "融券", "两融合计"]),
            _flows("融资发生额（元）", [(label, [(p[0], p[i]) for p in lines])
                                     for i, label in [(6, "融资净买入"), (4, "融资买入"), (5, "融资偿还")]]),
            _table("最近两融（金额为元）", "交易日 融资余额 融券余额 两融余额 融资买入 融资偿还 融资净买入 融资余额占比（%）", lines)]

    if ep == "margin_detail":
        volumes = _series(rows, "rqyl", "rqmcl", "rqchl")
        if any(v is not None for line in volumes for v in line[1:]):
            for line in volumes:
                line.append(_diff(line[2], line[3]))
            result.extend([_flows("个股融券发生量（股）",
                                  [(label, [(p[0], p[i]) for p in volumes])
                                   for i, label in [(2, "卖出量"), (3, "偿还量"), (4, "卖出减偿还")]]),
                           _table("个股近期融券（股）", "交易日 余量 卖出 偿还 卖出减偿还", volumes)])
    return result


def _connect(rows, notes):
    notes.append("沪深港通字段按披露机制分段。自20240819起不得将成交额解释为净流入，不合计南北向。")
    tables = []
    for post, group in groupby(rows, lambda r: r["date"] >= "20240819"):
        lines = _series(group, "north_money", "south_money")
        label = "披露调整后原值，不作净流入" if post else "披露调整前净流入"
        tables.extend([_flows(label + "（百万元）", [(name, [(p[0], p[i]) for p in lines])
                                                   for i, name in [(1, "北向"), (2, "南向")]]),
                       _table(label + "（百万元）最近观测", "交易日 北向 南向", lines)])
    return tables


def _block(rows, notes):
    notes.append("均价按成交金额除以成交量，仅当量额齐全且总量为正时计算。无对应收盘价不推断折溢价。")

    def totals(group):
        vol = _sum([_number(r, "vol") for r in group])
        amount = _sum([_number(r, "amount") for r in group])
        return [len(group), vol, amount, _ratio(amount, vol)]

    days = [[d, *totals(list(group))] for d, group in groupby(rows, key=lambda r: r["date"])]
    title = "记录数 成交量（万股） 成交额（万元） 均价（元）"
    return [_table("大宗交易区间汇总", "观测日数 " + title, [[len(days), *totals(rows)]]),
            _table("最近大宗交易", "交易日 " + title, days)]


def _leaders(ep, rows, notes):
    notes.append("龙虎榜可能跨日、跨原因或买卖榜重叠，逐行列示不累计。机构专用席位不代表所有机构。")
    seat = ep == "top_inst"
    keys = ("buy", "sell", "net_buy") if seat else ("l_buy", "l_sell", "net_amount")
    lines = _series(rows, *keys)
    for line, r in zip(lines, rows, strict=True):
        if seat:
            line.append({True: "机构专用", False: "其他席位"}.get(r.get("is_institution")))
        else:
            line.append(_number(r, "net_rate"))
    summary = []
    groups = [("全部记录", lines)]
    if seat:
        groups.append(("机构专用", [p for p in lines if p[-1] == "机构专用"]))
    for label, group in groups:
        valid = [p for p in group if p[3] is not None]
        peak = max(valid, key=lambda p: abs(p[3]), default=[None] * 4)
        summary.append([label, len(group), len({p[0] for p in group}), len(valid), peak[0], peak[3]])
    return [_table("龙虎榜记录极值，不累计", "项目 记录数 上榜日数 净额有效数 绝对净额最大日 对应净额（元）", summary),
            _table("最近龙虎榜席位（元）" if seat else "最近龙虎榜（元）",
                   "交易日 买入 卖出 净买入 " + ("类型" if seat else "净买入占比（%）"), lines)]


def _holders(ep, rows, notes):
    notes.append("每个截止日独立选最新公告。不能按本次持有数量推断期间买卖、资金流向或历史可见性。")
    ten = ep == "top10_holders"
    lines = []
    for d, group in groupby(rows, key=lambda r: r["date"]):
        group = list(group)
        ann = max((_date(r["ann_date"]) for r in group if r.get("ann_date")), default=None)
        current = [r for r in group if r.get("ann_date") == ann]
        if not ten:
            count = _number(current[0], "holder_num") if ann and len(current) == 1 else None
            previous = lines[-1][1] if lines else None
            lines.append([d, count, ann, _diff(count, previous), growth(previous, count)])
            continue
        ids = {r.get("holder_id") for r in current}
        shares = [_number(r, "hold_ratio") for r in current]
        total = _sum(shares)
        if (ann and len(current) == len(ids) == 10 and all(ids) and total is not None
                and total <= 100 and min(shares) >= 0):
            shares.sort(reverse=True)
            concentrations = [shares[0], sum(shares[:3]), sum(shares[:5]), total]
        else:
            concentrations = [None] * 4
        change = _diff(concentrations[-1], lines[-1][4]) if lines else None
        lines.append([d, *concentrations, ann, len(current), change])
    if ten:
        notes.append("仅同一公告十个不同股东且持股比例有效才计算集中度。排名按持股比例降序，不能证明一致行动关系。")
        return [_balances("股东集中度（%，变化为百分点）", lines, ["第一", "前三", "前五", "前十"]),
                _table("最近十大股东集中度（%）", "截止日 第一 前三 前五 前十 公告日 记录数 前十较前期（百分点）", lines)]
    return [_balances("股东户数变化", lines, ["户数"]),
            _table("最近股东户数", "截止日 户数 公告日 较前期变化（户） 较前期变化（%）", lines)]


def _holders_trade(rows, notes):
    notes.append("按公告口径区分增减持，变动数量取绝对值并由方向确定符号，不等于二级市场成交。")
    lines = []
    for r in rows:
        direction = r.get("in_de")
        qty = _number(r, "change_vol")
        if qty is not None:
            qty = abs(qty)
        signed = None if qty is None else {"IN": qty, "DE": -qty}.get(direction)
        lines.append([r["date"], {"IN": "增持", "DE": "减持"}.get(direction), qty, signed,
                      _number(r, "change_ratio")])
    return [_flows("增减持公告变动（股，减持记负）",
                   [("公告净变动", [(p[0], p[3]) for p in lines]),
                    *((label, [(p[0], p[2]) for p in lines if p[1] == label]) for label in ("增持", "减持"))]),
            _table("最近增减持公告", "公告日 类型 数量（股） 净变动（股） 占流通比例（%）", lines)]


def _event_summary(lines, field, title, unit):
    # Extreme of one record is meaningful even for overlapping notices.
    valid = [p for p in lines if p[field] is not None]
    peak = max(valid, key=lambda p: p[field], default=None)
    return _table(title, "首日 末日 记录数 数量有效数 最大记录日 单条最大量（" + unit + "）",
                  [[lines[0][0], lines[-1][0], len(lines), len(valid),
                    peak[0] if peak else None, peak[field] if peak else None]])


def _event(ep, rows, notes):
    if ep == "repurchase":
        notes.append("回购预案不证明执行，进度快照可能重复覆盖同一计划，严禁累计。均价仅按已完成记录计算。")
        lines = []
        for r in rows:
            qty, amount = _number(r, "vol"), _number(r, "amount")
            stage = r.get("proc")
            if stage not in ("预案", "实施", "完成", "股东大会通过", "停止实施", "股东大会未通过", "终止"):
                stage = None
            lines.append([r["date"], stage, qty, amount, _ratio(amount, qty) if stage == "完成" else None])
        stages = sorted({line[1] for line in lines if line[1] is not None})
        stats = []
        for phase in stages:
            records = [p for p in lines if p[1] == phase]
            stats.append([phase, len(records), records[0][0], records[-1][0]])
        return ([_table("回购公告记录数（非计划数）", "类型 记录数 首日 末日", stats)] if stats else []) + [
                _table("最近回购公告（非累计，预案不代表执行）",
                       "公告日 类型 公告数量（股） 公告金额（元） 完成均价（元）", lines)]
    if ep == "pledge_detail":
        notes.append("按公告日观察。质押及解押记录可能重复涉及同一笔，不可累加为质押余额，状态不能回推历史。")
        lines = []
        for r in rows:
            status = {"0": "未解押", "1": "已解押"}.get(r.get("is_release"))
            lines.append([r["date"], _number(r, "pledge_amount"), status, _number(r, "p_total_ratio")])
        return [_event_summary(lines, 1, "质押公告记录（不累计）", "万股"),
                _table("最近质押公告（非余额）", "公告日 数量（万股） 类型 占股本比例（原值）", lines)]
    if ep == "share_float":
        notes.append("解禁非减持，同日多条可能重叠，按原记录展示，不能按比例直接推断卖出压力。")
        lines = _series(rows, "float_share", "float_ratio")
        return [_event_summary(lines, 1, "解禁记录（非累计）", "股"),
                _table("最近解禁（非卖出量）", "解禁日 解禁数量（股） 解禁占比（%）", lines)]
    raise ValueError("unsupported event")


def _analyze(ep, rows, notes):
    if ep == "moneyflow":
        return _moneyflow(rows, notes)
    if ep in ("margin", "margin_detail"):
        return _margin(ep, rows, notes)
    if ep == "moneyflow_hsgt":
        return _connect(rows, notes)
    if ep == "block_trade":
        return _block(rows, notes)
    if ep in ("top_list", "top_inst"):
        return _leaders(ep, rows, notes)
    if ep == "hk_hold":
        notes.append("持股快照可能稀疏，持股差额不等于净买入。")
        lines = _series(rows, "vol", "ratio")
        return [_balances("互联互通持股（占比变化为百分点）", lines, ["持股量（股）", "持股占比（%）"]),
                _table("最近互联互通持股", "交易日 持股量（股） 持股占比（%）", lines)]
    if ep in ("top10_holders", "stk_holdernumber"):
        return _holders(ep, rows, notes)
    if ep == "pledge_stat":
        notes.append("质押比例取自供应商，变化为百分点。不能据此判定平仓风险是否触发。")
        lines = _series(rows, "pledge_ratio", "pledge_count", "unrest_pledge", "rest_pledge", "total_share")
        return [_balances("质押快照（比例变化为百分点）", lines, ["质押比例（%）", "质押笔数"]),
                _table("最近质押快照（数量为万股）", "截至日 质押比例（%） 笔数 无限售质押 限售质押 总股本", lines)]
    if ep == "stk_holdertrade":
        return _holders_trade(rows, notes)
    return _event(ep, rows, notes)


def flow_analysis(ep, rows):
    """Calculate only on the pinned observations. Multi-row events remain distinct."""
    if ep not in _DAILY and ep not in _MULTI:
        raise ValueError("unsupported flow endpoint")
    rows = sorted(rows, key=lambda r: _date(r["date"]))
    if len({r.get("symbol") for r in rows}) > 1:
        raise ValueError("mixed flow symbols")
    days = {r["date"] for r in rows}
    if ep in _DAILY and len(days) != len(rows):
        raise ValueError("ambiguous daily observations")
    notes = ["统计只覆盖实际观测。缺值不补零，无记录不证明没有事件。各明细表至多展示最近十二条，极值并列取最早观测。"]
    tables = _analyze(ep, rows, notes) if rows else []
    return dict(count=len(rows), date_field="date", observed_days=len(days), notes=notes,
                financial_tables=tables, formula_version="flow.v1",
                earliest=rows[0]["date"] if rows else None, latest=rows[-1]["date"] if rows else None,
                truncated=len(rows) > _LIMIT)
