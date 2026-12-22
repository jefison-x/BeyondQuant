# ADR-0133 A1/A2 资格记录

2026-12-21。仅隔离开发工作树与断网容器；未访问生产、模型或业务数据。候选 `/tmp/byq131-review` 是无 Git 元数据的预备快照，关键文件已以官方精确提交的 raw 内容重新校验；不能由该快照单独证明整个源码树来源。

| 项目 | 现行 0.2.0-rc.2 | 候选 0.3.0-rc.4 | 资格 |
| --- | --- | --- | --- |
| 官方标签提交 | `639ed015397290b3745d163aafe02ffee4aa3f84` | `22a53e17f6b4c38096bfa655da76c46f2f9887b3` | `git ls-remote` 官方仓库 PASS |
| `pnpm-lock.yaml` SHA256 | `80fe05eae33582ae26839afd05f1965f9b0e4be11034ddf9797af6085d5ba9b1` | `e2566702685d96e83685703a4f8e2fc0c28c812199432428169f238a97335f62` | 现行配置锁定；候选与官方 raw 匹配 |
| 角色镜像 | adapter、ordinary、judgment 同版 | 官方上游镜像已构建；BYQ 三角色组合仍需同源构建并校验 | BYQ 候选 NOT_RUN |
| Python 依赖 | `requirements.acp-candidate.lock` 固定 Pydantic 等；Dockerfile 另装 FastAPI/httpx/uvicorn/pytest | 需生成完整精确锁及 `pip check` | 候选 NOT_RUN |
| ACP 会话、取消、事件、压缩、子代理 | 现行运行路径 | 可能存在协议/行为变化 | 差异合同及整链 NOT_RUN |
| MCP 身份、授权、Judgment 隔离 | 现行 Product profile 和独立 Judgment profile | 需验证实际插件加载与两个准入路径 | NOT_RUN |
| 非法工具参数 | 旧镜像断网夹具复现终止 | 断网翻译器返回 `INVALID_TOOL_ARGUMENTS`，无工具派发 | 局部 PASS；原生重试整链 NOT_RUN |
| 原生重试 | 普通动态配置与 Judgment 配置均锁定 `maxRetries: 0`，兼容层校验 | 默认重试码含 `INVALID_TOOL_ARGUMENTS`；需要实际配置和逐步上界验证 | NOT_RUN |
| 持久状态回退 | 现行可读 | 新版写入后旧版读取、同会话重复打开 | NOT_RUN；升级阻断 |

## 可复现的断网实验

旧镜像：

```sh
docker run --rm --read-only --network none --pull never -i --entrypoint node \
  -w /opt/dsh-runtime byq-dev-4afbb9e30c-acp-unified --input-type=module \
  < docs/evidence/adr-0131/reproduce.mjs
```

退出 0，输出 `Baseline reproduced. No tool dispatched.`。候选快照经官方 `22a53e1` 的 lockfile SHA256 和 `packages/llm/llm-deepseek/src/translate.ts` SHA256 `5a4a7493cc57cac1c04140f8277dccff3129520d93ba3e518edef9a4c3a4c9c9` 逐文件校验后：

```sh
docker run --rm --read-only --network none --pull never -i --entrypoint node \
  -v /tmp/byq131-review/dsh-v0.3.0-rc.4:/upstream:ro -w /upstream \
  byq-dev-4afbb9e30c-acp-unified --experimental-transform-types --input-type=module \
  < docs/evidence/adr-0133/tool-input-smoke.mjs
```

退出 0，输出 `RC4 INVALID_TOOL_ARGUMENTS verified. No tool dispatched.`。夹具检查合法分片 `finish`、非法尾逗号，以及 `null`、数组、数字、字符串四种非对象参数均以 `INVALID_TOOL_ARGUMENTS` 拒绝；它没有工具派发路径，因此该输出仅描述夹具行为。其 loader 只载入翻译器及最小依赖；不证明插件、重试、ACP 会话或 Product 路径。直接把此候选夹具套旧源码会因目录布局不同 `ENOENT`，因此旧版使用其镜像内既有夹具。

## 阻断与后续

