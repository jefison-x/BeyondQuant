# 第五批确定性研究执行与 rc4 升级判断

2026-12-24。**技术建议为 GO，可将 rc4 作为 BYQ 0.9.7 的升级目标。** 结论限经过验证的五角色候选及配套服务代码，不能只替换 DSH 包。沿用单向升级范围。作出技术建议时默认仍为 rc2。随后维护者已同意采用，见[正式配置回归](adoption.md)。

## 本次变化

[ADR-0137](../../architecture/adr/ADR-0137-approval-delivery-and-backtest-wake.md) 将确定性业务提交从模型续轮移交给 Backend 与 Worker。审批后没有新的模型派发，因而[旧接收回执的中断窗口](approval-recovery.md)不再决定这些训练能否完成。旧请求若已尝试模型派发且外部结果未知，仍不重放。

| 验证 | 结果 |
| --- | --- |
| 浏览器与正式运行组件 | 真实 Chrome 和 rc4 通过 MCP 准备并申请。浏览器使用登录态经 Product API 批准，审批落库后、请求发往 Backend 前终止 Gateway、Adapter 与模型运行进程。仅启动 Gateway。定时器单次派发，原会话审批已提交，Product ML 工作区可查完成结果。PostgreSQL 证明原任务只产生一份训练、已确认回执、校验通过的特征与模型制品。 |
| 推理用量 | 隔离模型套接字收到原轮 4 次请求，审批后 0 次。Adapter 统计 32 个非缓存输入、8 个缓存读取和 20 个输出 token，未知用量为零。只使用合成数据和固定响应，无付费调用。 |
| 业务恢复 | [真实服务测试](domain-flows/ml_approval_results.txt)覆盖三次并发、响应丢失、重复审批和错误身份。另用合成数据库状态复现作业提交后、审批状态提交前中断，核对时禁止再次调用创建函数，成功补记原作业。 |
| 权限 | 复审前发现策略变更和并发撤权缺口，已补当前用户策略检查和赋权行共享锁。批准后启用拒绝策略阻断创建，恢复人工模式后原申请可执行。独立连接抢占赋权行时被 PostgreSQL 拒绝，撤权提交后创建函数不可达。已尝试的旧派发不能重新创建。 |
| 回测 | 5 项通过。原签名明确要求执行时，策略批准后 Signal Worker 和回测 Worker 自动处理。真实沙箱、重启、原任务单作业、撤权、取消、拒绝和篡改均复验。 |

[本轮测试记录](restart-approval/direct-results.txt)与[既有单向升级、浏览器和用量回归](restart-approval/regression.txt)共同支持判断。统一 rc4 镜像为 `sha256:6469be59d2cbfdeecc3fde63f86c15b2f4f338269ca71600a4e1b01e2201db76`。浏览器探针首次运行在停止 Adapter 后超时，原因是隔离套接字转发器未关闭失败连接。修复探针后复测。独立 Tester 通过真实业务和撤权测试，独立 Reviewer 在修复后复审通过，Root 核对浏览器与业务结果。

本轮复跑 247 项 Gateway、42 项 Backend 和 5 项回测测试，全部通过。单向升级复测中，Adapter 不可用时返回 503 并保留未发送草稿，恢复后返回 202。迟到回执没有恢复已消失的等待提示，原补数任务只自动读取一次。

## 适用范围

训练完成以业务结果与制品为准。原会话保留原始回答，没有生成新的研究解读，也未把审批前的回答计作完成确认。验证未覆盖人工点击审批按钮、外部模型实际账单或任意 Worker 崩溃后的局部重复计算。此前[真实模型配对](write-qualification.md)使用旧审批路径，最后一轮 rc2 完成 3/4、rc4 完成 4/4，小样本不证明新路径的真实模型完成率。此次无需额外推理完成训练，未重新运行付费配对。

[ADR-0133](../../architecture/adr/ADR-0133-dsh-030-qualification.md) 的版本采用仍需维护者决定，[ADR-0136](../../architecture/adr/ADR-0136-acp-child-task-assignment.md) 任务授权仍是提案。已验证范围支持进入采用评审，不能据此启用生产切换。

## 隔离复现

在工作树根目录使用已缓存镜像执行。

```bash
D=docs/evidence/adr-0133
bash "$D/domain-flows/ml_approval_run.sh"
bash "$D/domain-flows/backtest-auto-run.sh"
bash "$D/a3/direct-training.sh"
bash "$D/restart-approval/run.sh"
bash "$D/a3/run.sh" --five --a4-upgrade
bash "$D/business-probe.sh" regression
```
