# 项目 Alpha（前端仪表盘）架构与部署

最后更新：2026-09-14

## 本地开发端口

- Vite 开发服务器监听 `5173`
- Mock API 代理端口为 `5174`

## 部署方式

构建产物通过 GitHub Actions 推送到 Cloudflare Pages，静态资源开启 Brotli 压缩与一年强缓存。

### 环境变量

生产环境只需设置 `VITE_API_ORIGIN=https://api.alpha.internal`，严禁把任何私密 Token 放进 `VITE_` 前缀变量中。

## 监控与告警

前端异常通过 Sentry SDK 上报，sourcemap 在 CI 阶段上传并在发布后从公开目录删除。
