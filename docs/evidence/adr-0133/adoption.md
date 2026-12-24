# BYQ 0.9.7 正式配置回归

2026-12-24，维护者接受 [ADR-0136](../../architecture/adr/ADR-0136-acp-child-task-assignment.md) 并同意 [ADR-0133](../../architecture/adr/ADR-0133-dsh-030-qualification.md) 采用 rc4。本文记录开发分支验证。生产部署和发布审批另行处理。

## 可复现范围

从仓库根目录执行。使用本地已构建的统一镜像 ID，禁止可变标签。测试只使用临时数据库、随机卷、隔离网络和合成研究请求。浏览器使用本地 Chrome。模型调用使用隔离的协议夹具或本地传输替身，未读取生产密钥。本次回归不更新原有真实模型完成率统计。

```bash
set -euo pipefail
D=docs/evidence/adr-0133
export ACP_RELEASE_IMAGE="${1:?pass sha256 image ID}"
python3 -B "$D/check-candidate.py" "$ACP_RELEASE_IMAGE" --release
python3 -B "$D/release-smoke.py" "$ACP_RELEASE_IMAGE"
bash "$D/pdf-regression.sh"
bash "$D/business-probe.sh" regression
bash "$D/business-probe.sh" component
bash "$D/adapter/matrix.sh" "$ACP_RELEASE_IMAGE"
PROBE_NATIVE=1 bash "$D/adapter/matrix.sh" "$ACP_RELEASE_IMAGE"
CANDIDATE_IMAGE="$ACP_RELEASE_IMAGE" bash "$D/judgment-flow/run.sh"
bash "$D/adapter-retry/run.sh" --release
bash "$D/domain-flows/backtest-auto-run.sh"
bash "$D/domain-flows/ml_approval_run.sh"
bash "$D/a3/run.sh" --five --a4-upgrade
bash "$D/a3/run.sh" --five --a4-upgrade --slow-root
bash "$D/a3/run.sh" --five --a4-rc4 --deny
bash "$D/a3/direct-training.sh"
```

## 版本及运行边界

- 官方版本 `dsh-v0.3.0-rc.4`，提交 `22a53e17f6b4c38096bfa655da76c46f2f9887b3`，pnpm 锁摘要 `e2566702685d96e83685703a4f8e2fc0c28c812199432428169f238a97335f62`。
- Node 24.24.0。正式 Product 和 Judgment 配置、插件、Runner、Adapter 及部署身份均与仓库输入逐项核对。三个角色共用镜像，运行权限分别设置。
- [历史研究结果](direct-training.md)记录采用前的决策依据。此次只做原会话单向接续。禁止旧根重放及无证明接管。模型整轮默认无限额，用户显式限额仍生效。ADR-0131 另行决策，未启用步骤重试。

## 本地验证边界

- 正式镜像的 Compose 检查使用默认解析出的三个服务，替换镜像引用为同一 ID，去掉外部依赖、构建项和自动重启，创建隔离网络与临时卷，并在旧卷预置标记。真实 Gateway、MCP、Backend、Worker、PostgreSQL 与浏览器由集成测试分别启动。
- 首次上游完整 TypeScript 编译在本机内存不足时退出 137。受限构建模式使用上游 `benchmark-emit` 生成运行产物，完整上游类型检查不计为通过。前端的 Vue 类型检查独立执行。
- rc4 自带的 HTTP provider 允许内网地址，隔离回环测试曾观察到连接被拒绝。正式策略对原生 `web_fetch` 一律拒绝，普通网页正文下载暂不可用。PDF 走独立的公开地址校验与连接固定逻辑。主助手、市场研究角色和技能说明均要求优先查阅搜索结果与官方 PDF，无法核实的正文作为证据缺口。搜索凭证沿用 ADR-0115，本轮不对外搜索。
- 浏览器升级只用 rc2 原始卷，新 Adapter 通过既有 replacement-binding 接口验证后写入 rc4 卷。终态、同一请求的回执、持久消息和浏览器消息顺序分别核对。测试仅在原键核对成功且每次提交恰好收到一份 Adapter 接受记录时接受丢失的 HTTP 回包。

