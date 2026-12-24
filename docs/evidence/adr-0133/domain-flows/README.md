# 业务写入与恢复验证

从工作树根目录运行 `bash docs/evidence/adr-0133/domain-flows/run.sh`，另运行同一脚本的 `revoke` 参数验证撤权，以及 `bash docs/evidence/adr-0133/domain-flows/run-native-ml.sh` 验证原生 ML 进程。镜像固定为本地 digest，数据库为禁外网的独立临时 PostgreSQL，均使用合成数据。

- `results.txt` 记录 51 项通过。覆盖因子 API 提交、重复提交、独立进程 Worker、结果回读与取消 fencing，策略验证、版本和审批，回测独立 Worker、结果和取消 fencing、独立进程回执恢复，ML 策略审批、训练授权、训练/预测制品及进程重启。
- `results-native-ml.txt` 记录原生 LightGBM Worker 完成恢复。独立领取进程在领取后被杀，测试使租约过期，真实 worker.py 重新领取并生成模型。重放返回同一任务，新会话可读取模型。此测试通过存储接口准备合成任务，人工审批由上面的 Product API 测试覆盖。
- `results-revocation.txt` 记录 12 项通过。覆盖撤销续接许可后拒绝新业务请求、保留请求身份、计划授权撤销与用户策略变更。策略变更测试验证新的授权判断。

因子与回测的独立 Worker 使用实际计算实现。ML 进程生命周期原仓测试使用合成训练器，原生 LightGBM 另由独立探针验证。上述撤权测试不证明已开始执行的所有业务作业会因用户策略变更自动取消。无生产数据、外网调用或付费请求。
