# 第五批 A2 断网再资格 · 2026-12-22

> 本页保留阶段性实验记录。当前服务代码、复验命令与采用决定见[第五批正式服务复验](service-qualification.md)。

**NO-GO。** 官方 rc4 在保真修复配置语法后可以创建 ACP 会话，但普通研究入口有六个子代理工具和一个 PDF 工具加载失败。判断根的签名绑定成功不覆盖普通研究入口。保留现行 rc2，不推进 A3/A4，不启用模型重试。

## 可复现范围

从 #470 合并后的独立工作树运行 `python3 -B docs/evidence/adr-0133/requalify-acp.py`。需 PyYAML、Docker 和脚本指定的本地 linux/amd64 镜像。退出 0 表示复现所列阻断，不能作为升级通过信号。脚本核对镜像内来源标记或提交、Node、包与 CLI 版本、lockfile、配置和预期错误集合，插件错误变化时需重新判定。镜像不可用时停止，不能换用同名浮动标签。

两版来源和 lockfile 与[第一批记录](qualification.md)一致。本次重新核实官方标签 dsh-v0.3.0-rc.4 指向 22a53e17f6b4c38096bfa655da76c46f2f9887b3。镜像内 git HEAD、pnpm lockfile 和 Node 分别实测为该提交、e2566702…97335f62 和 v24.24.0。现行镜像内来源标记 639ed015…aa3f84，lockfile 80fe05ea…d5ba9b1，Node v24.21.0。两镜像在脚本中按完整镜像 ID 固定，候选是上游构建，未纳入 BYQ 三角色发布链。

脚本从现行 profile 在内存中生成临时 patch，旧版双引号长文本改为单行 JSON 字符串，重新解析全部字段比较。以显式禁用 agent-team 和 tool-agent-team 替换两条已退休的禁用项，继续禁用 tool-subagent-control。保留现有权限、子代理工具列表及角色内容。Product 临时 patch SHA256 为 `c67513d3641810ad652bc76a943b42eae1af2d41fbcd9a7a1b141999c0d7847c`，Judgment 为 `1bc4b4c9d27b757ee1f12d63ef60c839a792e708ba06471f71a6d2f2ccdc0c34`。实际执行 `--profile acp --dump-config` 无缺失项告警，两个版本合成配置中的六段 persona 逐字相同。headless 的 authorization 默认差异未在 ACP 复现。候选 fs-observation-policy 默认禁用，工具、文件与新插件的实际可达性仍需逐项验证。

## 8 组 ACP 初始化与创建会话

每组用新容器，UID 10002，无外部网络、无特权能力，只读挂载 BYQ 插件、技能和[探针](acp-session-probe.mjs)。使用临时容器写层、随机测试密钥、容器内回环 MCP 空工具列表，不接入提供商，不发送 prompt。首次只读根与 /tmp 内存挂载组合出现原生加载器错误，未计作产品失败。当前结果不覆盖部署文件系统限制。

| 角色 | 合法身份，两版各一次 | 错误 actor，两版各一次 |
| --- | --- | --- |
| Product | 发现客户端与签名根客户端分别列出工具，签名、身份字段和根绑定相符 | 身份插件报错，仅有发现客户端，无签名请求、无根绑定 |
| Judgment | 仅判断专用签名客户端列出工具，任务、调用标识和根绑定相符 | 身份插件报错，无 MCP 请求、无根绑定 |

所有组均收到协议 1 初始化和 session/new 回应。错误身份也能拿到原生会话 ID，因此必须继续核验绑定文件。探针核对文件类型、权限、大小、内容与原生 ID。未运行真实 Adapter、Backend 授权、业务写入、已持久化会话恢复或撤权测试。本结果不能证明实际工具可调用或完整隔离。

## 必须修复的差异

1. rc4 的 `packages/subagent/tool-subagent/src/index.ts` 在注册时拒绝 persona 和 toolFilter。五个研究代理和 research-judgment-turn 实测均在 persona 处失败。去掉 persona 仍会触发同一处 toolFilter 检查。ACP 合成树中 agent-preset-registry 默认禁用。不能删除白名单、允许模型自行选择角色或回落到父级权限。
2. 现行 byq-pdf-read.js 依赖 `@deepseek-ai/dsh-web-fetch-http/src/network.ts`。候选包已无该模块，rc4 Product 实测导入失败。必须先证明公开地址校验、解析后地址绑定、重定向逐跳复核、代理策略和资源上限仍有效。禁止放开任意网络读取。
3. 两版都报告 typert、typert-gateway 导入失败。它们是共同基线问题，不能归为 rc4 新回归，也不能计作插件清单合格。需独立检查构建产物和实际依赖。

后续按 [ADR-0133 研究权限决策](../../architecture/adr/ADR-0133-dsh-030-qualification.md) 处理候选边界。三角色身份、完整代理权限、原生失败恢复、取消、记账与重启仍未通过整链资格。A3 rc2 → rc4 单向迁移和 A4 浏览器仅在前置通过后开展。

后续验证见[候选插件构建及 PDF 回归](plugin-results.md)和[业务授权与撤权对照](business-authorization.md)。上述原始配置的失败结果保留为对照。
