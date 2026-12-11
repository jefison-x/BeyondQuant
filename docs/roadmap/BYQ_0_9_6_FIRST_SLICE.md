# BYQ 0.9.6 第一批：能力发现与通用取数合同

- 基线：`0.9.5-rc1` / `ca3a36c0`；本切片从同步后的 `origin/main` 建立。
- 授权：维护者接受 ADR-0122 并明确授权本计划的开发、PR 与测试操作；新数据品类仍按各自范围核验和 ADR 定界，合并与发布遵守现有门禁。
- 状态：能力发现与两种既有指数能力的通用申请已实现；真实 Product 热读、冷补数续研及已批准回测共享冷缺口已取得回执，关页中途续研和新增品类仍待验收。通用申请见 Accepted [ADR-0122](../architecture/adr/ADR-0122-data-capability-discovery-and-bounded-demand.md)，新增品类仍须分别核验并定界。

## 现有纵向路径

指数日线的现有调用链是 `byq_data_demand_create` 的
`conversation_index_history` → Backend 的会话和范围准入 → 既有数据需求及共享修复任务
→ Data Worker 的 Tushare 指数适配器 → 持久日线及交易日历覆盖复查 → 绑定原消息、范围和
`data_version` 的回执 → 原会话自动续研 → `byq_market_index_daily` 只读复读。
中证 500 估值使用 `conversation_index_valuation` 和同一只读工具的 `fields` 参数。
已授权回测继续按策略声明复用持久数据并冻结输入。上述路径及权限以
[ADR-0120](../architecture/adr/ADR-0120-conversation-index-history-preparation.md)、
[ADR-0121](../architecture/adr/ADR-0121-conversation-index-valuation-preparation.md) 和
[数据需求合同](../contracts/data-demand.md)为准。

Backend 已有 `market-data-capabilities.v1` 目录，Product API 已展示。此切片增加
`byq_market_data_capabilities`，由 Product MCP 在当前 Agent 身份下读取同一 Backend 目录；
不调用供应商、不建任务、不改变数据申请权限。目录的 `observed_coverage` 只是库中最早和最晚
日期，`provider_access_checked=false` 和 `coverage_completeness_claimed=false` 仍然有效。

## 通用合同设计

下一切片在 Backend 建立唯一的能力登记，包含稳定 `capability_id`、标的类型和市场、查询方式、
字段及单位、日期和公告语义、已支持的读工具及有界参数。动态的供应商权限、已入库覆盖、
可补数、回测可用性分别给出状态、核验时间和来源；不以一个总的“可用”代替四项事实。
供应商权限未核验时返回 `unknown`，观察到日期边界也不推断连续覆盖。

拟议的通用申请包含 `capability_id`、规范标的列表、所需字段、闭区间或时点、
`purpose`、幂等键，以及由 Backend 校验的原会话或已授权回测身份。一次组合问题可持有多个
分别验权的需求；每个需求的必需或可选标记绑定原消息，不能由客户端借此扩大权限。
Backend 必须先把申请映射到登记的有界契约，再按会话归属、标的、字段、日期、发布窗口、
供应商权限和用途检查。不存在映射时返回 `unsupported`，不得把未知品类转交给任意供应商入口。
同一缺口复用现有同步工作，各调用方保留独立回执和权限。读取继续绑定确切范围、字段与
`data_version`，分页和续研必须重复核对。现有专用 `scope_kind`、在途任务和历史回执保持可读。

结果状态至少区分 `ready`、`preparing`、`not_published`、`forbidden`、`unsupported`、
`provider_failed`、`partial`；外部结果未知时只对账原幂等键，不提交第二次写入。
必需需求全部核验后才派发自动续研；可选需求失败须在回答中说明受影响的结论。
复用现有 Data Worker、任务、覆盖复查和原会话消费者，不增加第二套调度或 Agent runtime。

## 权限门槛与先后顺序