## 构建记录

统一 Dockerfile 在 `official-dsh` 阶段固定上游提交和 pnpm 锁文件，构建原生模块、host、desktop、Typert 与 API Gateway。该阶段在本地实际生成 `sha256:e3bfa85724518ff8968b23e577bf2804f7ffc19dd311f287f9768f6fd60409a8`，Node 搜索中断与 GC 检查 6/6 通过。为复用已经完成的阶段并纳入最新策略和 Adapter，最终组装采用本机 Buildx 的 Docker driver，按该 ID 引用前一阶段，最终阶段与 `services/acp_unified/Dockerfile` 的第二个 FROM 起逐字一致。两阶段均由权威版本解析器提供构建参数。可从头构建同一配方，镜像 ID 以实际生成结果为准。

```bash
python3 -B - <<'BUILD'
import subprocess
from pathlib import Path
from scripts.dsh.acp_build import build_environment
from scripts.dsh.authoritative_version import load_authoritative_version
args = build_environment(load_authoritative_version(Path.cwd()))
cmd = ["docker", "buildx", "build", "--load", "-f", "services/acp_unified/Dockerfile",
       "-t", "byq-acp-rc4-qualification:local"]
for key, value in args.items():
    cmd.extend(["--build-arg", f"{key}={value}"])
subprocess.run([*cmd, "."], check=True)
BUILD
```

## 配套回归

| 范围 | 实测结果 |
| --- | --- |
| 版本解析、构建与发布契约、架构、CI 和开发清理 | 10 组 239 项通过，含旧卷、新卷和审批回执保护 |
| 统一镜像与进程隔离 | 单镜像契约 8 项、入口 7 项。启用正式 no-new-privileges 后，Product Runner 22 项、Judgment Runner 10 项、镜像内策略 2 项通过。未带该选项的测试容器被进程安全前置断言拒绝 |
| Adapter 测试套件 | 1057 通过，104 跳过，1 项弃用警告。将本次源码、测试与 Backend 指令文件只读挂载到隔离测试容器，未把跳过项列为通过 |
| 前端 | 76 个文件共 406 项通过，vue-tsc 与 Vite 构建通过。重复到达的已保存回答按工作流序号去重 |
| Backend 与 MCP | 权限轮换、签名凭据和待处理权限 42 项通过。组件测试覆盖 9 类写入、5 类未知结果、6 类拒绝、9 类读取 |
| 回测与训练 | 回测 5 项通过，训练经撤权、恢复、并发投递和收据丢失后仅执行一次，核验产物通过 |

## 统一镜像实测

本地镜像索引 `sha256:6573a166f0c212aced7a53cb4f57dc4395b0f3c725939f31bbffcb51e64bab2f`，Linux 运行清单 `sha256:1589147967e8391256a65f81f8f9282beae8f69e7457012f9c807176b33fd224`。以下结果均在这份镜像上取得，未用开发调试镜像代替。启动时等待 Docker 完成解包，不能以标签首次可见代替镜像可运行。

