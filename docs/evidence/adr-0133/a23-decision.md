# 第五批 A2 / A3 单向升级复验 · 2026-12-23

后续[五角色复验](adapter/five-roles.md)已修复下述三个入口缺失，并验证五个角色按具体任务和资源读取。下文对应旧候选镜像，保留作回归对照。

**NO-GO，默认版本保持 0.2.0-rc.2。** 现有 rc4 资格镜像可以运行已验证的会话接续场景。统一 Product 配置仍挡住三个研究入口。A2 全链未通过，按 [ADR-0133](../../architecture/adr/ADR-0133-dsh-030-qualification.md) 不签发正式 A3 资格。下列 A3 结果为隔离实验，不能用来跳过 A2。无需验证反向迁移。

## 阻断清单

| 条件 | 结果与证据 | 对采用的影响 |
| --- | --- | --- |
| 版本、插件和普通 / 判断入口 | PASS。rc4 提交 `22a53e17f6b4c38096bfa655da76c46f2f9887b3`，核对安装身份、锁、Node、Runner、配置与模块摘要。两个入口验证有效和无效身份。有效配置无加载失败，PDF 注册及本机地址拒绝通过 | 已解决旧配置解析和插件加载问题。加载成功不能证明角色有调用权 |
| 五个子代理 | 分别选择单任务配置时五项 PASS。已安装配置测试中两名签名子代理并行返回，另有两次越权拒绝。直接运行安装策略检查退出 2，根只开放市场和策略，缺因子、回测、机器学习 | **阻断**。须由可信任务分配选择已验证的角色与资源，禁止将各单项测试的权限求并集 |
| 真实业务授权 | [Adapter 任务授权](adapter/README.md)复测策略任务单读、外部任务拒绝、撤权竞争、重启转移与取消通过。仍依赖资格专用签发入口 | **阻断**。五个角色未全部通过正式授权、撤权与恢复。单角色模拟 MCP 不能计作真实研究完成率 |
| 调用、错误和计费 | 统一镜像内的断网 ACP 实验16 项通过，结果与原记录前 16 项一致，覆盖合法与损坏分片、取消、未知用量、显式上限、跨步骤计数等。另用[专用 Adapter 实验](adapter-retry/README.md)通过恢复、耗尽、缺失用量、调用上限和工具上限 5 项 | ACP 实验有 authorization 等待 credentials 的警告。工具上限可得到无答案 end_turn，必须核对 Adapter 终态。正式配置未启用实验重试，用户默认额度未改变 |
| 候选与正式配置 | 安装配置使用本地模型地址 127.0.0.1:18774，测试使用隔离启动脚本、临时密钥和测试数据。原生重试实验用专用覆盖配置 | **阻断**。需要同一份可交付配置通过计划要求的两种准入路径、完整授权与研究任务对照。现有证据不足以证明两种路径均可采用 |
| 会话迁移 | 见下表。替换基于 BYQ 公开历史和权威回执。原生压缩在独立副本上验证 | 迁移启动和 Gateway 扫描目前由资格夹具接线。正式入口仍要验证，不能把原生格式实验应用于业务卷 |

## A3 隔离结果

| 样本 | 观察 |
| --- | --- |
| 签名检查点 | 三个独立进程经 Product 槽追加消息，历史数 2 → 4 → 6 |
| 无额外摘要的 v1 绑定 | 旧卷只读。核对工作区、用户、会话、Trace、终态回执、释放事件和 Backend 代次。写入后、恢复 ACK 前停止，重启确认同一绑定。15 类前序不匹配及篡改终态等拒绝 |
| 同工作区两条正常会话 | Chrome 看到 R17、R18，另一条只有 S22。首次运行浏览器断言已过但脚本退出 1，原因未证实。随后两次全程通过，增加结算标记和调度次数诊断。原任务一次读取、一次定时派发、三次工具结算 |
| 失败和隔离 | 断网服务返回一次 HTTP 400，rc2 记录真实 session.failed。仅当终态摘要匹配原绑定且 Backend 再确认才允许替换。已隔离样本通过测试库预置隔离状态，分别保留正常问答或失败问题，直接请求拒绝，无 rc4 执行绑定。同工作区正常任务结算一次，重启无第二次派发，消息数 2 → 3 → 5 |
| 失败后明确发起新问题 | Chrome 在同一失败会话显示原问题 ZY-293 且没有伪造答案。输入 AB-907 返回 202，刷新后旧问题和新回答各一次。模型只收到一次新问题，未收到另一会话数据和失败指令。[ADR-0134](../../architecture/adr/ADR-0134-durable-conversation-continuity.md) 仅允许恢复已完成公开上下文。[Gateway 回归](../../../services/gateway/tests/test_product_agent.py) 按 `failure or failed or cancelled` 筛选 11 项通过，含失败后模糊指令拒绝和先前成功问答保留。没有将失败输入当成可自动执行的未完成任务 |
| 长会话与原生压缩 | 强制退出后两次恢复各保留最后 10 对问答。独立原生实验三阶段普通请求 12 / 13 / 1，摘要请求 20 / 2 / 0。[原生文件边界](a3/README.md) |
| 未决结果、撤权、迟到 | 独立 Tester 复跑 Backend 21 + 9 项通过。两组使用固定 Backend 依赖镜像挂载当前源码。与[浏览器补数矩阵](a4/README.md)分开判读 |

[本轮断网输出摘录](a23-results.txt)仅保留通过记录。重试插件警告、首次多会话失败和安装策略拒绝见上表。

## 复现

工作树根目录运行，仅使用已缓存的不可变镜像。命令分组独立执行。最后一组专门检测安装策略缺口，当前预期退出 2。

```sh
D=docs/evidence/adr-0133
image=sha256:601b58302205d3afd6f37022141af2a96aa36aa0e17876ac69ce6947a3aae0ed
python3 -B "$D/check-candidate.py" "$image" --unified
bash "$D/a3/guard.sh" "$image"
ADAPTER_IMAGE="$image" bash "$D/business-probe.sh" adapter
bash "$D/retry/run.sh" --unified
bash "$D/adapter-retry/run.sh"
python3 -B "$D/compaction/run.py" --unified
python3 -B "$D/forward-session.py" "$image" --long --kill-after-close
bash "$D/a3-pending/run.sh"
bash "$D/pending/run.sh" revocation
bash "$D/a3/run.sh" --unified
bash "$D/a3/run.sh" --multi --restart --unified
bash "$D/a3/run.sh" --failed --restart --unified
bash "$D/a3/run.sh" --isolated --unified
bash "$D/a3/run.sh" --failed-isolated --unified
```

```sh
docker run --rm --pull never --network none --read-only --cap-drop ALL -i \
  --entrypoint node "$image" --input-type=module <"$D/installed-roles.mjs"
```

```json
{"required":5,"missing":["delegate-factor-research","delegate-backtest-analysis","delegate-ml-research"],"loopbackModel":true}
```
