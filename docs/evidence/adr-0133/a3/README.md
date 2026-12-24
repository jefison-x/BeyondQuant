# A3 隔离单向升级验证

**结论**　无需在 rc2 上提前导出摘要。已验证两类 rc2 来源。原镜像生成的完整 v1 主绑定、以及带签名结算检查点的 v1 主绑定，都可在本实验的受控交接条件下接续到 rc4 Product 槽。尚不能批准默认升级。ADR-0133 的 A2 全链门槛仍未关闭，本次按维护者要求提前做 A3 定向实验，不改变采用条件。

| 路径 | 已观察到的结果 | 限制 |
| --- | --- | --- |
| [日线补数与临时提示](auto/repair.md) | rc2 经 MCP 提交，Data Worker 入库，Gateway 定时接续，rc4 复读。在线提示自动消失、离线重新登录与刷新通过 | 合成供应商和模型，专用只读候选，首问由隔离脚本提交 |
| [原版普通追问](historical.txt)与[签名对照](ordinary.txt) | rc2 首问、rc4 追问和第二次 rc4 启动分别持久化 2、4、6 条消息。每轮一次模型请求，逐条比对顺序、内容及最后一条回答 | 保留 BYQ 会话，按 ADR-0134 更换原生实例 |
| [原版未决任务](historical-pending.txt)与[签名对照](pending.txt) | 同一对话跨版本从等待进入可执行状态。v3 领取并派发一次，Adapter 结算。重启后精确查询相同预留，计数为 1，运行编号与终态一致，重复派发被拒绝。消息数为 2、3、5 | 无额外用户提问。脚本触发 Gateway 消费函数，未运行定时器和浏览器 |
| [原版会话与正式 MCP](historical-mcp.txt) | rc4 在原任务上完成 AgentRun 注册及绑定、授权、读取和审计。模型收到真实结果后回答，重启后未重复派发 | 只读一个研究任务，未运行交易、策略执行或通用写入 |
| [迁移中断](auto/restart.txt) | 写入 rc4 绑定后、恢复确认前退出 Adapter。新进程重新核对同一原始绑定与 Backend 代际，未改写已匹配的目标，原任务只派发一次 | 在完整落盘后停止，未模拟损坏卷 |
| [同工作区两条历史会话](auto/multi.txt) | 两条原版主绑定迁移后重启 Adapter，Gateway 经 HTTP 分别恢复两条会话。目标会话从 R17 接续到 R18，另一原链接保留 S22，无 R17 或 R18 | 同一用户的两个独立会话，只有一个未决任务 |
| [Chrome 保持打开](auto/live.txt) | 先看到 R17，任务完成后自动收到 R18，刷新各一条，未提交新问题 | 独立 Gateway HTTP 进程，定时线程发起一次 prompt |
| [关闭 Chrome](auto/offline.txt) | 任务完成前浏览器进程已退出。无浏览器时任务已结算，重新登录原链接后两条回答各一次 | 与在线组分别使用独立的新合成账号和数据库 |
| [原生压缩](../compaction/results.txt) | 同一原生 ID 经三个独立进程。普通请求 12、13、1 次，摘要请求 20、2、0 次。恢复后的模型输入包含早期 QX-0 摘要及 QX-11，再次重启后还包含 RX-0 摘要与 399.71 | 独立 ACP 实验，低阈值触发真实 compaction-basic，摘要内容由断网模型夹具生成 |
| [Backend 持久化](../a3-pending/results.txt) | 21 项通过，1 条依赖弃用警告。独立进程检查已派发但结果未知时禁止重放、迟到结算、启动身份轮换和会话替换 | 含原有回归测试，未启动 DSH |
| [独立业务授权复测](../a3-pending/adapter-rc4-results.txt) | 外部任务、错误身份、过期启动身份被拒绝，在途撤权和取消生效，恢复未复活已撤权限 | 独立的 Adapter 授权夹具，不能推断下述任务实际调用了业务工具 |

## 复现