| 流程 | 退出码 | 观测 |
| --- | --- | --- |
| 安装身份与 ACP | 0 | 正式 patch、部署身份、锁、Adapter、Runner、插件及技能摘要匹配。Product 与 Judgment 分别通过有效和无效身份检查，五种 preset 分别通过 |
| Compose 三角色 | 0 | 同一镜像三个健康实例，Adapter UID 10002。模拟已有 rc2 Compose 标签和标记文件，旧卷只读可见，rc4 卷可写且不含旧标记，审批回执可写 |
| PDF、OCR 与网络 | 0 | 27 项通过，覆盖地址固定、解析取消、扫描页、OCR 进程退出及慢流超时 |
| rc2 → rc4 浏览器 | 0 | 原链接进入待补数会话。暂不可用时追问返回 503 并保留草稿。恢复后定时器和主动追问共两次不同请求，两份直接回执。对原需求仅提交、认领、绑定、读取各一次。两个 AgentRun，六条已结算调用。提示消失后迟到等待回执没有令其重现，刷新后回答、草稿与顺序正确 |
| 原生五角色 | 0 | 行情、因子、策略、回测、ML 的原生子代理通过签名 MCP 读取获分派资源。伪造协调者角色在工具执行前被拒，撤权后的读取被拒。市场用例实际触发 PDF 私网拒绝及原生 HTTP 工具拒绝 |
| 独立判断 | 0 | 成功、取消、撤权、无有效清理证明、重启接续、已写结果恢复均通过。核对已完成结果没有新增模型请求，原研究计划未重复推进 |
| 官方模型路由与用量 | 0 | 不覆盖正式静态 profile，按根验证动态模型选择。非法参数只请求一次且不误报成功，缺失用量记为未知，调用上限和工具上限分别观察到 1、2 次模型请求，含缓存明细 |
| 授权生命周期 | 0 | 五角色均经 Adapter 自动签发，拒绝跨租户分派，撤权后重启和显式交接不会恢复已撤权限，取消研究后自动撤权 |
| 审批后停模 | 0 | Adapter 和模型停止后重启 Gateway，原会话精确审批，训练只完成一次，产物校验通过。初始请求 4 次，输入 32、缓存读取 8、输出 20 个 token，审批后新增请求 0 |
| 自动续研权限 | 0 | 默认 → 只读补数 → 默认。第二次补数请求在 MCP 前被拒。三次独立提交、三次直接回执，刷新后五条消息顺序正确，原需求只产生一次日线读取和一份回答 |
| 升级时延迟登记 | 0 | 在真实 Backend 暂缓新根的生命周期写入，收到四次同根同键的无副作用拒绝后放行。只成功登记一次。两次不同提交都获直接回执，追问、草稿和迟到提示检查通过。业务写入、授权、审计和结算次数与正常组一致 |

## 登记竞争与复验

更新研究提示后的第一次升级测试中，补数完成后第一次工具调用返回 `agent_conflict`，浏览器 120 秒内未收到回答。Gateway 日志还记录了一次目录请求超时。原始日志未保留 409 详情，不能据此断定初次失败的唯一原因。

另行构造了可复现的登记竞争。MCP 使用原始请求体和凭据，在 Backend 明确表示尚未登记本轮根运行时才等待。原有 100、250、500 毫秒三次等待下，连续四次登记前拒绝会让测试得到 409，预期为 201。新增 1000、2000 毫秒两次等待，总退避时间最多 3.85 秒，不含网络时间。只对有原始幂等键的根登记启用。无关冲突、子代理、授权和业务执行均未放开重放。没有新增模型调用。MCP 构建与 `npm run test:component` 通过。

补充的持续拒绝测试覆盖全部五次等待，六次请求后仍为 409 即停止。真实延迟组通过后，普通组再次遇到目录请求超时，未取得完整回答。Gateway 的 SSE 生成器在处理 `session.closed` 时会同步调用会话目录，阻塞事件循环。集成环境转发 Backend 请求的协程也运行在这个循环上，因此可能一直等到 HTTP 超时。活跃与归档两种会话的回归测试在修复前均检出阻塞。改由 `asyncio.to_thread` 执行原有的所有者、工作区、会话及 trace 校验，仍按顺序等待校验完成后再投影事件。Gateway 的用户会话、生命周期投递、接续权限、恢复、任务调度和事件存储套件 259 项通过，1 项弃用警告。

修复后使用同一镜像和更新的 Gateway、MCP 重新运行普通升级、延迟登记、自动续研拒绝和审批停模四组，全部退出 0。两组升级均观察到两个原始请求、两个直接回执和一份补数回答。表中给出各流程最后一次完整运行的计数。未完成的中间运行未计入通过。

## 本地评审

独立测试通过 160 项轻量检查，与上表存在重叠。独立审查及 MCP、Gateway 增量复审均通过。负责人复核通过，结论限 0.9.7 分支的默认运行配置和隔离回归。未运行远程 CI，未合并或部署。第六批原生坏参数恢复仍需单独处理。
