"""单锁串行发送队列：保证多群回复与定时任务绝不串群，并执行空闲让路与风控频控。"""

from __future__ import annotations

from dataclasses import dataclass, field
from queue import Empty, PriorityQueue
from typing import Callable
import itertools
import logging
import random
import threading
import time
import uuid

from wx_bot.brain.memory import ConversationMemory
from wx_bot.config import AppConfig
from wx_bot.driver.macos_ui import MacOSWeChatDriver
from wx_bot.event_log import EventLog
from wx_bot.models import OutgoingAction, SendResult
from wx_bot.safety import SafetyGuard, detect_sensitive_outgoing

logger = logging.getLogger(__name__)


@dataclass(order=True)
class _QueuedItem:
    priority: int
    seq: int
    action: OutgoingAction = field(compare=False)
    done: threading.Event | None = field(default=None, compare=False)
    state_lock: threading.Lock | None = field(default=None, compare=False)
    started: bool = field(default=False, compare=False)
    cancelled: bool = field(default=False, compare=False)
    result_holder: list[SendResult] | None = field(default=None, compare=False)
    allow_abort_retry: bool = field(default=True, compare=False)


class SerialDispatcher:
    """统一管理所有出站动作的串行发送线程。"""

    def __init__(
        self,
        cfg: AppConfig,
        driver: MacOSWeChatDriver,
        safety: SafetyGuard,
        idle_provider: Callable[[], float],
        memory: ConversationMemory | None = None,
        event_log: EventLog | None = None,
    ) -> None:
        self._cfg = cfg
        self._driver = driver
        self._safety = safety
        self._idle_provider = idle_provider
        self._memory = memory
        self._event_log = event_log
        self._queue: PriorityQueue[_QueuedItem] = PriorityQueue()
        self._seq = itertools.count()
        self._exec_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._last_send_ts: float = 0.0
        # 追踪所有待触发的急刹重试 Timer，确保硬急停时彻底清理
        self._timer_lock = threading.Lock()
        self._pending_timers: set[threading.Timer] = set()

    @staticmethod
    def _ensure_trace_fields(action: OutgoingAction) -> None:
        if not action.trace_id:
            action.trace_id = f"T{uuid.uuid4().hex[:8]}"
        if action.enqueued_at <= 0:
            action.enqueued_at = time.time()

    def enqueue(self, action: OutgoingAction) -> None:
        self._ensure_trace_fields(action)
        item = _QueuedItem(priority=action.priority, seq=next(self._seq), action=action)
        self._queue.put(item)
        logger.debug("入队发送动作: chat=%s priority=%d reason=%s trace=%s", action.chat_name, action.priority, action.reason, action.trace_id)

    def submit_and_wait(self, action: OutgoingAction, timeout: float = 15.0) -> SendResult:
        """提交出站动作并同步等待真实发送与回查结果（仍严格走单锁串行队列，绝不串群）。"""
        self._ensure_trace_fields(action)
        if self._worker is None or not self._worker.is_alive():
            return self.process_one(action, allow_abort_retry=False)

        done = threading.Event()
        state_lock = threading.Lock()
        holder: list[SendResult] = []
        item = _QueuedItem(
            priority=action.priority,
            seq=next(self._seq),
            action=action,
            done=done,
            state_lock=state_lock,
            result_holder=holder,
            allow_abort_retry=False,
        )
        self._queue.put(item)
        logger.debug(
            "同步入队发送动作: chat=%s priority=%d reason=%s timeout=%.1fs",
            action.chat_name,
            action.priority,
            action.reason,
            timeout,
        )
        done.wait(timeout=max(0.1, float(timeout)))
        if holder:
            return holder[0]

        with state_lock:
            if not item.started:
                item.cancelled = True
        if holder:
            return holder[0]
        return SendResult(
            ok=False,
            status="timeout",
            detail=f"等待发送与聊天记录回查超时（>{timeout:.1f}s），未确认消息是否成功发出（微信客户端可能被挂起，请亮屏解锁并检查微信）",
        )

    def _schedule_abort_retry(self, action: OutgoingAction, delay_sec: float = 6.0) -> None:
        timer_ref: list[threading.Timer] = []

        def _fire() -> None:
            with self._timer_lock:
                if timer_ref:
                    self._pending_timers.discard(timer_ref[0])
            if self._stop_event.is_set() or self._safety.is_paused():
                return
            self.enqueue(action)

        timer = threading.Timer(delay_sec, _fire)
        timer.daemon = True
        timer_ref.append(timer)
        with self._timer_lock:
            self._pending_timers.add(timer)
        timer.start()

    def cancel_pending_retries(self) -> int:
        """取消全部尚未触发的鼠标急刹重试定时器。"""
        with self._timer_lock:
            timers = list(self._pending_timers)
            self._pending_timers.clear()
        for t in timers:
            t.cancel()
        return len(timers)

    def clear_queue(self, reason: str = "已触发硬急停，取消排队发送") -> int:
        """清空发送队列中所有未开始项，并立即唤醒同步等待方。"""
        cleared = 0
        while True:
            try:
                item = self._queue.get_nowait()
            except Empty:
                break
            cleared += 1
            try:
                if item.state_lock is not None:
                    with item.state_lock:
                        if not item.started:
                            item.cancelled = True
                if item.result_holder is not None and not item.result_holder:
                    item.result_holder.append(
                        SendResult(ok=False, status="emergency_stop", detail=reason)
                    )
            finally:
                if item.done is not None:
                    item.done.set()
                self._queue.task_done()
        return cleared

    def emergency_stop(self, reason: str = "emergency_stop") -> dict[str, int]:
        """全局硬急停：立即暂停、取消全部重试 Timer 并清空排队发送。"""
        self._safety.pause()
        cancelled_timers = self.cancel_pending_retries()
        cleared_queue = self.clear_queue(reason=f"全局硬急停 ({reason})")
        logger.warning(
            "触发全局硬急停 [%s] | 取消重试=%d | 清空队列=%d",
            reason,
            cancelled_timers,
            cleared_queue,
        )
        if self._event_log is not None:
            self._event_log.append(
                "safety.emergency_stop",
                summary=f"全局硬急停 ({reason})",
                payload={
                    "reason": reason,
                    "cancelled_timers": cancelled_timers,
                    "cleared_queue": cleared_queue,
                },
            )
        return {
            "cancelled_timers": cancelled_timers,
            "cleared_queue": cleared_queue,
        }

    def start(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._stop_event.clear()
        self._worker = threading.Thread(target=self._loop, name="wx-serial-dispatcher", daemon=True)
        self._worker.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self.cancel_pending_retries()
        if self._worker is not None:
            self._worker.join(timeout=timeout)

    def process_one(self, action: OutgoingAction, *, allow_abort_retry: bool = True) -> SendResult:
        """同步处理单条出站动作（便于单元测试、本地 API 同步回执与 CLI 单次调用）。"""
        with self._exec_lock:
            return self._process_one_locked(action, allow_abort_retry=allow_abort_retry)

    def _process_one_locked(self, action: OutgoingAction, *, allow_abort_retry: bool = True) -> SendResult:
        self._ensure_trace_fields(action)
        start_ts = time.time()
        queue_wait_ms = max(0, int((start_ts - action.enqueued_at) * 1000))
        idle_wait_ms = 0
        is_control_ack = action.reason.startswith("指令:")

        if not is_control_ack and self._safety.is_paused():
            logger.info("全局暂停中，跳过动作: %s -> %s", action.reason, action.chat_name)
            return SendResult(ok=False, status="paused", detail="机器人处于全局暂停状态")

        if not is_control_ack and self._safety.is_blocked_by_takeover(
            action.chat_name, is_schedule=action.is_schedule
        ):
            rem = self._safety.takeover_remaining_seconds(action.chat_name)
            logger.info("会话 [%s] 处于人工接管期（剩余 %ds），跳过动作: %s", action.chat_name, rem, action.reason)
            return SendResult(ok=False, status="takeover", detail=f"人工接管中，剩余 {rem} 秒")

        # 出站硬安全门禁：高危凭据绝不发往微信群，日志仅记录命中类别和字数
        if getattr(self._cfg.safety, "block_sensitive_outgoing", True):
            is_sensitive, hit_kind = detect_sensitive_outgoing(action.text)
            if is_sensitive:
                detail = f"出站安全门禁拦截：检测到疑似高危凭据 ({hit_kind})"
                logger.warning("%s -> 会话=%s (char_count=%d)", detail, action.chat_name, len(action.text))
                if self._event_log is not None:
                    self._event_log.append(
                        "safety.sensitive_blocked",
                        chat_name=action.chat_name,
                        summary=detail,
                        trace_id=action.trace_id,
                        payload={
                            "kind": hit_kind,
                            "char_count": len(action.text),
                            "reason": action.reason,
                            "timings_ms": {"queue_wait_ms": queue_wait_ms, "total_ms": max(0, int((time.time() - start_ts) * 1000))},
                        },
                    )
                return SendResult(ok=False, status="sensitive_blocked", detail=detail)

        # 防重复发送拦截：按最终出站文本（含前缀）对齐回声/发件指纹
        if not is_control_ack:
            final_preview = self._safety.prepare_outgoing_text(action.text, skip_prefix=action.skip_prefix)
            is_dup, dup_reason = self._safety.check_duplicate_outgoing(action.chat_name, final_preview)
            if is_dup:
                logger.warning("%s (%s)", dup_reason, action.reason)
                if self._event_log is not None:
                    self._event_log.append(
                        "safety.duplicate_blocked",
                        chat_name=action.chat_name,
                        summary=dup_reason,
                        trace_id=action.trace_id,
                        payload={
                            "reason": action.reason,
                            "char_count": len(action.text),
                            "timings_ms": {"queue_wait_ms": queue_wait_ms, "total_ms": max(0, int((time.time() - start_ts) * 1000))},
                        },
                    )
                return SendResult(ok=False, status="duplicate_blocked", detail=dup_reason)

        allowed, reason = self._safety.can_send_quota()
        if not allowed:
            logger.warning("触发风控配额拦截，跳过发送: %s", reason)
            return SendResult(ok=False, status="rate_limited", detail=reason)

        # 真实发送模式下执行空闲让路，绝不打断主人打字
        if not self._cfg.bot.dry_run:
            idle_t0 = time.time()
            if not self._wait_for_user_idle(max_wait_sec=action.max_wait_for_idle_sec):
                logger.warning("等待主人空闲超时，暂缓/跳过发送至 [%s]", action.chat_name)
                return SendResult(ok=False, status="timeout_waiting_idle", detail="用户持续操作电脑，等待让路超时")
            self._respect_human_interval()
            idle_wait_ms = max(0, int((time.time() - idle_t0) * 1000))

        send_t0 = time.time()
        result = self._driver.send(action)
        send_ms = max(0, int((time.time() - send_t0) * 1000))
        total_ms = max(0, int((time.time() - start_ts) * 1000))
        timings_ms = {
            "queue_wait_ms": queue_wait_ms,
            "idle_wait_ms": idle_wait_ms,
            "send_ms": send_ms,
            "total_ms": total_ms,
        }
        self._last_send_ts = time.time()

        if result.ok:
            logger.info("发送成功 [%s] -> 会话=%s (%s, %dms)", result.status, action.chat_name, action.reason, total_ms)
            if self._event_log is not None and not is_control_ack:
                self._event_log.append(
                    "wx.send_ok",
                    chat_name=action.chat_name,
                    summary=f"[{action.reason}] {action.text[:100]}",
                    trace_id=action.trace_id,
                    payload={
                        "status": result.status,
                        "detail": result.detail,
                        "at_users": list(action.at_users),
                        "timings_ms": timings_ms,
                    },
                )
            # 只有回查确认真正发出后才回写群聊记忆，绝不污染记忆上下文
            if self._memory is not None and not action.reason.startswith("指令:"):
                self._memory.add_message(
                    action.chat_name,
                    self._cfg.bot.self_name or "助手",
                    action.text,
                    is_self=True,
                    is_bot=True,
                    source="dispatcher",
                )
        elif result.status == "aborted_by_user":
            if self._event_log is not None:
                self._event_log.append(
                    "safety.mouse_abort",
                    chat_name=action.chat_name,
                    summary=f"鼠标急刹中止发送(第 {action.retry_count + 1} 次): {action.reason}",
                    trace_id=action.trace_id,
                    payload={"timings_ms": timings_ms},
                )
            if allow_abort_retry and action.retry_count < 2 and not self._safety.is_paused():
                action.retry_count += 1
                logger.warning(
                    "检测到用户动鼠标，已紧急刹车交还控制权；将在空闲后自动重试第 %d/2 次: 会话=%s",
                    action.retry_count,
                    action.chat_name,
                )
                # 6 秒后重新入队等待主人空闲再补发，并纳入可取消清单支持硬急停
                self._schedule_abort_retry(action, delay_sec=6.0)
            else:
                logger.warning("检测到用户移动鼠标，已中止本次发送交还控制权: 会话=%s", action.chat_name)
        else:
            logger.error("发送失败 [%s] -> 会话=%s: %s", result.status, action.chat_name, result.detail)
            if self._event_log is not None:
                self._event_log.append(
                    "wx.send_failed",
                    chat_name=action.chat_name,
                    summary=f"[{result.status}] {result.detail[:120]}",
                    trace_id=action.trace_id,
                    payload={
                        "status": result.status,
                        "detail": result.detail,
                        "at_users": list(action.at_users),
                        "timings_ms": timings_ms,
                    },
                )
        return result

    def _wait_for_user_idle(self, max_wait_sec: float | None = None) -> bool:
        min_idle = self._cfg.safety.min_idle_seconds
        if min_idle <= 0:
            return True
        wait_limit = (
            self._cfg.safety.max_wait_for_idle_seconds
            if max_wait_sec is None
            else max(0.0, float(max_wait_sec))
        )
        deadline = time.time() + wait_limit
        logged_waiting = False
        while not self._stop_event.is_set():
            idle = self._idle_provider()
            if idle >= min_idle:
                return True
            if time.time() >= deadline:
                return False
            if not logged_waiting:
                logger.info(
                    "检测到用户正在使用键鼠（空闲 %.1fs < %.1fs），发送动作自动让路等待中…",
                    idle,
                    min_idle,
                )
                logged_waiting = True
            self._stop_event.wait(0.5)
        return False

    def _respect_human_interval(self) -> None:
        if self._last_send_ts <= 0:
            return
        target_gap = random.uniform(
            self._cfg.safety.min_send_interval_sec,
            self._cfg.safety.max_send_interval_sec,
        )
        elapsed = time.time() - self._last_send_ts
        if elapsed < target_gap:
            self._stop_event.wait(target_gap - elapsed)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except Empty:
                continue
            try:
                if item.state_lock is not None:
                    with item.state_lock:
                        if item.cancelled:
                            continue
                        item.started = True
                res = self.process_one(item.action, allow_abort_retry=item.allow_abort_retry)
                if item.result_holder is not None:
                    item.result_holder.append(res)
            except Exception as exc:
                logger.exception("串行发送队列处理异常: %s", exc)
                if item.result_holder is not None:
                    item.result_holder.append(SendResult(ok=False, status="error", detail=f"发送队列异常: {exc}"))
            finally:
                if item.done is not None:
                    item.done.set()
                self._queue.task_done()