从隔离工作树根目录执行。需要已缓存的精确镜像及本地 Docker。脚本不拉取镜像，不挂载任何存量会话。版本目录和数据库使用新建卷或 tmpfs。命令中的 ID 为本机实测值，重建后若 ID 不同，应复核并同步两个运行脚本的固定值。

```sh
D=docs/evidence/adr-0133
id=$(bash "$D/a3/build.sh")
test "$id" = sha256:c09a0d0b323b295c959e9c4e878d9d425ddba2e317f22da07dea39db9a441174
bash "$D/image/smoke.sh" "$id"
python3 "$D/check-candidate.py" "$id" --product-slot
bash "$D/a3/guard.sh" "$id"
bash "$D/a3/run.sh"
bash "$D/a3/run.sh" --pending
bash "$D/a3/run.sh" --historical
bash "$D/a3/run.sh" --historical --pending
bash "$D/a3/run.sh" --historical --mcp
bash "$D/a3/run.sh" --restart --pending
bash "$D/a3/run.sh" --browser
bash "$D/a3/run.sh" --offline
bash "$D/a3/run.sh" --multi --restart
python3 "$D/compaction/run.py"
bash "$D/a3-pending/run.sh"
ADAPTER_IMAGE="$id" bash "$D/business-probe.sh" adapter
```

[A2 候选](../candidate-image.md)上先叠加两项隔离修正。普通执行配置仅允许 deepseek-v4.1-flash，原默认 deepseek-v4-flash 引发 session/new -32603。校正后普通对话通过，任务接续仍报 -32603。rc4 的 packages/core/tools/src/index.ts 改为检查 inherited tools。仅为候选调整 BYQ 插件对该具体诊断的匹配，继续执行 ADR-0085 的空继承工具集合和调用前守卫。只增加该修正后同一任务链通过。[guard.sh 的 18 项测试](guard.txt)在已安装插件上通过，用 rc4 的诊断文本替换原测试的 rc2 文本。三角色启动、未知角色拒绝、已安装 ACP、插件内容和 PDF 定向检查通过。未修改 DSH、正式产品配置或默认镜像。

## 原版 rc2 的证据边界

- [运行脚本](run.sh)固定本地 rc2 镜像。指定 `--historical` 时，旧 Runner、Adapter、合同、DSH 和 profile 全部使用镜像内文件。旧版只生成主绑定，未生成 ADR-0134 签名检查点。原版组的 Gateway 事件由当前代码按旧 Adapter 的真实事件写入，未运行旧版完整 Gateway。默认对照组才挂载本工作树 Adapter、合同和临时旧 profile。两组均用脚本调用 Adapter，替代凭据解析和最后一跳模型网络，使用断网合成应答。版本切换时重建 Adapter 和 Product Runner，使用真实槽控制套接字及根进程管理。
- [候选迁移入口](historical.py)要求旧 Runner 已停止、旧工作区只读，且原版 v1 主绑定完好。测试明确禁止存在旧交接文件。旧端通过 Gateway 正常投影和 TraceStore 写入合成事件。在 rc4 端使用现行绑定读取器按旧路径验证文件所有权、权限、规范字节、工作区、原生标记、结算和进程清理状态。从连续公开事件还原终态回执，并核对其后紧接释放事件。不会提取私有推理或重放旧工具。
- [迁移检查](relocate.py)覆盖 15 组前驱异常和 5 组历史事件异常。Backend 在新启动代际下核实旧根、终态、授权和未决责任。原绑定摘要仅在迁移时计算，作为已有 Backend 协议的操作编号。旧端无需生成、保存或补签摘要。原版入口和签名对照独立选择，签名缺失或错误不会自动进入原版入口。
- 目标绑定在互斥锁内原子写入，只重定位工作目录。相同目标须再次取得 Backend 确认，已有其他内容、已开始接续或凭据不全均停止。支持同一所有者工作区内一条或多条完整 v1 主绑定，要求原生标记、连续且成功结束的公开记录。逐条向 Backend 查询活动目录，并排除重复工作目录、原生 ID 或业务根。按会话确认和写入，整个工作区不具备原子提交语义。全部成功前不开放服务，中断后重新核验相同绑定。未覆盖 v2、标记缺失、无释放记录、已归档会话混合存储、源卷被整体伪造等情况。既有卷和 Gateway 持久化记录必须来自可信受控存储。