优先完成 A2 的同一组断网事件并列整链验证，核对错误码传输、重试逐次收据、取消及清理；再做 A3 隔离状态与回退、A4 浏览器。风险等级：持久格式及回退 **高**，身份/授权与未知业务结果 **高**，ACP 事件及生命周期 **中高**，单独工具参数翻译 **中**。在所有高风险项通过前暂缓采用候选。

## A2 第二次检查：现行兼容合同与候选源码差异

在现行隔离 ACP 镜像中以 `--network none --read-only`、只读挂载本工作树的 Runtime Adapter 与 contracts，运行 `test_dsh_acp_compatibility.py` 及 `test_dsh_budget_semantics.py`：**48 passed, 2 skipped，exit 0**。主机 Python 没有 pytest；容器首次因只读根缺少临时目录未启动测试，随后以独立 `--tmpfs /tmp:rw,noexec,nosuid,size=64m` 运行通过。此结果只覆盖现行 BYQ 合同，不覆盖候选镜像。

```sh
docker run --rm --read-only --network none --pull never \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m \
  -v "$PWD/services/runtime-adapter:/study/service:ro" \
  -v "$PWD/packages:/study/packages:ro" \
  -e PYTHONPATH=/study/service:/study -w /study \
  --entrypoint python byq-dev-4afbb9e30c-acp-unified \
  -B -m pytest -q -p no:cacheprovider \
  service/tests/test_dsh_acp_compatibility.py \
  service/tests/test_dsh_budget_semantics.py
```

候选的 `packages/api/session-controller/src` 相对旧版有 38 个文件差异（2,852 行新增、1,771 行删除的 `git diff --no-index --stat` 读数）。`client/contract/sessions.ts` 增加 Session retained facets、connection 选项、`create.agentPreset`、`fork.allowMigration`；`refresh` 注释也加入 migration 延迟语义。这些是**静态兼容风险**，不是 BYQ 现有调用失败的证据。尤其需在候选上实测旧会话加载、同会话重复打开、长会话压缩、取消与回退读取。该快照无 Git 元数据，差异表尚未逐文件核对官方来源，不能作为候选全树资格。

BYQ 候选构建、ACP 整链、插件加载、MCP 授权、子代理、重启、A3/A4 均 **NOT_RUN**。当前仍是暂缓升级。

## A2 候选构建前置约束

`scripts/dsh/authoritative_version.py` 的 `RELEASE`、兼容族映射和 profile 根均精确固定于 `dsh-v0.2.0-rc.2`；`acp_build.py` 在构建前校验 manifest 与所有 profile/identity 文件，Dockerfile 再校验官方提交及 lockfile。该现行路径不能仅替换 tag 构建候选。为候选建立隔离的版本身份、profile 和兼容合同前，三角色候选镜像仍 **NOT_BUILT**；不应绕过 resolver 或使用旧版身份文件声称候选合格。此为资格工作未完成的前置项，并非已证实上游构建失败。

候选上游源码表明 `retryPolicy` 属于 provider，`dsh-llm-retry` 是执行插件；默认可重试码含 `INVALID_TOOL_ARGUMENTS`，但 BYQ 普通与 Judgment 的实际动态配置均锁定 `maxRetries: 0`。必须在候选实际组合中确认插件加载、逐步骤重试收据、整轮预算及停机保护。源码阅读不能替代这些运行证据。

## A2 BYQ profile 解析对照：候选阻断

以同一 BYQ `acp-0.2.0-rc.2` profile 文件只读挂载，分别在现行隔离镜像与已固定官方提交的候选上游镜像运行官方 CLI `--profile headless --patch <profile> --dump-config`，容器 `--network none --rm`，临时 DSH_HOME。对照仅检查配置解析；它不加载 BYQ Adapter、MCP 或真实 Agent。

| Profile | 现行 0.2.0-rc.2 | 候选 0.3.0-rc.4 |
| --- | --- | --- |
| Product | exit 0，输出配置树 | **exit 1**，`YAMLParseError: Missing closing "quote`，指向 `byq-product.patch.yml` 第 524 行第 7978 列 |
| Judgment | exit 0，输出配置树 | exit 0，但报告 patch entry `tool-subagent-list-agents` 与 `tool-ralph` not found |

复现命令（在本工作树根目录执行；替换 profile 文件名即可测试 Judgment）：

