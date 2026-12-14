# Data Center v1 Contract（daily-bar compatibility subset）

Phase 39 通过 browser-facing Product API 实现 Accepted ADR-0019 Tushare boundary。Browser 永不直接调用 Backend、PostgreSQL 或 Tushare。

Phase 53 按 ADR-0026 将 Product projection 扩展为 `data-center.v2`。下述原始 daily-bar semantics 保持兼容；security master、catalogue selection、response bounds 和真实 incremental behavior 以 [`security-master-v1.md`](security-master-v1.md) 为准。

Phase 54 按 ADR-0027 扩展为 `data-center.v3`，加入 `market-sync-automation.v1` member，同时保留所有 v1/v2 manual operations。

Phase 82 在 `data-center.v3` 中增加 additive `data_tasks` member。每项为
`data-task.v1` 安全投影，包含稳定任务/引用 identity、kind、purpose、status、stage、
`progress.completed/total/percent/unit`、rows、safe error 与时间戳。它只聚合既有同步、
按需准备、股票目录和 ML 训练状态，不是新的任务状态机；进度必须来自持久工作单元，
不得使用前端计时或模拟百分比。只要仍有缺失工作单元，百分比不得四舍五入为 100。

Phase 61 按 ADR-0034 增加面向具体任务的 `data-readiness-product.v1` 投影，并将 Agent daily research 固定为持久化 BYQ 数据读取。全库 coverage 只说明观察到的覆盖，不能替代任务 readiness。

## Source configuration

- 唯一 provider key 是 `tushare`；不接受 browser 提供的 URL 或 provider name。
- System credential 仅 admin 可用、write-only，由共享 ADR-0019 store 加密，使用 optimistic version，读取时 masked，并可审计。
- Product workflow 只允许一个 non-revoked Tushare system credential。若 storage 中存在多个 active credentials，runtime resolution fail closed，不隐式选择。
- Active database credential 优先于显式 `TUSHARE_TOKEN` bootstrap fallback。Secret/envelope fields 永不进入 Product response、sync row、audit detail、error 或 WorkflowTrace。

## Connection test

Test 接受一个 canonical A-share symbol 和一个 `YYYYMMDD` trade date，通过 Backend-owned Tushare adapter 执行 BYQ `DailyRequest`。Response 只含 provider/endpoint、credential source metadata、row count、有界 latency 和 check time。空的成功 provider result 也是有效连接；authorization/transport failures 使用稳定且不含 secret 的 errors。

## Sync jobs

- Legacy explicit request 包含 1–500 个唯一 canonical symbols。Catalogue 和 Stock Pool orchestration 最多冻结 6,000 symbols。每个 request 包含 `range` 或 `incremental` mode、最多 366 个自然日的闭区间，以及 idempotency key。
- Jobs 持久化为 `queued → running → completed|partial|failed`；刷新页面后仍可读取 progress 和 per-symbol normalized results。
- Provider rows 必须匹配 requested symbol，具有唯一 symbol/date keys、完整 OHLC values 和有效 high/low relationships，之后方可 import。
- Import 使用 `MarketDataStore` 与 `KEEP_NEW`；refresh 不以 last-write-wins 覆盖现有 authoritative BYQ row。Trusted Data Worker repair 只可用已验证 Tushare row 替换同主键的 non-authoritative/test source；Tushare-to-Tushare 仍不得静默覆盖。
- Tushare daily units 显式记录为 unadjusted stock bars、`lots` 和 `thousand_cny`，并带 BYQ request provenance。

## Coverage audit

Coverage 审计已持久化 observations：total rows/symbols/date bounds、provider/asset groups、per-symbol bounds、non-Tushare source issues 和 OHLC relationship issues。它设置 `completeness_claimed=false`；没有完整 trading-calendar/lifecycle proof 时，不把 date span 表述为完整历史覆盖。

## Market data capabilities

`GET /api/product/data-center/capabilities` returns `market-data-capabilities.v1`
for authenticated callers. It lists the enabled research datasets, their
query modes, fields, units and approved strategy uses. Observed coverage is the
first and last persisted trade date or announcement date. Index observations
are listed separately for the supported symbols. An empty window list
means that the data centre has no observed dates for that dataset.

Date bounds do not establish uninterrupted coverage, field availability or
current provider entitlement. The response sets `coverage_completeness_claimed`
and `provider_access_checked` to false. The catalogue uses a read-only database
snapshot. It creates no jobs and performs no provider calls.

Product MCP `byq_market_data_capabilities` reads this same Backend catalogue
for the authenticated Agent context. It is discovery only; individual reads and
preparation requests retain their own scope, authorization and version checks.
Only index entries with `preparation_scope` currently support capability-based
conversation preparation; other catalogue entries remain discoverable but are
not thereby authorized for self-service preparation.

