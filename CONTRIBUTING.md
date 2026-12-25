# 参与 BeyondQuant

BYQ 是**个人非商业研究源码公开项目**，不是 OSI 开源项目。请先阅读 [LICENSE](LICENSE)：
机构使用、一般商业使用和任何实盘交易（包括个人自有资金）不在公共许可范围内。

## 报告问题

普通用户可在小巴会话或“反馈与建议”中提交；公开前预览并确认脱敏内容。也可直接提交
GitHub Issue。不要附上密码、Token、完整对话、真实账户、数据库或行情缓存。
安全漏洞按 [SECURITY.md](SECURITY.md) 私密报告，不在公开 Issue 贴利用细节或密钥。

普通意见或 bug 报告不要求签署源码贡献协议，也不因提交反馈就转让你的私有策略和数据。

## 提交代码、文档或素材

1. 确认你是为自己行事、有权贡献的个人。机构或职务/受托成果须先获得独立书面授权。
2. 阅读 [贡献者许可协议](CONTRIBUTOR_LICENSE_AGREEMENT.md)。你保留版权，但额外授予
   jefison-x 商业使用、转让及再许可权；不同意就不要提交要求合入的贡献。
3. 遵守 [AGENTS.md](AGENTS.md)、[架构](ARCHITECTURE.md) 和
   [开发流程](docs/DEVELOPMENT_WORKFLOW.md)，先讨论重大范围变化，使用隔离 worktree 和分支。
4. 为每个新增第三方文件/片段说明原始来源、版本、许可证和修改情况；不能仅填“来自网上/AI”。
   依赖变更须更新锁和第三方清单。不得去掉原始声明或把 copyleft 内容改名成 BYQ 原创。
5. 提交 Draft PR，写清范围、测试和风险。每位贡献者按协议格式在 PR 评论中明确接受对应
   base 协议摘要及本次完整 head。维护者审查共同作者/来源，不以 commit author/email 当作签名。
6. head 或协议变化时重新接受；签署后由维护者重新运行检查。未完成授权记录、测试、审查不得合并。

第三方代码有独立许可证时，CLA 不会使其消失。机器人不能代表人或机构签署。
未来商业授权须由有权授权者另行签发；合入 PR 不授予贡献者使用 BYQ 整体经营业务的权利。

维护者可用 `python3 scripts/ci/check-contribution.py --repo jefison-x/BeyondQuant --pr <编号>
--expected-head <完整SHA>` 只读核验。脚本从 GitHub 获取 base 协议、个人接受评论和当前 head 的
维护者批准；未知作者、机器人代签、未核验的共同作者声明均阻断。自动核验不能代替真实来源审查。
共同作者不能只用提交尾注完成授权；遇到无法自动核验的独立书面授权，暂停合入，由维护者先
审核证据并安排受测的核验方式，不直接跳过门禁。普通 Issue 不受该源码贡献检查影响。

## 权利和联系

维护者联系入口：[jefison-x](https://github.com/jefison-x)。不要在公开审计记录中添加本机邮箱。
权属记录见 [OWNERSHIP.md](docs/legal/OWNERSHIP.md)，第三方边界见
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## Dependabot 安全更新

六个 npm 目录和四个 Python 服务分别按生态分组处理安全更新，常规版本升级仍走专项资格验证。第三方包仍按原许可使用。
只有本仓库 `dependabot/npm_and_yarn/` 或 `dependabot/pip/` 分支中由 GitHub Dependabot 发起的元数据变更
适用此流程。首个提交须来自 Dependabot，后续仅接受它或维护者的 GitHub 已验证提交。
npm 分支只允许修改已有 npm 清单、锁文件和生成的 npm 许可清单。pip 分支限于
backend、gateway、runtime-adapter、signal-sandbox 的 `pyproject.toml` 及生成的
Python 依赖清单。禁止跨生态混改。机器人不能签署 CLA。

1. 维护者核对上游公告、包来源、完整性、许可、安装脚本和锁差异。不得混入人工源码。
   在隔离工作树运行 `python3 scripts/ci/license-inventory.py`，如有变化，维护者在同分支
   以已验证签名提交对应生态的清单。Python 更新须核对构建依赖，并验证受影响服务的构建和测试。核对 D15 的 DSH 版本与历史复现边界。
2. 核对最终提交并完成上述审查后，维护者在该提交的 GitHub **Approve** 审查正文
   单独写一行 `BYQ dependency provenance reviewed`。普通评论无效。
   使用 GitHub 连接器预检时，证据中的 `files` 须包含该 PR 所有分页的文件记录，保留 `filename` 和 `status`。
3. 重新运行该提交的 PR CI。缺失批准、未解决的变更请求、提交变化或来源不明均阻断。
   必须通过原有测试和合并门禁。无法直接验证的变更应另行开展依赖资格工作并记录来源。
