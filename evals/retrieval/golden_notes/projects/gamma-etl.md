# 项目 Gamma（离线数仓 ETL）架构与部署

最后更新：2026-10-03

## 本地开发端口

- DuckDB Web UI 调试端口为 `4213`
- Airflow 调度界面监听 `8088`

## 部署方式

每日凌晨 02:30 由 Airflow 触发增量 Parquet 归档任务，清洗结果写入对象存储 `s3://gamma-lakehouse/silver/` 分区目录。

### 环境变量

任务依赖 `AWS_PROFILE=gamma-etl-readonly` 与 `DUCKDB_MEMORY_LIMIT=12GB`，避免 OOM 杀掉宿主机 worker。

## 监控与告警

如果凌晨任务到 04:00 仍未产出 `_SUCCESS` 标记文件，值班脚本会自动补跑一次并发送邮件日报。
