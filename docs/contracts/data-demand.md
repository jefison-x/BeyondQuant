# Agent data-demand contract

`data-demand.v1` is an owner/workspace/session-scoped facade over the existing
`market-data-requirement.v3`, repair request and per-session Data Worker jobs. It is not a
second synchronization engine or a provider API.

The first version accepts an immutable Stock Pool snapshot of at most 500 symbols, a date
range of at most five years, a closed declared-data requirement and one of `research`,
`backtest` or `machine_learning`. Backend resolves the frozen members and current Security
Master snapshot, partitions the request below the readiness matrix bound and idempotently
queues the existing repair flow. Only an administrator-owned personal workspace may create
a demand.

Status is derived from fresh readiness assessments and existing worker state:

- `queued` — the repair plan is durable and waiting for the Data Worker;
- `syncing` — at least one partition or trading session is in progress;
- `ready` — every partition satisfies the declared requirement;
- `partial` — processing terminated with some usable coverage and some missing data;
- `failed` — processing terminated without usable coverage.

Repair coordinator records may additionally remain internally
`waiting_for_sessions` while durable per-session jobs are queued or running. The public demand
continues to project this as `syncing`; a repair is `completed` only after a fresh readiness
assessment is `ready`. Session failures become bounded `partial|failed` diagnostics rather than
an enqueue-time success.

`byq_data_demand_create` and `byq_data_demand_get` are the MCP surface. Terminal notifications
are also projected through `byq_agent_context`, allowing Xiaoba to resume research on a later
turn without Backend injecting an unsolicited DSH prompt. MCP and DSH never receive provider
credentials, call Tushare directly, write market tables or redefine readiness rules.

The Data Center uses the existing Product API status projection to show recent demands. Browser
code does not call Backend, MCP, Data Worker or provider endpoints directly.

## Community migration classification

Community `DataSync.vue` progress and task intent are `PORT_UX`; its fake progress, TODO service
calls and direct synchronization shape are `DROP`. No Community code, schema or provider path is
copied.

## Historical single-snapshot preparation (H5)

The closed alternative request is `{purpose, scope_kind:"index_snapshot", index_symbol,
requested_as_of, idempotency_key}`. It accepts only the six canonical catalogue indexes and
an explicit non-future date. It needs no pre-existing Stock Pool snapshot; the existing nullable
snapshot column is empty only for this scope. It uses the existing repair coordinator and
Data Worker, fetching only index weights for at most three monthly partitions spanning the
62-day snapshot window. It does not download trading-calendar or daily-price datasets.

Readiness requires intact Tushare provenance, row/snapshot hashes, weights and evidence retrieved
after each required complete day. It selects the latest verified snapshot inside the frozen
window, never after the requested date. The final notification explicitly says that a single
snapshot does not establish historical rebalancing-series coverage or market-price readiness.
A request for today may remain unready until complete-day evidence is available.

Demand identity and repair references commit together. Same-key retries reuse the original
frozen plan before mutable readiness planning; changed input conflicts. `byq_data_demand_get`
accepts exactly one of `demand_id` and `idempotency_key`, with owner/workspace-scoped original-key
lookup for unknown writes. Browser access uses `/api/product/data-center/demands` and its exact
ID/key reads only. Administrator-owned workspace requirements remain unchanged.

## Conversation index history

`byq_data_demand_create` accepts `purpose: research`, `scope_kind: conversation_index_history`,
`symbols`, inclusive `start_date` and `end_date`, and `idempotency_key`. The first two supported codes
are `000300.SH` and `000905.SH`. The maximum is ten calendar years. The authenticated root of the
user's active personal conversation can submit one preparation under the shared workspace limit.
Backend verifies SSE calendar coverage and index daily bars. The Data Worker imports only missing
dates through the existing provider adapter. Backtests use the same persisted index series for
declared benchmarks and freeze the selected inputs.

`byq_market_index_daily` reads the verified range, source, summaries, and a bounded page of bars.
For a ready response, `verified_summary_markdown` formats the verified first and last trading
dates and closes, `close_to_close_return_pct`, trading-session count and source for the answer.
The return is `null` when the percentage cannot be represented as a finite number.
`lowest_intraday_price` and `highest_intraday_price` use daily lows and highs respectively.
`lowest_close` and `highest_close` use closing levels. The older `lowest_price` and
`highest_price` fields remain aliases for the intraday values.
Pass the returned `data_version` with the same symbols and dates for subsequent pages. Automatic
continuation admits only the exact sealed scope and version and records a successful re-read before
marking the continuation succeeded. See [ADR-0120](../architecture/adr/ADR-0120-conversation-index-history-preparation.md).

## Conversation index valuation

`byq_data_demand_create` accepts `scope_kind: conversation_index_valuation` for
`purpose: research` inside the owner's active personal conversation. It requires
`symbols: ["000905.SH"]`, inclusive dates within the last five calendar years,
and a non-empty unique subset of `pe`, `pe_ttm`, and `pb` in `fields`.
Only the current root with exact MCP ingress evidence may submit. Dates outside
the publication window return an explicit status without a repair.

