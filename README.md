# BeyondQuant

BeyondQuant（BYQ）是面向个人非商业使用的 AI 量化研究平台。你可以向研究助手「小巴」提出问题、
跟踪关注的股票和指数，或用有版本记录的策略与数据验证投资想法。研究对话、策略、回测结果和模拟交易
记录保存在个人工作区，便于复查数据来源和重现研究过程。

> **个人非商业研究源码公开项目，不是 OSI 开源项目。**
> 仅允许自然人为本人进行非商业学习、研究和模拟测试；**禁止机构使用、商业使用和任何
> 实盘交易，包括个人自有资金实盘及将软件输出用于真实交易。**
> 软件和 AI/回测输出不是投资建议或收益保证。在适用法律允许范围内按现状提供、限制责任，
> 不排除法律规定不得免责的责任。详见 [完整许可](LICENSE) 和 [风险说明](docs/legal/LICENSE_FAQ.md)。
>
> 维护者保留对其有权授权部分另行商业/机构授权的权利。贡献者保留版权，但代码合入须有
> [贡献授权](CONTRIBUTOR_LICENSE_AGREEMENT.md)；[第三方许可](THIRD_PARTY_NOTICES.md)不被覆盖。
> 授权联系入口：[jefison-x](https://github.com/jefison-x)。

<!-- byq:clean-break-current-phase=17 -->
<!-- 历史阶段标记供项目一致性检查使用。 -->
<!-- byq:current-completed-phase=97 -->

当前架构采用 [BYQ 0.10 Clean Break](docs/clean-break/adr/README.md) 基线。当前已完成 Phase 17 的
[限定范围技术验收](docs/clean-break/phase17-final-acceptance-20261102.md)。开发阶段和历史进度见
[项目状态](docs/roadmap/STATUS.md)，发布及候选版本见 [GitHub Releases](https://github.com/jefison-x/BeyondQuant/releases)。
本地候选版本的功能范围、升级与回退步骤见 [0.9.7-rc2 说明](docs/releases/0.9.7-rc2.md)。

## 产品架构与研究流程

DeepSeek Harness（DSH）负责分析和选择工具。BYQ 负责身份、权限、审批、数据覆盖和业务结果的持久化。
浏览器通过 Gateway 的 Product API 操作产品，研究助手通过 BYQ MCP 调用量化领域能力。

```mermaid
flowchart TD
    Web["浏览器 · 小巴与研究工作区"] --> Gateway["Gateway · Product API"]
    Gateway -->|启动或接续研究| Adapter["Runtime Adapter"]
    Adapter --> DSH["DeepSeek Harness"]
    DSH -->|调用量化工具| MCP["BeyondQuant MCP"]
    MCP --> Backend["BYQ Backend · 权限、审批与持久化"]
    Gateway -->|工作区与业务操作| Backend
    Backend --> Center["数据中心 · 检查数据覆盖"]
    Center -->|支持范围有缺口| Worker["Data Worker · 后台补数"]
    Worker --> Provider["Tushare API"]
    Worker -->|入库并复查| Center
    Center -->|已核验数据与版本| Backend
    Backend -->|补数就绪且允许自动接续| Gateway
    Backend -->|获批的回测冻结输入版本| Backtest["Backtest Worker"]
```

数据已就绪时，助手直接读取。遇到支持范围内的缺口，补数和覆盖检查可在后台继续。
启用自动接续时，核验通过后小巴会在原会话复读对应版本并继续回答，关闭页面也能完成。
用户可停止续研或在个人偏好中关闭自动接续。需要批准的回测等操作仍由用户在审批中心确认。
详见[补数与续研规则](docs/architecture/adr/ADR-0119-automatic-research-after-data-preparation.md)
及[架构边界](ARCHITECTURE.md)。

## 当前能力

- Browser Product Plane：提供持久化用户名/密码会话和按 owner 隔离的 Product API
  访问。
- Gateway 通过 Runtime Adapter 调用 DSH，界面从 Product API 读取会话和业务状态。
- BeyondQuant MCP 是唯一的 Agent-to-Domain 能力边界。
- PostgreSQL 是 BYQ 唯一的 domain store，并提供逻辑迁移及备份/恢复工具。
- 支持 ResearchTask、Experiment、Artifact、Approval、因子研究、策略草稿/版本、
  确定性的 signal-snapshot Backtest、Stock Pool，以及仅模拟的 Paper Trading 领域。
- 提供 Vue 产品工作区，覆盖研究、策略、Backtest、Stock Pool、Paper Trading、
  资产/设置、Data Center、Plugin Center 和受保护的运维界面。
- 提供按 owner 隔离的加密模型凭证、profile 和 Product Agent binding；规范化的
  workspace 资产传输；以及受平台 Approval 优先级约束的个人 Agent Policy
  preset/rule。
- 九个响应式管理员运维工作台，由有界 Product API projection、规范化 DSH
  runtime/usage 计量及带审计的监控阈值支撑。
- 仅使用 Tushare 的 Data Center：提供加密只写凭证、不可变 `L/P/D` 股票主数据
  snapshot、由 catalogue/Stock Pool 驱动的持久化日线同步任务、真实增量刷新、
  如实的 PostgreSQL coverage 审计，以及由可信交易日历驱动的全市场日同步 worker。
- 支持会话按需补齐范围内的个股数据，以及[沪深 300、中证 500 最长十年的指数日线和交易日历](docs/architecture/adr/ADR-0120-conversation-index-history-preparation.md)。
  已核验的数据可供研究读取和已授权的回测复用。回测保存所用数据版本。
- [中证 500 最近五年的历史估值](docs/architecture/adr/ADR-0121-conversation-index-valuation-preparation.md)覆盖
  PE、PE TTM 和 PB。普通用户补数、原会话续研和回测复用均已在隔离测试环境验收。
- 在隔离、无凭证的 Pandas 环境中执行信号；冻结规范化 bar，并为已批准的策略版本
  和 Backtest 生成不可变、规范化的 `signal_snapshot` Artifact。
- 基于内容寻址的前复权研究输入，同时保留原始执行 bar、持久化复权因子，并按声明
  日期结算已实现的分红和送转行动。
- 闭合的基准、历史指数成分、日估值和财务指标输入，具备 point-in-time、
  no-look-ahead readiness 及运行前修复能力。
- 独立、无 Provider/模型凭证的可信 LightGBM CPU Worker，使用固定 Python/LightGBM/NumPy
  profile，从冻结股票池和市场输入生成可审计 FeatureSnapshot 与 native-text ModelArtifact。

## 当前限制

- 项目仍处于预发布阶段。团队邀请、工作区共享和商业控制面暂不在产品范围内。
- 自动补数受数据能力、供应商权限和时间范围限制。数据尚未发布、授权不足或缺少支持时，
  研究结果应说明实际可用范围和缺项。

基础 Compose topology 需要 `BYQ_MCP_TOKEN` 等内部服务 secret 和 bootstrap
兼容配置。Provider secret 仍由 Backend/Runtime Adapter 持有，绝不能暴露给 DSH、
MCP、Gateway response 或 frontend code。无密钥 CI 和 smoke test 不得嵌入真实凭证。

参见 [ADR-0002](docs/architecture/adr/ADR-0002-initial-runtime-topology.md)、
[ADR-0003](docs/architecture/adr/ADR-0003-gateway-dsh-runtime-integration.md)、
[DSH 集成方案](docs/architecture/dsh-runtime-integration-options.md)、
[实施计划](docs/roadmap/IMPLEMENTATION_PLAN.md)和
[开发流程](docs/DEVELOPMENT_WORKFLOW.md)。

本项目的架构规则具有规范性。修改前请阅读
[ARCHITECTURE.md](ARCHITECTURE.md) 和 [AGENTS.md](AGENTS.md)。
