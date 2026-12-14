# Linux systemd 与 macOS launchd 常驻服务对比

最后更新：2026-10-20

## Linux systemd 配置要点

服务文件放在 `~/.config/systemd/user/oimate.service`，通过 `loginctl enable-linger $USER` 确保 SSH 断开后用户级守护进程不被系统回收。

### 阻止配置错误引发重启风暴

将 `Restart=on-failure` 与 `RestartPreventExitStatus=78` 配合使用。当缺少 API Key 或配置文件语法错误时，进程以退出码 `78` 退出，systemd 立刻停止无意义循环重启。

## macOS launchd 配置要点

plist 文件位于 `~/Library/LaunchAgents/com.oimate.daemon.plist`。launchd 没有类似 `RestartPreventExitStatus` 的退出码白名单，因此需要注入环境变量 `OIMATE_LAUNCHD_SUPERVISED=1`，遇到致命配置错误时映射为退出码 `0` 配合 `KeepAlive.SuccessfulExit=false` 刹车。

## 密钥管理规范

绝不将 `DEEPSEEK_API_KEY` 或 `FEISHU_APP_SECRET` 写进 unit/plist 文件正文，统一放在权限为 `0600` 的 `~/.oimate/daemon.env` 中。
