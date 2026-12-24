# 升级期间的追问和补数回执乱序

2026-12-23，BYQ 0.9.7 第五批。沿用[日线补数隔离实验](repair.md)的 rc2 原始会话、合成行情、离线模型、正式 MCP 和 Data Worker。首问仍由实验驱动提交。Chrome 登录后只访问前端和 Gateway。没有接入生产或外部模型。

## 复现

从本地专用日线读取镜像构建含最新 Adapter 代码的 rc4 测试镜像。保留原有四工具权限，未改变默认配置。构建时复用 Judgment 实验的源码覆盖脚本，不会启动 Judgment。重建后需核对输出镜像与脚本固定 ID。

```sh
D=docs/evidence/adr-0133
sed 's/^base=.*/base=sha256:505c3a41a8084b37f8a915d5247b74be37da2728becdb1085a6bbc10d5546827/' "$D/judgment-flow/build.sh" | bash
# sha256:451143f118adb1981474110724c4db95a6bf41dee492a3f3c21956fba2da823e
bash "$D/a3/run.sh" --repair --follow
# 关页对照使用 repair.md 的原专用镜像
bash "$D/a3/run.sh" --repair --offline
```

## 复现的问题与修复

- rc2 已停、rc4 尚未上线时，真实发送追问得到普通 503，详情为 `Agent runtime authority is not ready`。前端无从确认写入情况。Gateway 对这次写前拒绝改用已有的 `prompt_not_saved`，保留输入并移除未保存的气泡。
- 续研答案刚展示时立即追问，曾得到 `previous public answer persistence is pending`。Gateway 现在仅在此条件下重读会话投影，最多额外四次，等待合计 1.6 秒，另计服务调用耗时。每次检查会话仍属于当前实例。等待耗尽或实例失效时明确告知未发送。没有重试用户消息写入，写入后的不确定结果仍走原回执核对逻辑。
- 浏览器首次人工发送在升级窗口被拒绝。续研成功后，测试再次点击发送。未启用自动重发用户输入。模型夹具要求原问题、补数申请回答、补数后回答和追问在 rc4 请求中各出现一次，再回答原标的及日期。

## 验收范围

Gateway 的 `task_continuation_delivery` 定时线程负责补数续研。观察器仅记录真实 Adapter 请求的调用线程。浏览器用 Playwright 暂缓交付一条真实的补数详情 GET 响应，保留原状态及正文。Backend 的迟到答案归属由 `test_conversation_preparation_watches_only_exact_acp_ingress` 中的 `late_after_bound` 和 `late_after_new_answer` 等用例另行验证。

专用阶段判断由 `workers/judgment/worker.py` 消费。该消费者对已有根只读核对，未调用 Adapter 的 `acp-root/recover`。本组不能证明专用判断崩溃后自动清理，也未授权 Gateway 重放未知执行。通用镜像权限选择与 A4 仍需独立验证。

## 实测结果

两条运行命令均退出 0。在线组关键日志如下。

```text
POST 503
PASS pending receipt held, unavailable Adapter preserved unsent follow-up
READY
POST 202
PASS delayed waiting receipt delivered after hint removal
PASS manual follow-up, late receipt, draft, order and reload
PASS durable reattachment and ACK before automatic read
PASS Gateway timer submitted one prompt and the original continuation settled
PASS one verified answer persisted for the original data demand
PASS one submission, claim, bind and daily read; two AgentRuns, authorizations and audits, six settled ingresses
```

Chrome 的两次点击只有一次获准。另有一次定时续研。页面显示原问、补数申请回答、日线回答、追问、追问回答共五条，刷新后顺序和数量相同。临时提示移除后才释放 waiting 回执，提示未重现，未发送的新草稿仍在。刷新后服务端状态为 succeeded。关页组在首次看到提示后退出 Chrome，无浏览器时完成续研，再登录及刷新均保留两条回答，提示消失，浏览器未提交新问题。

Gateway 全套 525 项通过，含写前实例不可用、短暂等待、等待超时和等待期间实例失效。独立 Tester 在临时 PostgreSQL 上运行 Backend 补数用例 16 项，前端 AgentView 和 ResearchDataPreparationPanel 共 76 项，均通过。
