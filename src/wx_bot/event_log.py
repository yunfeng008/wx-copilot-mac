"""wx_bot Append-Only 结构化事件日志（data/events.jsonl）。

用途：
1. 记录入站上报幕僚长、发消息成功/失败/急刹、人工接管与控制塔审批等关键轨迹；
2. 通过 local_api (/events) 暴露给幕僚长夜间复盘（jarvis_reflect.py）实现双仓事件闭环。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
import json
import threading
import time
import uuid

from wx_bot.safety import redact_payload, redact_sensitive_text


class EventLog:
    """线程安全的只追加 JSONL 事件记录器（内置敏感信息脱敏）。"""

    def __init__(self, path: Path, *, redact: bool = True) -> None:
        self._path = path
        self._redact = bool(redact)
        self._lock = threading.RLock()
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def set_redact(self, enabled: bool) -> None:
        with self._lock:
            self._redact = bool(enabled)

    @property
    def path(self) -> Path:
        return self._path

    def append(
        self,
        event_type: str,
        *,
        chat_name: str = "",
        sender: str = "",
        summary: str = "",
        payload: dict[str, Any] | None = None,
        trace_id: str = "",
        redact: bool | None = None,
    ) -> dict[str, Any]:
        now = datetime.now()
        should_redact = self._redact if redact is None else bool(redact)
        raw_summary = str(summary or "").strip()
        raw_payload = dict(payload) if isinstance(payload, dict) else {}
        summary_redacted = False
        payload_redacted = False
        if should_redact:
            safe_summary, summary_redacted = redact_sensitive_text(raw_summary)
            safe_payload, payload_redacted = redact_payload(raw_payload)
            if not isinstance(safe_payload, dict):
                safe_payload = {}
            if summary_redacted or payload_redacted:
                safe_payload["redacted"] = True
                safe_payload.setdefault("original_len", len(raw_summary))
        else:
            safe_summary = raw_summary
            safe_payload = raw_payload

        rec: dict[str, Any] = {
            "id": f"W{now.strftime('%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}",
            "ts": round(time.time(), 3),
            "time": now.strftime("%Y-%m-%d %H:%M:%S"),
            "date": now.strftime("%Y-%m-%d"),
            "type": str(event_type or "unknown").strip(),
            "chat_name": str(chat_name or "").strip(),
            "sender": str(sender or "").strip(),
            "summary": safe_summary[:360],
            "payload": safe_payload,
        }
        if trace_id:
            rec["trace_id"] = str(trace_id).strip()
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with self._lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with self._path.open("a", encoding="utf-8") as f:
                    f.write(line)
            except Exception:
                pass
        return rec

    def recent(self, *, limit: int = 50, today_only: bool = False, event_type: str = "") -> list[dict[str, Any]]:
        if not self._path.exists():
            return []
        today = datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            try:
                lines = self._path.read_text(encoding="utf-8", errors="replace").splitlines()
            except Exception:
                return []

        max_n = max(1, min(int(limit), 300))
        out: list[dict[str, Any]] = []
        for raw in reversed(lines):
            s = raw.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            if today_only and str(ev.get("date", "")) != today:
                continue
            if event_type and not str(ev.get("type", "")).startswith(event_type):
                continue
            out.append(ev)
            if len(out) >= max_n:
                break
        return out
