"""串行发送队列与空闲让路逻辑测试。"""

from pathlib import Path
import tempfile
import unittest

from wx_bot.config import AppConfig, BotConfig, SafetyConfig
from wx_bot.dispatcher import SerialDispatcher
from wx_bot.models import OutgoingAction, SendResult
from wx_bot.safety import SafetyGuard


class _FakeDriver:
    def __init__(self) -> None:
        self.sent: list[OutgoingAction] = []

    def send(self, action: OutgoingAction) -> SendResult:
        self.sent.append(action)
        return SendResult(ok=True, status="sent", detail="mock")


class TestDispatcher(unittest.TestCase):
    def test_idle_wait_and_pause_control(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                bot=BotConfig(dry_run=False),
                safety=SafetyConfig(
                    min_idle_seconds=3.0,
                    max_wait_for_idle_seconds=5.0,
                    min_send_interval_sec=0.05,
                    max_send_interval_sec=0.05,
                ),
            )
            safety = SafetyGuard(cfg.bot, cfg.safety, Path(td) / "state.json")
            driver = _FakeDriver()

            # 模拟前 2 次检测到用户活跃（0.5s），第 3 次空闲达到 4.0s
            idle_seq = iter([0.5, 1.0, 4.0])
            dispatcher = SerialDispatcher(
                cfg=cfg,
                driver=driver,  # type: ignore[arg-type]
                safety=safety,
                idle_provider=lambda: next(idle_seq, 5.0),
            )

            res = dispatcher.process_one(OutgoingAction(chat_name="测试小群", text="你好", reason="测试"))
            self.assertTrue(res.ok)
            self.assertEqual(len(driver.sent), 1)

            # 全局暂停后普通消息会被拦截，但指令确认允许发出
            safety.pause()
            res_blocked = dispatcher.process_one(OutgoingAction(chat_name="测试小群", text="普通消息", reason="AI"))
            self.assertFalse(res_blocked.ok)
            self.assertEqual(res_blocked.status, "paused")

            res_ack = dispatcher.process_one(OutgoingAction(chat_name="测试小群", text="已暂停", reason="指令:pause"))
            self.assertTrue(res_ack.ok)


if __name__ == "__main__":
    unittest.main()
