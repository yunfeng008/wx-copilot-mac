"""可插拔消息监听抽象接口（便于未来无缝切换本地 DB 解密或企微通道）。"""

from __future__ import annotations

from abc import ABC, abstractmethod

from wx_bot.models import IncomingMessage


class MessageListener(ABC):
    """消息采集层统一抽象。"""

    @abstractmethod
    def warmup(self) -> None:
        """冷启动采集当前基线，避免启动瞬间把历史旧消息当成新消息回复。"""

    @abstractmethod
    def poll(self) -> list[IncomingMessage]:
        """轮询一次并返回自上次调用以来新增的标准化消息列表。"""
