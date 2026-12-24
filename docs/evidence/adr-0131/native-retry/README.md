# rc4 原生恢复断网验证

从工作树根目录执行。传入带本批源码的本地统一镜像完整 ID，不能使用可变标签。需要本地已有脚本固定的 Backend、PostgreSQL 镜像和 Docker。

```bash
export ACP_RELEASE_IMAGE=sha256:fb685e058dc0142ca5b6c61b0d1cfe2e7b27a21b6427bf3922d1e80b8d7fa4ae
bash docs/evidence/adr-0131/native-retry/run.sh
```

可以追加一个或多个用例名，只运行指定场景。默认用例见 [run.sh](run.sh)。[驱动](probe.py) 在断网容器内运行真实 Adapter、Product Runner、DSH 和请求代理。每组使用临时卷、临时用户和独立数据库。凭据解析、提供商响应和工具服务均为隔离替身。日志故障通过拒绝写入完成行模拟，超时用例只缩短最后一跳的测试等待。策略观察函数断言实际配置，原样返回配置。脚本不会设置生产密钥。

[实测日志](results.txt) 保留每组末次通过记录。每个 USAGE 是该用例首轮封存结果。取消用例另验同一会话的新问题，PASS 的三次请求包含原轮一次及下一轮两次。分组、镜像和验收范围见[回归记录](../recovery.md)。
