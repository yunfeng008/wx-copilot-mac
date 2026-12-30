"""永久聊天归档（SQLite FTS5）、后台无焦点窗口 OCR 解析、去重修复与检索总结 API 单元测试。"""

from __future__ import annotations

from pathlib import Path
import json
import tempfile
import unittest
import urllib.request

from wx_bot.brain.archive import ChatArchive, parse_time_bound
from wx_bot.brain.memory import ConversationMemory
from wx_bot.brain.router import MessageRouter
from wx_bot.brain.script_runner import ScriptRunner
from wx_bot.config import AppConfig, BotConfig, ListenerConfig, LLMConfig, SafetyConfig
from wx_bot.listener.macos_zero_touch import MacOSZeroTouchListener
from wx_bot.listener.window_ocr_watcher import (
    WindowOCRWatcher,
    match_allowed_chat,
    parse_ocr_blocks_to_bubbles,
)
from wx_bot.local_api import LocalControlServer
from wx_bot.models import IncomingMessage
from wx_bot.safety import SafetyGuard


class _FakeLLM:
    enabled = True

    def __init__(self) -> None:
        self.last_prompt = ""

    def chat(self, prompt: str, *, session_key=None, system_override=None) -> str:
        self.last_prompt = prompt
        return "【总结】1. 核心议题：发布窗口确认；2. 待办：张三今天补齐接口单测。"


class _FakeBridge:
    def __init__(self, windows_payload: dict | None = None, notif_payloads: list[dict] | None = None) -> None:
        self.windows_payload = windows_payload or {"ok": True, "windows": []}
        self.notif_payloads = list(notif_payloads or [])

    def read_chat_windows(self, **kwargs):
        return self.windows_payload

    def read_notifications(self):
        if self.notif_payloads:
            return self.notif_payloads.pop(0)
        return {"ok": True, "items": []}

    def read_wechat_ax(self):
        return {"ok": True, "nodes": []}


class _DummyDispatcher:
    def emergency_stop(self, reason: str = ""):
        return {"cancelled_timers": 0, "dropped_queued": 0}


