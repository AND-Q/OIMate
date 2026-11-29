"""L2 Doom-Loop 死循环熔断检测器，按单轮对话追踪相同工具调用的连续失败"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from oimate.tools.base import RiskLevel

# 同一工具与同样参数连续失败达到告警和熔断的默认次数
DEFAULT_WARN_THRESHOLD = 3
DEFAULT_STOP_THRESHOLD = 5

DoomLoopAction = Literal["ok", "warn", "stop"]


@dataclass(frozen=True)
class DoomLoopDecision:
    """单次工具调用记录后的熔断判定结果"""

    action: DoomLoopAction
    count: int
    # 触发告警或熔断时追加到当前工具结果末尾的提示，未触发时为 None
    hint: str | None = None


def _call_fingerprint(tool_name: str, arguments: Mapping[str, Any]) -> tuple[str, str]:
    """把工具名和规范化排序后的参数序列化为可哈希的调用指纹"""
    canonical_args = json.dumps(
        arguments,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return (tool_name, canonical_args)


class DoomLoopDetector:
    """在单轮 run_turn 内检测重复失败的死循环，支持写/执行成功清零"""

    def __init__(
        self,
        *,
        warn_threshold: int = DEFAULT_WARN_THRESHOLD,
        stop_threshold: int = DEFAULT_STOP_THRESHOLD,
    ) -> None:
        self.warn_threshold = warn_threshold
        self.stop_threshold = stop_threshold
        # { (工具名, 参数字符串): 连续失败次数 }
        self._failures: dict[tuple[str, str], int] = {}

    def record(
        self,
        *,
        tool_name: str,
        arguments: Mapping[str, Any],
        is_error: bool,
        risk_level: RiskLevel | None = None,
    ) -> DoomLoopDecision:
        """记录一次工具执行结果，返回正常、提醒换思路或熔断终止的判定"""
        key = _call_fingerprint(tool_name, arguments)

        if not is_error:
            # 写入或执行类工具成功说明外部状态可能已改变，清空所有失败计数避免误伤正常开发循环
            if risk_level in ("write", "exec"):
                self._failures.clear()
            else:
                # 只读/网络工具成功不清空其他调用的计数，仅清除当前相同调用自身的计数
                self._failures.pop(key, None)
            return DoomLoopDecision(action="ok", count=0)

        count = self._failures.get(key, 0) + 1
        self._failures[key] = count

        if count >= self.stop_threshold:
            return DoomLoopDecision(
                action="stop",
                count=count,
                hint=(
                    f"\n[Doom loop detected: identical call to '{tool_name}' failed "
                    f"{count} times in a row. Stopping this turn.]"
                ),
            )
        if count >= self.warn_threshold:
            return DoomLoopDecision(
                action="warn",
                count=count,
                hint=(
                    f"\n[Warning: identical call to '{tool_name}' has failed {count} times "
                    "in a row. Stop retrying the same arguments; change your approach or "
                    "ask the user for help.]"
                ),
            )
        return DoomLoopDecision(action="ok", count=count)
