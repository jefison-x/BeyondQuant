# BYQ 0.9.7 综合回归

2026-12-24，在第六批 e4aa6596 基础上进行隔离维护。未访问生产、调用外部模型或发布。以本地统一镜像 `sha256:9d03ae9f64e093830f6fec8cb4fb8e4f23612226ecc05c5785d1ab93bc21e019` 为准，平台 manifest 为 `sha256:d5af73c0e33461b553db38f9f784194ba4b3b6edfc2335f834f2e2a336cca561`。沿用[第六批构建方式](../adr-0131/recovery.md)，上游版本与编译层未变。正式身份、插件哈希、PDF 和五个角色配置检查通过。

## 发现与修正

rc4 选择器的补数读取仅列股票日线。既有 Backend 可验证基金、指数等冻结范围，普通根却也缺少相应的直接读取入口。以 [ADR-0125](../../architecture/adr/ADR-0125-bounded-fund-etf-research.md) 为例，即使基金已准备好，DSH 守卫仍会拒绝 Backend 要求使用的工具。

- 普通根和补数根使用与 Backend 既有只读业务分类一致的七项读取。行情时段与数据能力发现仅补给普通根。普通官方交互根经过这些只读工具后，仍可按 ADR-0131 纠正下一步的坏参数。
- 每次补数复读仍须通过 Backend 的租户、会话、范围、数据版本与参数校验。未改变任务接续、子角色、审批或网络权限。未给自动接续启用模型重试。
- 旧测试在首次迁移前就要求目标绑定存在，重启分支还会在无通信目录的进程中启动 HTTP。统一镜像改用普通会话打开路径触发迁移，并在 Gateway 接管前重启实际 Adapter。产品服务的迁移判据没有变化。
- 浏览器用例在管道开启 pipefail 时完整消费日志，并按提交前记录的原键核对直接回复或对账结果。仅见到最终回答不足以断言只提交一次。

## 复验方法

工作树根目录，使用本地预装测试镜像。以下命令各自独立，使用合成数据和离线模型。基金测试每题一个用户回合、零新建业务任务，五步模型夹具，等待首次回答最多 45 秒。浏览器经 Gateway/Product API 操作，底层使用正式 Adapter、Runner、MCP、Backend 和临时 PostgreSQL。

```bash
export ACP_RELEASE_IMAGE=sha256:9d03ae9f64e093830f6fec8cb4fb8e4f23612226ecc05c5785d1ab93bc21e019
D=docs/evidence/adr-0133
python3 -B "$D/check-candidate.py" "$ACP_RELEASE_IMAGE" --release
bash "$D/a3/funds.sh"
bash "$D/a3/run.sh" --five --offline
bash "$D/a3/run.sh" --five --multi --restart
bash "$D/a3/run.sh" --five --a4-upgrade
python3 -B "$D/compaction/run.py" --release "$ACP_RELEASE_IMAGE"
bash docs/evidence/adr-0131/native-retry/run.sh control lost-control mixed round-cap write lost-write empty network-drop cancel
```

## 三个合成交易日的基金读取

| 问题 | 已核对值 | 提交至刷新检查耗时 |
| --- | --- | ---: |
| 015915.OF 单位净值最大回撤 | -10% | 8792 ms |
| 512480.SH 与沪深 300 价格变动、ETF 份额变化 | -1%、2%、-20 万份 | 4631 ms |

样本日期为 2026-12-01 至 12-03。以上是合成数据计算结果。两题均核验一条用户消息、一条回答、一次 AgentRun、一条授权、一条成功审计和一次已结算基金读取。重载原链接后可继续输入，回答含版本标识。没有把份额变化解释成资金流。该用例验证已准备数据的读取，冷区间补数使用独立的股票样本。

## 连续性与安全回归

- 关闭 Chromium 后，任务在浏览器进程不存在时结算。重新登录原会话看到 R17 和 R18，刷新各保留一次。Gateway 定时线程提交一次，Backend 核验三条工具派发及结算。该场景未观察到补数提示。
- 同一工作区生成两个 rc2 绑定，在接管前重启 rc4 Adapter。Gateway 恢复两个会话。目标会话自动接续，另一个会话只保留 S22，不包含 R17 或 R18。最终一次复跑直接收到回执。早前一次观测到对账但缺直接回执，旧脚本判失败，该次不计通过。
- 降低压缩阈值，在三个断网进程中核验同一原生会话。普通请求数 12、13、1，摘要请求数 20、2、0。最后一轮模型输入保留早期 QX-0 和 RX-0 摘要、QX-11 与第二期结果 399.71。该实验使用独立合成副本验证原生压缩，正式目录迁移另由浏览器链路验证。
- 第六批九项重点复测覆盖授权和审计、丢回执、混合参数、跨步骤上限、正常写入及丢回执、空响应、断网和取消。取消后同会话下一题可恢复。运行时 JS 35 项通过。独立 Gateway 恢复和产品会话测试 126 项通过，AgentView 56 项通过，均无跳过。Gateway 有一条依赖弃用警告。

- 正式 Data Worker 使用合成响应完成冷区间补数。升级前后同一会话，Adapter 暂时不可用时追问返回 503，草稿保留。恢复后 202 受理一次。迟到等待回执未让提示重现，刷新顺序正确。一次需求、一项认领、一次绑定、一次行情复读，两个 AgentRun 各有授权和审计，六次工具派发均已结算。
- 隔离 PostgreSQL 上执行 Backend 的 test_fund_research、test_fund_event_research、test_acp_domain_call_proof、test_data_ready_continuation、test_session_isolation 和 test_continuation_budget_ledger，113 项通过，无跳过，一条 Starlette 依赖弃用警告。覆盖日期、版本、标的与权限不符时拒绝读取。

[末次运行摘录](acceptance-097-results.txt)保留原始通过记录。修订过程中的失败包括旧脚本只检查同步回执、运行中修改 shell 文件造成行偏移、压缩实验未将正式 rc4 路由指向回环，以及合成模型只读取最后一段用户上下文。修正后用固定脚本重新运行。

## 证据边界

[公开 ETF 原题的真实模型记录](../adr-0131/recovery.md)来自第六批。此次未复用之前的付费授权。两道基金题使用脚本化模型驱动正式工具调用，不衡量自然语言选工具能力。原题和这两道题不能合并为同一模型完成率。本次未取得统一的首个可见进度、恢复耗时和真实模型费用对照。未在当前镜像逐项重跑双用户、双标签页、模拟数月以及每种专项补数的浏览器组合。未执行远端 CI、镜像发布或生产变更。
