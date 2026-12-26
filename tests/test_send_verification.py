"""发送链路防“假成功”与真实聊天记录回查校验单元测试。"""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import time
import unittest

from wx_bot.brain.memory import ConversationMemory
from wx_bot.config import AppConfig, BotConfig, SafetyConfig
from wx_bot.dispatcher import SerialDispatcher
from wx_bot.driver.macos_ui import (
    MacOSWeChatDriver,
    chat_history_contains_message,
    header_matches_target,
)
from wx_bot.event_log import EventLog
from wx_bot.local_api import LocalControlServer
from wx_bot.models import OutgoingAction, SendResult
from wx_bot.safety import BOT_ZERO_WIDTH_MARKER, SafetyGuard


class _MockBridge:
    """可编程模拟原生桥接器，覆盖锁屏、微信挂起、未回查与延迟回查命中等场景。"""

    def __init__(
        self,
        send_response: dict[str, object],
        history_responses: list[dict[str, object]] | None = None,
    ) -> None:
        self._send_response = send_response
        self._history_responses = list(history_responses or [])
        self.send_calls: list[dict[str, object]] = []
        self.history_calls: int = 0

    def send_message(self, **kwargs: object) -> dict[str, object]:
        self.send_calls.append(dict(kwargs))
        return dict(self._send_response)

    def read_chat_history(self) -> dict[str, object]:
        idx = min(self.history_calls, len(self._history_responses) - 1) if self._history_responses else -1
        self.history_calls += 1
        if idx < 0:
            return {"ok": False, "status": "verify_timeout", "detail": "无历史记录"}
        return dict(self._history_responses[idx])


