"""L2 上下文压缩核心逻辑：Token 估算、轮次切分与历史摘要构造"""

from __future__ import annotations

import json
from dataclasses import dataclass

from oimate.providers.base import Message, ToolSpec
from oimate.session.events import (
    AssistantMessageEvent,
    CompactionEvent,
    SessionEvent,
    ToolResultEvent,
    UserMessageEvent,
)

# 构造历史抄本时，单条工具输出最多保留的字符数，避免摘要请求本身超窗
SUMMARY_TRANSCRIPT_TOOL_MAX_CHARS = 2_000

SUMMARY_SYSTEM_PROMPT = (
    "你负责把较早的对话历史浓缩成一份简明、准确的上下文交接摘要，供后续对话继续使用。\n"
    "请使用与原对话一致的语言，严格按以下四个小节输出，不要编造未发生过的事实：\n"
    "\n"
    "## 目标\n"
    "- 用户的核心目标、明确约束和已纠正过的偏好\n"
    "\n"
    "## 已完成\n"
    "- 已完成的工作、验证结果与关键结论\n"
    "\n"
    "## 关键文件\n"
    "- 涉及的精确文件路径、命令、关键报错或重要标识符（没有则写“无”）\n"
    "\n"
    "## 待办\n"
    "- 尚未完成的事项或下一步计划（没有则写“无”）\n"
    "\n"
    "规则：\n"
    "- 保持简洁，优先保留精确的文件路径、命令、报错信息和用户明确要求。\n"
    "- 如果输入中已包含早期摘要，请将仍然有效的信息与新对话合并去重，"
    "丢弃已过时的内容，不要整段照抄。\n"
    "- 只输出摘要正文，不要回应原对话中的问题。"
)


@dataclass(frozen=True)
class CompactionPlan:
    """一次上下文压缩的切分计划"""

    prev_summary: str | None
    events_to_compact: list[SessionEvent]
    compacted_through_sequence: int
    compacted_turns: int


def estimate_text_tokens(text: str) -> int:
    """按简单字符规则估算文本 Token 数：非 ASCII（如中文）约每字 1 token，ASCII 约 4 字符 1 token"""
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_chars = len(text) - non_ascii
    return non_ascii + (ascii_chars + 3) // 4


def estimate_request_tokens(
    messages: list[Message],
    tools: list[ToolSpec] | tuple[ToolSpec, ...] = (),
) -> int:
    """估算单次模型请求的输入 Token 总量（含消息正文、工具调用参数、思考过程与工具定义）"""
    # 与 openai_compat.serialize_messages 保持一致：计入所有回传给模型的 reasoning
    total = 0
    for msg in messages:
        # 每条消息计入固定角色封装开销
        total += 4
        total += estimate_text_tokens(msg.content)
        if msg.reasoning:
            total += estimate_text_tokens(msg.reasoning)
        for tc in msg.tool_calls:
            total += estimate_text_tokens(tc.name)
            args_json = json.dumps(tc.arguments, ensure_ascii=False, sort_keys=True)
            total += estimate_text_tokens(args_json)

    for spec in tools:
        total += estimate_text_tokens(spec.name)
        total += estimate_text_tokens(spec.description)
        params_json = json.dumps(spec.parameters, ensure_ascii=False, sort_keys=True)
        total += estimate_text_tokens(params_json)

    return total


def split_events_for_compaction(
    events: list[SessionEvent],
    *,
    keep_last_turn: bool,
) -> CompactionPlan | None:
    """按完整对话轮次切分待压缩事件，绝不拆开 assistant(tool_calls) 与 tool_result

    - 自动压缩（keep_last_turn=True）：只保留最后一个轮次（当前正在回答的提问），
      压缩之前全部轮次；总共不超过 1 轮时返回 None
    - 手动 /compact（keep_last_turn=False）：压缩全部有效轮次；没有有效轮次时返回 None
    """
    prev_summary: str | None = None
    cutoff_seq = 0
    for ev in events:
        if isinstance(ev, CompactionEvent):
            prev_summary = ev.summary
            cutoff_seq = ev.compacted_through_sequence

    active_events: list[SessionEvent] = [
        ev
        for ev in events
        if ev.sequence > cutoff_seq
        and isinstance(ev, (UserMessageEvent, AssistantMessageEvent, ToolResultEvent))
    ]
    if not active_events:
        return None

    turns: list[list[SessionEvent]] = []
    for ev in active_events:
        if isinstance(ev, UserMessageEvent):
            turns.append([ev])
        else:
            if not turns:
                turns.append([])
            turns[-1].append(ev)

    if keep_last_turn:
        if len(turns) <= 1:
            return None
        selected_turns = turns[:-1]
    else:
        selected_turns = turns

    events_to_compact = [ev for turn in selected_turns for ev in turn]
    if not events_to_compact:
        return None

    return CompactionPlan(
        prev_summary=prev_summary,
        events_to_compact=events_to_compact,
        compacted_through_sequence=events_to_compact[-1].sequence,
        compacted_turns=len(selected_turns),
    )


def _clip_tool_output(content: str, max_chars: int = SUMMARY_TRANSCRIPT_TOOL_MAX_CHARS) -> str:
    """抄本中单条超长工具输出按 40% 开头 + 60% 结尾截断，保留尾部报错与测试汇总"""
    if len(content) <= max_chars:
        return content
    head_len = int(max_chars * 0.4)
    tail_len = max_chars - head_len
    omitted = len(content) - head_len - tail_len
    if tail_len <= 0:
        return f"{content[:head_len]}\n... [省略 {omitted} 字符]"
    return f"{content[:head_len]}\n... [省略 {omitted} 字符] ...\n{content[-tail_len:]}"


def build_summary_messages(
    prev_summary: str | None,
    events_to_compact: list[SessionEvent],
) -> list[Message]:
    """把旧摘要（如有）与待压缩事件整理成纯文本抄本，构造不带工具的 2 条摘要请求消息"""
    parts: list[str] = []
    if prev_summary:
        parts.append(f"[已有早期摘要]\n{prev_summary}")

    lines: list[str] = []
    for ev in events_to_compact:
        if isinstance(ev, UserMessageEvent):
            lines.append(f"User:\n{ev.content}")
        elif isinstance(ev, AssistantMessageEvent):
            segments: list[str] = []
            if ev.content:
                segments.append(ev.content)
            for tc in ev.tool_calls:
                args_json = json.dumps(tc.arguments, ensure_ascii=False, sort_keys=True)
                segments.append(f"[ToolCall] {tc.name}({args_json})")
            if segments:
                lines.append("Assistant:\n" + "\n".join(segments))
        elif isinstance(ev, ToolResultEvent):
            clipped = _clip_tool_output(ev.content)
            lines.append(f"[ToolResult: {ev.tool_name} ({ev.status})]\n{clipped}")

    if lines:
        parts.append("[待压缩对话记录]\n" + "\n\n".join(lines))

    transcript = "\n\n".join(parts)
    return [
        Message(role="system", content=SUMMARY_SYSTEM_PROMPT),
        Message(role="user", content=transcript),
    ]