Each dataset also has a stable `capability_id` (equal to its existing `id`),
`asset_type`, and separate `availability` facts. Provider access remains
`unknown` with no check time until a credential-scoped probe is recorded.
Persisted coverage reports only whether date bounds were observed in the current
read-only database snapshot, with a UTC `checked_at`; it never claims all dates
or fields inside those bounds are present. Generic preparation reports whether
an Accepted bounded scope is registered, not whether a particular request is
ready or authorized. Backtest eligibility remains
`requires_approved_strategy`; the catalogue does not approve a strategy or
freeze an input version. These facts do not change the existing read and demand
authorization checks.

The two index datasets supply `research_contract` for the existing read
tool. Date bounds are inclusive and coverage is checked against trading
sessions. The first page defaults to 20 rows and each page allows up to 200,
with an offset of at most 7,500. Positive offsets require the SHA-256
`data_version` returned for the same symbols, dates, and requested fields.
A mismatch returns `version_changed`.

Unsealed broad-index history reads and SW2021 comparison or breadth reads
apply the same publication cutoff in Asia/Shanghai time. A range ending today
waits until the later of 18:30 and the configured synchronization time, even
if rows are already stored. Future end dates are also unpublished. A
`not_published` response includes the requested dates and no data version.
In the SSE session context, `current_session.state` describes the trading
calendar date. `current_session.pre_open` describes the period before the
scheduled 09:15 opening auction on a verified trading date. An unverified
calendar returns null for `pre_open`. Sealed continuations keep their verified,
version-bound input. Index valuation preparation and unsealed valuation reads
may also proceed on a calendar-verified non-trading date. Publication checks
control when BYQ may proceed. Provider publication and complete data coverage
are verified separately.

## SW2021 and broad-index preparation

Under [ADR-0123](../architecture/adr/ADR-0123-sw2021-and-csi1000-read-only-research.md),
an administrator may submit `scope_kind=sw2021_comparison` and inclusive
`start_date` / `end_date` to the existing
`POST /api/product/data-center/research-preparations` route. The physical
request is limited to 60 calendar days and at most 20 verified open sessions.
The same preparation receipt and retry routes apply.

The Data Worker verifies the SSE calendar and publication window before
fetching industry bars. It prepares the SW2021 level-one catalogue and four
industry fields alongside canonical close data for CSI 300, CSI 500 and CSI
1000. Completion requires verified coverage on the same open dates across
the industry catalogue and all three benchmarks. A partial snapshot remains
available by its original stored version for inspection. An administrator
preparation receipt does not grant any new conversation or backtest permission.

The catalogue publishes `sw2021_comparison` for the ordinary foreground
research coordinator. Its read-only MCP tool `byq_market_industry_comparison`
accepts inclusive dates, one or more of `close`, `amount_ten_thousand_cny`,
`pe`, and `pb`, and an optional `data_version`. Business reads require the
exact active conversation ingress. They do not call Tushare.

The response aligns selected industry fields and CSI 300/500/1000 closes
to the same SSE sessions, with the first session as the common base. Only
complete coverage yields a version. The version includes the exact dates and
field set in canonical order. Changing the projection, including adding turnover
(`amount_ten_thousand_cny`), requires a fresh unpinned read and the version
returned for that projection. A pinned read returns missing evidence without
substitute rows if coverage is lost, or `version_changed` if a different
complete version is available.

Under ADR-0124 an administrator may use the same preparation route with
`scope_kind=sw2021_breadth`. The ordinary foreground tool accepts
`mode=breadth` in place of `fields`. The prepared range requires two to
20 verified trading sessions. Aggregate results use a fixed base-date
membership and adjusted endpoint returns, with explicit participant
and exclusion counts. An empty historical partition is reported as partial
membership coverage. Statistics for that industry describe evidenced members. A single `industry_code` returns a versioned page
of base members. Returns and the up ratio are fractions. Industry benchmark
price returns remain part of the comparison projection. ADR-0127 allows
ordinary research to prepare these registered projections through Product MCP
and continue in the original conversation with a pinned data version. Both
remain research-only.

## Fund and ETF research

[ADR-0125](../architecture/adr/ADR-0125-bounded-fund-etf-research.md) registers
`fund_nav_research` for 015915.OF A shares and `etf_price_share_research`
for 512480.SH with the CSI 300 as a broad-index comparator. The existing
administrator preparation endpoint accepts the scope kind and inclusive
start/end dates. Windows are bounded to 60 calendar days and 40 verified
open sessions. Only completed historical dates are prepared.

