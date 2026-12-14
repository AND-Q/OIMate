# 项目 Beta（实时风控引擎）架构与部署

最后更新：2026-09-29

## 本地开发端口

- Go gRPC 核心服务监听 `9091`
- Prometheus 指标暴露端口为 `9092`

## 部署方式

使用多阶段 Alpine Dockerfile 打包为 24MB 静态二进制镜像，部署在杭州可用区的 Kubernetes 集群中，开启 HPA 按 CPU 65% 自动扩缩容。

### 环境变量

必须通过 Vault 注入 `RISK_REDIS_DSN` 与 `KAFKA_BROKERS`，严禁写死在 ConfigMap 中。

## 监控与告警

当 P99 规则评估延迟连续 3 分钟超过 `45ms` 时，Alertmanager 会通过飞书群机器人发出 P1 级别告警。