```sh
docker run --rm --network none --pull never --tmpfs /tmp:rw,nosuid,size=64m \
  -v "$PWD/plugins/dsh-byq/profiles/acp-0.2.0-rc.2:/byq-profiles:ro" \
  -e DSH_HOME=/tmp/dsh-home --entrypoint node \
  byq-dev-4afbb9e30c-acp-unified \
  /opt/dsh-runtime/apps/cli/lib/bin.js --profile headless \
  --patch /byq-profiles/byq-product.patch.yml --dump-config
docker run --rm --network none --pull never --tmpfs /tmp:rw,nosuid,size=64m \
  -v "$PWD/plugins/dsh-byq/profiles/acp-0.2.0-rc.2:/byq-profiles:ro" \
  -e DSH_HOME=/tmp/dsh-home --entrypoint node \
  byq-adr133-upstream-rc4:qualification \
  /opt/dsh/apps/cli/lib/bin.js --profile headless \
  --patch /byq-profiles/byq-product.patch.yml --dump-config
```

这证明**现有静态 Product profile 不能直接由候选 CLI 解析**；`services/runtime-adapter/app/continuation_budget.py` 的动态分支读取该源 profile 后追加 overlay（其中一个分支仅替换受控 header），所以附加 overlay 不会自动解决原始解析问题。仍不能断言经过候选适配的新版 profile 必然失败。Judgment 的缺失 entry 提示也未证明安全禁用仍完整，需逐一审查实际组合。现行 profile 和 Product 路由未改动。按工程流程对未文档化的 DSH 兼容变化停止受影响的候选整链准入；可继续隔离分析和 Proposed ADR。需要在新资格 profile 中修复解析、比较最终配置及插件身份，再运行三角色启动、授权和会话测试。不得以 `--dump-config` 退出 0 代替插件加载证据。

限于诊断，在 `/tmp` 的副本将第 524–556 行这一段跨行双引号 `persona` 转为 YAML 折叠块并调整缩进；候选 CLI 随即 `--dump-config` exit 0，但仍报告上述两个缺失 entry。这支持解析器对旧 profile 写法的兼容差异定位；**未验证 persona 字节语义相同、插件加载或安全准入**，临时副本未进入 Product 镜像，也未修改现行 profile。不能把这一临时变换当成采用修复。

后续语义核查发现该折叠块实验使首个 `persona` 多出两个反斜杠（PyYAML BaseLoader 解析值长度 17118→17120），因此它**不满足文本保真**。新增仅用于诊断的 [`profile-parse-probe.py`](profile-parse-probe.py)：从现行解析结果生成单行 JSON/YAML 双引号标量，重新解析后断言六个 persona 字符串逐字相同。生成到 `/tmp` 的候选文件在 rc4 `--dump-config` exit 0，仍有上述两个缺失 entry 提示。该保真检查使用 PyYAML，尚未比较 DSH 两版运行时实际传入模型的最终文本，不构成 Product profile 迁移。

独立 Tester 复验了正例及拒绝源码路径、现有文件、符号链接、悬空符号链接和相对路径的负例；输出文件权限为 `0600`。独立 Reviewer 指出的覆盖源码风险已通过只允许 `/tmp` 下新文件和独占、禁止跟随链接的创建方式修正。两项审查均 PASS，仍仅限解析诊断。

候选输出还新增基础配置中的 `agent-team` 与 `tool-agent-team` 条目；现行同一对照输出无这两个 ID。候选配置树里它们没有 `disabled: true`，但尚未证明其实际加载或权限。上游源码 `packages/team/agent-team/src/index.ts` 的 `defaultEnabled` 为 `false`，`packages/team/tool-agent-team/src/index.ts` 按 root Session mode 注册团队工具，因此**配置树存在不等于模型可用**。对 Product DSH 的工具暴露和 Engineering 隔离仍按高风险待核处理；候选资格 profile 应显式禁用这些新入口并在实际运行时核验。旧 `tool-subagent-list-agents` 已并入 `tool-subagent-control` 的注册路径，而现行 BYQ Product profile 会禁用后者；旧 `tool-ralph` 在候选基础配置中不存在。对两条 missing-entry 提示仍需用实际插件和工具清单确认禁用效果。

## 当前升级裁决：NO-GO

