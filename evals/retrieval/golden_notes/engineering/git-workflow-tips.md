# Git 变基、二分查错与工作树技巧

最后更新：2026-09-18

## 用 `git bisect` 快速定位回归提交

当某个历史测试突然挂了但不知道是近 50 个提交里哪一个引入的，使用二分法最多 6 步锁定罪魁祸首：

```bash
git bisect start
git bisect bad HEAD
git bisect good v0.4.0
git bisect run uv run pytest tests/test_compaction.py
```

## 用 `git worktree` 做 A/B 对比实验

在同一个仓库同时检出 `main` 与实验分支跑评测，不需要来回 `git stash` 或克隆两份：

```bash
git worktree add ../oimate-baseline origin/main
```

实验结束后执行 `git worktree remove ../oimate-baseline` 清理干净。

## 提交规范

统一采用 `<type>: <中文描述>` 格式，每次提交只包含一个独立完整的变更，避免把无关格式化改动混进核心修复里。