| 范围 | 当前依据 | 本切片 | 后续门槛 |
| --- | --- | --- | --- |
| 两只宽基指数日线 | ADR-0120 | 目录发现，只读 | 将原申请映射到通用合同，证明权限和回执等价 |
| 中证 500 估值 | ADR-0121 | 目录发现，只读 | 同上；字段、五年窗口和版本不放宽 |
| 普通会话中证 1000、沪深 300 估值 | 尚无本用途授权 | 不启用 | 核验账号覆盖并接受新增权限 ADR |
| 基金、ETF、申万行业、宏观 | 仅部分适配器或供应商样本 | 不启用 | 分品类核验来源、日期语义、覆盖、用途并接受扩权 ADR |
| 后台自动续研读取或回测用途扩大 | ADR-0119/0120/0121 仅覆盖现有范围 | 不扩大 | 接受明确的新权限和版本冻结合同 |

第一项实现验收只证明 MCP 目录可发现和原准入未变。自然语言发现→申请→冷补数→续研、
研究与回测并发、浏览器和真实供应商证据，须在通用申请实现及对应权限接受后逐项执行；
不得以此只读切片宣称 0.9.6 第一批或整个版本完成。

角色目录仅增加无参数、只读的发现工具，保留现有角色版本；既有执行的准备、读取和取消
授权不因工具发现变化而撤销。新增申请或读取权限仍须单独定版。

## 本地验证记录

`git diff --check` 和受影响 Python 文件的 `py_compile`：PASS。
MCP `npm run build`：FAIL（测试环境缺 `node_modules`，`tsc` 不存在；未进入编译）。
Backend 定向 pytest：FAIL（测试环境缺 `sqlalchemy`，导入 `conftest` 即停止）。
MCP 定向合同、实际 Python 用例、真实 Product API/浏览器、远端 CI：NOT_RUN。缺依赖属于测试环境限制，
不作为功能 PASS，也不重复运行同类失败命令。

### ADR-0122 接受后的进展

维护者已接受 ADR-0122 并授权继续本计划。第一项只读发现的 MCP 锁文件依赖已安装；
`npm run build`、`market-data-test`、`data-demand-test` 和实际本地环回
`domain-server-wire-test` 后续均 PASS。此前缺依赖的失败保留为当时环境记录。
当前通用申请只登记 `index_daily` 与 `index_valuation`，并映射原有会话范围、
共享 Data Worker、覆盖核验及续研回执。MCP 参数 schema 在此切片仍明确列出这两种
能力；新增品类需要相应合同和业务核验，不能只加一行目录登记就宣称可用。

Backend 定向测试在只读挂载当前源码、临时 PostgreSQL 测试库的隔离容器中
PASS：两种能力映射、未知/额外字段拒绝、角色目录及缺失 root ingress 证明共 5 个用例，
0 失败。两次初始收集失败来自临时测试容器配置（先缺插件目录挂载，随后连接数低于
项目测试库启动需要）；按实际参数纠正后仅重跑受影响的定向用例。临时容器和网络
已按精确名称删除并核对不存在；现有测试栈、卷和浏览器未改。

独立审查对上述两只指数的映射和 Clean Break 边界给出 PASS。新 Backend 测试对
入口证明、续研回执和提交函数使用 mock，因此真实 Product 会话、冷补数、版本复读、
研究与回测并发及完整阶段验收仍为 NOT_RUN，不由这些定向 PASS 代替。

PR #450 首次精确提交 `a42a755c` 的 hosted CI 为 FAIL：计划作业的历史扫描在新测试
文件两处合成幂等键字面量上命中 `generic-api-key`，因此后续组件作业被跳过、聚合门禁
连带失败。两处均是测试用固定假值，未发现真实凭据。保留该失败回执，改用简短测试键并
重写当前分支的最后一个本地提交后，以新提交重新验证；旧 run 不改记为 PASS。

后续发现原 Product 助手 profile 仍指引旧专用范围，不能满足“先发现再申请”的验收。
已改为先读同一能力目录，再仅对 `index_daily` 或 `index_valuation` 提交通用范围；
受委派的市场研究角色只有目录读取权，不获得补数写入权。profile 身份摘要同步更新，
相关 ACP 架构测试 14 PASS，独立审查 PASS。真实模型是否遵循该顺序仍为 NOT_RUN。

