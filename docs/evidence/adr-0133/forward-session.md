# rc2 → rc4 单向会话接续

**A2 定向断网测试通过。** 本轮覆盖正常关闭、25 轮长会话和连续异常退出。按修订后的 [ADR-0133](../../architecture/adr/ADR-0133-dsh-030-qualification.md)，不要求 rc2 能读取 rc4 写入的会话，未进行回退验证。

## 验证步骤

[驱动程序](forward-session.py)为三个阶段分别启动全新的断网容器，只传递上一轮的合成原生会话目录。每次更换运行标识、启动身份和签名密钥。保持原生根会话 ID 和逻辑工作目录，使用正常关闭标准输入、等待进程退出并核对退出码的方式取得一致样本。每个用户输入只向回环模拟模型请求一次。以下为正常关闭的短对话对照。

| 阶段 | 预期 | 直接 ACP | 镜像内 Adapter 兼容层 |
| --- | --- | --- | --- |
| rc2 新建 | 记录合成研究对象 QX-431、基准日及 R17 结果 | PASS | PASS |
| rc4 首次恢复 | 原请求与回答按顺序各出现一次，追加 R18 结果 | PASS | PASS |
| rc4 再次启动 | 前两轮问答按顺序各出现一次，继续追问 | PASS | PASS |

[模拟服务](loopback.mjs)检查真正送到模型的消息角色、内容与顺序。追问不携带历史答案。直接 ACP 使用 session/new 和 session/resume，检查持久根标记与签名工具请求。恢复响应可省略会话 ID，若有则必须与原 ID 一致。[Adapter 路径](forward-adapter.py)使用镜像内实际传输、模型路由、根绑定验证和回答归一化，每轮只允许一份预期答案。未模拟生成真实研究结论。

## 长会话与强制退出

使用安装的 Adapter 兼容层和真实 DSH CLI。每个阶段记录模型实际收到的历史对数，逐条断言角色、内容、顺序，恢复提示内的公开问答另按 JSON 逐条比对。长样本在基准问题前增加 24 组中文问答，用户正文超过 26,000 字符。测试服务以 UTF-8 流式解码，避免跨网络块的中文字符被错误替换。

| 场景 | rc2 请求数 | rc4 首次读取 | rc4 再启动读取 |
| --- | ---: | ---: | ---: |
| 正常长会话 | 25 | 25 对 | 26 对 |
| rc2 在回答完成后立即 SIGKILL | 1 | 1 对 | 2 对 |
| 长会话同一时点 SIGKILL | 25 | 10 对 | 11 对 |
| 长会话同一时点 SIGKILL，rc4 收到 session/close 确认后再 SIGKILL | 25 | 10 对 | 10 对 |

强制退出时不拷贝可疑原生目录。独立 ACP 样本用本次实际归一化且状态为 completed 的问答在内存中构造公开历史，单独验证恢复输入，不代表 Backend 持久化。新会话按正式 conversation-rehydration.v1 组合一次提示，最后的 R17、后续的 R18 在对应模型请求中各出现一次。最近 20 条、每条 6,000 字符、总计 24,000 字符的限制不变。未测试触发 DSH 原生压缩。

[未决任务对照](pending/README.md)覆盖 PostgreSQL Backend 25 + 9 项及 Gateway 20 项。该组独立验证重启、撤权、执行中或结果未知的任务不重放、迟到结果归属。未将尚未完成的任务伪造成已完成回答。

## 真实浏览器重开历史

Chrome 通过同源 Product API 登录临时普通用户。Vue、Gateway、Backend 和 PostgreSQL 在隔离网络运行。使用 [HTTP 测试桥](browser/runtime_fixture.py)连接两个实际安装的 ACP 兼容层与 DSH CLI。模拟部分包括 Runtime HTTP 生命周期、模型和 MCP。浏览器只连接前端及其同源代理。两个版本没有共享 DSH 目录。

