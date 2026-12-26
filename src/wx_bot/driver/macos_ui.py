"""macOS 拟人化微信发送驱动（支持 Dry-Run 演练、前置锁屏拦截与聊天记录回查确认）。"""

from __future__ import annotations

import logging
import re
import time
from typing import Literal

from wx_bot.bridge import MacOSBridge
from wx_bot.config import AppConfig
from wx_bot.models import OutgoingAction, SendResult
from wx_bot.safety import BOT_ZERO_WIDTH_MARKER, SafetyGuard

logger = logging.getLogger(__name__)

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_GROUP_COUNT_SUFFIX_RE = re.compile(r"\s*[\(（]\d+[\)）]\s*$")
_KNOWN_FAIL_STATUSES = {
    "aborted_by_user",
    "screen_locked",
    "screen_recording_denied",
    "wechat_inactive",
    "verify_timeout",
    "verify_failed",
    "error",
}


def normalize_for_verify(raw: str) -> str:
    """标准化文本用于聊天记录回查匹配（去零宽字符、空白与标点，保留汉字/字母/数字并小写）。"""
    clean = _ZERO_WIDTH_RE.sub("", raw or "")
    alnum = "".join(ch for ch in clean if ch.isalnum()).lower()
    if alnum:
        return alnum
    return "".join(ch for ch in clean if not ch.isspace()).lower()


def header_matches_target(header: str, chat_name: str) -> bool:
    """校验当前微信聊天窗口标题是否与目标群名一致（标题过短或为空时不误拒）。"""
    h_norm = normalize_for_verify(_GROUP_COUNT_SUFFIX_RE.sub("", header or ""))
    t_norm = normalize_for_verify(_GROUP_COUNT_SUFFIX_RE.sub("", chat_name or ""))
    if len(h_norm) < 2 or len(t_norm) < 2:
        return True
    if h_norm in ("微信", "wechat", "搜索", "聊天信息"):
        return True
    if t_norm in h_norm or h_norm in t_norm:
        return True
    if t_norm[:2] in h_norm or h_norm[:2] in t_norm:
        return True
    h_set, t_set = set(h_norm), set(t_norm)
    overlap = len(h_set & t_set)
    return overlap / max(1, min(len(h_set), len(t_set))) >= 0.5


def _bigram_recall(needle: str, haystack: str) -> float:
    if len(needle) < 2:
        return 1.0 if needle in haystack else 0.0
    bigrams = [needle[i : i + 2] for i in range(len(needle) - 1)]
    hits = sum(1 for bg in bigrams if bg in haystack)
    return hits / len(bigrams)


def chat_history_contains_message(
    messages: list[str],
    needle_raw: str,
    *,
    input_texts: list[str] | None = None,
) -> bool:
    """判断真实聊天记录列表中是否已出现目标消息（排除仅残留在输入框中的未发文本）。"""
    needle = normalize_for_verify(needle_raw)
    if not needle:
        return False
    joined_history = normalize_for_verify("".join(messages or []))
    if not joined_history:
        return False
    check = needle if len(needle) <= 24 else needle[-20:]
    if check in joined_history:
        return True
    if len(needle) > 24 and needle[:20] in joined_history:
        return True

    joined_input = normalize_for_verify("".join(input_texts or []))
    if joined_input and check in joined_input:
        return False
    if len(check) >= 5:
        tail_history = normalize_for_verify("".join((messages or [])[-6:]))
        if _bigram_recall(check, tail_history) >= 0.70:
            return True
    return False


