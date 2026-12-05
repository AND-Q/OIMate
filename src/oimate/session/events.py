"""
本文件用于规定的就是每种 type 的一行必须包含哪些字段。
会话日志的事件结构定义，所有对话与工具执行记录只追加写入
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter

from oimate.providers.base import TokenUsage, ToolCall
from oimate.tools.base import ToolStatus


def utc_now_iso() -> str:
    """返回精确到毫秒的当前 UTC 时间字符串，如 2025-06-01T08:00:00.123Z"""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class _BaseEvent(BaseModel):
    """所有会话事件的公共父类，提供序号与创建时间两个字段"""

    # 事件序号，从 1 开始逐条递增，由 SessionStore 校验连续性
    sequence: int = Field(ge=1)
    # 事件创建时间，未传入时自动取当前 UTC 时间
    created_at: str = Field(default_factory=utc_now_iso)


SessionKind = Literal["interactive", "subagent", "scheduled"]


class SessionStartEvent(_BaseEvent):
    """会话首条事件，记录工作区、模型与冻结的静态前缀信息"""

    # 事件类型标签，每个子类固定一个值，反序列化时据此区分事件种类
    type: Literal["session_start"] = "session_start"
    session_id: str
    workspace: str
    model: str
    system_prompt: str
    # 系统提示词与工具定义的短哈希，用来确认请求前缀没有变化
    prefix_hash: str
    # 会话来源类型：interactive（普通交互）、subagent（子代理）、scheduled（定时任务）
    session_kind: SessionKind = "interactive"
    # 子代理来源追溯字段：触发该子会话的父会话 ID、父工具调用 ID 与可选短标签
    parent_session_id: str | None = None
    parent_call_id: str | None = None
    subagent_label: str | None = None
    # 定时任务来源追溯字段：触发该定时会话的任务名称
    scheduled_job: str | None = None
    # 可选交互入口渠道标识（如 "feishu"），终端会话为 None
    channel: str | None = None
    tool_names: list[str] = Field(default_factory=list)
    # 会话启动时已加载并冻结的规则文件路径列表，供恢复与回放展示
    rule_files: list[str] = Field(default_factory=list)
    # 会话启动时已加载并冻结的长期记忆摘要列表（如 USER.md (120/1,500)）
    memory_summary: list[str] = Field(default_factory=list)
    # 会话启动时已发现并注入索引的 Skill 名称列表
    skill_names: list[str] = Field(default_factory=list)


class UserMessageEvent(_BaseEvent):
    """用户输入事件，附带本轮固化的运行环境上下文"""

    type: Literal["user_message"] = "user_message"
    content: str
    # 发送时的 UTC 时间与工作目录，写入日志后恢复会话时原样复用
    runtime_context: str = ""


class AssistantMessageEvent(_BaseEvent):
    """助手单次响应事件，记录回复文本、思考过程、工具调用与 Token 用量"""

    type: Literal["assistant_message"] = "assistant_message"
    content: str = ""
    # 模型返回的思考过程（reasoning_content），不支持的模型为 None
    reasoning: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: TokenUsage = Field(default_factory=TokenUsage)
    # 模型结束本次输出的原因，取自 finish_reason，如 stop、tool_calls
    stop_reason: str | None = None


class ApprovalEvent(_BaseEvent):
    """Gatekeeper 对工具调用的权限判定记录"""

    type: Literal["approval"] = "approval"
    call_id: str
    tool_name: str
    # 与 Gatekeeper 返回的 ApprovalDecision 一一对应
    decision: Literal["allow", "auto_approved", "ask_approved", "ask_denied", "deny"]
    reason: str = ""
    scope: Literal["once", "rule"] = "rule"
    # 自动审查模式调用模型产生的 Token 消耗，不进入主对话消息流
    reviewer_usage: TokenUsage | None = None


class ToolResultEvent(_BaseEvent):
    """工具执行结果事件，按 call_id 与工具调用成对记录"""

    type: Literal["tool_result"] = "tool_result"
    # 与 AssistantMessageEvent.tool_calls 中某次调用的 id 对应
    call_id: str
    tool_name: str
    content: str
    is_error: bool = False
    # 执行状态：ok、error、denied（被拒绝）、timeout（超时）、cancelled（被取消）
    status: ToolStatus = "ok"
    duration_ms: int = 0
    # 超长工具输出落盘后的文件路径，未触发落盘时为 None
    artifact_path: str | None = None
    # 子代理工具执行期间累计消耗的 Token 用量，供主会话汇总统计（不发给模型）
    subagent_usage: TokenUsage | None = None
    # 可选结构化元信息（如文件读写快照、子代理会话 ID），仅落库供 L2 重放与回放，不发给模型
    metadata: dict[str, Any] | None = None


class CompactionEvent(_BaseEvent):
    """上下文压缩点事件，记录压缩后的历史摘要与新起点"""

    type: Literal["compaction"] = "compaction"
    summary: str
    # 摘要覆盖到的最后一条事件序号，序号不大于它的事件不再发给模型
    compacted_through_sequence: int
    system_prompt: str
    prefix_hash: str
    # 本次压缩重新加载并冻结的规则文件路径列表
    rule_files: list[str] = Field(default_factory=list)
    # 本次压缩重新加载并冻结的长期记忆摘要列表
    memory_summary: list[str] = Field(default_factory=list)
    # 本次压缩重新扫描并冻结的 Skill 名称列表
    skill_names: list[str] = Field(default_factory=list)
    tokens_before: int = 0
    tokens_after: int = 0


class ErrorEvent(_BaseEvent):
    """运行过程中发生的可恢复或不可恢复错误事件"""

    type: Literal["error"] = "error"
    # 机器可读的错误码，如 empty_stream、max_steps
    code: str
    message: str
    recoverable: bool = True


# 所有事件类型的联合；按 type 字段的值直接选出对应的事件类来解析
SessionEvent = Annotated[
    SessionStartEvent
    | UserMessageEvent
    | AssistantMessageEvent
    | ApprovalEvent
    | ToolResultEvent
    | CompactionEvent
    | ErrorEvent,
    Field(discriminator="type"),
]

# 模块加载时构建一次解析器，之后逐条解析时复用
_EVENT_ADAPTER: TypeAdapter[SessionEvent] = TypeAdapter(SessionEvent)


def parse_session_event(raw_line: str) -> SessionEvent:
    """将单条事件的 JSON 文本反序列化为对应的 SessionEvent 实例"""
    return _EVENT_ADAPTER.validate_json(raw_line)
