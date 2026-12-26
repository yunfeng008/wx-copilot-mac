"""群聊静默旁听记忆模块：按会话维护滑动历史窗口并持久化到磁盘。"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from pathlib import Path
import json
import threading
import time


@dataclass(slots=True)
class MemoryEntry:
    """单条群聊记忆记录。"""

    timestamp: str
    sender: str
    content: str
    is_self: bool = False
    is_bot: bool = False
    is_at_me: bool = False


class ConversationMemory:
    """为每个白名单会话保存最近 N 条静默旁听记录，供 DeepSeek 上下文与裁判使用。"""

    def __init__(self, store_file: Path, max_entries_per_chat: int = 30) -> None:
        self._store_file = store_file
        self._max_entries = max(5, max_entries_per_chat)
        self._lock = threading.RLock()
        self._chats: dict[str, deque[MemoryEntry]] = defaultdict(
            lambda: deque(maxlen=self._max_entries)
        )
        self._store_file.parent.mkdir(parents=True, exist_ok=True)
        self._load()

    def _load(self) -> None:
        if not self._store_file.exists():
            return
        try:
            raw = json.loads(self._store_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            for chat_name, items in raw.items():
                if not isinstance(items, list):
                    continue
                dq: deque[MemoryEntry] = deque(maxlen=self._max_entries)
                for item in items[-self._max_entries :]:
                    if not isinstance(item, dict):
                        continue
                    dq.append(
                        MemoryEntry(
                            timestamp=str(item.get("timestamp", "")),
                            sender=str(item.get("sender", "")),
                            content=str(item.get("content", "")),
                            is_self=bool(item.get("is_self", False)),
                            is_bot=bool(item.get("is_bot", False)),
                            is_at_me=bool(item.get("is_at_me", False)),
                        )
                    )
                self._chats[str(chat_name)] = dq
        except Exception:
            pass

    def _save(self) -> None:
        payload = {
            chat: [asdict(e) for e in dq]
            for chat, dq in self._chats.items()
            if dq
        }
        tmp = self._store_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._store_file)

    def add_message(
        self,
        chat_name: str,
        sender: str,
        content: str,
        *,
        is_self: bool = False,
        is_bot: bool = False,
        is_at_me: bool = False,
        timestamp: str | None = None,
    ) -> None:
        """静默记录一条消息（用户发言、群友发言或机器人自己的回复）。"""
        text = content.replace("\u200b", "").strip()
        if not chat_name.strip() or not text:
            return
        ts = timestamp or time.strftime("%m-%d %H:%M")
        entry = MemoryEntry(
            timestamp=ts,
            sender=sender.strip() or "未知",
            content=text,
            is_self=is_self,
            is_bot=is_bot,
            is_at_me=is_at_me,
        )
        with self._lock:
            self._chats[chat_name].append(entry)
            self._save()

    def get_recent(self, chat_name: str, limit: int = 20) -> list[MemoryEntry]:
        with self._lock:
            dq = self._chats.get(chat_name)
            if not dq:
                return []
            return list(dq)[-max(1, limit) :]

    def format_transcript(self, chat_name: str, limit: int = 20, exclude_last: bool = False) -> str:
        """将群聊记忆格式化为清晰易读的对话流水，供 LLM 理解前因后果。"""
        entries = self.get_recent(chat_name, limit=limit + (1 if exclude_last else 0))
        if exclude_last and entries:
            entries = entries[:-1]
        if not entries:
            return "（暂无更早的群聊记录）"

        lines: list[str] = []
        for e in entries:
            role_tag = ""
            if e.is_bot:
                role_tag = "[助手回复]"
            elif e.is_self:
                role_tag = "[主人]"
            elif e.is_at_me:
                role_tag = "[@我]"
            prefix = f"[{e.timestamp}] {e.sender}{role_tag}"
            lines.append(f"{prefix}: {e.content}")
        return "\n".join(lines)

    def clear(self, chat_name: str | None = None) -> None:
        with self._lock:
            if chat_name is None:
                self._chats.clear()
            else:
                self._chats.pop(chat_name, None)
            self._save()
