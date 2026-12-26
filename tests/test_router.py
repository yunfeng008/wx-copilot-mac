"""消息路由、权限隔离、人工接管与通知解析测试。"""

from pathlib import Path
import tempfile
import unittest

from wx_bot.brain.router import MessageRouter
from wx_bot.brain.script_runner import ScriptRunner
from wx_bot.bridge import MacOSBridge
from wx_bot.config import AppConfig, BotConfig, LLMConfig, RuleConfig, SafetyConfig, ScriptConfig
from wx_bot.listener.macos_zero_touch import MacOSZeroTouchListener
from wx_bot.models import IncomingMessage
from wx_bot.safety import SafetyGuard


class _FakeLLM:
    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self.prompts: list[str] = []

    def chat(self, prompt: str, session_key: str | None = None, system_override: str | None = None) -> str:
        self.prompts.append(prompt)
        return f"AI回复:{prompt[:20]}"


class TestRouterAndListener(unittest.TestCase):
    def _build_router(self, td: str) -> tuple[MessageRouter, SafetyGuard, _FakeLLM]:
        cfg = AppConfig(
            bot=BotConfig(
                self_name="张三",
                command_prefix="/bot",
                allowed_chats=["测试小群", "文件传输助手"],
                admin_senders=["张三"],
            ),
            safety=SafetyConfig(human_takeover_minutes=15),
            llm=LLMConfig(enabled=True),
            rules=[
                RuleConfig(
                    name="测试打招呼",
                    chats=["测试小群"],
                    senders=["李四"],
                    keywords=["在吗"],
                    reply="我在呢",
                    at_sender=True,
                )
            ],
            scripts=[
                ScriptConfig(name="ping", command=["python3", "-c", "print('pong')"], enabled=True),
            ],
        )
        safety = SafetyGuard(cfg.bot, cfg.safety, Path(td) / "state.json")
        llm = _FakeLLM(enabled=True)
        scripts = ScriptRunner(cfg.scripts)
        return MessageRouter(cfg, safety, llm, scripts), safety, llm

    def test_rule_and_at_me(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            router, _, _ = self._build_router(td)
            # 命中固定规则
            acts = router.handle(IncomingMessage(chat_name="测试小群", sender="李四", content="在吗？"))
            self.assertEqual(len(acts), 1)
            self.assertEqual(acts[0].text, "我在呢")
            self.assertEqual(acts[0].at_users, ["李四"])

            # 群内被 @ 触发 AI
            acts2 = router.handle(
                IncomingMessage(chat_name="测试小群", sender="王五", content="@张三 帮总结下", is_at_me=True)
            )
            self.assertEqual(len(acts2), 1)
            self.assertTrue(acts2[0].text.startswith("AI回复:"))
            self.assertEqual(acts2[0].at_users, ["王五"])

    def test_human_takeover_on_self_message(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            router, safety, _ = self._build_router(td)
            # 主人自己在群里手动发言 -> 触发该群接管静默，不产生回复
            acts = router.handle(
                IncomingMessage(chat_name="测试小群", sender="张三", content="这件事我来处理", is_self=True)
            )
            self.assertEqual(acts, [])
            self.assertTrue(safety.is_blocked_by_takeover("测试小群"))

            # 接管期间别人触发规则也会静默不插嘴
            acts_blocked = router.handle(IncomingMessage(chat_name="测试小群", sender="李四", content="在吗？"))
            self.assertEqual(acts_blocked, [])

            # 但主人显式用 /bot 前缀仍可直接唤醒
            acts_force = router.handle(
                IncomingMessage(chat_name="测试小群", sender="张三", content="/bot 帮我查一下", is_self=True)
            )
            self.assertEqual(len(acts_force), 1)

    def test_script_permission_and_remote_at(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            router, _, _ = self._build_router(td)
            # 非管理员尝试运行脚本会被拦截
            denied = router.handle(
                IncomingMessage(chat_name="测试小群", sender="陌生人", content="/bot run ping", is_self=False)
            )
            self.assertIn("安全拦截", denied[0].text)

            # 主人允许运行白名单脚本
            ok_act = router.handle(
                IncomingMessage(chat_name="文件传输助手", sender="张三", content="/bot run ping", is_self=True)
            )
            self.assertIn("pong", ok_act[0].text)

            # 远程 /at 群发 @所有人
            at_act = router.handle(
                IncomingMessage(
                    chat_name="文件传输助手",
                    sender="张三",
                    content="/at 测试小群 | all | 三点开会",
                    is_self=True,
                )
            )
            self.assertEqual(at_act[0].chat_name, "测试小群")
            self.assertTrue(at_act[0].at_all)
            self.assertEqual(at_act[0].text, "三点开会")

    def test_notification_parser(self) -> None:
        cfg = AppConfig(bot=BotConfig(self_name="张三", allowed_chats=["测试小群", "小明"]))
        listener = MacOSZeroTouchListener(cfg, MacOSBridge(Path("/nonexistent")))

        # 旧版格式兼容
        msg = listener.parse_notification_texts(["微信", "测试小群", "[有人@我] 李四: @张三 晚上开会"])
        self.assertIsNotNone(msg)
        assert msg is not None
        self.assertEqual(msg.chat_name, "测试小群")
        self.assertEqual(msg.sender, "李四")
        self.assertTrue(msg.is_at_me)
        self.assertIn("晚上开会", msg.content)

        # macOS 27 实测精确格式（捕获通知 #5）
        real_msgs = listener.parse_notification_window(
            ["Notification Center", '微信 小明, [语音] 5"', "小明", '[语音] 5"']
        )
        self.assertEqual(len(real_msgs), 1)
        self.assertEqual(real_msgs[0].chat_name, "小明")
        self.assertEqual(real_msgs[0].sender, "小明")
        self.assertEqual(real_msgs[0].content, '[语音] 5"')

        # WeChat 4.2.0 实测群聊 @了你 通知格式
        wx4_at = listener.parse_notification_window(
            ["Notification Center", "微信 测试群, 张三在群聊中@了你", "测试群", "张三在群聊中@了你"]
        )
        self.assertEqual(len(wx4_at), 1)
        self.assertEqual(wx4_at[0].chat_name, "测试群")
        self.assertEqual(wx4_at[0].sender, "张三")
        self.assertTrue(wx4_at[0].is_at_me)
        self.assertEqual(wx4_at[0].content, "在群聊中@了你")

        # 同窗口多条微信通知堆叠 + 群聊 @我
        stacked = listener.parse_notification_window(
            [
                "Notification Center",
                "微信 测试小群, [有人@我] 李四: @张三 在吗",
                "测试小群",
                "[有人@我] 李四: @张三 在吗",
                "微信 小明, 晚上吃啥",
                "小明",
                "晚上吃啥",
            ]
        )
        self.assertEqual(len(stacked), 2)
        self.assertEqual(stacked[0].chat_name, "测试小群")
        self.assertEqual(stacked[0].sender, "李四")
        self.assertTrue(stacked[0].is_at_me)
        self.assertEqual(stacked[1].chat_name, "小明")
        self.assertEqual(stacked[1].content, "晚上吃啥")


if __name__ == "__main__":
    unittest.main()