PR #450 的下一精确提交 642ae4c2 在 hosted run 47214527200 中：plan、
contribution、docs、architecture、gateway、runtime、mcp、frontend、integration
均 PASS；Backend FAIL，local-ci 与 ci-gate 随之 FAIL。Backend 的唯一失败是
test_cipher_authenticates_aad_and_tamper：旧测试把密文末字节固定写成 0x00，
当该字节原本就是零时没有发生篡改，导致偶发“未抛异常”。本任务之外的组件结果不
被该失败改记；旧 run 整体仍为 FAIL。已将测试改为对末字节执行 XOR 1，
并让通用能力映射对未接受的未来 scope 失败关闭。当前源码的失败用例在独立
tmpfs PostgreSQL 测试库上 1 PASS、0 FAIL；测试容器与网络已精确清理。
独立审查对两处最小修复 PASS。新 head 的 hosted CI 与真实 Product 仍待验证。

PR #450 的下一精确提交 b161c0dd 在 hosted run 47283970393 中，frontend
依赖审计因新安全公告 FAIL；前端单元测试 76 文件、372 用例 PASS。该 run 的
其他作业按各自结果记录，不将旧 frontend FAIL 记为通过。为恢复既有 CI 门禁，
本分支把 DOMPurify 更新到 3.5.1、vue-tsc 更新到 3.3.14、Vue Test Utils
更新到 2.6.0，并对其仅开发期的间接依赖 glob、minimatch、editorconfig
指定已修复版本。干净 npm ci、npm audit（0 项漏洞）、vue-tsc/Vite 构建、
76 文件/372 个前端单元测试，以及 js-beautify 与 Vue Test Utils html()
格式化路径均 PASS。独立审查对已测试范围 PASS。新 head 的 hosted CI 待验证。

精确提交 58f2bc69 的 hosted run 47285456603：frontend 审计及组件检查 PASS，
architecture FAIL 于 npm 锁文件更新后法务依赖清单未同步（
`test_declaration_inventory_is_current`）。已用仓库现有生成命令更新
`docs/legal/npm-license-inventory.json`；清单校验 PASS，相关架构测试 4 PASS。
该 run 的旧 architecture FAIL 保留；新的精确提交须重新验收。

### 真实 Product 首次验收与冷链路故障（2026-12-04）

精确提交 `02576e75` 的 hosted CI run `47286558332` 全部 PASS，
包括 Backend、MCP、Frontend、Runtime、Architecture、Integration、local-ci 和 ci-gate。
同一提交的 Backend、MCP 与 ACP 统一镜像在保留原 PostgreSQL/其他服务的
`byq-index-answer-cold` 隔离栈按服务更新并通过健康检查；Gateway/Product API
`/readyz` PASS。原镜像摘要和候选镜像摘要在维护状态目录
`pr450-096-first-slice/candidate-images.compose.json` 及本次执行记录中保留。
测试栈及登录页继续开放，未清理卷或数据。

普通测试用户 `qa_index_20261125`（role=user，原个人 Workspace）经 Gateway
登录成功；`market-data-capabilities.v1` 返回 5 项登记，`index_daily` 与
`index_valuation` 分别标记 `conversation_index_history` 和
`conversation_index_valuation`，供应商权限仍明确为未核验。热区间会话
`conversation_184a2a97ef734d0f8aada8480455e520` 在真实模型调用中先显示
“查询数据能力目录”，再读取指数日线，回答包含两只指数的 2026-11-18 至
2026-11-24 数值和数据限制；此路径 PASS，不能代替冷补数验收。

未预设操作步骤的冷区间问题在会话
`conversation_1dd55745bc1041cbb2ca77e4521a43b5` 中先发现能力及缺口，
随后尝试通用补数却被拒绝，最终仅报告缺口。Backend `data_demands` 对该会话
为 0 行。定位到 MCP `byq_data_demand_create` 的证明转发条件遗漏
`scope_kind=capability`，而 Backend 正确要求指数准备的根 ACP 证明。
提交 `56197c6d` 仅把已登记的通用能力申请送入原有证明转发器，并增加
`index_daily`、`index_valuation` 两个真实 MCP 入口测试；本地 MCP 构建、
ACP ingress 和 data-demand 测试 PASS，独立审查对功能、安全边界与架构 PASS。

