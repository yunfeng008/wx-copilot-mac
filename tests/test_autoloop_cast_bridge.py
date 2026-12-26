"""双仓联动测试：wx_bot Append-Only 事件日志、上报本地熔断器与微信端直控控制塔指令。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest

from wx_bot.brain.llm import LLMClient
from wx_bot.brain.memory import ConversationMemory
from wx_bot.brain.router import MessageRouter
from wx_bot.brain.script_runner import ScriptRunner
from wx_bot.chief_bridge import ChiefOfStaffBridge
from wx_bot.config import AppConfig, BotConfig, ChiefConfig, LLMConfig, SafetyConfig
from wx_bot.event_log import EventLog
from wx_bot.models import IncomingMessage
from wx_bot.safety import SafetyGuard


class TestEventLogAndBridge(unittest.TestCase):
    def test_event_log_append_and_recent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            elog = EventLog(Path(td) / "events.jsonl")
            elog.append("wx.send_ok", chat_name="测试群", sender="张三", summary="发送成功")
            elog.append("chief.escalated", chat_name="测试群", sender="李四", summary="上报 bug")

            all_items = elog.recent(limit=10, today_only=True)
            self.assertEqual(len(all_items), 2)
            self.assertEqual(all_items[0]["type"], "chief.escalated")

            only_chief = elog.recent(limit=10, event_type="chief.")
            self.assertEqual(len(only_chief), 1)
            self.assertEqual(only_chief[0]["chat_name"], "测试群")

    def test_chief_bridge_local_breaker_trips_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            elog = EventLog(Path(td) / "events.jsonl")
            cfg = ChiefConfig(enabled=True, api_url="http://127.0.0.1:8093/api/wx_event", timeout_sec=3)
            bridge = ChiefOfStaffBridge(cfg, event_log=elog)
            self.assertEqual(bridge.base_url, "http://127.0.0.1:8093")

            with patch.object(bridge, "_http_json", return_value=(False, {}, "Connection refused")):
                for i in range(3):
                    ok, _ = bridge.escalate(
                        chat_name=f"群{i}",
                        sender="同事",
                        content="接口报错 500",
                        summary="500 报错",
                        transcript="同事: 接口报错 500",
                        cooldown_sec=0,
                    )
                    self.assertFalse(ok)

                snap = bridge.breaker_snapshot()
                self.assertEqual(snap["state"], "open")
                self.assertGreater(snap["cooldown_remaining_sec"], 0)

                # 熔断期内直接快速拒绝，不再发 HTTP 请求
                ok4, msg4 = bridge.escalate(
                    chat_name="新群",
                    sender="同事",
                    content="又报错",
                    summary="报错",
                    transcript="同事: 又报错",
                    cooldown_sec=0,
                )
                self.assertFalse(ok4)
                self.assertIn("熔断冷却中", msg4)

            bridge.reset_local_breaker()
            self.assertEqual(bridge.breaker_snapshot()["state"], "closed")

            with patch.object(bridge, "_http_json", return_value=(True, {"ok": True, "message": "已入队"}, "")):
                ok5, msg5 = bridge.escalate(
                    chat_name="测试群",
                    sender="同事",
                    content="修一下",
                    summary="修一下",
                    transcript="同事: 修一下",
                    cooldown_sec=0,
                )
                self.assertTrue(ok5)
                self.assertEqual(msg5, "已入队")

    def test_router_hub_approve_reject_breakers_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            elog = EventLog(Path(td) / "events.jsonl")
            cfg = AppConfig(
                bot=BotConfig(self_name="我", dry_run=True),
                safety=SafetyConfig(),
                llm=LLMConfig(enabled=False),
                chief=ChiefConfig(enabled=True, api_url="http://127.0.0.1:8093/api/wx_event"),
            )
            safety = SafetyGuard(cfg.bot, cfg.safety, Path(td) / "state.json")
            memory = ConversationMemory(Path(td) / "memory.json")
            chief = ChiefOfStaffBridge(cfg.chief, event_log=elog)
            router = MessageRouter(cfg, safety, LLMClient(cfg.llm), ScriptRunner([]), memory=memory, chief=chief, event_log=elog)

            with patch.object(chief, "get_hub_summary", return_value=(True, "控制塔总览：待审批 1")) as m_hub:
                acts = router.handle(IncomingMessage(chat_name="文件传输助手", sender="我", content="/hub", is_self=True))
                m_hub.assert_called_once()
                self.assertEqual(len(acts), 1)
                self.assertIn("待审批 1", acts[0].text)

            with patch.object(chief, "respond_hub_ticket", return_value=(True, "已批准工单 T1210-120000-abcd")) as m_resp:
                acts = router.handle(
                    IncomingMessage(
                        chat_name="文件传输助手",
                        sender="我",
                        content="/approve T1210-120000-abcd 最小改动即可",
                        is_self=True,
                    )
                )
                m_resp.assert_called_once_with(decision="approve", ticket_id="T1210-120000-abcd", feedback="最小改动即可")
                self.assertIn("已批准工单", acts[0].text)

            with patch.object(chief, "respond_hub_ticket", return_value=(True, "已拒绝工单")) as m_rej:
                acts = router.handle(IncomingMessage(chat_name="文件传输助手", sender="我", content="/reject 暂不需要", is_self=True))
                m_rej.assert_called_once_with(decision="reject", ticket_id="", feedback="暂不需要")
                self.assertIn("已拒绝", acts[0].text)

            with patch.object(chief, "get_or_reset_breakers", return_value=(True, "已复位全部熔断器")) as m_brk:
                acts = router.handle(IncomingMessage(chat_name="文件传输助手", sender="我", content="/breakers reset codex", is_self=True))
                m_brk.assert_called_once_with(reset=True, agent="codex")
                self.assertIn("已复位", acts[0].text)


if __name__ == "__main__":
    unittest.main()
