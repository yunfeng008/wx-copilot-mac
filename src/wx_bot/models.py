"""核心数据模型定义。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal


@dataclass(slots=True)
class IncomingMessage:
    """标准化的入站微信消息事件。"""

    chat_name: str
    sender: str
    content: str
    is_at_me: bool = False
    is_self: bool = False
    source: Literal["notification", "wechat_ax", "local"] = "notification"
    timestamp: datetime = field(default_factory=datetime.now)
    raw_id: str = ""


@dataclass(slots=True)
class OutgoingAction:
    """标准化的出站发送动作。"""

    chat_name: str
    text: str
    at_users: list[str] = field(default_factory=list)
    at_all: bool = False
    priority: int = 10
    is_schedule: bool = False
    reason: str = ""
    skip_prefix: bool = False
    retry_count: int = 0
    max_wait_for_idle_sec: float | None = None
    trace_id: str = ""
    enqueued_at: float = 0.0


@dataclass(slots=True)
class SendResult:
    """拟人化发送执行结果。"""

    ok: bool
    status: Literal[
        "sent",
        "dry_run",
        "aborted_by_user",
        "paused",
        "takeover",
        "rate_limited",
        "duplicate_blocked",
        "sensitive_blocked",
        "emergency_stop",
        "timeout_waiting_idle",
        "screen_locked",
        "screen_recording_denied",
        "wechat_inactive",
        "verify_timeout",
        "verify_failed",
        "timeout",
        "error",
    ]
    detail: str = ""
