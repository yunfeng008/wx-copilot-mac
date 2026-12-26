"""V1.5 智能升级测试：群聊静默旁听记忆、DeepSeek JSON 裁判、require_at 与群总结。"""

from pathlib import Path
import tempfile
import unittest

from wx_bot.brain.judge import SmartGroupJudge
from wx_bot.brain.llm import extract_json_object
from wx_bot.brain.memory import ConversationMemory
from wx_bot.brain.router import MessageRouter
from wx_bot.brain.script_runner import ScriptRunner
from wx_bot.config import (
    AppConfig,
    BotConfig,
    ChatPolicyConfig,
    LLMConfig,
    RuleConfig,
    SafetyConfig,
)
from wx_bot.models import IncomingMessage
from wx_bot.safety import SafetyGuard


class _FakeDeepSeek:
    def __init__(self, json_reply: dict | None = None, chat_reply: str = "DeepSeek回答") -> None:
        self.enabled = True
        self.json_reply = json_reply
        self.chat_reply = chat_reply
        self.chat_prompts: list[str] = []
        self.json_prompts: list[str] = []

    def chat(self, prompt: str, session_key: str | None = None, system_override: str | None = None) -> str:
        self.chat_prompts.append(prompt)
        return self.chat_reply

    def chat_json(
        self,
        prompt: str,
        *,
        system_prompt: str,
        model_override: str | None = None,
        temperature: float = 0.2,
    ) -> dict | None:
        self.json_prompts.append(prompt)
        return self.json_reply

    def clear_history(self, session_key: str | None = None) -> None:
        pass


