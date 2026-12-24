# 第五批 · 统一 rc4 三角色候选

仅限 ADR-0133 的 A2 隔离资格环境。未发布、未切换正式版本。镜像采用实验专用身份和离线模型配置，不能作为发布镜像。

## 构建来源与复现

- [构建脚本](image/build.sh)锁定本地官方源码构建镜像和现行统一镜像的不可变 ID。后者提供系统、Python 依赖和三角色入口。替换原 DSH 运行目录、Node、Adapter、两个 Runner 和 BYQ 工具。全程关闭构建网络，未从生产环境读取配置或数据。
- [Dockerfile](image/Dockerfile)核对官方源码提交 `22a53e17f6b4c38096bfa655da76c46f2f9887b3`、pnpm 锁文件与 Node 24.24.0，生成并构建 Typert。[候选安装脚本](image/install.py)只在镜像内调整 BYQ 的版本常量、兼容族、会话目录和 PDF 传输导入。保留 DSH 上游实现。
- [配置生成器](image/prepare.py)使用 rc4 原生预设，Product 仅选择行情和策略两个并行只读入口，Judgment 保留独立根。清单表示已选择的配置项，尚未核对完整运行插件图。当前构建没有通过正式 authoritative_version 和 acp_build 采用流程。

仓库根目录执行下列命令。使用固定镜像 ID 做测试，避免测试中途标签变化。

```sh
set -eu
D=docs/evidence/adr-0133
bash "$D/image/build.sh"
image=$(docker image inspect -f '{{.Id}}' byq-qualification-dsh-rc4:local)
bash "$D/image/smoke.sh" "$image"
python3 "$D/check-candidate.py" "$image"
ADAPTER_IMAGE="$image" bash "$D/business-probe.sh" adapter
```

## 验证边界

三角色启动使用镜像默认入口。原生 ACP 运行实验直接启动安装的 CLI，以回环模拟模型和 MCP 检查委派、签名和拒绝行为。[任务授权实验](adapter/README.md)使用镜像内的 Adapter 同步入口、真实 MCP 和 Backend 的候选副本、合成身份及独立 PostgreSQL。它们是独立实验，尚不能证明从 Gateway 发起的 DSH 研究任务在原生对话恢复后能继续执行。代理 PDF、模型预算、未知写入与会话迁移仍在独立验收范围。后续[单向升级候选](forward-session.md)更新了根会话恢复权限，重跑安装检查时请使用其新镜像 ID。

## 本次实测

本地镜像 ID 为 `sha256:4b7bdc95ad94dc4dda2ee82d32443d5c36515717f1fe043096f880ee321cbffc`，未推送到镜像仓库。

| 测试 | 结果 |
| --- | --- |
| 默认角色入口 | Adapter 报告 rc4 ready。Product、Judgment 各自以 PID 1 启动控制套接字并发布就绪文件。未知角色退出 64 |
| 安装内容 | 实际 Node 与环境版本、上游提交、锁摘要、两 Runner 固定提交、配置字节与摘要、BYQ 关键模块哈希均相符 |
| 原生 ACP | Product、Judgment 合法身份绑定成功，错误身份只触发预期拒绝。两个 Product 子实例并行读取，交叉调用均被拒，父会话收到两份结果 |
| PDF 与技能 | 镜像内工具注册成功，回环地址被拒。技能目录非空，未全面执行技能 |
| Adapter 任务授权 | 真实进程重启，按已转移根自动签发新授权，未转移和已撤权身份仍被拒。已登记的请求在撤权提交后未读到任务数据。研究取消触发授权撤销 |

中间镜像检查发现旧 Runner 固定提交、继承的兼容族与 Node 版本、缺少 rc4 会话根以及原生模块临时缓存问题。最终构建修正上述项，给 rc4 会话根设置 root:10002 和 0710。官方依赖的 NARB_DISABLE_NATIVE_CACHE=1 使子进程直接加载只读二进制。两 Runner 固定此值，未放宽临时目录权限。原生 ACP 探针使用只读根、无网络、无额外能力和 noexec 临时目录。

独立测试复现安装及授权检查。一次初始授权对照在 PostgreSQL 初始化时报错，重试通过。原始输出被截断，未确定具体数据库异常。后续隔离 Backend 在授权同步前取得既有 schema_bootstrap_lock，防止与夹具跨进程建表交错。该锁仅用于隔离验证。

串行化后，使用同一个最终镜像 ID，连续三次从空 PostgreSQL 启动，每次 7 项授权与恢复检查全部通过。禁用原生缓存的性能影响及长期会话表现尚未评估。
