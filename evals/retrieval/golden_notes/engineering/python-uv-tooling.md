# Python uv 与 Ruff 工程化常用命令

最后更新：2026-10-05

## 环境与依赖管理

- 初始化虚拟环境并按锁文件同步：`uv sync`
- 添加开发依赖（测试和 lint 工具）：`uv add --dev pytest ruff`
- 在不污染项目依赖的情况下临时运行工具：`uvx ruff check .`

## 打包与全局安装

使用 `uv tool install .` 可以将 CLI 工具安装到用户级隔离环境，直接全局运行命令；升级本地修改则用 `uv tool install --reinstall --editable .`。

## 排查技巧

### 锁文件冲突

合并分支遇到 `uv.lock` 冲突时，不要手动编辑锁文件，直接执行 `uv lock` 重新生成，再用 `uv run pytest -v` 回归验证。
