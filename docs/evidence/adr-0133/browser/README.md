# 历史会话浏览器接续验证

在仓库根目录执行 `bash docs/evidence/adr-0133/browser/run.sh`。使用本地镜像、临时 PostgreSQL 和仅内部可访问的 Docker 网络。脚本退出时删除本次容器和网络。需要本机 Google Chrome、字体和 Debian 系统库。所有账号、问题和答案均为合成数据。

设置 `BYQ_BROWSER_ACP=1` 可让两轮合成回答分别经过 rc.2 和 rc.4 的真实 ACP 进程。脚本检查两个进程退出码、Gateway 发给夹具的完整已落库问答上下文以及浏览器刷新后的回答去重。镜像必须预先存在，脚本不会拉取镜像或调用付费模型。

浏览器使用实际前端源码构建的静态页面、Chromium、Gateway、Backend 和 PostgreSQL。登录通过真实 Product API 建立浏览器 Cookie。首次完成后重启 Gateway，关闭并重新打开浏览器，访问原会话链接发送「继续」，再刷新检查两条答案各出现一次。浏览器请求被限制在前端同源地址。

`runtime_fixture.py` 代替 Adapter 的 HTTP/SSE 传输，生成合成生命周期事件和终端回执。ACP 模式由 `../browser-acp.sh` 启动两个隔离进程，使用真实 Adapter 兼容层和回环模型检查传入上下文。两轮在独立 ACP 进程中执行，旧原生目录未直接迁移到第二轮。原生目录单向恢复由 `../forward-session.py` 单独验证。此测试没有运行真实生产 Adapter 的完整权限、进程槽与模型服务，也不能证明真实供应商或长时间运行的恢复能力。
