# Docker 容器排障与镜像瘦身清单

最后更新：2026-09-21

## 镜像体积优化

- Python 服务优先选 `python:3.12-slim` 而不是完整的 `python:3.12`，能减少约 750MB 体积。
- 使用多阶段构建（multi-stage build），将 `gcc`、`build-essential` 留在 builder 阶段，运行阶段仅拷贝 `.venv` 与源码。
- 在 `.dockerignore` 中排除 `.git`、`.venv`、`.pytest_cache` 和本地大数据目录。

## 线上排障命令

### 僵尸进程与信号不响应

如果容器 `docker stop` 每次都要卡满 10 秒才被 `SIGKILL` 强杀，通常是使用了 shell 形式 `CMD python app.py` 导致 PID 1 是 `/bin/sh` 吞掉了 `SIGTERM`。改为 exec 数组形式 `CMD ["python", "app.py"]` 或加 `--init`（tini）即可秒退。

### 磁盘占满清理

查看容器日志和悬空层占用：`docker system df -v`；安全清理未使用的构建缓存：`docker builder prune --keep-storage=5GB`。