Use the same `fields` with `byq_market_index_daily` for a read-only valuation
result. Without `fields`, the tool reads index daily bars. The valuation version
binds the selected fields, dates, calendar and verified values. Subsequent
pages and automatic continuation require the original version. The server
computes the latest value, observation date, exact count at or below that value,
and percentile over the entire verified window. Ties are included, so a latest
value at the window maximum has a percentile of 100%. Pagination only changes
the returned detail rows. The shared summary includes the selected metric
definitions with a link to the Tushare documentation and uses the same wording
for direct reads and automatic continuation. Approved strategies can declare
`data_requirements.index_valuation: {index_symbol, fields}` to reuse the same
persisted series under the existing backtest approval flow.

## Capability-based conversation preparation (ADR-0122)

`byq_market_data_capabilities` reads the same Backend catalogue as the browser's
Product API. Only catalogue entries with `preparation_scope` may be submitted
through `byq_data_demand_create` with `scope_kind: capability`, the exact
`capability_id`, `purpose: research`, symbols, inclusive dates and an
idempotency key. `index_daily` maps to the existing conversation index history
contract; `index_valuation` maps to the existing CSI 500 valuation contract and
requires the same selected `fields`. Under ADR-0127, `fund_nav_research`
accepts exactly `["015915.OF"]` and a closed historical window with its end
date as the end-of-day announcement cutoff. That preparation uses unit NAV.
A sealed NAV continuation may read only the same dates, cutoff, basis and
pinned fund data version. `etf_price_share_research` accepts exactly
`["512480.SH"]` for its registered historical window. It prepares unadjusted
ETF closes, corresponding CSI 300 closes and ETF share counts in ten
thousand shares. All three series must cover every verified session before
the continuation can run. Both fund capabilities accept up to 60 inclusive
calendar days and 40 verified sessions, with at least two verified sessions.
A sealed ETF read uses the original dates and pinned fund data version.
The three named ADR-0126 fund-event samples accept their fixed symbol and
window. `fund_holdings_research` and `fund_dividend_research` require the
original completed Shanghai `as_of_date`. A cutoff before announcement
returns `not_disclosed` without enqueuing. `etf_split_research` uses its
fixed trading window. A continuation preserves the requested capability,
dates, applicable cutoff and data version. The physical repair remains
shared by event kind and window.
`cn_macro_release_research` accepts `["CN_MACRO"]` and one completed
Shanghai `as_of_date`. Its Worker materializes only the named dated
official release evidence. The historical projection contains releases
published on or before the cutoff, with the latest evidenced revision
selected per series and previous visible stages retained. The receipt
binds the exact cutoff, and a sealed read requires its projection version.
For SW2021, `sw2021_comparison` and `sw2021_breadth` accept exactly
`["SW2021"]`. Comparison requires its selected `fields`. Breadth uses
an explicit single `industry_code` for member details or `null` for the
aggregate projection, and requires at least
two verified sessions. Both enforce a maximum of 60 calendar days and 20
verified sessions. A window ending on a date whose close is still pending
returns `not_published` without a repair. A sealed read preserves dates, selected
fields or breadth scope, and the verified industry data version. Member
pagination can change within that scope. The Worker shares physical repairs
by capability and dates across eligible requests.
Backend rejects extra fields, unregistered capability IDs and scopes outside
the original permissions. Existing specific
scope kinds, in-flight demands, historical receipts and data versions remain
readable. The capability alias uses the original Agent ingress proof and
continuation binding; it does not create another worker or synchronization path.

## Research sync request views

`GET /api/product/data-center/research-sync-requests` requires a durable
browser session. The default `view=personal` lists the current personal
Workspace's recent conversation requests. Each item has a data preparation
status, an independently reconciled continuation status, and the active
conversation identifier when the user can open it.

`view=operations` requires the durable research-sync operations group. It projects
the requester, scope and shared synchronization ID and state. It does not
include conversation links or content. Both views are bounded to 50 recent
requests and use the existing durable demand and repair records.

The research group can submit scoped preparation and read personal receipts.
Existing user accounts default to research, and existing administrator accounts
default to both groups. An administrator can replace membership using the
original group set and a reason. The Backend persists the actor, prior and new
groups, timestamp and reason together with the change.

The operations group can view and update per-capability admission controls.
Paused capabilities reject new research preparations with
`research_sync_paused`. At the configured limit, a new physical repair returns
`research_sync_capacity_reached`. Reusing an existing active repair consumes
its existing slot. Capacity counts queued, running and waiting shared repairs,
and the default continues to use the existing service-level limits. Already
accepted work can finish while new admissions are paused. Writes use the exact
policy revision and leave an audit record.

### Stopping a shared research synchronization

An operations user can submit `POST /api/product/data-center/research-sync-requests/{sync_id}/stop`
with the displayed `stop_attempt` as `attempt` and a nonblank `reason` of up to 240
characters. The same attempt is idempotent. A stale attempt or a finished
job returns 409. The stop transaction records the actor, reason, prior state,
time and affected count. It cancels queued or syncing private research receipts
and their pending, unbound continuations. The personal view shows cancellation
and retains the link to the conversation. The operations view also shows
`stop_audit` for the affected attempt.

Queued and waiting repairs return `stopped`. Running repairs return `stopping`
and keep their capacity slot until the Worker checks the stop at a batch
boundary or settles the current step. An in-flight provider call may finish
and persist verified data. Already scheduled shared trading-day jobs can
continue. A new submission during shutdown returns `research_sync_stopping`.
After the stop, a new submission key can request the same scope subject to
admission controls. Replaying the original key returns its cancelled receipt.
Stopping one user's automatic continuation leaves the shared repair and
other users' continuations active.
