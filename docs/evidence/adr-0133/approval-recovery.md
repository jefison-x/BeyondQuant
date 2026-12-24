# 第五批审批恢复与回测唤醒资格

最新判断见[确定性研究执行与升级建议](direct-training.md)。下文保留当时验证条件与结论。

2026-12-24，隔离维护。**暂不切换默认 rc4。** 已证明审批派发前同时重启 Gateway 与 Adapter 能恢复原会话，训练只写入一次。已证明回测可在策略获批后自行启动。独立审查仍发现一项无法保证自动完成的中断窗口。

候选统一镜像为 `sha256:6469be59d2cbfdeecc3fde63f86c15b2f4f338269ca71600a4e1b01e2201db76`。本轮只使用离线脚本响应和隔离合成数据，未调用付费服务。此前真实模型样本及其局限见[写入对照](write-qualification.md)。本次没有对新镜像重新测量真实模型完成率。

## 结果

| 场景 | 观察与裁决 |
| --- | --- |
| 审批决定已经落库、初次认领未发生 | Gateway 重新读取正式 Backend 的可信待审提交来源，核对当前任务、作用域与用户，认领一次。重复核对不再派发。[契约测试](domain-flows/ml_approval_results.txt)使用模拟 Adapter。 |
| 已认领、发送前两个服务同时退出 | Chrome 登录后在原会话请求训练，用浏览器登录态通过 Product API 批准唯一匹配申请。测试在原始请求离开 Gateway 前阻塞，然后同时终止 Gateway、Adapter 容器并重启。浏览器只查询，定时器自动发起一次续轮。真实 rc4、MCP、Backend 和 ML Worker 完成训练，核对冻结参数、唯一业务写入、签名调用、特征与模型制品、刷新后原会话新增回答。[两次用量核对](restart-approval/stack-results.txt)均通过。 |
| 已接收，Backend 尚未确认，两个服务退出 | [进程验证](restart-approval/results.txt)使用真实 Gateway 定时器、Adapter 和私有 HTTP，模拟 Backend 与模型。重启只回填原运行，模型调用次数未增加。这个探针不证明中断的训练本身会完成。 |
| 在外部调用边界退出 | [精确中断测试](../../../services/runtime-adapter/tests/test_approval_prompt_receipts.py)在进入 run_prepared_prompt 时直接退出。接收记录已落盘，原运行可以查到，重建后没有第二次调用。此时也可能一次都没有到达外部服务。没有证据能区分外部未收到和收到后响应丢失。防重放通过，自动完成未通过。 |
| 回测等待策略审批 | [五项专项](domain-flows/backtest-auto-results.txt)覆盖明确签名意图、审批前重启、批准后自动唤醒、真实沙箱和两个 Worker、原任务只产生一份回测作业。单独拒绝执行权限、执行前撤权、参数篡改、拒绝审批及取消均受保护。此项验证到业务结果层，没有将模型回复计入验收。 |
| rc2 单向升级与历史研究接续 | [Chrome 和真实调度](restart-approval/regression.txt)验证原会话接续、补数、用户追问、迟到结果、临时提示消失和一次自动读取。 |

审批续接首次全链路试验中发现冷启动超过原 5 秒 HTTP 等待，导致查询授权时尚未绑定新根。已将审批等待调整为 30 秒，丢响应后只核对同一键和指令摘要。定时器只能凭持久的 prepared 记录派发已认领任务。未命中、身份冲突、存储故障或外部结果未知均不授权重放。另修复接收记录写在工作线程实际准备之前的问题，并将回测创建与执行权限分别复核。Signal Worker 在启动阶段加载构造器，避免持锁期间再次初始化数据库。

两次完整核账都只有原始轮和审批续轮。原轮各 4 次请求，续轮分别 6 次和 5 次，差异来自等待训练完成的只读查询。逐进程核对本地推理端收到的请求数和 Adapter 统计。每次脚本返回 10 个输入 token（含 2 个缓存命中）和 5 个输出 token，未知用量和未核对运行均为零。训练工具一次准备、一次提交，不能把两次入站误计为两次训练。此验证不涉及外部账单或真实扣款。

## 复现

历史探针对应提交 e5201328。在该提交的隔离工作树根目录执行，脚本均使用临时存储。Adapter 专用回执卷必须保留且不可挂载给 DSH。两个候选 Compose 配置已用隔离变量展开核对，均仅挂载至 runtime-adapter。MCP 分组验证通过。单容器缺少 Adapter，另起隔离栈后首次写入因缺少原会话返回 422。按 tests/smoke/run.sh 配置已认证来源策略、当前 Adapter 启动身份与匹配的合成用户会话后，优化研究与完整合同脚本均通过，见[回归记录](restart-approval/regression.txt)。

```bash
D=docs/evidence/adr-0133
bash "$D/restart-approval/run.sh"
bash "$D/domain-flows/ml_approval_run.sh"
bash "$D/domain-flows/backtest-auto-run.sh"
bash "$D/a3/restart-training.sh"
bash "$D/a3/run.sh" --five --a4-upgrade
bash "$D/authorization-writes/run-all.sh"
```

## 剩余决策

[ADR-0137](../../architecture/adr/ADR-0137-approval-delivery-and-backtest-wake.md) 为提案。不能用 Adapter 已接收代替外部服务已执行。下一项资格工作应验证外部接收证据或原请求幂等核对能力，或重新设计已批准的确定性业务提交与模型回复之间的依赖。当前不放宽未知结果保护，不启用生产切换。
