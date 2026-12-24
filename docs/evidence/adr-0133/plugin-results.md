# 第五批 · rc4 插件加载与 PDF 断网对照

**隔离候选加载通过。正式版本仍不切换。** [原始对照](requalification.md)中的现行配置、固定官方源码镜像均保持原样。以下修改只在断网容器的临时写层生效。

## 构建与加载

[构建脚本](plugin-build.sh)在固定 rc4 源码镜像执行上游 generate-typert.ts，为 55 个包生成 55 份产物。分别用 tsdown 构建 registry 和 API gateway，在工作区与 CLI 的 node_modules 中解析到这些包及 loader。没有禁用插件或修改 DSH 源码。将 BYQ PDF 插件复制到临时目录，仅把已删除的 network.ts 导入替换为[候选传输实现](pdf-network.mjs)。

[集成探针](plugin-probe.py)在构建后以 UID/GID 10002 启动工具与 ACP。核对初始化、原生会话、身份绑定、签名请求、报错组件和缺失模块。观察到以下结果。

| 用例 | 结果 |
| --- | --- |
| Product、Judgment 有效身份 | 均成功绑定并发出签名工具列表请求，未检出加载错误 |
| Product、Judgment 无效身份 | 仅身份插件拒绝，无绑定，无签名请求 |
| Product 原生委派 | 行情读取一次，越权调用被阻止，父会话收到结果，未检出加载错误 |

模型和 MCP 响应为本机脚本。未将这个实验与[正式业务链路对照](business-authorization.md)合并计算。完整插件清单、正式镜像构建和单向升级仍需独立核验。

## PDF 边界

- 只允许受限 HTTP(S) 直连。全部 DNS 答案都须为允许的公网地址，每跳重新验证，固定连接地址，保留原 URL 主机名。拒绝私网、混合 DNS、映射地址和不可核验的代理。取消后立即停止等待 DNS，底层系统查询可能稍后才结束。
- 复用原 BYQ 同源跳转限制、最多 5 次重定向、15 MiB 上限、30 秒总时限和 Worker 隔离。传输单测 6 项通过，原有下载和解析回归 17 项通过。慢流用例在测试进程中先核对选定地址，再将最终 socket 映射到断网容器的回环服务器，约 30 秒后连接关闭。未尝试外网下载或验证实际 OCR 引擎。
- **代理模式仍为 NO-GO**。无法证明远端代理的 DNS 解析和地址绑定，候选直接拒绝，不能声称代理与旧版功能等价。当前 Product Runner 会清除 HTTP_PROXY、HTTPS_PROXY、ALL_PROXY 等环境变量，已单独复跑 test_child_environment_forces_runner_runtime_root_and_drops_authority 通过。不能用清除环境变量证明所有网络部署都不走代理。

## 复现

从仓库根目录执行，使用已有的不可变镜像，不拉取镜像，不连接外部服务。

```sh
D=docs/evidence/adr-0133
python3 "$D/plugin-probe.py"
bash "$D/pdf-regression.sh"
docker run --rm --pull never --network none --cap-drop ALL --user 10002:10002 \
  -v "$PWD/$D:/evidence:ro" --entrypoint node \
  sha256:0bdf885463b847c1c6a28d2e81ccceb7a2e2d9529eb94a619ec439280442d8ec \
  --test /evidence/pdf-network.test.mjs
```