The ordinary foreground MCP tool `byq_market_fund_research` reads an
already prepared snapshot. NAV requests include an explicit end-of-day
`as_of_date`. Each NAV row retains its valuation and announcement dates.
The `visibility_note` explains that announcement dates establish neither
market-close availability nor the original unrevised value.
Only announced values can enter the selected unit NAV or adjusted NAV
series. Return and maximum drawdown describe that basis and window.
ETF requests compare unadjusted closing prices and benchmark points on
the same trading dates and report share changes in ten thousand shares.
Share changes give no currency flow measure. Missing or unpublished
observations do not establish complete coverage. Exact versions bind
the selected scope and visibility. Under ADR-0127 ordinary research sessions can submit a verified gap
through `byq_data_demand_create`. The Worker prepares the data and the original
conversation resumes with the bound version. Backtest eligibility requires
separate qualification.

[ADR-0126](../architecture/adr/ADR-0126-fund-disclosure-and-corporate-action-evidence.md)
adds three exact-window administrator preparation scopes to the same MCP
tool. Each has a separately versioned snapshot.

| Scope | Inclusive request window | Read cutoff |
| --- | --- | --- |
| `fund_holdings_research` | `2024-12-31` to `2024-12-31` (512480.SH report period) | Required end-of-day `as_of_date` |
| `fund_dividend_research` | `2026-01-16` to `2026-01-16` (510880.SH announcement date) | Required end-of-day `as_of_date` |
| `etf_split_research` | `2026-06-29` to `2026-07-08` (512480.SH trading window) | Completed historical observations |

Holdings use the approved quarterly disclosure and fund-asset-net-value
denominator. Positions from the later annual report remain outside that
snapshot. Dividend results keep announcement, record, ex-dividend and
payment dates distinct. The split scope separates unadjusted closes,
split-adjusted price comparisons and raw share counts. Disclosure rows
become visible only from their announcement date under the declared
end-of-day convention. ADR-0127 permits ordinary signed research sessions
to prepare these three exact samples and continue with a pinned version.

## Task readiness

`POST /api/product/data-center/readiness` 接受 1–20 个 canonical A-share symbols、闭区间日期和 `research|backtest` 使用场景。Gateway 只转发当前可信 browser principal/workspace；Backend 绑定最新 immutable Security Master snapshot，复用 lifecycle-aware requirement/assessment，并返回：

- `usable|limited|unavailable` 结论、股票和日期范围；
- required sessions、ready/missing item counts 和 calendar completeness；
- 面向用户的缺失数据标签、有界至 50 条的问题和补齐建议；
- `checked_against=persisted_byq`，明确不代表刚刚调用了 Provider。

请求是只读且不会隐式同步。非法代码/日期、超过 20 个股票、未知字段或缺少可信 principal 均 fail closed。UI 在不可用时引导有权限的管理员进入既有同步流程，不把一个泛化 `success` 当成数据完整证明。

## Agent daily research

MCP `byq_market_daily` 调用 Backend `POST /v1/data/research/daily`，只读取 `market_daily_bars` 中 `data_source=tushare` 的持久化记录。返回实际 coverage、cutoff、缺失说明和 `live_provider_called=false`。Agent 读取不得触发 Tushare；旧 `GET /v1/data/daily` 仅保留为非 Agent 兼容接口。

## Daily automation

- Configuration 仅 admin 可用、versioned 且 idempotent：`enabled`、`HH:MM` schedule、固定 `Asia/Shanghai` timezone、1–30 catch-up calendar days，以及可选 atomic security-master refresh。
- Browser 只创建 Product API configuration 或 run-now commands；trusted `data-worker` 刷新 calendar 并执行 provider requests。
- 每个 open session 最多一个 durable job。Jobs leased 后经 `queued → running → completed|failed` 转换，最多四次 attempts，并有 bounded backoff/recovery。
- 每个 session 使用一个 exact-date、unscoped `daily` request，以 `KEEP_NEW` 导入完整 normalized response；`pre_close` 与 raw unadjusted OHLCV/amount 一同保留。
- 缺失仅限 adjustment/corporate-action evidence 时，repair 只调用对应 exact-date supplement contracts，不重新下载已验证 daily bars。Repair 必须等待重新评估或其 session 子任务终态；enqueue 本身不能产生 `completed`。
- `provider_snapshot_complete` 表示一个非空 exact-date provider snapshot 通过 normalization 且完整导入；不表示每个 catalogue member 都交易，也不取代 Phase 55 的 lifecycle-aware readiness assessment。
- Public status 包含 worker heartbeat/health、latest calendar open date、latest complete session、next configured run 和有界 recent job/command projections；不暴露 credential 或 raw provider envelope。
