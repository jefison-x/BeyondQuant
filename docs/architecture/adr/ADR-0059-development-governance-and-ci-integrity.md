# ADR-0059：开发治理与 CI 证据一致性

> **Current non-product governance/security policy; historical as Product Core architecture.**
> Its exact process or security scope remains effective under
> [ADR-0088](ADR-0088-clean-break-baseline-activation.md), while the
> [Clean Break baseline](../../clean-break/adr/README.md) controls BYQ 0.10 Product Core.


- Status: Accepted
- Date: 2026-09-05
- Decision scope: maintenance workflow、Engineering/operator 权限说明与 CI integrity；不改变 Product 权限或 DSH baseline
- Acceptance: 维护者在治理审查后明确要求“按照你的建议……治理与 ci 整改，最后修正……DSH 升级方案”。本记录只接受该整改范围，不授权本次推送、合并、部署或 DSH 升级。
- Supersedes: ADR-0015/开发流程中未区分 Engineering 与授权 operator 的部署措辞；DSH_UPGRADE_LANE 的自动合并非目标仅指未经授权的升级机器人；其余边界不变。

## 决策

1. 规范按职责唯一归属：AGENTS 是入口；ARCHITECTURE 是持久边界；Accepted ADR 是具名例外；
   DEVELOPMENT_WORKFLOW 是执行/权限门禁；STATUS 是当前 Product Phase；专项计划是任务步骤；
   ci-policy 与其受测脚本是风险验证政策。历史 Phase 验收不是当前通用流程。
   只有显式声明范围和 supersedes 的 Accepted ADR 覆盖原规则，不能用“较新文件”自动扩权。
2. 区分 Product Phase、maintenance/bugfix、dependency upgrade、docs/review、operations。
   “继续开发”只选 STATUS Next phase；明确指定维护可独立执行，不修改完成 Phase、不提前实现下一阶段。
3. 开发、push/PR、merge、production deploy 是独立授权范围，可由维护者一次性明确覆盖。
   未覆盖的外部写动作不能推定授权。默认 Draft/human gate；v1.0 前只有明确合并授权且
   GitHub auto-merge、服务器 required checks 可验证时才使用 ADR-0015 squash auto-merge。
   设置关闭、未满足下文连接器修订的 API 403、检查缺失/跳过/过期时停在 Draft，不使用 admin bypass 或立即手动 merge 代替。
   本 ADR 不修改 GitHub 设置，不以本地检查冒充平台强制门禁。下述已接受的 2026-11-03
   CLEAN 路径修订仅在其具名范围内覆盖“只能 auto-merge”的限制。
4. Engineering code agent 本身没有生产部署权限。维护者可另行授权其在 Product 之外作为
   trusted operator 执行既有 deployment lane；记录授权、目标 commit/image、服务白名单、
   readiness/业务 smoke、rollback 和必要 backup。不得把该权限传给 Product DSH、Backend 或浏览器。
   自动 destructive migration、数据删除、release/tag 不包含在普通部署授权中。
5. STOP 暂停受影响的越界实现/发布，允许继续只读调查、隔离复现、测试和 Proposed ADR。
   ADR 必须有维护者对精确决策的接受记录才能 Accepted；泛化“继续”不等于接受新边界。
6. 隔离 worktree 默认根为 `/home/jefison/projects/.byq-worktrees`，运维可通过
   `BYQ_ENGINEERING_WORKTREE_ROOT` 指定专用根。不得使用仓库根、主工作区、Community、系统根或整个 home/tmp。
   Backend 仅校验申报路径合同，不挂载主机源码、不调用 Git；宿主工程工具验证真实路径与 worktree 登记。
7. CI 按影响选择完整组件 suite，依赖/契约/迁移/运行时组合触发 integration。
   本次源码构建的 run-scoped 镜像必须同时用于测试与 Compose；构建失败不得回退旧镜像。
   日志脱敏后保留；cleanup 必须独立运行且失败使 gate 失败。
8. fork PR 只在无生产网络/凭据的 GitHub-hosted 临时 runner 执行，不转入 self-hosted，
   不使用 pull_request_target 执行贡献者代码。汇总 gate 明确要求正确 lane 真正 success。
   平台不允许执行时保持未验证，不以 skipped 代替通过。

## 完成与兼容