class TestSmartV15(unittest.TestCase):
    def test_extract_json_object_tolerant(self) -> None:
        raw = '```json\n{"should_reply": true, "reply": "收到", "reason": "明确提问"}\n```'
        parsed = extract_json_object(raw)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertTrue(parsed["should_reply"])
        self.assertEqual(parsed["reply"], "收到")

    def test_memory_persistence_and_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = Path(td) / "memory.json"
            m1 = ConversationMemory(store, max_entries_per_chat=10)
            m1.add_message("测试群", "张三", "明天几点的火车？", timestamp="09:00")
            m1.add_message("测试群", "李明", "上午九点半", is_self=True, is_bot=True, timestamp="09:01")

            # 重启后重新加载不失忆
            m2 = ConversationMemory(store, max_entries_per_chat=10)
            transcript = m2.format_transcript("测试群")
            self.assertIn("张三: 明天几点的火车？", transcript)
            self.assertIn("[助手回复]: 上午九点半", transcript)

    def test_noise_filter_skips_llm_call(self) -> None:
        self.assertTrue(SmartGroupJudge.is_obvious_noise("[得意]"))
        self.assertTrue(SmartGroupJudge.is_obvious_noise("[语音] 5\""))
        self.assertTrue(SmartGroupJudge.is_obvious_noise("好的！"))
        self.assertFalse(SmartGroupJudge.is_obvious_noise("李明明天几点回家吃饭？"))

    def test_smart_judge_silence_and_reply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                bot=BotConfig(self_name="李明", allowed_chats=["测试群"]),
                safety=SafetyConfig(),
                llm=LLMConfig(enabled=True),
                chat_policies=[
                    ChatPolicyConfig(
                        chat="测试群",
                        mode="smart",
                        smart_debounce_sec=0.0,
                        at_sender=True,
                    )
                ],
                rules=[
                    RuleConfig(
                        name="必须@才触发的打招呼",
                        chats=["测试群"],
                        keywords=["在吗"],
                        reply="我在呢",
                        require_at=True,
                        at_sender=True,
                    )
                ],
            )
            safety = SafetyGuard(cfg.bot, cfg.safety, Path(td) / "state.json")
            memory = ConversationMemory(Path(td) / "memory.json")

            # 1) 裁判认为群友闲聊 -> 保持静默，但消息依然被静默记入 memory
            llm_silent = _FakeDeepSeek(
                json_reply={"should_reply": False, "reply": "", "reason": "群友普通闲聊"}
            )
            router = MessageRouter(cfg, safety, llm_silent, ScriptRunner([]), memory=memory)  # type: ignore[arg-type]
            # 没 @ 且命中 require_at=True 的规则 -> 不走规则，走 smart 裁判 -> 静默
            acts = router.handle(IncomingMessage(chat_name="测试群", sender="张三", content="在吗，中午吃面吗"))
            self.assertEqual(acts, [])
            self.assertIn("中午吃面吗", memory.format_transcript("测试群"))

            # 2) 裁判认为明确在问主人 -> 自动出面带上下文回复，无需 @
            llm_reply = _FakeDeepSeek(
                json_reply={
                    "should_reply": True,
                    "at_sender": True,
                    "reply": "刚查了一下，明天高铁是早上9点半发车。",
                    "reason": "明确咨询行程",
                }
            )
            router2 = MessageRouter(cfg, safety, llm_reply, ScriptRunner([]), memory=memory)  # type: ignore[arg-type]
            acts2 = router2.handle(
                IncomingMessage(chat_name="测试群", sender="张三", content="李明明天几点的高铁呀？")
            )
            self.assertEqual(len(acts2), 1)
            self.assertEqual(acts2[0].at_users, ["张三"])
            self.assertIn("9点半", acts2[0].text)
            # 确认上一条被静默记住的闲聊也被喂进了裁判上下文
            self.assertTrue(llm_reply.json_prompts)
            self.assertIn("中午吃面吗", llm_reply.json_prompts[0])

            # 3) 主人随时可通过 /bot summary 测试群 一键总结刚才静默旁听的内容
            summary_acts = router2.handle(
                IncomingMessage(
                    chat_name="文件传输助手",
                    sender="李明",
                    content="/bot summary 测试群",
                    is_self=True,
                )
            )
            self.assertEqual(len(summary_acts), 1)
            self.assertTrue(llm_reply.chat_prompts)
            self.assertIn("李明明天几点的高铁呀", llm_reply.chat_prompts[-1])

    def test_chief_escalation_on_bug_report(self) -> None:
        class _FakeChief:
            def __init__(self) -> None:
                self.enabled = True
                self.events: list[dict] = []

            def escalate(self, **kwargs) -> tuple[bool, str]:
                self.events.append(kwargs)
                return True, "ok"

        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                bot=BotConfig(self_name="李明", allowed_chats=["客户反馈群"]),
                safety=SafetyConfig(),
                llm=LLMConfig(enabled=True),
                chat_policies=[
                    ChatPolicyConfig(
                        chat="客户反馈群",
                        mode="smart",
                        smart_debounce_sec=0.0,
                        chief_mode="investigate",
                        chief_project="safechat",
                        chief_cooldown_sec=300,
                    )
                ],
            )
            safety = SafetyGuard(cfg.bot, cfg.safety, Path(td) / "state.json")
            memory = ConversationMemory(Path(td) / "memory.json")
            llm = _FakeDeepSeek(
                json_reply={
                    "should_reply": True,
                    "at_sender": True,
                    "reply": "收到，我马上安排技术排查，有进展第一时间群里同步您。",
                    "reason": "客户反馈闪退Bug",
                    "escalate_to_chief": True,
                    "chief_summary": "客户反馈 macOS 新版打开闪退，请排查启动流程",
                }
            )
            fake_chief = _FakeChief()
            router = MessageRouter(
                cfg,
                safety,
                llm,  # type: ignore[arg-type]
                ScriptRunner([]),
                memory=memory,
                chief=fake_chief,  # type: ignore[arg-type]
            )
            acts = router.handle(
                IncomingMessage(chat_name="客户反馈群", sender="王总", content="刚装的最新版点开闪退打不开")
            )
            # 既礼貌安抚了群里，又自动把工单摘要上报给了幕僚长
            self.assertEqual(len(acts), 1)
            self.assertIn("排查", acts[0].text)
            self.assertEqual(len(fake_chief.events), 1)
            self.assertEqual(fake_chief.events[0]["project_hint"], "safechat")
            self.assertEqual(fake_chief.events[0]["mode"], "investigate")
            self.assertIn("闪退", fake_chief.events[0]["summary"])


if __name__ == "__main__":
    unittest.main()
