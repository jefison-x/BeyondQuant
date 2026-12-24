# 审批续轮双进程重启验证

在工作树根目录运行 `bash docs/evidence/adr-0133/restart-approval/run.sh`。容器关闭外部网络，临时目录随容器销毁。测试使用固定本地镜像，不下载镜像。

探针启动独立的 Gateway、Adapter 和合成 Backend 进程。Gateway 使用实际 TaskContinuationDelivery 定时器和审批恢复逻辑，经 HTTP 调用真实 RuntimeAdapter。Adapter 使用项目测试中的根运行配置和 FakeHarness，调用计数写入临时文件并同步到磁盘。Backend 使用 SQLite 保存模拟的审批状态，Gateway 的身份、会话恢复及业务授权由测试桩提供。

- 构造升级前已认领但只有 prepared 回执的旧模型轮。新定时器读取回执后不重放。测试随后单独模拟原发送者抵达 Adapter。
- 在 Adapter 接受且测试模型已调用后，拦住 Backend 的提交回执并终止两个进程。重启后定时器回填原运行标识，调用次数保持不变。

当前结果见 [direct-results.txt](direct-results.txt)。[旧结果](results.txt) 对应 e5201328。新审批走[直接业务派发](../direct-training.md)。此探针覆盖进程退出及 HTTP 传输，未调用真实模型，也未验证生产身份或真实账单。正式 Backend 授权由独立测试覆盖。