修复镜像已仅更新隔离栈 MCP 两服务并健康。尝试新会话时，用户消息虽持久化，
运行入口返回 409，未接受新模型执行；未重复提交。原因是上一失败会话的
`byq_data_demand_create` ingress sequence 8 为 `unknown`，对应根运行
`34762a02bbbc4062a138604d670e97e1` 仍为 active/active，Backend 的
精确根关闭持续返回 409。同一 Workspace 的新根按既有保护被拒绝。
此项历史未知结果不修改、不强行清除，保留供对账。修复后的真实冷补数、
原会话自动续研、关页接续、回测并发及浏览器登录流仍为 NOT_RUN。

### 修复后的真实冷链路复验（2026-12-04）

精确提交 `234b23cf` 的 hosted CI run `47296558317` 全部 PASS。第一套隔离栈的
未知工具结果和 active 根继续保留供对账；未篡改回执或清理数据。另在已有、
独立且无未关闭根的 `byq-index-coverage-cold` 隔离栈，仅更新 Backend、两个
MCP、三个 ACP 服务镜像，配置比较证明其余 12 个服务定义不变，六个服务
健康检查 PASS；PostgreSQL、Gateway、Frontend 和 Data Worker 保持原样。

普通用户经 Gateway 登录，在会话
`conversation_1df74db5156144f0bd76611bf21b49ca` 提交未指定工具步骤的
沪深300/中证500 冷区间问题，根运行 `ceacf9bfb11040f88640a8b815efb070`
被接受。真实工具入口顺序包括 `byq_market_data_capabilities`、
`byq_market_index_daily`、`byq_data_demand_create`、
`byq_data_demand_get` 和准备后的日线复读；通用申请入口序号 9 为
`settled`。持久请求 `datademand_7d79934466d546ffa4219859ba1288fb`
达到 `ready`，范围为两个指数的 2026-11-25 至 12-03 日线，绑定共享修复请求
`datarepair_090a0740784b4593814fa3d6c72be721`，该修复请求为
`completed`。首轮答案引用已准备数据、
版本和覆盖；原会话自动启动第二根 `154b40366f544eb8a762074efd76585f`，
再次读取日线并保存第二份核验答案。两根均为 `completed/closed`。
因此真实发现→通用申请→冷补数→原会话续研与复读路径 PASS。

该 Product API 重放中的 conversation `status=unknown`、
`containment.status=completed`，尽管两根均关闭且两份答案已持久化。
真实 Chromium 经普通账号登录 `/agent` 后可见两份已持久答案，浏览器登录与
完成后重进会话 PASS。`status=unknown` 的原因及其对再次发问的影响尚未验收；
关页中途续研、回测并发和新增数据品类仍为 NOT_RUN。测试栈、
原失败栈及当前浏览器页面均保留。会话回执保存在维护状态目录
`pr450-096-first-slice/cold-coverage-session.json`。

同一普通用户随后以自然语言询问中证500 2026-11-25 至 12-02 的
PE、PE TTM、PB，会话 `conversation_74f3b8cd995d4425afcec217b26370ab`、
根 `359f4102fc74499c9fd4444b9487d061` 完成并关闭。MCP 入口先
`byq_market_data_capabilities`，再 `byq_market_index_daily`，均为
`settled`；答案引用 6 个交易日 × 3 字段、无缺口及确切 `data_version`。
这证明已覆盖的估值热读 PASS，未发生补数申请，因此不作为估值冷补数证据。
回执保存在同目录 `valuation-session.json`。

### 同会话恢复、版本表述与浏览器关页复验（2026-12-05）

上一冷补数会话 `conversation_1df74db5156144f0bd76611bf21b49ca` 的两根
均已 `completed/closed`，持久需求仍为 `ready`。空闲释放后，普通用户对原会话
只提交一次有界续问，Gateway 返回 202，根
`7182edb4f82343c0994a4ff07cf10321`。Product 事件出现
`session.reattached`，随后只读 `byq_market_index_daily`，答案持久化，
工具入口 `settled` 且根 `completed/closed`。同会话恢复与再次发问 PASS；
此前只读重放的 `status=unknown` 未阻止受保护的恢复，不作为运行仍活跃的证明。
回执保存在维护状态目录 `pr450-096-first-slice/same-session-followup.json`。

