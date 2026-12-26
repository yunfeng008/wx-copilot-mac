"""贾维斯语音合成（离线降级）与多轮自由对话测试。"""

from pathlib import Path
import tempfile
import unittest

from wx_bot.brain.memory import ConversationMemory
from wx_bot.config import AppConfig, BotConfig, LLMConfig
from wx_bot.voice.jarvis_chat import JarvisDialog
from wx_bot.voice.tts import JarvisTTS, clean_text_for_speech


class _FakeDialogLLM:
    def __init__(self) -> None:
        self.enabled = True
        self.calls: list[list[dict[str, str]]] = []

    def _call_completions(self, messages: list[dict[str, str]], **kwargs) -> tuple[bool, str]:
        self.calls.append(messages)
        return True, f"收到，你刚说了：{messages[-1]['content'][-15:]}"


class TestVoiceAndDialog(unittest.TestCase):
    def test_clean_text_for_speech(self) -> None:
        s = clean_text_for_speech("**你好** https://example.com/a\u200b [测试]")
        self.assertNotIn("**", s)
        self.assertNotIn("https://", s)
        self.assertIn("相关链接", s)

    def test_jarvis_multi_turn_and_group_context(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                bot=BotConfig(self_name="李明", allowed_chats=["文件传输助手", "测试群"]),
                llm=LLMConfig(enabled=True),
            )
            mem = ConversationMemory(Path(td) / "memory.json")
            mem.add_message("测试群", "张三", "周末去动物园吧")

            llm = _FakeDialogLLM()
            dialog = JarvisDialog(cfg, llm, mem, Path(td) / "dialog.json")  # type: ignore[arg-type]

            r1 = dialog.ask("明天降温怎么穿衣")
            self.assertIn("明天降温", r1)

            # 第二轮自动带入上一轮记忆，且提及“测试群”时自动附带微信群旁听记录
            r2 = dialog.ask("对了，测试群刚才说了啥？")
            self.assertTrue(r2)
            last_call = llm.calls[-1]
            # system + user1 + assistant1 + user2
            self.assertEqual(len(last_call), 4)
            self.assertIn("周末去动物园吧", last_call[-1]["content"])

            # 重置对话记忆
            r3 = dialog.ask("清空对话")
            self.assertIn("清空", r3)
            self.assertEqual(dialog.history(), [])

    def test_tts_offline_fallback_synthesizes_audio(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tts = JarvisTTS(Path(td))
            out_mp3 = Path(td) / "hello.mp3"
            res = tts.synthesize("您好，语音助手已上线。", out_mp3)
            self.assertTrue(res.ok, res.detail)
            self.assertIsNotNone(res.audio_path)
            assert res.audio_path is not None
            self.assertTrue(res.audio_path.exists())
            self.assertGreater(res.audio_path.stat().st_size, 200)
            self.assertIn(res.engine, ("edge-tts", "macos-say", "macos-say-aiff"))


if __name__ == "__main__":
    unittest.main()
