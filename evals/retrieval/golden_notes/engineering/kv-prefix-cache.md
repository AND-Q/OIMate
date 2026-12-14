# KV Prefix Cache 实战优化笔记

最后更新：2026-10-12

## 缓存命中的硬前提

在多轮 Agent 对话中，上游推理引擎只对字节级完全一致的前缀复用 KV Cache。任何提前注入的动态时间戳、随机 UUID 或漂移的 Tool Schema 都会导致整段前缀失效。

### 工具注册表排序

所有内置工具与外部 MCP 工具必须按名称字典序排序输出，并在会话启动时写入 `session_start` 事件冻结。

```python
tools = sorted(registry.specs(), key=lambda spec: spec.name)
```

### 动态上下文后置

当前时间、工作区路径和 Git 分支绝不能放进 System Prompt，而是固化到每条 `user_message` 顶部的 `<runtime_context>` 块中，保证 `resume` 后重放结果字节级一致。

## 踩坑记录

### 思考模型回放（Preserved Thinking）

早期的实现只在最后一轮保留 `reasoning_content`，跨轮丢弃历史思考过程反而每次都击穿 DeepSeek 的前缀缓存。2026-10-10 起改为全轮完整回放 `reasoning_content`，缓存命中率从 48% 提升到 92.3%。
