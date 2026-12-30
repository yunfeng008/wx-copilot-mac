"""微信群聊永久归档与检索模块（纯 Python 标准库 SQLite + FTS5）。

设计目标：
1. 打破 memory.json 单群 200 条上限，长期持久化白名单群的每一条捕获记录；
2. 兼容通知中心横幅与后台窗口 OCR 双源入库：自动去重，并在 OCR 拿到更完整正文时原地补全通知横幅截断；
3. 支持按群名、发言人、关键词、时间范围（today / yesterday / 24h / 7d / 日期）高速检索与 AI 总结。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
import hashlib
import logging
import re
import sqlite3
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

_NORM_SPACE_RE = re.compile(r"[\s\u200b\u200c\u200d\ufeff]+")
_NORM_PUNCT_RE = re.compile(r"[，。！？、；：“”‘’（）()【】\[\]《》<>.,!?;:'\"`~·—\-]+")
_RELATIVE_DURATION_RE = re.compile(r"^(\d+)\s*([mhdw])$", re.IGNORECASE)
_IMPORT_BRACKET_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?|\d{2}-\d{2}\s+\d{2}:\d{2})\]\s*([^:：\n]{1,40})[:：]\s*(.+)$"
)
_IMPORT_WECHAT_HEADER_RE = re.compile(
    r"^([^\n:：]{1,40})\s+(\d{4}[-/]\d{1,2}[-/]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?|\d{1,2}[-/]\d{1,2}\s+\d{1,2}:\d{2}|\d{1,2}:\d{2})\s*$"
)
_IMPORT_SIMPLE_RE = re.compile(r"^([^:：\n]{1,32})[:：]\s*(.+)$")


def normalize_for_dedup(text: str) -> str:
    """用于跨来源（通知横幅 vs 后台 OCR）去重比对的宽松归一化文本。"""
    cleaned = _NORM_SPACE_RE.sub("", text or "")
    cleaned = _NORM_PUNCT_RE.sub("", cleaned)
    return cleaned.lower()


def _strip_ellipsis_suffix(text: str) -> str:
    t = (text or "").strip()
    for suffix in ("...", "……", "…"):
        if t.endswith(suffix):
            t = t[: -len(suffix)].strip()
    return t


def parse_time_bound(raw: str | int | float | None, *, is_end: bool = False) -> int | None:
    """将常见时间表达（today/yesterday/24h/7d/YYYY-MM-DD/ISO/时间戳）解析为毫秒时间戳。"""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return None
        return int(val * 1000) if val < 10_000_000_000 else int(val)

    s = str(raw).strip()
    if not s:
        return None
    lower = s.lower()
    now = datetime.now()

    if lower in ("today", "今天", "今日"):
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        target = start + timedelta(days=1) - timedelta(milliseconds=1) if is_end else start
        return int(target.timestamp() * 1000)

    if lower in ("yesterday", "昨天", "昨日"):
        start = (now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        target = start + timedelta(days=1) - timedelta(milliseconds=1) if is_end else start
        return int(target.timestamp() * 1000)

    m_rel = _RELATIVE_DURATION_RE.match(lower)
    if m_rel:
        amount = int(m_rel.group(1))
        unit = m_rel.group(2).lower()
        delta_map = {
            "m": timedelta(minutes=amount),
            "h": timedelta(hours=amount),
            "d": timedelta(days=amount),
            "w": timedelta(weeks=amount),
        }
        target = now if is_end else (now - delta_map[unit])
        return int(target.timestamp() * 1000)

    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        val = float(s)
        return int(val * 1000) if val < 10_000_000_000 else int(val)

    # 尝试解析纯日期或日期时间
    date_only_formats = ("%Y-%m-%d", "%Y/%m/%d")
    for fmt in date_only_formats:
        try:
            dt = datetime.strptime(s, fmt)
            if is_end:
                dt = dt.replace(hour=23, minute=59, second=59, microsecond=999000)
            return int(dt.timestamp() * 1000)
        except ValueError:
            pass

    dt_formats = (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
    )
    for fmt in dt_formats:
        try:
            dt = datetime.strptime(s, fmt)
            return int(dt.timestamp() * 1000)
        except ValueError:
            pass

    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None


def _parse_display_timestamp_ms(ts_str: str | None) -> int:
    """尽量把历史显示时间（如 '12-30 14:20' 或 '2026-12-30 14:20:00'）还原为毫秒时间戳。"""
    if not ts_str or not ts_str.strip():
        return int(time.time() * 1000)
    s = ts_str.strip()
    parsed = parse_time_bound(s, is_end=False)
    if parsed is not None:
        return parsed
    now = datetime.now()
    for fmt, prefix in (
        ("%Y-%m-%d %H:%M:%S", f"{now.year}-"),
        ("%Y-%m-%d %H:%M", f"{now.year}-"),
        ("%Y/%m/%d %H:%M", f"{now.year}/"),
    ):
        try:
            dt = datetime.strptime(f"{prefix}{s}", fmt)
            # 若跨年导致时间晚于当前超过 1 天，回拨一年
            if dt > now + timedelta(days=1):
                dt = dt.replace(year=now.year - 1)
            return int(dt.timestamp() * 1000)
        except ValueError:
            pass
    m_time = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", s)
    if m_time:
        try:
            dt = now.replace(
                hour=int(m_time.group(1)),
                minute=int(m_time.group(2)),
                second=int(m_time.group(3) or 0),
                microsecond=0,
            )
            return int(dt.timestamp() * 1000)
        except ValueError:
            pass
    return int(time.time() * 1000)


@dataclass(slots=True)
class ArchivedMessage:
    """单条永久归档的聊天消息。"""

    id: int
    chat_name: str
    sender: str
    content: str
    timestamp: str
    epoch_ms: int
    is_self: bool = False
    is_bot: bool = False
    is_at_me: bool = False
    source: str = "notification"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ChatArchive:
    """基于 SQLite + FTS5 的本地永久群聊归档与检索引擎。"""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._fts_mode: str = "none"  # trigram / unicode61 / none
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_name TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    content TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    epoch_ms INTEGER NOT NULL,
                    is_self INTEGER NOT NULL DEFAULT 0,
                    is_bot INTEGER NOT NULL DEFAULT 0,
                    is_at_me INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'notification',
                    norm_content TEXT NOT NULL DEFAULT '',
                    content_hash TEXT NOT NULL DEFAULT ''
                );
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_chat_time ON messages(chat_name, epoch_ms DESC);"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_chat_hash ON messages(chat_name, content_hash, epoch_ms DESC);"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_time ON messages(epoch_ms DESC);"
            )

            # 尝试建立 FTS5 索引（优先 trigram 以原生支持中文任意子串，降级为 unicode61）
            self._init_fts(cur)
            self._conn.commit()

    def _init_fts(self, cur: sqlite3.Cursor) -> None:
        existing = cur.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='messages_fts'"
        ).fetchone()
        if existing is not None:
            sql_text = str(existing["sql"] or "").lower()
            self._fts_mode = "trigram" if "trigram" in sql_text else "unicode61"
            return

        for mode, tok in (("trigram", "tokenize='trigram'"), ("unicode61", "tokenize='unicode61'")):
            try:
                cur.execute(
                    f"""
                    CREATE VIRTUAL TABLE messages_fts USING fts5(
                        chat_name,
                        sender,
                        content,
                        content='messages',
                        content_rowid='id',
                        {tok}
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
                        INSERT INTO messages_fts(rowid, chat_name, sender, content)
                        VALUES (new.id, new.chat_name, new.sender, new.content);
                    END;
                    """
                )
                cur.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
                        INSERT INTO messages_fts(messages_fts, rowid, chat_name, sender, content)
                        VALUES('delete', old.id, old.chat_name, old.sender, old.content);
                    END;
                    """
                )
                cur.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
                        INSERT INTO messages_fts(messages_fts, rowid, chat_name, sender, content)
                        VALUES('delete', old.id, old.chat_name, old.sender, old.content);
                        INSERT INTO messages_fts(rowid, chat_name, sender, content)
                        VALUES (new.id, new.chat_name, new.sender, new.content);
                    END;
                    """
                )
                self._fts_mode = mode
                return
            except sqlite3.OperationalError:
                continue
        self._fts_mode = "none"

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    @staticmethod
    def _is_generic_sender(sender: str, chat_name: str) -> bool:
        s = (sender or "").strip()
        return not s or s in ("未知", "群友", "未知成员") or s == chat_name.strip()

    @staticmethod
    def _hash_content(norm_text: str) -> str:
        return hashlib.sha256(norm_text.encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def _texts_match_or_truncate(existing_raw: str, existing_norm: str, new_raw: str, new_norm: str) -> bool:
        """判断两条消息是否属于同一条内容的重复/通知横幅截断补全。"""
        if not existing_norm or not new_norm:
            return False
        if existing_norm == new_norm:
            return True
        # 处理通知横幅被截断带 '...' 或 OCR 拿到更完整正文的情况
        ex_no_ell = normalize_for_dedup(_strip_ellipsis_suffix(existing_raw))
        nw_no_ell = normalize_for_dedup(_strip_ellipsis_suffix(new_raw))
        shorter, longer = (
            (ex_no_ell, nw_no_ell) if len(ex_no_ell) <= len(nw_no_ell) else (nw_no_ell, ex_no_ell)
        )
        if len(shorter) >= 8 and (longer.startswith(shorter) or shorter in longer):
            return True
        return False

    def record(
        self,
        chat_name: str,
        sender: str,
        content: str,
        *,
        is_self: bool = False,
        is_bot: bool = False,
        is_at_me: bool = False,
        source: str = "notification",
        timestamp: str | None = None,
        epoch_ms: int | None = None,
        dedup_window_sec: float = 90.0,
    ) -> tuple[bool, int]:
        """写入一条归档记录；返回 (是否真正新增/更新, 记录 id)。

        智能去重策略：
        - 同一群在 dedup_window_sec 内遇到相同内容：
          - 若两边 sender 均非占位且明确不同（如 A 和 B 先后发“收到”），视为不同消息，均保留；
          - 若为同一来源或跨来源重复（如 notification 后 window_ocr 再次扫到），不重复插入；
            如果新消息正文更完整（例如 OCR 补全了被通知截断的原文）或 sender 更准确，则原地更新。
        """
        chat = (chat_name or "").strip()
        text = (content or "").replace("\u200b", "").strip()
        if not chat or not text:
            return False, 0

        snd = (sender or "").strip() or "未知"
        ms = epoch_ms if epoch_ms is not None else _parse_display_timestamp_ms(timestamp)
        ts_str = (timestamp or "").strip() or datetime.fromtimestamp(ms / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
        norm = normalize_for_dedup(text)
        if not norm:
            return False, 0
        c_hash = self._hash_content(norm)

        with self._lock:
            cur = self._conn.cursor()
            if dedup_window_sec > 0:
                window_ms = int(dedup_window_sec * 1000)
                rows = cur.execute(
                    """
                    SELECT id, sender, content, norm_content, is_self, is_bot, is_at_me, source
                    FROM messages
                    WHERE chat_name = ? AND epoch_ms BETWEEN ? AND ?
                    ORDER BY epoch_ms DESC
                    LIMIT 40
                    """,
                    (chat, ms - window_ms, ms + window_ms),
                ).fetchall()

                for row in rows:
                    ex_sender = str(row["sender"])
                    ex_content = str(row["content"])
                    ex_norm = str(row["norm_content"])
                    if not self._texts_match_or_truncate(ex_content, ex_norm, text, norm):
                        continue

                    # 两边都是明确且不同的具体人名（例如 A 和 B 先后发 "收到"）-> 绝不误杀去重
                    ex_generic = self._is_generic_sender(ex_sender, chat)
                    new_generic = self._is_generic_sender(snd, chat)
                    if not ex_generic and not new_generic and ex_sender != snd and bool(row["is_self"]) == bool(is_self):
                        continue

                    # 若来源相同且时间极近但不是跨源补全，直接判定重复
                    need_update = False
                    merged_content = ex_content
                    merged_norm = ex_norm
                    merged_hash = c_hash
                    merged_sender = ex_sender
                    merged_is_self = int(bool(row["is_self"]) or is_self)
                    merged_is_bot = int(bool(row["is_bot"]) or is_bot)
                    merged_is_at_me = int(bool(row["is_at_me"]) or is_at_me)

                    # 如果新正文明显更完整（例如补全通知中心 '...' 截断），原地升级正文
                    if len(text) > len(ex_content) + 1:
                        merged_content = text
                        merged_norm = norm
                        merged_hash = c_hash
                        need_update = True
                    else:
                        merged_hash = self._hash_content(ex_norm)

                    # 如果旧记录 sender 是占位而新记录 sender 明确，升级 sender
                    if ex_generic and not new_generic:
                        merged_sender = snd
                        need_update = True

                    if (
                        merged_is_self != int(row["is_self"])
                        or merged_is_bot != int(row["is_bot"])
                        or merged_is_at_me != int(row["is_at_me"])
                    ):
                        need_update = True

                    row_id = int(row["id"])
                    if need_update:
                        cur.execute(
                            """
                            UPDATE messages
                            SET sender = ?, content = ?, norm_content = ?, content_hash = ?,
                                is_self = ?, is_bot = ?, is_at_me = ?
                            WHERE id = ?
                            """,
                            (
                                merged_sender,
                                merged_content,
                                merged_norm,
                                merged_hash,
                                merged_is_self,
                                merged_is_bot,
                                merged_is_at_me,
                                row_id,
                            ),
                        )
                        self._conn.commit()
                        return True, row_id
                    return False, row_id

            cur.execute(
                """
                INSERT INTO messages (
                    chat_name, sender, content, timestamp, epoch_ms,
                    is_self, is_bot, is_at_me, source, norm_content, content_hash
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat,
                    snd,
                    text,
                    ts_str,
                    ms,
                    1 if is_self else 0,
                    1 if is_bot else 0,
                    1 if is_at_me else 0,
                    source,
                    norm,
                    c_hash,
                ),
            )
            new_id = int(cur.lastrowid or 0)
            self._conn.commit()
            return True, new_id

    def count_all(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM messages").fetchone()
            return int(row["cnt"]) if row else 0

    def list_chats(self) -> list[dict[str, Any]]:
        """列出所有已归档群聊及其消息数、最早/最晚时间。"""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    chat_name,
                    COUNT(*) AS count,
                    MIN(timestamp) AS first_timestamp,
                    MAX(timestamp) AS last_timestamp,
                    MAX(epoch_ms) AS last_epoch_ms
                FROM messages
                GROUP BY chat_name
                ORDER BY last_epoch_ms DESC
                """
            ).fetchall()
            return [
                {
                    "chat_name": str(r["chat_name"]),
                    "count": int(r["count"]),
                    "first_timestamp": str(r["first_timestamp"] or ""),
                    "last_timestamp": str(r["last_timestamp"] or ""),
                    "last_epoch_ms": int(r["last_epoch_ms"] or 0),
                }
                for r in rows
            ]

    @staticmethod
    def _row_to_msg(row: sqlite3.Row) -> ArchivedMessage:
        return ArchivedMessage(
            id=int(row["id"]),
            chat_name=str(row["chat_name"]),
            sender=str(row["sender"]),
            content=str(row["content"]),
            timestamp=str(row["timestamp"]),
            epoch_ms=int(row["epoch_ms"]),
            is_self=bool(row["is_self"]),
            is_bot=bool(row["is_bot"]),
            is_at_me=bool(row["is_at_me"]),
            source=str(row["source"]),
        )

    def get_history(
        self,
        chat_name: str,
        *,
        since: str | int | float | None = None,
        until: str | int | float | None = None,
        sender: str = "",
        limit: int = 200,
    ) -> list[ArchivedMessage]:
        """按时间正序返回某群指定时段内的历史记录（默认取最新 limit 条并正序排列）。"""
        chat = (chat_name or "").strip()
        if not chat:
            return []
        clauses = ["chat_name = ?"]
        params: list[Any] = [chat]

        since_ms = parse_time_bound(since, is_end=False)
        until_ms = parse_time_bound(until, is_end=True)
        if since_ms is not None:
            clauses.append("epoch_ms >= ?")
            params.append(since_ms)
        if until_ms is not None:
            clauses.append("epoch_ms <= ?")
            params.append(until_ms)
        if sender.strip():
            clauses.append("sender LIKE ?")
            params.append(f"%{sender.strip()}%")

        lim = max(1, min(2000, int(limit)))
        where_sql = " AND ".join(clauses)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT id, chat_name, sender, content, timestamp, epoch_ms,
                       is_self, is_bot, is_at_me, source
                FROM messages
                WHERE {where_sql}
                ORDER BY epoch_ms DESC, id DESC
                LIMIT ?
                """,
                (*params, lim),
            ).fetchall()
        items = [self._row_to_msg(r) for r in rows]
        items.reverse()
        return items

    def search(
        self,
        query: str = "",
        *,
        chat_name: str = "",
        sender: str = "",
        since: str | int | float | None = None,
        until: str | int | float | None = None,
        limit: int = 100,
    ) -> list[ArchivedMessage]:
        """全文检索聊天记录（优先使用 FTS5 trigram，短词/任意子串自动精准回退 LIKE）。"""
        q = (query or "").strip()
        chat = (chat_name or "").strip()
        snd = (sender or "").strip()
        since_ms = parse_time_bound(since, is_end=False)
        until_ms = parse_time_bound(until, is_end=True)
        lim = max(1, min(1000, int(limit)))

        clauses: list[str] = []
        params: list[Any] = []
        if chat:
            clauses.append("m.chat_name = ?")
            params.append(chat)
        if snd:
            clauses.append("m.sender LIKE ?")
            params.append(f"%{snd}%")
        if since_ms is not None:
            clauses.append("m.epoch_ms >= ?")
            params.append(since_ms)
        if until_ms is not None:
            clauses.append("m.epoch_ms <= ?")
            params.append(until_ms)

        # 支持空格分隔的多关键词 AND 搜索
        tokens = [t for t in q.split() if t]
        use_fts = bool(tokens) and self._fts_mode == "trigram" and all(len(t) >= 3 for t in tokens)

        with self._lock:
            if use_fts:
                fts_expr = " AND ".join('"' + t.replace('"', '""') + '"' for t in tokens)
                where_parts = ["messages_fts MATCH ?", *clauses]
                where_sql = " AND ".join(where_parts)
                try:
                    rows = self._conn.execute(
                        f"""
                        SELECT m.id, m.chat_name, m.sender, m.content, m.timestamp, m.epoch_ms,
                               m.is_self, m.is_bot, m.is_at_me, m.source
                        FROM messages_fts
                        JOIN messages m ON m.id = messages_fts.rowid
                        WHERE {where_sql}
                        ORDER BY m.epoch_ms DESC, m.id DESC
                        LIMIT ?
                        """,
                        (fts_expr, *params, lim),
                    ).fetchall()
                    return [self._row_to_msg(r) for r in rows]
                except sqlite3.OperationalError:
                    pass

            for tok in tokens:
                clauses.append("(m.content LIKE ? OR m.sender LIKE ?)")
                like_val = f"%{tok}%"
                params.extend([like_val, like_val])

            where_sql = " AND ".join(clauses) if clauses else "1=1"
            rows = self._conn.execute(
                f"""
                SELECT m.id, m.chat_name, m.sender, m.content, m.timestamp, m.epoch_ms,
                       m.is_self, m.is_bot, m.is_at_me, m.source
                FROM messages m
                WHERE {where_sql}
                ORDER BY m.epoch_ms DESC, m.id DESC
                LIMIT ?
                """,
                (*params, lim),
            ).fetchall()
        return [self._row_to_msg(r) for r in rows]

    def format_transcript(
        self,
        entries: list[ArchivedMessage],
        *,
        max_chars: int = 12000,
    ) -> str:
        """将归档消息列表格式化为紧凑易读的对话流水（超长时优先保留最近记录）。"""
        if not entries:
            return "（该时间范围内暂无聊天记录）"
        lines: list[str] = []
        for e in entries:
            role_tag = ""
            if e.is_bot:
                role_tag = "[助手]"
            elif e.is_self:
                role_tag = "[主人]"
            elif e.is_at_me:
                role_tag = "[@我]"
            lines.append(f"[{e.timestamp}] {e.sender}{role_tag}: {e.content}")

        if max_chars <= 0:
            return "\n".join(lines)

        kept: list[str] = []
        total = 0
        for line in reversed(lines):
            if total + len(line) + 1 > max_chars and kept:
                break
            kept.append(line)
            total += len(line) + 1
        kept.reverse()
        if len(kept) < len(lines):
            omitted = len(lines) - len(kept)
            kept.insert(0, f"（前面省略了 {omitted} 条较早消息，以下为最近 {len(kept)} 条）")
        return "\n".join(kept)

    def summarize(
        self,
        llm: Any,
        chat_name: str,
        *,
        since: str | int | float | None = "today",
        until: str | int | float | None = None,
        query: str = "",
        limit: int = 300,
        max_chars: int = 12000,
    ) -> dict[str, Any]:
        """拉取某群归档记录并调用大模型生成结构化摘要。"""
        chat = (chat_name or "").strip()
        if not chat:
            return {"ok": False, "error": "缺少目标群名 chat"}

        entries = self.get_history(chat, since=since, until=until, limit=limit)
        if not entries:
            return {
                "ok": True,
                "chat": chat,
                "count": 0,
                "since": str(since or ""),
                "summary": f"群聊「{chat}」在该时间范围内暂无归档记录。",
            }

        transcript = self.format_transcript(entries, max_chars=max_chars)
        if llm is None or not getattr(llm, "enabled", False):
            return {
                "ok": False,
                "chat": chat,
                "count": len(entries),
                "error": "大模型未启用，无法自动总结（可直接使用 /archive/history 读取原文）",
                "transcript": transcript,
            }

        focus_hint = f"\n主人特别关注的问题/主题：{query.strip()}" if query.strip() else ""
        prompt = (
            f"以下是个人微信群「{chat}」的真实聊天归档记录（共 {len(entries)} 条，"
            f"时间跨度：{entries[0].timestamp} ~ {entries[-1].timestamp}）：\n\n"
            f"{transcript}\n\n"
            f"请为主人做一份清晰、客观、抓重点的中文总结，严格忠于聊天记录，不要编造未提及的细节。{focus_hint}\n"
            "输出结构建议（用简洁纯文本，不用 Markdown 表格）：\n"
            "1. 核心议题与结论\n"
            "2. 待办事项 / 需要主人跟进的点（标明是谁提的）\n"
            "3. 关键信息或风险提醒"
        )
        sys_prompt = (
            "你是主人的个人微信群聊情报秘书。总结要求准确、凝练、有条理，保留关键人名、时间与数字，不编造事实。"
        )
        summary_text = llm.chat(prompt, session_key=None, system_override=sys_prompt)
        return {
            "ok": True,
            "chat": chat,
            "count": len(entries),
            "first_timestamp": entries[0].timestamp,
            "last_timestamp": entries[-1].timestamp,
            "since": str(since or ""),
            "query": query.strip(),
            "summary": summary_text,
        }

    def import_text(self, chat_name: str, raw_text: str, *, self_name: str = "") -> dict[str, int]:
        """将手动复制或合并转发出来的微信历史文本批量导入归档库。"""
        chat = (chat_name or "").strip()
        if not chat or not (raw_text or "").strip():
            return {"imported": 0, "skipped": 0}

        records: list[tuple[str, str, str]] = []  # (timestamp, sender, content)
        lines = [ln.rstrip() for ln in raw_text.splitlines()]
        cur_sender = ""
        cur_ts = ""
        cur_buf: list[str] = []

        def _flush() -> None:
            nonlocal cur_sender, cur_ts, cur_buf
            if cur_sender and cur_buf:
                body = "\n".join(x for x in cur_buf if x.strip()).strip()
                if body:
                    records.append((cur_ts, cur_sender, body))
            cur_sender = ""
            cur_ts = ""
            cur_buf = []

        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            m_br = _IMPORT_BRACKET_RE.match(stripped)
            if m_br:
                _flush()
                records.append((m_br.group(1).strip(), m_br.group(2).strip(), m_br.group(3).strip()))
                continue
            m_hdr = _IMPORT_WECHAT_HEADER_RE.match(stripped)
            if m_hdr:
                _flush()
                cur_sender = m_hdr.group(1).strip()
                cur_ts = m_hdr.group(2).strip()
                continue
            if cur_sender:
                cur_buf.append(stripped)
                continue
            m_simple = _IMPORT_SIMPLE_RE.match(stripped)
            if m_simple:
                records.append(("", m_simple.group(1).strip(), m_simple.group(2).strip()))
            else:
                records.append(("", "未知", stripped))
        _flush()

        imported = 0
        skipped = 0
        base_ms = int(time.time() * 1000)
        for idx, (ts_raw, snd, body) in enumerate(records):
            ms = _parse_display_timestamp_ms(ts_raw) if ts_raw else (base_ms + idx)
            is_self = bool(self_name and snd == self_name)
            added, _ = self.record(
                chat,
                snd,
                body,
                is_self=is_self,
                source="import",
                timestamp=ts_raw or None,
                epoch_ms=ms,
                dedup_window_sec=300.0,
            )
            if added:
                imported += 1
            else:
                skipped += 1
        return {"imported": imported, "skipped": skipped}

    def clear(self, chat_name: str | None = None) -> int:
        with self._lock:
            cur = self._conn.cursor()
            if chat_name is None:
                cur.execute("DELETE FROM messages")
            else:
                cur.execute("DELETE FROM messages WHERE chat_name = ?", (chat_name.strip(),))
            deleted = cur.rowcount
            self._conn.commit()
            return int(deleted)
