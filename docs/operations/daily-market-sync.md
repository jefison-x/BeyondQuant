# Daily Market Synchronization

Phase 54 在 trusted `data-worker` Compose service 中运行 daily automation。
Schedule 默认 disabled，可由 administrator 在 Data Center → 行情同步 →
每日自动同步 中启用。

## 正常运行

- 默认 schedule：18:30 Asia/Shanghai。
- 默认 catch-up：最近 7 个 calendar days，上限 30。
- 每个 cycle 刷新 SSE trading calendar，并为每个缺失 open session 创建一个 job。
- 每个 job 请求该精确日期完整 Tushare stock `daily` snapshot，并以
  `KEEP_NEW` import。
- 启用时，先刷新 atomic `L/P/D` stock catalogue，再处理新排队 daily jobs。

Data Center 应显示不超过两分钟的 worker heartbeat。Completed session 显示
provider row count 和 content hash。

## Recovery

Provider/credential failures 保持 secret-free。Session jobs 以有界 interval
retry，四次 attempts 后转为 `failed`。Worker 启动时将 expired running leases
退回 queue。修复 source 后使用“立即检查并同步”；run-now command 重置 due
session 的 failed jobs，但 HTTP request 本身不执行 provider work。

Worker unhealthy 时，只检查 `data-worker` service logs 和 Compose
health/dependency state。不得向 browser、DSH、MCP、signal sandbox 或 backtest
worker 暴露 database、credential envelope、raw Tushare response/provider
access。

## Completeness 含义

`provider_snapshot_complete` 只证明一个非空 exact-date provider snapshot
已规范化并完整 import；不证明当日每个 security 都可交易。Phase 55 增加面向
signal/backtest execution 的 lifecycle/suspension-aware readiness。

## 会话中的个股历史与共享请求预算（ADR-0140）

管理员在数据中心的「行情同步」下展开「查看接口回执」，可查看北京时间当日各接口的调度次数（含重试）和当前系统凭据最近的验证结果。配置积分不代表官方余额，成功回执仅证明对应调用，空结果不能证明无权限。更换凭据后重新核对权限。

Backend 与 Data Worker 共用同一数据库和配置。Compose 的 TUSHARE_POINTS 默认为 2000。确认常规数据 5000 积分档后，将两项服务的 TUSHARE_POINTS 都设为 5000 并重建。默认使用 HTTPS。TUSHARE_REQUEST_INTERVAL_SECONDS 为 0 时按配置档位自动选择安全间隔，正数只能放慢。5000 档按 0.13 秒间隔调度，单接口仍服从供应商的权限和频次。多个独立系统若共用一个账号需额外分配预算。

会话研究可以一次提出完整个股区间。日线及每日估值按代码和日期范围取数，日线另按交易日对齐复权因子。财务指标按报告期分组，三大合并报表逐季取数。全市场财务筛选限指定单个报告期，按实际返回的标准股票代码及非空指标筛选。以上历史缓存独立于每日全市场同步，不作为回测输入。停牌、未披露、当时是否可见都需额外证据，不能从缺行或当前版本推断。
