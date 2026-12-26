"""人机协同安全引擎测试：防死循环、全局暂停持久化、人工接管与频控。"""

from pathlib import Path
import tempfile
import unittest

from wx_bot.config import BotConfig, SafetyConfig
from wx_bot.safety import BOT_ZERO_WIDTH_MARKER, SafetyGuard


class TestSafetyGuard(unittest.TestCase):
    def test_anti_echo_zero_width_and_hash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            guard = SafetyGuard(BotConfig(), SafetyConfig(), Path(td) / "state.json")
            out = guard.prepare_outgoing_text("收到")
            self.assertTrue(out.endswith(BOT_ZERO_WIDTH_MARKER))
            guard.record_bot_sent("测试群", out)

            # 带零宽字符必然识别为回声
            self.assertTrue(guard.is_bot_echo("测试群", out))
            # 即使通知中心剥掉了零宽字符，依然能靠近期指纹命中
            stripped = out.replace(BOT_ZERO_WIDTH_MARKER, "")
            self.assertTrue(guard.is_bot_echo("测试群", stripped))
            # 其他正常内容不误判
            self.assertFalse(guard.is_bot_echo("测试群", "晚上吃什么"))

            # 发送失败回滚防回声指纹后，去掉零宽字符的同文案不再被误判为回声
            guard.unrecord_bot_sent("测试群", out)
            self.assertFalse(guard.is_bot_echo("测试群", stripped))

    def test_cross_instance_pause_and_takeover(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "state.json"
            g1 = SafetyGuard(BotConfig(), SafetyConfig(human_takeover_minutes=10), state_file)
            g2 = SafetyGuard(BotConfig(), SafetyConfig(human_takeover_minutes=10), state_file)

            self.assertFalse(g2.is_paused())
            g1.pause()
            self.assertTrue(g2.is_paused())
            g1.resume()
            self.assertFalse(g2.is_paused())

            g1.mark_human_takeover("产品群", minutes=5)
            self.assertTrue(g2.is_blocked_by_takeover("产品群", is_schedule=False))
            # 默认定时任务不被人工接管阻塞
            self.assertFalse(g2.is_blocked_by_takeover("产品群", is_schedule=True))

    def test_rate_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            guard = SafetyGuard(
                BotConfig(),
                SafetyConfig(max_sends_per_minute=2, max_sends_per_day=5),
                Path(td) / "state.json",
            )
            self.assertTrue(guard.can_send_quota()[0])
            guard.consume_send_quota()
            guard.consume_send_quota()
            ok, reason = guard.can_send_quota()
            self.assertFalse(ok)
            self.assertIn("分钟级", reason)


if __name__ == "__main__":
    unittest.main()
