# 正式 Adapter 的 rc4 原生重试与用量核对

2026-12-23，第五批 A2。使用真实 RuntimeAdapter、Product Runner、rc4 CLI、ACP、请求代理、工具守卫和临时 PostgreSQL 上的 Backend。每个场景只提交一个问题。Backend 签收终态后 Adapter 确认并释放。容器网络仅有隔离回环和本地套接字。模型凭据、Messages SSE 与只读 MCP 响应为合成数据。未使用付费端点或生产数据。

## 实验边界

[候选构造](prepare.py)仅在临时副本中把发布身份及目录改为 rc4，并修改普通执行策略校验。[驱动](probe.py)断言原始策略仍为 0，再注入仅限 INVALID_TOOL_ARGUMENTS 的 maxRetries 3。使用 [日线只读候选](../a3/auto/repair.md) 的授权配置，将静态路由和配置摘要同步改到官方 DeepSeek。普通账号限制由真实用户存储写入，Adapter 通过 Backend 读取。未改默认重试策略、部署清单或生产权限。

| 场景 | 发出请求 | 新输入 / 缓存读 / 缓存写 / 输出 | 终态 |
|---|---:|---|---|
| 首次工具 JSON 损坏，第二次回答 | 2 | 23 / 4 / 2 / 9 | 仅一次成功回答 |
| 连续损坏，耗尽单步三次重试 | 4 | 50 / 8 / 4 / 22 | 失败，无回答 |
| 缺少最终输出用量 | 1 | 未知 | 失败，不重放，标记不完整 |
| 用户设置最多一次模型调用 | 1 | 11 / 2 / 1 / 4 | 下一次被拒，本轮额度耗尽，会话空闲 |
| 用户设置最多一次工具调用 | 2 | 23 / 4 / 2 / 9 | 首次读取成功，第二次被守卫拒绝，空回答按失败处理 |

[实测输出](results.txt)由断言保护。逐次比对实际 HTTP 请求、内存回执、磁盘 JSONL 和进程汇总。已确认未发送的连接失败不计模型调用。Chat 的输入量含缓存，无法拆分时单列未分类输入。未知量不能按零用量结算。磁盘记录按根保留，汇总范围为 Adapter 进程生命周期，未验证跨重启费用汇总、供应商账单或金额。阶段判断插件和专用 Runner 另行测试，未包含在这五组普通根实验内。

## 复现

工作树根目录运行以下命令，需要本地已有脚本固定的镜像。第二段可从日线候选重新构建临时 profile 镜像。构建的镜像 ID 随本地构建元数据变化。

```bash
D=docs/evidence/adr-0133
bash "$D/adapter-retry/run.sh"
```

```bash
set -eo pipefail
D=docs/evidence/adr-0133
base=$(grep '^image=' "$D/retry/run.sh" | cut -d= -f2)
tmp=$(mktemp -d "$D/.probe.XXXXX")
image=$(python3 -B "$D/adapter-retry/prepare.py" "$tmp" "$base" |
  DOCKER_BUILDKIT=0 docker build --network none --pull=false -q -)
for f in compat_init.py runtime.py server.py dsh_acp.py; do unlink "$tmp/$f"; done
rmdir "$tmp"
CANDIDATE_IMAGE="$image" bash "$D/adapter-retry/run.sh"
```
