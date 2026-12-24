# 未决研究任务接续与防重放

本组使用合成身份和离线一次性 PostgreSQL，源码只读挂载。所有容器均禁止外网，测试结束后删除数据库及容器。无需访问生产或调用模型。

在工作树根目录运行：

```bash
bash docs/evidence/adr-0133/pending/run.sh
bash docs/evidence/adr-0133/pending/run.sh revocation
```

## 覆盖范围

- Backend 使用真实 PostgreSQL 验证同一根运行转移的精确幂等、旧权限失效、执行中请求仍为未知且不能再次执行、不同作用域拒绝，以及 ACP 旧请求迟到隔离。
- Gateway 测试验证重启后附着原运行、未知结果不再次提交或退款、撤权后仅可协调、取消恢复和迟到答案归属原问题。Gateway 测试使用已有模拟 Adapter 和临时文件，不能单独证明真实浏览器或 DSH 端到端表现。
- 撤权补充测试使用真实 PostgreSQL 验证权限持久化及撤销、过期不可刷新、未决回执不能重新入队、取消优先于迟到活动、工作线程与取消竞争。

具体结果见 `results.txt` 和 `revocation-results.txt`。这些验证聚焦权限和恢复契约，不证明未知外部执行的实际结果，也不会重新发起未知请求。