class TestSendVerification(unittest.TestCase):
    def _make_runtime(self, td: str, bridge: _MockBridge, *, verify_timeout: float = 0.4, verify_interval: float = 0.06):
        cfg = AppConfig(
            bot=BotConfig(
                dry_run=False,
                self_name="主人",
                reply_prefix="",
                allowed_chats=["家人", "测试小群"],
            ),
            safety=SafetyConfig(
                min_idle_seconds=0.0,
                max_wait_for_idle_seconds=2.0,
                min_send_interval_sec=0.01,
                max_send_interval_sec=0.01,
            ),
        )
        data_dir = Path(td)
        safety = SafetyGuard(cfg.bot, cfg.safety, data_dir / "state.json")
        memory = ConversationMemory(data_dir / "memory.json")
        event_log = EventLog(data_dir / "events.jsonl")
        driver = MacOSWeChatDriver(
            cfg,
            bridge,  # type: ignore[arg-type]
            safety,
            verify_timeout_sec=verify_timeout,
            verify_interval_sec=verify_interval,
        )
        dispatcher = SerialDispatcher(
            cfg=cfg,
            driver=driver,
            safety=safety,
            idle_provider=lambda: 10.0,
            memory=memory,
            event_log=event_log,
        )
        return cfg, safety, memory, event_log, driver, dispatcher

    def test_screen_locked_never_records_success_or_pollutes_memory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bridge = _MockBridge(
                send_response={
                    "ok": False,
                    "verified": False,
                    "status": "screen_locked",
                    "detail": "Mac 处于锁屏状态，微信客户端可能被挂起，请亮屏解锁后重试",
                }
            )
            _, safety, memory, event_log, _, dispatcher = self._make_runtime(td, bridge)
            action = OutgoingAction(chat_name="家人", text="这衣服大小合适吗？", reason="幕僚长遥控发送", skip_prefix=True)

            res = dispatcher.process_one(action)
            self.assertFalse(res.ok)
            self.assertEqual(res.status, "screen_locked")
            self.assertIn("亮屏解锁", res.detail)

            # 绝不写 wx.send_ok，绝不污染 memory.json，绝不消耗配额，且回滚防回声指纹
            self.assertEqual(event_log.recent(event_type="wx.send_ok"), [])
            failed_events = event_log.recent(event_type="wx.send_failed")
            self.assertEqual(len(failed_events), 1)
            self.assertEqual(failed_events[0]["payload"]["status"], "screen_locked")
            self.assertEqual(memory.get_recent("家人"), [])
            self.assertEqual(safety.snapshot().sends_today, 0)
            self.assertFalse(safety.is_bot_echo("家人", "这衣服大小合适吗？"))

    def test_unverified_bridge_ok_retries_history_and_confirms_on_second_poll(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bridge = _MockBridge(
                send_response={"ok": True, "verified": False, "status": "sent", "detail": "已按键"},
                history_responses=[
                    {"ok": True, "method": "ocr", "chat_title": "家人 (4)", "messages": ["妈: 刚刚发了图"], "input_texts": []},
                    {
                        "ok": True,
                        "method": "ocr",
                        "chat_title": "家人 (4)",
                        "messages": ["妈: 刚刚发了图", "这衣服大小合适吗?"],
                        "input_texts": [],
                    },
                ],
            )
            _, safety, memory, event_log, _, dispatcher = self._make_runtime(td, bridge)
            action = OutgoingAction(chat_name="家人", text="这衣服大小合适吗？", reason="幕僚长遥控发送", skip_prefix=True)

            res = dispatcher.process_one(action)
            self.assertTrue(res.ok)
            self.assertEqual(res.status, "sent")
            self.assertEqual(bridge.history_calls, 2)
            self.assertEqual(len(event_log.recent(event_type="wx.send_ok")), 1)
            self.assertEqual(len(memory.get_recent("家人")), 1)
            self.assertEqual(safety.snapshot().sends_today, 1)

    def test_unverified_bridge_timeout_when_stuck_in_input_box(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bridge = _MockBridge(
                send_response={"ok": True, "verified": False, "status": "sent", "detail": "已按键"},
                history_responses=[
                    {
                        "ok": True,
                        "method": "ocr",
                        "chat_title": "家人 (4)",
                        "messages": ["妈: 旧消息"],
                        # 消息仍卡在输入框里未发出，绝对不能算作已发送
                        "input_texts": ["这衣服大小合适吗？"],
                    }
                ],
            )
            _, safety, memory, event_log, _, dispatcher = self._make_runtime(
                td, bridge, verify_timeout=0.25, verify_interval=0.05
            )
            action = OutgoingAction(chat_name="家人", text="这衣服大小合适吗？", reason="测试", skip_prefix=True)

            res = dispatcher.process_one(action)
            self.assertFalse(res.ok)
            self.assertEqual(res.status, "verify_timeout")
            self.assertGreaterEqual(bridge.history_calls, 2)
            self.assertIn("微信客户端可能被挂起", res.detail)
            self.assertEqual(event_log.recent(event_type="wx.send_ok"), [])
            self.assertEqual(len(event_log.recent(event_type="wx.send_failed")), 1)
            self.assertEqual(memory.get_recent("家人"), [])
            self.assertEqual(safety.snapshot().sends_today, 0)
            self.assertFalse(safety.is_bot_echo("家人", "这衣服大小合适吗？"))

    def test_wrong_chat_header_fails_verification_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bridge = _MockBridge(
                send_response={"ok": True, "verified": False, "status": "sent", "detail": "已按键"},
                history_responses=[
                    {
                        "ok": True,
                        "method": "ocr",
                        "chat_title": "测试小群 (5)",
                        "messages": ["这衣服大小合适吗？"],
                        "input_texts": [],
                    }
                ],
            )
            _, safety, memory, event_log, _, dispatcher = self._make_runtime(td, bridge)
            action = OutgoingAction(chat_name="家人", text="这衣服大小合适吗？", reason="测试", skip_prefix=True)

            res = dispatcher.process_one(action)
            self.assertFalse(res.ok)
            self.assertEqual(res.status, "verify_failed")
            self.assertIn("测试小群", res.detail)
            self.assertEqual(bridge.history_calls, 1)
            self.assertEqual(memory.get_recent("家人"), [])
            self.assertEqual(safety.snapshot().sends_today, 0)

    def test_inline_verified_bridge_succeeds_without_extra_poll(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bridge = _MockBridge(
                send_response={
                    "ok": True,
                    "verified": True,
                    "verify_method": "ocr",
                    "status": "sent",
                    "detail": "已发送并在聊天记录中回查确认(ocr，第 1 次回查命中)",
                }
            )
            _, safety, memory, event_log, _, dispatcher = self._make_runtime(td, bridge)
            action = OutgoingAction(chat_name="家人", text="收到啦", reason="测试", skip_prefix=True)

            res = dispatcher.process_one(action)
            self.assertTrue(res.ok)
            self.assertEqual(res.status, "sent")
            self.assertEqual(bridge.history_calls, 0)
            self.assertEqual(len(event_log.recent(event_type="wx.send_ok")), 1)
            self.assertEqual(len(memory.get_recent("家人")), 1)
            self.assertEqual(safety.snapshot().sends_today, 1)

    def test_submit_and_wait_and_local_api_sync_send_report_real_result(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bridge = _MockBridge(
                send_response={
                    "ok": False,
                    "verified": False,
                    "status": "wechat_inactive",
                    "detail": "微信客户端可能被挂起，请亮屏解锁并保持微信窗口可见",
                }
            )
            cfg, safety, memory, event_log, _, dispatcher = self._make_runtime(td, bridge)
            dispatcher.start()
            try:
                srv = LocalControlServer(cfg, safety, memory, dispatcher, event_log=event_log)
                payload = srv._dispatch_sync_send(
                    OutgoingAction(chat_name="家人", text="测试同步回执", reason="幕僚长遥控发送", skip_prefix=True),
                    timeout_sec=3.0,
                )
                self.assertFalse(payload["ok"])
                self.assertFalse(payload["verified"])
                self.assertEqual(payload["status"], "wechat_inactive")
                self.assertIn("亮屏解锁", payload["error"])
                self.assertEqual(event_log.recent(event_type="wx.send_ok"), [])
                self.assertEqual(memory.get_recent("家人"), [])
            finally:
                dispatcher.stop()

    def test_submit_and_wait_timeout_cancels_unstarted_item(self) -> None:
        class _SlowDriver:
            def __init__(self) -> None:
                self.release = threading.Event()
                self.started = threading.Event()
                self.calls: list[str] = []

            def send(self, action: OutgoingAction) -> SendResult:
                self.calls.append(action.text)
                if action.text == "阻塞任务":
                    self.started.set()
                    self.release.wait(timeout=2.0)
                return SendResult(ok=True, status="sent", detail="ok")

        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                bot=BotConfig(dry_run=False),
                safety=SafetyConfig(min_idle_seconds=0.0, min_send_interval_sec=0.01, max_send_interval_sec=0.01),
            )
            safety = SafetyGuard(cfg.bot, cfg.safety, Path(td) / "state.json")
            slow_driver = _SlowDriver()
            dispatcher = SerialDispatcher(
                cfg=cfg,
                driver=slow_driver,  # type: ignore[arg-type]
                safety=safety,
                idle_provider=lambda: 10.0,
            )
            dispatcher.start()
            try:
                dispatcher.enqueue(OutgoingAction(chat_name="家人", text="阻塞任务", priority=1, reason="测试"))
                self.assertTrue(slow_driver.started.wait(timeout=1.0))

                res = dispatcher.submit_and_wait(
                    OutgoingAction(chat_name="家人", text="应被取消的任务", priority=5, reason="测试"),
                    timeout=0.15,
                )
                self.assertFalse(res.ok)
                self.assertEqual(res.status, "timeout")

                slow_driver.release.set()
                time.sleep(0.15)
                # 超时后未开始执行的同步请求已被取消，不会在后台偷偷补发
                self.assertEqual(slow_driver.calls, ["阻塞任务"])
            finally:
                slow_driver.release.set()
                dispatcher.stop()

    def test_screen_recording_denied_reports_exact_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bridge = _MockBridge(
                send_response={
                    "ok": False,
                    "verified": False,
                    "status": "screen_recording_denied",
                    "detail": "未授予 macOS「屏幕录制」权限，无法回查聊天记录",
                }
            )
            _, safety, memory, event_log, _, dispatcher = self._make_runtime(td, bridge)
            action = OutgoingAction(chat_name="家人", text="测试权限提示", reason="测试", skip_prefix=True)

            res = dispatcher.process_one(action)
            self.assertFalse(res.ok)
            self.assertEqual(res.status, "screen_recording_denied")
            self.assertIn("屏幕录制", res.detail)
            self.assertEqual(event_log.recent(event_type="wx.send_ok"), [])
            self.assertEqual(memory.get_recent("家人"), [])
            self.assertEqual(safety.snapshot().sends_today, 0)

    def test_matching_helpers_handle_ocr_jitter_and_headers(self) -> None:
        self.assertTrue(header_matches_target("家人 (4)", "家人"))
        self.assertFalse(header_matches_target("产品讨论群 (12)", "家人"))
        self.assertTrue(chat_history_contains_message(["这衣服大小合适吗?"], f"这衣服大小合适吗？{BOT_ZERO_WIDTH_MARKER}"))
        # OCR 单个字轻微抖动（合 -> 台）仍可凭 bigram 命中
        self.assertTrue(chat_history_contains_message(["这衣服大小台适吗"], "这衣服大小合适吗？"))
        # 仅在输入框中出现不能判为命中
        self.assertFalse(
            chat_history_contains_message(["昨天聊的内容"], "这衣服大小合适吗？", input_texts=["这衣服大小合适吗？"])
        )


if __name__ == "__main__":
    unittest.main()