这次公开回答有一项**版本表述 FAIL**：首轮含 11/24 基点的读取实际版本为
`1b5e5a4181ed149a50c83ff610e44684a6033e16eead0c0149dd65d7d4bb5f33`，
续问 11/25–12/03 范围的版本为
`d0eacf403cfe9ce8525aec6103a0e45ad175e742cd01e7490c455476766e4a4c`。
Backend 的 ready-input 哈希包含精确需求指纹，范围不同即不可把两次哈希
称为同一个版本；助手却把后者说成前者前缀的完整值。已收紧 Product 角色
说明并同步身份哈希，本地 ACP 架构检查 14 PASS、独立审查 PASS。

用仓库现有统一 ACP 构建入口生成候选镜像
`sha256:6b0d0b1a9e8c64f3aec7a7cbd8879390fde59b62d855bb04a84630a6be5a4f3c`；
隔离栈配置比较仅三个 ACP 服务的镜像引用变化，更新后三者健康，其他服务和卷
保持原样。原会话只提交一次版本核对续问，根
`a3bb84e95fda403795a79ef27b181bd8` 202 接受、`completed/closed`；
Backend 工具入口记录两次 `byq_market_index_daily` 均 `settled`，版本分别为
7 交易日范围的 `d0eacf40…4a4c` 与 8 交易日范围的 `1b5e5a41…5f33`。
真实回答明确给出各自标的、日期、完整哈希，指出两者并非同一版本。
此定向 Product 复验 PASS；回执保存在维护状态目录
`pr450-096-first-slice/version-scope-retest.json`。

尝试以 Chromium 在新估值冷区间提交后关页：首次采集把登录 URL 的
`redirect=/agent` 误判为已登录，未提交；核对路由后仅重试一次，
等待提交响应超时。Gateway 日志、会话表与根运行表均无新的创建或提问，
所以没有模型调用、补数请求或产品失败回执。按测试采集错误停止该浏览器批次，
估值冷补数与关页中途续研仍为 NOT_RUN；不重发同一问题。原测试栈、
当前浏览器页面、旧失败回执及卷均保留。

### 中证500估值冷补数的 Product API 复验（2026-12-05）

普通用户可见目录在提交前仅观察到估值数据截至 2026-12-02；
`provider_access_checked=false`，不能从目录推断供应商权限。一次自然语言
问题要求比较中证500 12-02 与 12-03 的 PE、PE TTM、PB，会话
`conversation_ce73a3b19d7e4b0a92ef6cbdbc6c419a`、首根
`775c8f29927b426483d09c7b1966d863` 经 Gateway 202 接受。
持久工具入口依次发现目录、读取估值、创建通用需求
`datademand_ea5673e623e347c0a0ab875435c0b382`，均 `settled`。
首轮仅报告已就绪的 12-01、12-02 值与 12-03 缺口，没有把缺失值编造为行情。
共享修复请求 `datarepair_1dc53befb4774d228a03214e68351551` 为
`completed`，需求为 `ready`；原会话自动启动第二根
`f731c8784e5a40f5a52cb50d4cff66e0`，复读入口 `settled`，返回
`data_version=17bc54a231651d5d6f5d8e826f5aa20e6d8df9893d8d9ec1a7469ddec05a5459`。
两根均 `completed/closed`，两份答案持久化。第二份答复给出 12-03 的
PE 33.3271、PE TTM 28.0742、PB 2.0546，以及与 12-02 的差值。
因此 Product API 的估值发现→通用申请→冷补数→原会话续研与版本复读 PASS。
回执保存在维护状态目录 `pr450-096-first-slice/valuation-cold-api.json`。

**范围精度 FAIL**：提问只需比较 12-02 和 12-03，实际需求和续研范围为
12-01 至 12-03，额外取了 12-01 一天。虽然未越过 Backend 的授权上限，
仍不符合计划中“仅提交分析所需范围”的断言。本次不能作为精确最小范围验收
PASS，也不能代替已停止的浏览器关页批次；后者仍为 NOT_RUN。