1. 在页面发送合成问题。rc2 收到完整回答后立即被强制结束，测试桥转发已归一化的 R17 答案。页面显示基准值 387.25。
2. 关闭浏览器，重启 Gateway，使用新浏览器上下文重新登录。打开原链接可见 R17。只发送“继续”。
3. Gateway 发给新进程的上下文恰为原问题和已保存的 R17 回答。[rc4 探针](browser-acp.py)验证模型实际接收的内容并返回 R18，页面显示 399.71。刷新后 R17 和 R18 在助手消息中各显示一次。共两次提交、两次模型请求，未自动重发旧请求。

此组验证真实页面、持久公开历史与真实版本输入的衔接。测试桥按轮次指定版本，未运行正式 Runtime 的版本目录迁移或 Product Runner 调度。独立运行 Gateway 的 test_product_agent.py 共 88 项通过，包含上一条公开回答尚未落库时阻止启动新根的反例，与未决任务组部分重叠。

## 发现与修正

1. 先前的实验权限插件只接受 startup，合法 resume 也被拒。新候选只允许启动环境指定、深度为零且没有父级的根恢复，继续使用本轮工具清单。负例验证错误 ID、伪子实例和旧工具均不可用。
2. 一次在收到 end_turn 后立即强杀 rc2 进程的试验中，下一轮只读到用户请求，未读到最后一条回答。此为合成实验。Adapter 现在分别判断进程已退出和历史可复用。即使收到关闭确认，非零退出、信号终止、本地超时强制清理和未知传输均不能复用。旧运行结算和清理确认仍保留，下一轮走已有的公开历史恢复。
3. Product Slot 正常关闭输入也会发 CANCEL。签名退出回执仅允许清理已证明、退出码为零、无终止信号、原因是 process_exit 或 cancelled 的组合参与复用判断。仍须独立满足成功终态、精确 ACK、session/close 成功、调用排空和预算结算等条件。运行时 9 个相关测试文件合计 235 项通过，包含重复 ACK、真实 Slot 传输类配合模拟回执的正反例。

4. 一轮浏览器复跑出现创建会话 201 后没有提交问题。初始会话列表迟到可使正在创建的会话失去当前页面身份。AgentView 现在允许初始化期间输入，按钮和快捷键共用发送条件，初始化完成前保留草稿。视图 55 项测试和 vue-tsc 通过，修复后使用真实 ACP 模式复跑重开、追问和刷新均通过。

## 复现

本轮以 `byq-qualification-dsh-rc4:forward` 为基础，仅覆盖 Adapter 的 runtime.py、compat/dsh_acp.py 和 compat/acp_slot_transport.py，沿用 image/install.py 的版本和提交替换。运行下列命令需有相应本地镜像。

```sh
set -eu
D=docs/evidence/adr-0133
id=sha256:00a2dca03976e173b86f23b3ae792b4af161de21e3a9db326611a7a5b19294bc
bash "$D/image/smoke.sh" "$id"
python3 "$D/check-candidate.py" "$id"
python3 "$D/forward-session.py" "$id"
python3 "$D/forward-session.py" "$id" --adapter
python3 "$D/forward-session.py" "$id" --long
python3 "$D/forward-session.py" "$id" --crash
python3 "$D/forward-session.py" "$id" --long --crash
python3 "$D/forward-session.py" "$id" --long --kill-after-close
BYQ_BROWSER_ACP=1 bash "$D/browser/run.sh"
docker run --pull never --rm --network none --cap-drop ALL --user 10002:10002 \
  -v "$PWD/$D:/evidence:ro" --entrypoint node "$id" --test /evidence/resume-policy.test.mjs
```

三角色启动、已安装插件和权限负例检查均通过。rc2 样本保留已知两项 Typert 导入错误。这里的固定逻辑目录没有覆盖 BYQ 版本目录映射、Product Runner 迁移、长会话压缩、携带未决业务写入的实际迁移和跨租户迁移。仍需完成 A2 其余项目、A3 单向升级和 A4 验证，正式采用保持 NO-GO。
