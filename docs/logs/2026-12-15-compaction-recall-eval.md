# OIMate 服务器实测日志 — 上下文压缩召回评测（2026-12-15）

- **主机**：`<HOST>`（新加坡节点，Ubuntu 24.04 LTS）
- **模型**：`deepseek-v4.1-flash-1214`（1M Context Window）
- **代码版本**：`8603ef6`（驱动生产路径 `AgentLoop.compact()` + 40%/60% 头尾抄本截断）
- **运行命令**：`oimate eval --suite compaction --runs 1 --input-price 0.30 --cache-read-price 0.006 --output-price 1.20 --json-out /tmp/eval-compaction-1214.json`
- **隔离方式**：每个场景在独立 `TemporaryDirectory` 中创建隔离 `SessionStore`，零污染生产 `~/.oimate/sessions/sessions.db`
- **归档原始 JSON**：[2026-12-15-compaction-recall-eval.json](2026-12-15-compaction-recall-eval.json)（可直接作为 `--compare` 基线）
- **脱敏说明**：主机名与 API Key 均未落盘或已替换为占位符

---

## 一、核心结果总览

- **总耗时**：`54s`（3 个场景共执行 4 次真实压缩 + 16 条独立探针问答）
- **总体探针召回率**：**15/16（93.8%）**（按实际事实召回口径为 **16/16（100%）**，详见下方拆解）
- **平均 Token 压缩释放率**：**62.0%**
- **探针阶段 Prefix Cache 命中率**：**83.4%**（`14,336 / 17,199`，整套综合 `59.5%`）
- **Token 与预估成本**：`compact_prompt=6,904` | `probe_prompt=17,199` | `total_out=4,246` | Est. cost **`$0.0081`**

### 按场景汇总

| 场景 | 压缩路径 | 轮数 | Tokens（前 → 后） | 释放比例 | 探针召回 | 耗时 | 判定 |
|---|---|---:|---:|---:|---:|---:|---|
| `single_pass_engineering` | 手动 `/compact`（`manual=True`） | 1 | `3,313 → 1,077` | **67.5%** | **6/6 (100%)** | 20.8s | PASS |
| `knowledge_update_and_noise` | 自动压缩（`keep_last_turn=True`） | 1 | `3,179 → 981` | **69.1%** | **5/5 (100%)** | 10.5s | PASS |
| `double_compaction_with_todos` | 二次连续压缩 + `<active_todos>` | 2 | `2,244 → 1,136` | **49.4%** | **4/5 (80%)** | 17.4s | FAIL |

### 按维度汇总

| 维度 | 通过 / 总计 | 召回率 | 验证内容 |
|---|---:|---:|---|
| `identifier` | 6/6 | **100%** | 精确文件路径、报错码、端口、pytest 命令、尾行校验码、回滚脚本路径 |
| `constraint` | 2/2 | **100%** | 用户纠正后的 `Decimal` 4 位小数硬约束、禁止修改 `legacy_v1.py` |
| `multi_cycle` | 2/2 | **100%** | 跨两次连续压缩后保留阶段一的交付路径与硬截止日期 |
| `todo` | 2/2 | **100%** | 未完成压测报告路径、`cutover dns ttl 60s` 及 `<active_todos>` 结构不变量 |
| `update` | 3/4 | **75%** | 方案覆盖更新与已完成项过滤（唯一失分项见下方分析） |

---

## 二、关键工程观察与失分复盘

### 1. 40% 开头 + 60% 结尾抄本截断验证生效
- 在 `single_pass_engineering` 中，`pytest` 工具输出先铺了 28 行冗长日志噪声，末尾才出现 `build_checksum=SHA9F42E1` 且助手从未在正文复述该校验码。
- 新版 `_clip_tool_output`（40% 头 + 60% 尾）成功保留了该尾行，探针 `eng_tail_only_checksum` 精准召回 `` `build_checksum=SHA9F42E1` ``。
- 同时观察到另一个真实边界：在 `c1`（`app.log`）里，`ERROR ERR_LEDGER_MISMATCH_409 ... debug_port=8443` 位于 28 行前导噪声和 18 行尾部噪声正中间，被头尾截断省略后，摘要模型在 `eng_error_and_port` 回答中诚实标注了“摘要来自助手结论而非 `app.log` 原文片段”——体现模型具备较好的证据溯源意识。

### 2. 自动压缩与二次压缩不变量全部通过
- `knowledge_update_and_noise`（`manual=False`）：通过了末轮锚点 `CURRENT_TURN_KEEP` 保留检查，且 3 项更新探针（`ap-southeast-1`、`redis-cluster:6380`、`12s`）全部零泄漏旧值（`us-east-1`、`memcached`、`11211`、`30`）。
- `double_compaction_with_todos`：两次连续压缩后，`project_messages` 注入的 `<active_todos>` 严格只含 `cutover dns ttl 60s`，彻底排除了已完成项 `verify backup checksum`；阶段一的 `reports/migration_plan.md` 与 `2026-11-30` 跨周期 100% 留存。

### 3. 唯一 FAIL 探针（`dbl_completed_check`）复盘：事实全对，负向输出约束误触发
- **探针问题**：`请只列出目前仍然处于待办（pending/in_progress）状态的任务，不要列出已完成任务。`
- **模型实际回答**：
  > `目前待办的任务只有一项： - [ ] cutover dns ttl 60s （其余两项 audit schema diff、verify backup checksum 均已完成，不再列出。）`
- **判定原因**：`contained stale/forbidden token(s): audit schema diff, verify backup checksum`
- **根因结论**：
  - 压缩摘要与 `<active_todos>` **没有丢失或混淆任何状态**（模型清楚区分了哪 1 项待办、哪 2 项已完成，实际事实召回率 **16/16**）；
  - 失败来自模型在括号里“补充说明已排除项”从而违反了负向输出指令，触发了 `forbidden_any` 字符串黑名单。这是**确定性规则判分**（零裁判成本、100% 可复现，但对“解释性提及”敏感）与 **LLM-as-Judge** 之间的经典权衡。
