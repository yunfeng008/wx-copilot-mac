"""人机协同安全引擎：全局暂停、人工接管静默、防死循环去重与风控频控。"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import hashlib
import json
import re
import threading
import time

from wx_bot.config import BotConfig, SafetyConfig

# 不可见零宽字符，附加在机器人发出的消息末尾以彻底杜绝“自己回复自己”
BOT_ZERO_WIDTH_MARKER = "\u200b"

# 高危凭据与隐私脱敏规则（参考 Freefall Safety Gate / Redaction 设计）
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"
)
_API_KEY_RE = re.compile(
    r"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,}|xox[baprs]-[A-Za-z0-9-]{16,})\b"
)
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{16,}")
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)((?:password|passwd|pwd|api[_-]?key|secret|token|密码|口令)\s*(?:[:=：]|是)\s*)([^\s，。；;,\"']{4,})"
)
_OTP_RE = re.compile(r"((?:验证码|校验码|动态码|OTP|code)\s*(?:[:=：]|是|为)?\s*)(\d{4,8})\b", re.IGNORECASE)
_BANK_CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){15,18}\d(?!\d)")
_CN_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
_CN_ID_RE = re.compile(r"(?<!\d)(\d{4})\d{10}(\d{3}[\dXx])(?!\d)")


def _digits_only(raw: str) -> str:
    return "".join(ch for ch in raw if ch.isdigit())


def _is_luhn_valid(digits: str) -> bool:
    if not (16 <= len(digits) <= 19):
        return False
    total = 0
    alt = False
    for ch in reversed(digits):
        n = ord(ch) - 48
        if alt:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        alt = not alt
    return total % 10 == 0


def redact_sensitive_text(text: str) -> tuple[str, bool]:
    """脱敏日志/事件流中的密钥、口令、验证码、银行卡、手机号与身份证号。"""
    if not text:
        return "", False
    out = str(text)
    changed = False

    def _sub(pattern: re.Pattern[str], repl: Any, src: str) -> str:
        nonlocal changed
        new_src, count = pattern.subn(repl, src)
        if count:
            changed = True
        return new_src

    out = _sub(_PRIVATE_KEY_RE, "[REDACTED_PRIVATE_KEY]", out)
    out = _sub(_API_KEY_RE, "[REDACTED_API_KEY]", out)
    out = _sub(_BEARER_RE, r"\1[REDACTED_TOKEN]", out)
    out = _sub(_SECRET_ASSIGN_RE, r"\1[REDACTED]", out)
    out = _sub(_OTP_RE, r"\1[REDACTED_CODE]", out)

    def _mask_card(m: re.Match[str]) -> str:
        nonlocal changed
        raw = m.group(0)
        digits = _digits_only(raw)
        if _is_luhn_valid(digits):
            changed = True
            return f"{digits[:4]}****{digits[-4:]}"
        return raw

    out = _BANK_CARD_RE.sub(_mask_card, out)
    out = _sub(_CN_ID_RE, r"\1**********\2", out)
    out = _sub(_CN_PHONE_RE, r"\1****\2", out)
    return out, changed


def redact_payload(obj: Any, *, _depth: int = 0) -> tuple[Any, bool]:
    """递归脱敏事件 payload 中的字符串字段（限制深度防异常嵌套）。"""
    if _depth > 4:
        return obj, False
    if isinstance(obj, str):
        return redact_sensitive_text(obj)
    if isinstance(obj, dict):
        changed = False
        new_dict: dict[Any, Any] = {}
        for k, v in obj.items():
            nv, c = redact_payload(v, _depth=_depth + 1)
            new_dict[k] = nv
            changed = changed or c
        return new_dict, changed
    if isinstance(obj, list):
        changed = False
        new_list: list[Any] = []
        for item in obj:
            ni, c = redact_payload(item, _depth=_depth + 1)
            new_list.append(ni)
            changed = changed or c
        return new_list, changed
    return obj, False


def detect_sensitive_outgoing(text: str) -> tuple[bool, str]:
    """出站硬门禁：检测高危凭据（私钥/API Key/Bearer 令牌/显式密码/银行卡号）。"""
    if not text:
        return False, ""
    if _PRIVATE_KEY_RE.search(text):
        return True, "private_key"
    if _API_KEY_RE.search(text):
        return True, "api_key"
    if _BEARER_RE.search(text):
        return True, "bearer_token"
    if _SECRET_ASSIGN_RE.search(text):
        return True, "password_or_secret"
    for m in _BANK_CARD_RE.finditer(text):
        if _is_luhn_valid(_digits_only(m.group(0))):
            return True, "bank_card"
    return False, ""


@dataclass(slots=True)
class SafetySnapshot:
    paused: bool
    active_takeovers: dict[str, int]
    sends_last_minute: int
    sends_today: int


class SafetyGuard:
    """协调人类与机器人的发送权与风控边界。"""

    def __init__(self, bot_cfg: BotConfig, safety_cfg: SafetyConfig, state_file: Path) -> None:
        self._bot_cfg = bot_cfg
        self._safety_cfg = safety_cfg
        self._state_file = state_file
        self._lock = threading.RLock()

        # 近期机器人发出的消息指纹，防止读链路回声引发死循环
        self._recent_sent_hashes: deque[tuple[float, str]] = deque()
        # 按群记录人工接管截止时间戳
        self._human_takeover_until: dict[str, float] = {}
        # 发送频控记录
        self._minute_window: deque[float] = deque()
        self._day_key: str = time.strftime("%Y-%m-%d")
        self._day_count: int = 0
        # 缓存全局暂停状态
        self._paused: bool = False
        self._state_mtime: float = -1.0

        self._state_file.parent.mkdir(parents=True, exist_ok=True)
        self._sync_state_from_disk(force=True)

    # ------------------------------------------------------------------
    # 全局暂停 / 恢复（支持跨进程通过 state.json 实时控制）
    # ------------------------------------------------------------------

    def _sync_state_from_disk(self, force: bool = False) -> None:
        if not self._state_file.exists():
            return
        try:
            mtime = self._state_file.stat().st_mtime
            if not force and mtime == self._state_mtime:
                return
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            self._paused = bool(data.get("paused", False))
            raw_takeovers = data.get("human_takeover_until", {})
            now = time.time()
            self._human_takeover_until = {
                str(k): float(v)
                for k, v in raw_takeovers.items()
                if float(v) > now
            }
            # 仅在磁盘存在对应字段时加载持久化配额与近期发送指纹，兼容旧版 state.json
            if isinstance(data.get("minute_window"), list):
                cutoff_min = now - 60.0
                self._minute_window = deque(
                    float(ts) for ts in data["minute_window"] if float(ts) >= cutoff_min
                )
            if isinstance(data.get("day_key"), str) and data["day_key"]:
                today = time.strftime("%Y-%m-%d", time.localtime(now))
                if data["day_key"] == today:
                    self._day_key = today
                    self._day_count = max(0, int(data.get("day_count", 0)))
                else:
                    self._day_key = today
                    self._day_count = 0
            if isinstance(data.get("recent_sent_hashes"), list):
                cutoff_fp = now - 600.0
                restored: list[tuple[float, str]] = []
                for entry in data["recent_sent_hashes"]:
                    if isinstance(entry, (list, tuple)) and len(entry) == 2:
                        ts_val, fp_val = float(entry[0]), str(entry[1])
                        if ts_val >= cutoff_fp and fp_val:
                            restored.append((ts_val, fp_val))
                self._recent_sent_hashes = deque(restored[-100:])
            self._state_mtime = mtime
        except Exception:
            # 状态文件损坏时保守不崩溃
            pass

    def _persist_state(self) -> None:
        now = time.time()
        self._refresh_quota_windows(now)
        cutoff_fp = now - 600.0
        while self._recent_sent_hashes and self._recent_sent_hashes[0][0] < cutoff_fp:
            self._recent_sent_hashes.popleft()
        active = {k: v for k, v in self._human_takeover_until.items() if v > now}
        payload = {
            "paused": self._paused,
            "human_takeover_until": active,
            "minute_window": [round(ts, 3) for ts in self._minute_window],
            "day_key": self._day_key,
            "day_count": self._day_count,
            "recent_sent_hashes": [
                [round(ts, 3), fp] for ts, fp in list(self._recent_sent_hashes)[-100:]
            ],
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        tmp = self._state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._state_file)
        self._state_mtime = self._state_file.stat().st_mtime

    def is_paused(self) -> bool:
        with self._lock:
            self._sync_state_from_disk()
            return self._paused

    def pause(self) -> None:
        with self._lock:
            self._paused = True
            self._persist_state()

    def resume(self) -> None:
        with self._lock:
            self._paused = False
            self._persist_state()

    # ------------------------------------------------------------------
    # 按群人工接管静默期
    # ------------------------------------------------------------------

    def mark_human_takeover(self, chat_name: str, minutes: int | None = None) -> int:
        """检测到主人手动在该群发言，自动让机器人在该群静默一段时间。"""
        duration_min = (
            self._safety_cfg.human_takeover_minutes if minutes is None else max(0, minutes)
        )
        if duration_min <= 0:
            return 0
        with self._lock:
            self._sync_state_from_disk()
            self._human_takeover_until[chat_name] = time.time() + duration_min * 60
            self._persist_state()
        return duration_min

    def clear_human_takeover(self, chat_name: str | None = None) -> None:
        with self._lock:
            self._sync_state_from_disk()
            if chat_name is None:
                self._human_takeover_until.clear()
            else:
                self._human_takeover_until.pop(chat_name, None)
            self._persist_state()

    def takeover_remaining_seconds(self, chat_name: str) -> int:
        with self._lock:
            self._sync_state_from_disk()
            until = self._human_takeover_until.get(chat_name, 0.0)
            rem = int(until - time.time())
            return max(0, rem)

    def is_blocked_by_takeover(self, chat_name: str, is_schedule: bool = False) -> bool:
        if is_schedule and not self._safety_cfg.takeover_blocks_schedules:
            return False
        return self.takeover_remaining_seconds(chat_name) > 0

    # ------------------------------------------------------------------
    # 防死循环（零宽标记 + 近期发送指纹去重）
    # ------------------------------------------------------------------

    @staticmethod
    def _fingerprint(chat_name: str, text: str) -> str:
        normalized = text.replace(BOT_ZERO_WIDTH_MARKER, "").strip()
        raw = f"{chat_name.strip()}::{normalized}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def prepare_outgoing_text(self, text: str, skip_prefix: bool = False) -> str:
        """为机器人发送的正文加上可见前缀（可选）与零宽防回声标记。"""
        body = text.strip()
        if not skip_prefix and self._bot_cfg.reply_prefix:
            if not body.startswith(self._bot_cfg.reply_prefix):
                body = f"{self._bot_cfg.reply_prefix}{body}"
        if self._safety_cfg.append_zero_width_marker and not body.endswith(BOT_ZERO_WIDTH_MARKER):
            body = f"{body}{BOT_ZERO_WIDTH_MARKER}"
        return body

    def record_bot_sent(self, chat_name: str, final_text: str) -> None:
        """记录机器人刚刚发出的消息（持久化），供监听端过滤回声与防重复发送。"""
        now = time.time()
        fp = self._fingerprint(chat_name, final_text)
        with self._lock:
            self._sync_state_from_disk()
            self._recent_sent_hashes.append((now, fp))
            # 清理 10 分钟前的旧指纹
            cutoff = now - 600
            while self._recent_sent_hashes and self._recent_sent_hashes[0][0] < cutoff:
                self._recent_sent_hashes.popleft()
            self._persist_state()

    def unrecord_bot_sent(self, chat_name: str, final_text: str) -> None:
        """发送失败或校验未通过时回滚提前写入的防回声指纹，避免误过滤后续真实消息。"""
        fp = self._fingerprint(chat_name, final_text)
        with self._lock:
            removed = False
            for idx in range(len(self._recent_sent_hashes) - 1, -1, -1):
                if self._recent_sent_hashes[idx][1] == fp:
                    del self._recent_sent_hashes[idx]
                    removed = True
                    break
            if removed:
                self._persist_state()

    def check_duplicate_outgoing(
        self,
        chat_name: str,
        text: str,
        *,
        window_sec: int | None = None,
    ) -> tuple[bool, str]:
        """检查是否短期内已向同一会话发过完全相同内容（防上游重试/定时任务重复社死）。"""
        win = (
            getattr(self._safety_cfg, "duplicate_send_window_sec", 300)
            if window_sec is None
            else max(0, int(window_sec))
        )
        if win <= 0 or not (text or "").strip():
            return False, ""
        now = time.time()
        cutoff = now - float(win)
        fp = self._fingerprint(chat_name, text)
        with self._lock:
            self._sync_state_from_disk()
            for sent_ts, sent_fp in reversed(self._recent_sent_hashes):
                if sent_ts < cutoff:
                    break
                if sent_fp == fp:
                    ago = max(1, int(now - sent_ts))
                    return True, f"防重复拦截：{ago}s 前刚向「{chat_name}」发过相同内容（窗口 {win}s）"
        return False, ""

    def is_bot_echo(self, chat_name: str, content: str) -> bool:
        """判断一条入站消息是否其实是机器人自己刚发出去的回声。"""
        if BOT_ZERO_WIDTH_MARKER in content:
            return True
        now = time.time()
        fp = self._fingerprint(chat_name, content)
        with self._lock:
            cutoff = now - 600
            while self._recent_sent_hashes and self._recent_sent_hashes[0][0] < cutoff:
                self._recent_sent_hashes.popleft()
            for _, sent_fp in self._recent_sent_hashes:
                if sent_fp == fp:
                    return True
        return False

    # ------------------------------------------------------------------
    # 发送频率风控限制
    # ------------------------------------------------------------------

    def _refresh_quota_windows(self, now: float) -> None:
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        if today != self._day_key:
            self._day_key = today
            self._day_count = 0
        cutoff = now - 60.0
        while self._minute_window and self._minute_window[0] < cutoff:
            self._minute_window.popleft()

    def can_send_quota(self) -> tuple[bool, str]:
        now = time.time()
        with self._lock:
            self._sync_state_from_disk()
            self._refresh_quota_windows(now)
            if len(self._minute_window) >= self._safety_cfg.max_sends_per_minute:
                return False, f"触发分钟级风控上限 ({self._safety_cfg.max_sends_per_minute}/分钟)"
            if self._day_count >= self._safety_cfg.max_sends_per_day:
                return False, f"触发单日风控上限 ({self._safety_cfg.max_sends_per_day}/天)"
            return True, ""

    def consume_send_quota(self) -> None:
        now = time.time()
        with self._lock:
            self._sync_state_from_disk()
            self._refresh_quota_windows(now)
            self._minute_window.append(now)
            self._day_count += 1
            self._persist_state()

    def snapshot(self) -> SafetySnapshot:
        now = time.time()
        with self._lock:
            self._sync_state_from_disk()
            self._refresh_quota_windows(now)
            active = {
                k: max(0, int(v - now))
                for k, v in self._human_takeover_until.items()
                if v > now
            }
            return SafetySnapshot(
                paused=self._paused,
                active_takeovers=active,
                sends_last_minute=len(self._minute_window),
                sends_today=self._day_count,
            )