class TestChatArchive(unittest.TestCase):
    def test_record_search_and_truncate_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat_archive.db"
            archive = ChatArchive(db_path)
            try:
                # 1. 通知横幅抓到被截断的长消息，带准确发言人
                added1, row_id1 = archive.record(
                    "核心研发群",
                    "张三",
                    "今天下午三点我们评审一下支付回调超时重试...",
                    source="notification",
                )
                self.assertTrue(added1)

                # 2. 3 秒后后台窗口 OCR 扫到同一条完整长消息（无发言人，占位为群名）-> 原地补全正文且保留张三
                added2, row_id2 = archive.record(
                    "核心研发群",
                    "核心研发群",
                    "今天下午三点我们评审一下支付回调超时重试的幂等方案和数据库锁粒度",
                    source="window_ocr",
                )
                self.assertTrue(added2)
                self.assertEqual(row_id1, row_id2)

                # 3. 不同群友连发相同短消息“收到” -> 绝不误杀，保留两条
                ok_a, _ = archive.record("核心研发群", "张三", "收到", source="notification")
                ok_b, _ = archive.record("核心研发群", "李四", "收到", source="notification")
                self.assertTrue(ok_a)
                self.assertTrue(ok_b)

                hist = archive.get_history("核心研发群", since="today")
                self.assertEqual(len(hist), 3)
                self.assertEqual(hist[0].sender, "张三")
                self.assertIn("数据库锁粒度", hist[0].content)

                # 4. 中文短词与多词 AND 检索
                hits_short = archive.search("幂等", chat_name="核心研发群")
                self.assertEqual(len(hits_short), 1)
                hits_multi = archive.search("支付 锁粒度", chat_name="核心研发群")
                self.assertEqual(len(hits_multi), 1)
                hits_sender = archive.search("收到", chat_name="核心研发群", sender="李四")
                self.assertEqual(len(hits_sender), 1)
                self.assertEqual(hits_sender[0].sender, "李四")

                # 5. 总结接口
                llm = _FakeLLM()
                res = archive.summarize(llm, "核心研发群", since="today", query="评审主题")
                self.assertTrue(res["ok"])
                self.assertEqual(res["count"], 3)
                self.assertIn("数据库锁粒度", llm.last_prompt)
                self.assertIn("评审主题", llm.last_prompt)
            finally:
                archive.close()

    def test_memory_json_auto_migration_and_import(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mem_file = Path(td) / "memory.json"
            mem_file.write_text(
                json.dumps(
                    {
                        "产品讨论群": [
                            {"timestamp": "12-30 10:00", "sender": "王五", "content": "旧记忆第一条"},
                            {"timestamp": "12-30 10:05", "sender": "赵六", "content": "旧记忆第二条"},
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            archive = ChatArchive(Path(td) / "chat_archive.db")
            try:
                mem = ConversationMemory(mem_file, max_entries_per_chat=10, archive=archive)
                self.assertEqual(archive.count_all(), 2)

                # 新写 memory 自动双写 archive
                mem.add_message("产品讨论群", "王五", "新增消息第三条", source="notification")
                self.assertEqual(archive.count_all(), 3)

                # 导入手动复制的历史记录文本
                raw_export = (
                    "张三 2026-12-29 14:20\n"
                    "昨天上线前记得检查环境变量\n"
                    "[2026-12-29 14:22] 李四: 好的已经核对过了\n"
                )
                imp = archive.import_text("产品讨论群", raw_export, self_name="我")
                self.assertEqual(imp["imported"], 2)
                self.assertEqual(archive.count_all(), 5)
            finally:
                archive.close()

    def test_parse_time_bound_variants(self) -> None:
        from datetime import datetime
        from wx_bot.brain.archive import _parse_display_timestamp_ms

        self.assertIsNotNone(parse_time_bound("today"))
        self.assertIsNotNone(parse_time_bound("yesterday"))
        self.assertIsNotNone(parse_time_bound("24h"))
        self.assertIsNotNone(parse_time_bound("7d"))
        self.assertIsNotNone(parse_time_bound("2026-12-30"))
        self.assertIsNone(parse_time_bound("not-a-date"))

        # 验证 Python 3.15 下无年份的 MM-DD HH:MM 能准确还原真实月日
        ms = _parse_display_timestamp_ms("12-26 17:52")
        dt = datetime.fromtimestamp(ms / 1000.0)
        self.assertEqual((dt.month, dt.day, dt.hour, dt.minute), (12, 26, 17, 52))


class TestWindowOCRWatcher(unittest.TestCase):
    def test_parse_ocr_blocks_left_right_multiline_and_noise(self) -> None:
        blocks = [
            # 时间分隔线（应过滤）
            {"text": "16:20", "min_x": 0.45, "max_x": 0.55, "mid_y": 0.85, "height": 0.022},
            # 群友张三昵称 + 两行长消息
            {"text": "张三", "min_x": 0.11, "max_x": 0.20, "mid_y": 0.79, "height": 0.020},
            {"text": "今天的压测报告已经发群文件了", "min_x": 0.11, "max_x": 0.62, "mid_y": 0.75, "height": 0.028},
            {"text": "麻烦大家下班前看一眼有没有问题", "min_x": 0.11, "max_x": 0.65, "mid_y": 0.71, "height": 0.028},
            # 主人右侧气泡
            {"text": "收到，我马上核对一下", "min_x": 0.52, "max_x": 0.88, "mid_y": 0.61, "height": 0.028},
            # 居中系统提示（应过滤）
            {"text": "李四撤回了一条消息", "min_x": 0.35, "max_x": 0.65, "mid_y": 0.52, "height": 0.020},
        ]
        bubbles = parse_ocr_blocks_to_bubbles(blocks, chat_name="核心研发群", self_name="主人")
        self.assertEqual(len(bubbles), 2)
        self.assertFalse(bubbles[0].is_self)
        self.assertEqual(bubbles[0].sender, "张三")
        self.assertIn("压测报告", bubbles[0].content)
        self.assertIn("下班前看一眼", bubbles[0].content)
        self.assertTrue(bubbles[1].is_self)
        self.assertEqual(bubbles[1].sender, "主人")
        self.assertEqual(bubbles[1].content, "收到，我马上核对一下")

    def test_watcher_incremental_archive_and_human_takeover(self) -> None:
        self.assertEqual(match_allowed_chat("核心研发群 (18)", ["核心研发群"]), "核心研发群")

        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                bot=BotConfig(self_name="主人", allowed_chats=["核心研发群"], data_dir=td),
                safety=SafetyConfig(human_takeover_minutes=15),
                listener=ListenerConfig(enable_window_ocr=True),
            )
            archive = ChatArchive(Path(td) / "chat_archive.db")
            try:
                mem = ConversationMemory(Path(td) / "memory.json", archive=archive)
                safety = SafetyGuard(cfg.bot, cfg.safety, Path(td) / "state.json")
                bridge = _FakeBridge(
                    windows_payload={
                        "ok": True,
                        "windows": [
                            {
                                "window_id": 101,
                                "window_title": "核心研发群 (18)",
                                "chat_title": "核心研发群",
                                "is_main": False,
                                "blocks": [
                                    {"text": "张三", "min_x": 0.11, "max_x": 0.20, "mid_y": 0.78, "height": 0.020},
                                    {"text": "开屏第一条历史", "min_x": 0.11, "max_x": 0.50, "mid_y": 0.74, "height": 0.028},
                                ],
                            }
                        ],
                    }
                )
                watcher = WindowOCRWatcher(cfg, bridge, archive, memory=mem, safety=safety)

                # 第 1 次冷启动扫描：补录历史进归档，但不触发人工接管
                r1 = watcher.poll_once()
                self.assertEqual(r1["archived"], 1)
                self.assertFalse(safety.is_blocked_by_takeover("核心研发群"))

                # 第 2 次相同画面：不重复入库
                r2 = watcher.poll_once()
                self.assertEqual(r2["archived"], 0)

                # 第 3 次画面新增主人右气泡 -> 增量入库 + 刷新热记忆 + 触发人工接管
                bridge.windows_payload["windows"][0]["blocks"].append(
                    {"text": "我来亲自回复一下", "min_x": 0.55, "max_x": 0.89, "mid_y": 0.60, "height": 0.028}
                )
                r3 = watcher.poll_once()
                self.assertEqual(r3["archived"], 1)
                self.assertTrue(safety.is_blocked_by_takeover("核心研发群"))
                self.assertEqual(archive.count_all(), 2)
            finally:
                archive.close()


class TestCrossDedupAndAPI(unittest.TestCase):
    def test_cross_dedup_keeps_different_senders_same_text(self) -> None:
        cfg = AppConfig(
            bot=BotConfig(self_name="主人", allowed_chats=["核心研发群"]),
            listener=ListenerConfig(enable_notifications=True, enable_wechat_ax=False),
        )
        bridge = _FakeBridge(
            notif_payloads=[
                {"ok": True, "items": []},  # warmup
                {
                    "ok": True,
                    "items": [
                        {
                            "window_title": "Notification Center",
                            "texts": ["Notification Center", "微信 核心研发群, 张三: 收到", "核心研发群", "张三: 收到"],
                        }
                    ],
                },
                {
                    "ok": True,
                    "items": [
                        {
                            "window_title": "Notification Center",
                            "texts": ["Notification Center", "微信 核心研发群, 李四: 收到", "核心研发群", "李四: 收到"],
                        }
                    ],
                },
            ]
        )
        listener = MacOSZeroTouchListener(cfg, bridge)
        listener.warmup()
        m1 = listener.poll()
        m2 = listener.poll()
        self.assertEqual(len(m1), 1)
        self.assertEqual(m1[0].sender, "张三")
        self.assertEqual(len(m2), 1)
        self.assertEqual(m2[0].sender, "李四")

    def test_local_api_and_router_archive_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                bot=BotConfig(self_name="主人", allowed_chats=["核心研发群", "文件传输助手"], data_dir=td),
                safety=SafetyConfig(),
                llm=LLMConfig(enabled=True),
            )
            archive = ChatArchive(Path(td) / "chat_archive.db")
            try:
                mem = ConversationMemory(Path(td) / "memory.json", archive=archive)
                safety = SafetyGuard(cfg.bot, cfg.safety, Path(td) / "state.json")
                llm = _FakeLLM()
                router = MessageRouter(cfg, safety, llm, ScriptRunner([]), memory=mem, archive=archive)

                archive.record("核心研发群", "张三", "服务器磁盘快满了需要清理日志")
                archive.record("核心研发群", "李四", "我下午三点处理磁盘清理")

                # 微信指令 /search 和 /summary
                act_search = router.handle(
                    IncomingMessage(chat_name="文件传输助手", sender="主人", content="/search 核心研发群 | 磁盘", is_self=True)
                )
                self.assertEqual(len(act_search), 1)
                self.assertIn("命中 2 条", act_search[0].text)

                act_sum = router.handle(
                    IncomingMessage(chat_name="文件传输助手", sender="主人", content="/summary 核心研发群 today 磁盘", is_self=True)
                )
                self.assertEqual(len(act_sum), 1)
                self.assertIn("【总结】", act_sum[0].text)

                # 本地 HTTP API 测试（随机空闲端口 0 -> 由系统分配）
                server = LocalControlServer(
                    cfg,
                    safety,
                    mem,
                    _DummyDispatcher(),  # type: ignore[arg-type]
                    port=0,
                    archive=archive,
                    llm=llm,
                )
                server.start()
                try:
                    assert server._server is not None
                    port = server._server.server_address[1]
                    base = f"http://127.0.0.1:{port}"

                    with urllib.request.urlopen(f"{base}/archive/chats") as resp:
                        chats_res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(chats_res["ok"])
                    self.assertEqual(chats_res["chats"][0]["chat_name"], "核心研发群")

                    with urllib.request.urlopen(f"{base}/archive/search?chat=%E6%A0%B8%E5%BF%83%E7%A0%94%E5%8F%91%E7%BE%A4&q=%E7%A3%81%E7%9B%98") as resp:
                        search_res = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(search_res["count"], 2)

                    req = urllib.request.Request(
                        f"{base}/archive/summarize",
                        data=json.dumps({"chat": "核心研发群", "since": "today", "query": "磁盘"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req) as resp:
                        sum_res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(sum_res["ok"])
                    self.assertIn("【总结】", sum_res["summary"])
                finally:
                    server.stop()
            finally:
                archive.close()


if __name__ == "__main__":
    unittest.main()
