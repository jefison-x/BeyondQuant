# A4 浏览器对照与按轮选择研究权限

2026-12-23，BYQ 0.9.7 第五批。范围是日线补数后复读、原会话追问和刷新。使用真实 Chrome、前端源码、Gateway、Backend、PostgreSQL、MCP、Data Worker、Adapter、Product Runner 和官方 DSH 进程。浏览器仅通过同源 Product API 登录及提交，测试不替它写入首问、答案、任务或业务回执。

## 复现

在仓库根目录执行。需要本地缓存镜像、Chrome 和字体。构建仅使用本地输入，Docker 构建元数据可能改变镜像 ID，复建后须核对镜像并更新实验脚本中的固定引用。

```sh
D=docs/evidence/adr-0133
node "$D/a4/policy.test.mjs"
bash "$D/judgment-flow/build.sh" --a4
image=sha256:601b58302205d3afd6f37022141af2a96aa36aa0e17876ac69ce6947a3aae0ed
bash "$D/image/smoke.sh" "$image"
CANDIDATE_IMAGE="$image" bash "$D/judgment-flow/run.sh"
bash "$D/a3/run.sh" --a4-rc2
bash "$D/a3/run.sh" --a4-rc4
bash "$D/a3/run.sh" --a4-rc4 --deny
bash "$D/a3/run.sh" --a4-upgrade
bash "$D/a3/run.sh" --repair --follow --unified
bash "$D/a3/run.sh" --browser --unified
```

基线 rc2 为 `sha256:24b1407f8f9a1e1d1d414e8f05925c7898451b6bd997d62dc17d81c00d1b1684`。候选 rc4 全部使用上面的同一镜像，不再替换成日线专用 profile。三角色入口就绪、未知角色拒绝以及[判断重启实验](../judgment-flow/README.md)均退出 0。两个版本都使用当前工作树的 Gateway、Backend、MCP 和前端。数据库、账号、行情和密钥仅供当次隔离运行。凭据解析和模型最后一跳使用离线夹具，行情供应商返回合成数据。未使用真实供应商或付费模型。

## 选择与授权

- [选择器](policy.mjs)只读取当前根的受控环境。普通协调根沿用候选的两个委派入口并允许注册、授权、审计、申请补数和日线查询。补数续研只允许注册、授权、审计和日线读取。预留任务只允许相同三项生命周期工具和研究任务读取。两种续研均不允许委派。独立判断使用专用入口。
- Adapter 在 Backend 核验并绑定原补数请求之后向 Product Runner 传递精确的 `rdcontinuation_` 标识。Runner 拒绝格式错误或与任务预留并存的标识。模型文本不参与权限选择。选择器仅限制 DSH 工具执行，MCP 和 Backend 的身份、资源、业务授权及审批检查继续生效。
- [观察器](serve.py)检查送入 Runner 的实际标识和三个根的终态回执。[浏览器](browser.mjs)检查同一 URL、两条用户提交、三条回答、补数等待提示、自动消失和刷新后回执。正常实验中模型分别收到 5、5、1 次请求，拒绝对照的续研多一次。按轮统计工具结果，正常复用原生会话时忽略上一轮已存在的工具结果，仍要求原始问题和回答各出现一次。
- 候选的执行守卫不保证隐藏工具名称。反向实验在完成日线复读及审计后，让模型再次请求补数。DSH 返回 `BYQ_ROLE_DENIED`，随后仍回答原问题。Backend 日志只有一次补数、一次领取、一次绑定、一次读取，两组注册、授权、审计和六次工具结算。没有额外补数或未结算的工具调用。

## 实测矩阵

| 场景 | rc2 | 统一 rc4 |
| --- | --- | --- |
| 新建会话，浏览器首问，真实 MCP 申请和后台补数 | PASS | PASS |
| 定时续研复读持久日线，回答回到原会话 | PASS | PASS |
| 提示消失，手动追问并刷新，五条消息顺序与数量 | PASS | PASS |
| Runner 实际标识 | 三轮均无新增标识 | 普通 → 补数只读 → 普通 |
| 只读轮再次申请补数 | 未运行，旧版没有候选选择器 | PASS，进入 MCP 前拒绝 |
| 旧会话升级，升级窗口中追问、迟到回执、刷新 | 作为单向迁移来源 | PASS，A4 由 Chrome 首问，另有 A3 驱动首问对照 |
| SignalJob 预留任务跨版本续研 | 作为单向迁移来源 | PASS，4 次授权范围检查，3 次工具结算 |

首次对照误用已创建的空会话和仅适用于异常重建的历史断言。修正后由 Chrome 新建会话，分别核对原生历史和重建历史。最终对照以脚本退出 0、浏览器断言和 Backend 日志一致为准。该矩阵只证明隔离场景的链路，不计为自然语言研究完成率。真实原题、不同数据集、付费供应商效果及所有角色的全量能力未运行。默认镜像及生产配置未更改。


## 浏览器发起的单向升级

`--a4-upgrade` 从空目录开始。原 Chrome 在 rc2 发送首问，看见日线补数提示后，隔离驱动在首轮结算完成时调用保留会话的内部释放接口。[停机检查](drain.py)等待 Gateway 采集真实关闭事件，摘取已注册会话的标识供第二次登录使用。没有重写轨迹、模型历史或补数状态。停止旧浏览器、前端、Gateway、Adapter 与 Runner，保留临时数据库和原始卷。新浏览器登录原链接，[追问与迟到回执检查](../a3/auto/follow.md)覆盖升级窗口内的拒绝、草稿保留、恢复后的人工再次点击和刷新。新实例从只读 rc2 卷迁移，自动续研只发生一次。

以下为关键输出，所有复现命令最终退出 0。

```text
PASS --a4-rc2 Runner selectors default / default / default
PASS --a4-rc4 Runner selectors default / data-read / default
PASS DSH denied second demand before MCP
PASS Gateway collected actual rc2 release and retained original registration
PASS pending receipt held, unavailable Adapter preserved unsent follow-up
PASS delayed waiting receipt delivered after hint removal
PASS manual follow-up, late receipt, draft, order and reload
PASS durable reattachment and ACK before automatic read
PASS Gateway timer submitted one prompt and the original continuation settled
PASS one submission, claim, bind and daily read; two AgentRuns, authorizations and audits, six settled ingresses
```

独立 Tester 运行 Product slot 与 ACP 兼容测试 146 项，另选补数专项 2 项复测通过。Product Runner 21 项在启用 no-new-privileges 的断网容器通过。首次未启用时有 10 项按安全前置条件拒绝运行，复测未放宽断言。独立 Reviewer 对隔离候选的功能、测试和架构审查通过，Root 对上述 A4 链路验收通过。模型最后一跳为脚本化响应，不能据此推断真实付费模型的完成率、耗时或成本。