### 两个指定日期的精确范围复验（2026-12-05）

针对上述范围精度 FAIL，Product 角色说明增加有界规则：比较两个指定日期时，
以两日期间的闭区间查询；只有计算确实缺少参考日数据时才扩展日期，
不为未请求的趋势背景额外前移一天。同步更新角色技能、身份及权威清单哈希。
本地 ACP 权威版本检查 14 PASS，独立审查 PASS。原失败回执保留。

统一 ACP 候选镜像 `sha256:f5fcb48ba4228a0094a37b753da38f8659102993b55679f09fa9cbdd906b5738`
构建通过。隔离栈配置对账证明仅 `runtime-adapter`、`acp-product-runner`、
`acp-judgment-runner` 的镜像变化；更新前三者无活动根，更新后三者健康，
Gateway `/readyz` PASS。其他服务、卷及当前浏览器页面保持原样。

普通用户经 Gateway/Product API 只提交一次自然语言问题，比较中证500
2026-12-03 与 12-04 的 PE、PE TTM、PB。会话
`conversation_846aec9639434a6aa9ba11bf3351ec22` 的持久需求
`datademand_36f8fe6601bc416e9f55de9f4ccb44` 精确绑定
`000905.SH`、`index_valuation` 三字段、2026-12-03 至 12-04，
没有额外日期；范围精度复验 PASS。共享修复请求
`datarepair_692fcd66331f484ab25d84cb122a5c36` 为 `completed`，
需求 `ready`；两根 `b8bfda3a37144afa98944c100fd994db` 和
`c7b61e76c9294741824dd0bd0e8485b8` 均 `completed/closed`，
发现、申请及复读工具入口均 `settled`。首轮回答明确等待 12-04 日历核验，
续研回答给出两日三字段、差值、实际覆盖和精确范围版本
`d1eac42589ef74eb87fa08dd8737fe13e8d1d02c0976a4bdfb5d96e9d3660aba`。
真实 Product 精确范围与冷补数续研 PASS。会话回执保存在维护状态目录
`pr450-096-first-slice/exact-dates-product.json`。

此前浏览器采集错误的批次继续停止；关页中途续研、研究与回测并发、
新数据品类仍为 NOT_RUN。本次未执行生产部署，也不宣称 0.9.6 完成。

### 研究与已批准回测共享冷缺口（2026-12-06）

隔离栈先以普通账号对沪深300 12-03 至 12-04 进行真实 Product 研究与已批准
策略的信号准备。研究会话 `conversation_4dd6b6aa90104a97ae99180d48d22cd8`
冷补数及原会话续研完成；信号任务
`signaljob_5180a466a4f24bd281c3978411ac16ab`、回测
`backtest_d02f423fd6d1410b84a57a3e8509ed04` 完成，冻结的两日基准收盘
4059.9323、4005.7912 与研究答案一致。但研究修复在回测修复创建前已完成，
这次只证明已落库数据复用，不能作为严格并发证据。

随后选用仍缺 12-04 日线的中证500（000905.SH），并复用现有已批准策略、
股票池及普通账号。确认无其他活动根、补数、信号和回测后，仅在该隔离栈短暂停止
Data Worker，让信号准备与自然语言研究的两项请求都形成持久回执后立即恢复；
Worker 恢复已核实。信号任务
`signaljob_ec18ee8016e14636a15a1d89672fda65` 与需求
`datademand_d1a360e1a46f4ff89940560423dac554` 分别绑定不同的修复请求。
两请求创建于 UTC 22:59:34.357 与 22:59:44.985，Worker 首次领取于
22:59:45.051，故两者在处理开始前均已排队。回测准备所需的指数行
`000905.SH/20261204` 由 Tushare `index_daily` 在 22:59:45.204 写入一次；
其修复 22:59:45.223 完成，研究修复于 22:59:45.227 领取、
22:59:45.231 完成。Worker 对已就绪需求先核验并跳过供应商取数，
`_sync_missing_index_daily` 还以每指数事务锁保护缺口检查与导入。
因此这次同一冷缺口的缺口同步路径复用 PASS；两个调用方保有各自回执。
供应商 HTTP 请求次数没有独立计数回执，保留为 NOT_MEASURED；
“无第二次缺口取数”依据上述持久时序和当前 Worker 的 ready 短路、
每指数事务锁实现，不冒充独立供应商调用计量。