## Gateway 与真实浏览器

[浏览器实验](auto/browser.sh)在隔离网络内启动独立的 Gateway、Adapter HTTP、MCP、Backend、PostgreSQL、Vite 和 Chrome。旧端用正式注册函数保存任务上下文。rc4 候选在启动时迁移，浏览器不承担迁移。独立 [Gateway 启动脚本](auto/gateway.py)从原有任务注册记录读取身份，调用正式会话恢复函数，经 Adapter HTTP 校验、持久化恢复边界并确认。只在隔离实验中增加启动入口与传输转发，未改变正式部署。

[Chrome](auto/browser.mjs)通过同源 Product API 登录和打开原会话，先确认只有 R17。测试随后通过独立进程模拟 SignalJob 完成。未手动调用消费或唤醒函数，也未缩短调度间隔。观察器断言唯一成功的 prompt 来自 Gateway 自己的 TaskContinuationDelivery 线程。核对 Backend 持久预留为已结算、派发计数为一，浏览器未提交新问题，刷新后两条回答各一份。离线组还等待第一个 Chrome 进程退出后才完成任务，确认结算后再启动新浏览器。SignalJob 未显示数据准备专用提示，不能据此推断该提示出现后会消失。

- 非浏览器对照组的 [Gateway 驱动](gateway/driver.py)使用正式事件投影、TraceStore、恢复边界写入和确认、Backend 终态核验、对话上下文选择与 v3 消费函数。第一次将历史截在释放前，漏掉 session.closed，重启时 TraceStore 正确拒绝断号。现在保留该事件，再持久化 session.reattached 并确认。没有修改序号。测试通过进程内调用连接 Adapter，手动触发消费轮次和生命周期投递。没有启动 Gateway HTTP 服务、定时器或浏览器。
- [任务夹具](job.py)用合成用户提交 SignalJob，预置已验证快照，在对照组模拟停机期间完成，在浏览器组等页面就绪后再完成。未运行信号计算 worker。Gateway 和 Adapter 通过 Unix 套接字访问真实 Backend，状态保存在隔离 PostgreSQL。普通对照组使用空工具目录。

## 正式 MCP 读取

`--mcp` 启动[仓库 MCP 服务](mcp.sh)，在独立断网容器编译运行。通过专用套接字转发原始协议，MCP 不挂载会话、控制账本或数据库。旧资格策略只允许委派，实测返回 BYQ_ROLE_DENIED。只放行读取但省略 AgentRun 注册时，Backend 返回 409，未执行读取。最终[候选策略](continuation-policy.mjs)将预留回合限定在注册、授权、原任务读取和审计四个工具，不允许委派或业务写入。实际对象、身份和预留仍由 MCP 和 Backend 核验。

[Backend 独立核对](verify.py)要求四次范围准入，AgentRun 创建与原生身份绑定各一次，三次工具进入与结算，授权、精确任务读取、审计各一次，无中止。测试模型在接续回合有五次请求，四次分别发起工具调用，最后一次读取审计结果并回答。任务只派发一次。以上证明协议和权限制约下可执行这条读取路径，不代表真实模型一定会选择该工具序列。

- [压缩夹具](../compaction/run.py)在独立副本上实验。仅改 BYQ 标记得到 -32602，再移动 cwd 索引仍得到 -32603。整文件重压成单帧也失败。成功路径同步标记、目录索引及原生 v4 首帧 cwd，断言后续压缩帧逐字节一致。该格式实验不能直接用于业务卷，Product 槽替换路径不改写原生文件。

正式准入仍需覆盖其他存量卷形态、完整 A2 与 A4。模型和任务完成由断网夹具驱动，未验证实际付费模型。只考察 rc2 到 rc4 单向升级。