class MacOSWeChatDriver:
    """通过原生桥接器执行拟人化切群、艾特与发送，并在发送后回查真实聊天记录确认送达。"""

    def __init__(
        self,
        cfg: AppConfig,
        bridge: MacOSBridge,
        safety: SafetyGuard,
        *,
        verify_timeout_sec: float = 3.5,
        verify_interval_sec: float = 0.45,
    ) -> None:
        self._cfg = cfg
        self._bridge = bridge
        self._safety = safety
        self._verify_timeout_sec = max(0.2, float(verify_timeout_sec))
        self._verify_interval_sec = max(0.05, float(verify_interval_sec))

    def send(self, action: OutgoingAction) -> SendResult:
        final_text = self._safety.prepare_outgoing_text(
            action.text,
            skip_prefix=action.skip_prefix,
        )

        # 发送前提前记录防死循环指纹，避免并发读回声；若失败则会回滚
        self._safety.record_bot_sent(action.chat_name, final_text)

        if self._cfg.bot.dry_run:
            at_desc = []
            if action.at_all:
                at_desc.append("@所有人")
            at_desc.extend(f"@{u}" for u in action.at_users)
            at_str = f" [{' '.join(at_desc)}]" if at_desc else ""
            logger.info("[演练模式 DRY-RUN] -> 会话=%s%s | 内容=%s", action.chat_name, at_str, final_text.strip())
            return SendResult(ok=True, status="dry_run", detail=f"演练发送至 {action.chat_name}")

        res = self._bridge.send_message(
            chat_name=action.chat_name,
            text=final_text,
            at_users=action.at_users,
            at_all=action.at_all,
            restore_app=self._cfg.safety.restore_previous_app,
            mouse_abort_px=self._cfg.safety.mouse_abort_threshold_px,
            verify=True,
            verify_timeout_sec=self._verify_timeout_sec,
            verify_interval_sec=self._verify_interval_sec,
        )
        ok = bool(res.get("ok"))
        status = str(res.get("status", "error"))
        detail = str(res.get("detail", ""))
        verified = bool(res.get("verified", False))

        if ok and verified:
            self._safety.consume_send_quota()
            return SendResult(ok=True, status="sent", detail=detail or "已发送并在聊天记录中回查确认")

        if ok and not verified:
            # 纵深防御：绝不盲信桥接器未校验的 ok=True，主动回查聊天记录确认送达
            verify_res = self._verify_delivery_via_bridge(action, final_text)
            if verify_res.ok:
                self._safety.consume_send_quota()
                return verify_res
            self._safety.unrecord_bot_sent(action.chat_name, final_text)
            return verify_res

        # 发送失败/中止：回滚防回声指纹，绝不消耗配额，也不记为已发送
        self._safety.unrecord_bot_sent(action.chat_name, final_text)
        mapped: Literal[
            "aborted_by_user",
            "screen_locked",
            "screen_recording_denied",
            "wechat_inactive",
            "verify_timeout",
            "verify_failed",
            "error",
        ] = (status if status in _KNOWN_FAIL_STATUSES else "error")  # type: ignore[assignment]
        return SendResult(ok=False, status=mapped, detail=detail or "微信发送失败")

    def _verify_delivery_via_bridge(self, action: OutgoingAction, final_text: str) -> SendResult:
        """当桥接器未内联完成校验时，在 Python 侧轮询真实聊天记录（带超时与重试）。"""
        needle = final_text.replace(BOT_ZERO_WIDTH_MARKER, "").strip()
        if not needle:
            if action.at_all:
                needle = "所有人"
            elif action.at_users:
                needle = action.at_users[0].strip()

        if not needle:
            return SendResult(ok=False, status="verify_failed", detail="发送内容为空，无法回查聊天记录")

        deadline = time.monotonic() + self._verify_timeout_sec
        attempts = 0
        last_status = "verify_timeout"
        last_detail = ""

        while True:
            attempts += 1
            snap = self._bridge.read_chat_history()
            snap_ok = bool(snap.get("ok"))
            snap_status = str(snap.get("status", "error"))
            snap_detail = str(snap.get("detail", ""))

            if not snap_ok:
                last_status = snap_status if snap_status in _KNOWN_FAIL_STATUSES else "verify_failed"
                last_detail = snap_detail
                if snap_status in ("screen_locked", "wechat_inactive", "screen_recording_denied"):
                    return SendResult(
                        ok=False,
                        status=snap_status,  # type: ignore[arg-type]
                        detail=snap_detail or "微信客户端可能被挂起，请亮屏解锁后重试",
                    )
            else:
                chat_title = str(snap.get("chat_title", ""))
                if chat_title and not header_matches_target(chat_title, action.chat_name):
                    return SendResult(
                        ok=False,
                        status="verify_failed",
                        detail=f"回查校验失败：当前微信聊天窗口为「{chat_title}」，与目标群「{action.chat_name}」不符",
                    )
                messages = [str(x) for x in (snap.get("messages") or [])]
                input_texts = [str(x) for x in (snap.get("input_texts") or [])]
                if chat_history_contains_message(messages, needle, input_texts=input_texts):
                    method = str(snap.get("method", "history"))
                    return SendResult(
                        ok=True,
                        status="sent",
                        detail=f"已发送并在聊天记录中回查确认({method}，第 {attempts} 次回查命中)",
                    )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(self._verify_interval_sec, remaining))

        final_detail = last_detail or (
            f"发送后在 {self._verify_timeout_sec:.1f}s 内回查聊天记录 {attempts} 次未确认到该消息"
            "（微信客户端可能被挂起，请亮屏解锁并检查微信）"
        )
        final_status: Literal["verify_timeout", "verify_failed", "error"] = (
            last_status if last_status in ("verify_timeout", "verify_failed") else "verify_timeout"
        )  # type: ignore[assignment]
        return SendResult(ok=False, status=final_status, detail=final_detail)