研究会话 `conversation_3cea1c207b4345ecbd4e2bc9f49cf664` 的两根均
`completed/closed`；已批准策略的信号任务及回测
`backtest_ff02e4610d8a4711ad86345816a03f04` 均完成。Product API 回测清单
冻结 12-03/12-04 中证500收盘 6594.3071、6415.0383，估值证明版本
`c0bb01c2b521021e806dfafa828ce3a5bfcf628616edddfa1116fd387868d3a8`；
研究最终答案使用相同的两日收盘和独立的指数日线版本。
请求提交回执保存在维护状态目录
`pr450-096-first-slice/controlled-index-backtest-20261206.json`；
修复时序、任务终态、指数行来源、工具结算、Product 最终答案和回测冻结清单的
只读权威对账保存在同目录
`controlled-index-backtest-reconcile-20261206.json`。

**公开回答准确性 FAIL**：研究续研的最终答案同时称 `state=ready`、返回两行，
却把上轮缺口的 `missing_count=1` 带入新答案，并附加了未请求且换算错误的
成交额描述。Backend 的 ready 判定要求缺口为零，数据行与回测冻结值一致；
这是 Product 角色的表述问题。已最小收紧续研覆盖计数和非请求字段规则，
本地权威版本检查 14 PASS、独立审查 PASS。原错误回答保留，
不能用上游共享取数 PASS 冲抵。

统一 ACP 候选镜像
`sha256:064438b784e31d9148c526ee9fe0b4bc0259dedc027482b3e37c5d40b9058c62`
构建通过；隔离栈配置对账仅三个 ACP 服务镜像变化，更新前三者无活动根，
更新后三者健康，Gateway `/readyz` PASS。原会话只提交一次自然续问，根
`8a643fe3f1494fc2a59b93a7d9ac4452` 202 接受、`completed/closed`，
`byq_market_index_daily` 入口 `settled` 并返回同一两日版本
`6bc76e5edca4c246cafa1ea88bd32d2e3eae9cb3de3b91436c2341d7561ee053`。
新持久答案核对两日收盘 6594.3071、6415.0383，明确
`state=ready`、`required_cell_count=2`、返回 2 行、`missing_count=0`，
并更正前次矛盾；没有附加成交额换算。针对该公开回答问题的 Product
复验 PASS；续问 202 提交回执在维护状态目录
`pr450-096-first-slice/ready-coverage-retest-20261206.json`，
工具结算和持久答案在上述 `controlled-index-backtest-reconcile-20261206.json`
只读对账中。
关页中途续研、新增品类及其他尚未运行的负向场景仍为 NOT_RUN；
本次未执行生产部署或 0.9.6 发布。

### 目录状态分项合同（2026-12-07）

按 ADR-0122 给现有五项能力添加稳定 `capability_id`、显式标的类型和四项独立状态：
供应商权限仍为 `unknown`，不把历史账号样本当作当前权限；持久覆盖只表示本次只读
数据库快照观察到日期边界或暂无记录，附 UTC 核验时间，不宣称区间完整；通用补数状态
调用与实际准入相同的 Accepted scope 映射；回测资格明确仍需已批准策略。
Product API 与 MCP 继续转发同一 Backend 目录，原有 `id`、`observed_coverage` 和权限
判断不变。发布日期、分页和版本限制的完整登记仍待后续切片。

本地只读镜像内五项目录状态合同 PASS；Python AST 语法、`git diff --check` 与前端
`vue-tsc --noEmit` PASS；独立审查对本次增量功能及架构 PASS。当前提交的 Backend
数据库用例、远端 CI 和真实 Product/browser 验收仍为 NOT_RUN。前一提交的 CI 和
Product 证据不冒充本次目录增量的验收。