EngineeringTask `completed` 沿用 ADR-0011，仅表示 tested Draft PR 交付完成，不表示 merged/deployed。
合并、部署和观察结果另行记录证据；不在本次重写其持久状态机。
DSH ADR-0058 保持 Proposed；治理整改不接受候选运行时。DSH 升级仍先 U0 资格审查。

## 验收与回滚

必须验证风险分类负例、镜像构建失败禁止继续、fork lane/gate、日志脱敏、资源清理和 worktree 逃逸。
不依赖真实模型 key、GitHub 写权限或生产数据库。治理/CI 回滚通过新 PR，不恢复漏测为临时部署捷径。

## Accepted amendment — 2026-09-09：浏览器验证不绑定 Chrome MCP

- Acceptance：维护者明确要求“直接去除掉chrome MCP 测试要求，后续我都准备将系统中安装的chrome 删除掉。”
- Scope：当前及后续 Product、维护修复和发布中的浏览器工具选择；不改变产品架构、测试覆盖或发布授权。
- Supersedes：AGENTS 第36条、DEVELOPMENT_WORKFLOW Product Completion 门禁，以及
  ADR-0018/0019/0022/0044 和历史 Phase、DSH 升级、Post-U8 计划中对 Chrome MCP 的
  专属工具要求。仅替代工具限定，不取消各项验收的业务断言和证据要求。

真实浏览器验证可以使用 Playwright 管理的 Chromium 或其他适合目标环境的测试浏览器。
不再要求 Chrome MCP、系统安装的 Google Chrome、个人登录浏览器或人工开启调试端口。
工具缺失本身不阻塞交付；缺失真实 Product API、持久化、两用户隔离或受影响页面的
桌面/移动端、网络/Console、视觉证据仍须补验。Mock-only、静态页和单纯 HTTP 200 不算完成。

历史报告保留原工具和失败事实；不得将旧 Chrome MCP 失败改写为成功。已有且覆盖当前
修改的真实浏览器证据可按内容采纳，不为补工具名称而重复整套测试。记录工具、受测版本、
范围、结果和限制。此修订不卸载软件、不修改个人浏览器或插件配置，也不绕过远端 CI、
合并 preflight、部署和付费评测的独立授权门禁。

## Accepted amendment — 2026-09-10：常规升级采用轻量部署流程

- Acceptance：维护者认可“升级前备份数据、保存旧镜像和配置、部署通过 CI 的新镜像、验证，失败切回旧镜像；普通应用回退不恢复数据库”，并明确要求“好的，记住了，以后升级就按这个新流程执行。”
- Scope：当前及后续常规应用升级的部署与恢复验证；不改变应用架构、CI 或每次部署的授权范围。
- Supersedes：DSH_012RC1_ROLLOUT 第3节及历史发布步骤中被解释为每次常规升级都须重新执行完整数据库恢复演练、重建回滚方案的要求。历史升级验收事实保持不变。

常规升级按以下顺序执行：

1. 升级前完成数据备份，保留当前配置和实际旧镜像身份；检查备份成功、可读及校验和。
2. 核对目标是已通过所需 CI 的精确镜像；复用适用的既有部署与回退配置，不重新设计回滚方案。
3. 必要时关闭新会话入口并排空活动回合，完成会话一致性备份；仅更新受影响服务。
4. 核对实际镜像、服务健康和基本业务功能，恢复入口并记录结果。
5. 应用异常时优先切回保存的旧镜像及配置，保留当前业务数据库。

普通应用升级不以重新进行完整数据库隔离恢复演练为发布前置条件。只有数据库结构、
存储格式、不兼容或不可逆数据变更，或已有恢复证据失效时，才针对受影响部分补充恢复验证；
不自动扩大为全部数据库重演。既有备份恢复证据可以复用，但不得声称已验证本次新备份的完整恢复。

保留精确旧镜像作为首选回退制品，不依赖现场重编译；必要重建必须重新核验依赖和制品身份。
应用回退不默认恢复数据库；恢复备份可能丢失备份之后的新数据，实际生产数据恢复须另行明确授权。
本修订不授权自动删数据、清理历史制品、付费模型测试、正式 release/tag，或省略实际健康与基本业务验证。

## Accepted amendment — 2026-11-03：已满足平台要求的 CLEAN PR 使用普通 squash

- Status：**Accepted**（2026-11-03）。
- Acceptance：维护者对提案提交 `5b0c8280` 的精确条款及应用于本次治理 PR、PR #424、
  继续推送/CI/合并及已授权发布部署的确认，明确回复“接受修订并按上述范围继续”。
