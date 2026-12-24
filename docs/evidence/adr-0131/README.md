# ADR-0131 修复前验证

第六批已接受 ADR-0131，见[原生恢复验证](recovery.md)。以下为原始记录。

2026-12-21，在独立开发栈检验 [ADR-0131](../../architecture/adr/ADR-0131-deepseek-tool-input-recovery.md) 的故障假设。未访问生产。以下均为基线证据。

## 确定性复现

在已包含官方 DSH 的隔离 ACP 镜像中用合成事件驱动原翻译器。无需模型密钥、业务权限或网络，未执行工具。

```sh
docker run --rm -i --network none --read-only --pull never --entrypoint node \
  -w /opt/dsh-runtime "$ISOLATED_ACP_IMAGE" --input-type=module < docs/evidence/adr-0131/reproduce.mjs
```

合法分片产生 finish。带尾逗号的参数在 message_stop 抛出与现场一致的错误。这证明解析器对该类输入的行为，无法据此推断现场具体错在哪个字符。

## 原题自然运行

仅使用隔离环境普通用户，按 ADR-0115 将该用户已有的官方 DeepSeek 密钥另存为该用户独立搜索凭据，未读取生产凭据。通过 Chromium 登录回环前端，经 Gateway 发送原题一次。计划最多一个用户回合、零业务任务、总时限 300 秒。

> 帮我查一下，tushare 500元 的数据接口能否获取到全面etf数据？

四次公开检索、二十二次网页读取均有完成事件。返回内容区分了基础日线、专项份额规模及单独授权的实时数据。刷新后可见问答，共两条消息。终态 session.result，序号 60，轮次 completed / closed，业务工具入口记录为零。没有重复发送。本次未触发非法 JSON，不能证明恢复路径已通过。