**对现行 BYQ 配置直接切换到官方 `dsh-v0.3.0-rc.4`：不可升级。** 这不是“尚未决定”：已复现的 Product profile 解析失败阻断普通研究入口；现行统一 ACP 测试镜像 Node `v24.21.0` 不满足候选的最低 Node 版本；候选专用三角色身份/profile/构建、实际授权和插件清单尚未完成资格验证。A3 旧→新→旧数据回退及 A4 Gateway 浏览器流程均未运行，因 A2 前置失败不应强行继续。上游构建和 120 项测试 PASS 只证明官方 DSH 的定向能力，不解除 BYQ 阻断。

此裁决只针对**当前直接升级**，不声称 rc4 永久不可采用。以后若要重新评估，须先有接受的候选边界决策、保真且无缺失安全 patch 的 profile、符合版本要求的精确 Node/DSH 三角色镜像和实际插件/授权负例；再完成 A2 整链、A3 双隔离栈回退、A4 真实 Product API 浏览器。任一身份、租户、未知业务结果或回退失败均继续 NO-GO。当前推荐维持 `0.2.0-rc.2`，在独立工作中处理不依赖升级的用户体验问题。

## A2 官方上游候选构建与定向测试

重新从官方 GitHub `dsh-v0.3.0-rc.4` 浅克隆到独立 `/tmp/byq-adr133-official-rc4`，Git HEAD 为 `22a53e17f6b4c38096bfa655da76c46f2f9887b3`，工作树干净，lockfile SHA256 为 `e2566702685d96e83685703a4f8e2fc0c28c812199432428169f238a97335f62`。这是带 Git 元数据的官方候选来源，取代预备快照作为后续资格输入。

首次构建探针沿用保留的每角色 ACP Dockerfile 的 Node 22 基础镜像；安装后显示官方候选 `package.json` 要求 Node `^24.22.3 || >=26.13.1`，实得 `v22.23.3`。现行统一 ACP 测试镜像另经 `node --version` 实测为 `v24.21.0`，也低于候选要求。已主动取消该不合格编译（exit 130），不能算上游构建失败或通过。之后将[独立上游资格 Dockerfile](Dockerfile.upstream-qualification) 固定至 Node 24 镜像摘要 `sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202`；实际 Node `v24.24.0`。官方源码、提交、lockfile、冻结 pnpm 依赖、原生模块与 host libraries/CLI 构建均通过，镜像 ID `sha256:bd4b3056a7f78e2ab94fa8b7f6f9fb8b8c30f1ae8f732ceb02ed79229f159d76`，linux/amd64，1,260,049,485 字节。独立 Tester 在该镜像复验下列 120 项测试。独立 Reviewer 指出 Dockerfile 只查 HEAD 和 lockfile 时可能容纳改动源码；已追加最终 Git 工作树洁净校验并重建，最终镜像 ID `sha256:0bdf885463b847c1c6a28d2e81ccceb7a2e2d9529eb94a619ec439280442d8ec`，该最终镜像的四组测试重跑为 **120 PASS**，构建层重用前次测试镜像的依赖与 CLI 构建层。本镜像**仅为官方 DSH 上游资格**，没有 BYQ Adapter、profile、MCP 身份或三角色组合，也不是可部署 Product 镜像。

该镜像中使用 `--network none --rm` 运行官方 Vitest：

| 定向套件 | 结果 | 边界 |
| --- | --- | --- |
| `packages/llm/llm-deepseek/tests/stream.spec.ts` | 50 PASS | 流与参数翻译；无 BYQ 工具派发 |
| `packages/llm/llm-retry/tests/retry.spec.ts` | 32 PASS | 原生重试插件单元行为；未加载 BYQ 实际组合 |
| `packages/api/session-controller/tests/client-contract.client.spec.ts` | 7 PASS | 官方客户端合同；非 BYQ ACP 接入 |
| `packages/api/session-controller/tests/continuation.host.spec.ts` | 31 PASS | 官方续接行为；无 BYQ 持久业务任务 |

合计 **120 PASS，exit 0**。首次以只读容器启动 Vitest 时，Vite 尝试写入 `/opt/dsh/node_modules/.vite-temp` 而失败；随后使用一次性可写容器运行，网络仍关闭，容器由 `--rm` 清理。测试未使用真实模型、生产数据或 BYQ Product API。尚缺候选三角色、实际配置下 `maxRetries: 0`、插件加载、权限、预算和回退证据，故采用结论不变。
