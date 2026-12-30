"""群聊静默旁听记忆模块：按会话维护滑动历史窗口并持久化到磁盘。"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from pathlib import Path
import json
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from wx_bot.brain.archive import ChatArchive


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

    def __init__(
        self,
        store_file: Path,
        max_entries_per_chat: int = 30,
        archive: ChatArchive | None = None,
    ) -> None:
        self._store_file = store_file
        self._max_entries = max(5, max_entries_per_chat)
        self._archive = archive
        self._lock = threading.RLock()
        self._chats: dict[str, deque[MemoryEntry]] = defaultdict(
            lambda: deque(maxlen=self._max_entries)
        )
        self._store_file.parent.mkdir(parents=True, exist_ok=True)
        self._load()
        self._migrate_to_archive_if_empty()

    @property
    def archive(self) -> ChatArchive | None:
        return self._archive

    def _migrate_to_archive_if_empty(self) -> None:
        """首次启用 SQLite 归档库时，自动将现有 memory.json 存量记录无损迁入。"""
        if self._archive is None:
            return
        try:
            if self._archive.count_all() > 0:
                return
            for chat_name, dq in self._chats.items():
                for entry in dq:
                    self._archive.record(
                        chat_name,
                        entry.sender,
                        entry.content,
                        is_self=entry.is_self,
                        is_bot=entry.is_bot,
                        is_at_me=entry.is_at_me,
                        source="memory_migration",
                        timestamp=entry.timestamp,
                        dedup_window_sec=120.0,
                    )
        except Exception:
            pass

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
        source: str = "notification",
    ) -> None:
        """静默记录一条消息（用户发言、群友发言或机器人自己的回复），同步写入永久归档库。"""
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
        if self._archive is not None:
            try:
                self._archive.record(
                    chat_name,
                    entry.sender,
                    entry.content,
                    is_self=is_self,
                    is_bot=is_bot,
                    is_at_me=is_at_me,
                    source=source,
                )
            except Exception:
                pass

    def add_message_memory_only(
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
        """仅更新热记忆滑窗（适用于已写入 ChatArchive 的跨引擎消息，避免重复写库）。"""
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
            dq = self._chats[chat_name]
            # 防止通知中心与后台窗口 OCR 在几秒内重复把同一条写进内存滑窗
            if dq and dq[-1].content == entry.content and (
                dq[-1].sender == entry.sender or dq[-1].is_self == entry.is_self
            ):
                return
            dq.append(entry)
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
