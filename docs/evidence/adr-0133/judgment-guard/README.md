# 判断工具次数守卫验证

在隔离工作树根目录运行

```bash
bash docs/evidence/adr-0133/judgment-guard/run.sh
node --test plugins/dsh-byq/runtime/byq-judgment-tool-guard.test.js
```

第一项使用本地已有的精确镜像
`sha256:4b7bdc95ad94dc4dda2ee82d32443d5c36515717f1fe043096f880ee321cbffc`。
容器禁网、只读根文件系统、非特权用户，使用临时目录及本机回环的合成
MCP 和模型服务。探针通过真实 rc4 ACP 流程发出两次相同的工具请求，
核对只有一次到达 MCP，工具守卫日志顺序为 ready、tool、blocked，
第二次拒绝原因是 BYQ_JUDGMENT_TOOL_LIMIT。模型共收到三次合成请求。
启动时可能出现未启用授权及网页服务的警告，这两项未用于探针。

第二项覆盖默认不限次数、显式次数、精确 MCP 工具名、篡改及存储失败。
此探针验证 DSH hook 与本地插件行为，未连接真实业务系统、付费模型或
生产数据。完整 Adapter 生命周期和租户授权需由各自的集成测试验证。