- Scope：v1.0 正式发布前、已有本任务 merge 授权的 PR；不授予未来任务的永久合并授权。
- Supersedes：本 ADR 第3条、ADR-0015 的执行澄清、AGENTS 和开发流程中，
  把“只能使用 auto-merge”应用到所有门禁已通过的 CLEAN PR 的限制。其余门禁继续有效。

GitHub 将 [CLEAN](https://docs.github.com/en/graphql/reference/pulls#mergestatestatus)
定义为可合并且提交检查通过。PR #424 的真实平台响应是
`Pull request is in clean status`：全部检查通过后，开启 auto-merge 仍被拒绝。
不再把这种已就绪状态要求为每个 PR 单独申请一次流程例外。

采用以下两条正常路径：

1. GitHub 支持并接受 squash auto-merge 时，继续使用现有 auto-merge 路径。
2. 全部现有门禁通过且 ready PR 为 `MERGEABLE` / `CLEAN` 时，允许普通 squash。
   不必先调用 auto-merge 取得拒绝；当前任务的 merge 授权已覆盖此合并方式。

两条路径均须复用 `scripts/ci/check-github-gates.py` 的只读预检，包括精确 head 上最新
有效 CI、实际执行成功的 `local-ci` / `ci-gate` 及所有 required checks/reviews、strict/up-to-date
保护、贡献/来源审查与仓库 auto-merge/squash 设置验证，并保留独立审查证据。
动作前再次核对 PR head/base、ready 状态和 GitHub 判定；普通
[合并 API](https://docs.github.com/en/rest/pulls/pulls#merge-a-pull-request) 的 `sha` 参数
或等效 `--match-head-commit` 必须锁定已验收 head。head/base 或门禁变化时停止并重新预检。

禁止 `--admin`、bypass、取消检查、修改保护规则、force-push main，或把非 CLEAN、403、
缺失/失败/跳过/过期/未知检查解释为可直接合并。设置关闭、保护/ruleset 未验证时仍停在 Draft；
平台要求 merge queue 时必须遵守队列。v1.0 发布时本例外失效，恢复人工合并门禁。
发布、部署、数据操作和版本 tag 继续使用各自授权与验证通道，不由合并规则授予。

维护者已明确授权将本修订用于当前治理 PR 及 PR #424，以解决本次流程阻塞。
接受、推送/CI、合并与部署证据分别记录；本地测试和文档提交不代表已通过远端 CI、合并或部署。

## 2026-12-22 GitHub 连接器只读预检修订

- Status: Accepted
- 维护者确认精确条款后回复“接受，授权把修订并入 #470，复跑 CI 后按原授权合并，继续第五批”。本修订适用于 #470 和后续已单独授权的预发布合并。此处仅记录 #470 的合并授权。
- 本节仅替代第 3 条、ADR-0015 和 2026-11-03 CLEAN 路径中对分支保护管理接口 403 一律停止、必须读取 strict 配置的要求。常规预检保留。

GitHub 连接器可能无法读取管理配置，但能读取受保护分支的检查摘要。仅当
`GET /branches/main/protection` 返回 403 且原因为 `Resource not accessible by integration`，
允许按[开发流程](../../DEVELOPMENT_WORKFLOW.md)使用以下证据共同预检。

1. 公开分支摘要确认 main 受保护，所有人适用的必需检查包含 local-ci 和 ci-gate，并验证提供检查的应用。仓库允许 squash 和 auto-merge。存在未核验规则集或明确相反的配置时停止。
2. 直接核验当前 main 是 PR head 的祖先，比较开始和结束时的 PR 身份、基线与 head。该证明只针对本次提交，不能推断仓库已启用 strict。
3. 仅认可当前 PR 精确 head 的最新 BeyondQuant CI，核对工作流、检查套件、任务、尝试次数、应用和执行结果。全部必需检查与贡献审查均成功，复验贡献者权属、审查记录并保留独立审查证据。
4. Draft 预检只允许转为 ready。合并前重新采集并预检，GitHub 须明确返回可合并且 CLEAN，普通 squash 锁定已验收 head。遵循服务器保护、审查和队列要求，不能以本地结果覆盖平台拒绝。

自动化读取仅限可信 Engineering 环境。其他 403、证据不全或过期、审查未通过、基线变化、非 CLEAN 均停止。
禁止修改仓库保护、使用管理员绕过或直接推送 main。v1.0 到期边界和发布部署授权保持不变。
