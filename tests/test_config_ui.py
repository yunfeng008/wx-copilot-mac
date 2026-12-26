"""测试 wx_bot 可视化配置网页、TOML 无损写回与热重载。"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import socket
import tempfile
import unittest
import urllib.request

from wx_bot.brain.llm import LLMClient
from wx_bot.brain.memory import ConversationMemory
from wx_bot.brain.script_runner import ScriptRunner
from wx_bot.config import load_config
from wx_bot.config_store import read_config_for_ui, save_config_from_ui
from wx_bot.dispatcher import SerialDispatcher
from wx_bot.driver.macos_ui import MacOSWeChatDriver
from wx_bot.local_api import LocalControlServer
from wx_bot.safety import SafetyGuard
from wx_bot.scheduler.cron import CronScheduler


SAMPLE_TOML = """
[bot]
dry_run = true
self_name = "测试主人"
command_prefix = "/bot"
reply_prefix = "[助手] "
poll_interval_sec = 0.35
allowed_chats = ["家人群"]
admin_senders = ["文件传输助手"]
data_dir = "./data"

[safety]
min_idle_seconds = 5.0
human_takeover_minutes = 15
takeover_blocks_schedules = false

[llm]
enabled = true
base_url = "https://api.deepseek.com/v1"
api_key_env = "DEEPSEEK_API_KEY"
api_key = "sk-super-secret-keep-intact-12345"
model = "deepseek-chat"
system_prompt = "保持自然口语化"

[[scripts]]
name = "time"
description = "时间"
command = ["uptime"]
timeout_sec = 10
enabled = true
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestConfigUI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self._tmp.name) / "config.toml"
        self.cfg_path.write_text(SAMPLE_TOML.strip() + "\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_read_redacts_secret_and_save_preserves_llm_and_auto_whitelists(self) -> None:
        ui = read_config_for_ui(self.cfg_path)
        self.assertTrue(ui["llm_info"]["has_api_key"])
        self.assertNotIn("sk-super-secret-keep-intact-12345", json.dumps(ui, ensure_ascii=False))

        ok, msg, new_cfg = save_config_from_ui(
            self.cfg_path,
            {
                "bot": {
                    "dry_run": False,
                    "self_name": "测试主人",
                    "allowed_chats": ["家人群"],
                },
                "chat_policies": [
                    {
                        "chat": "产品讨论群",
                        "mode": "smart",
                        "focus_senders": ["张三", "李四"],
                        "role_hint": "保持专业简洁",
                        "at_sender": True,
                        "enabled": True,
                    }
                ],
                "schedules": [
                    {
                        "name": "每日早报提醒",
                        "cron": "0 9 * * *",
                        "chat": "运营公告群",
                        "at_all": True,
                        "at_users": [],
                        "message": "大家早安，记得打卡！",
                        "enabled": True,
                    }
                ],
            },
        )
        self.assertTrue(ok, msg)
        assert new_cfg is not None

        # 原有 llm.api_key 与 scripts 完整保留
        self.assertEqual(new_cfg.llm.api_key, "sk-super-secret-keep-intact-12345")
        self.assertEqual(len(new_cfg.scripts), 1)
        self.assertEqual(new_cfg.scripts[0].name, "time")

        # 群策略与定时任务中出现的新群名自动加入白名单
        self.assertIn("家人群", new_cfg.bot.allowed_chats)
        self.assertIn("产品讨论群", new_cfg.bot.allowed_chats)
        self.assertIn("运营公告群", new_cfg.bot.allowed_chats)
        self.assertEqual(new_cfg.chat_policies[0].focus_senders, ["张三", "李四"])
        self.assertTrue(new_cfg.schedules[0].at_all)

        # CronScheduler 热重载后立即触发新任务
        sched = CronScheduler([], LLMClient(new_cfg.llm), ScriptRunner(new_cfg.scripts))
        self.assertEqual(sched.tick(datetime(2026, 12, 10, 9, 0)), [])
        sched.reload(new_cfg.schedules)
        acts = sched.tick(datetime(2026, 12, 10, 9, 0))
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0].chat_name, "运营公告群")
        self.assertTrue(acts[0].at_all)
        self.assertIn("大家早安", acts[0].text)

    def test_save_rejects_invalid_cron(self) -> None:
        ok, err, new_cfg = save_config_from_ui(
            self.cfg_path,
            {
                "schedules": [
                    {
                        "name": "坏任务",
                        "cron": "99 99 * *",
                        "chat": "家人群",
                        "message": "hi",
                        "enabled": True,
                    }
                ]
            },
        )
        self.assertFalse(ok)
        self.assertIsNone(new_cfg)
        self.assertIn("时间表达式无效", err)

    def test_http_ui_and_config_roundtrip(self) -> None:
        cfg = load_config(self.cfg_path)
        data_dir = Path(self._tmp.name) / "data"
        data_dir.mkdir(exist_ok=True)
        safety = SafetyGuard(cfg.bot, cfg.safety, data_dir / "state.json")
        memory = ConversationMemory(data_dir / "memory.json")
        driver = MacOSWeChatDriver(cfg, bridge=None, safety=safety)  # type: ignore[arg-type]
        dispatcher = SerialDispatcher(cfg, driver, safety, idle_provider=lambda: 10.0)
        reloaded: list[object] = []
        port = _free_port()
        srv = LocalControlServer(
            cfg,
            safety,
            memory,
            dispatcher,
            port=port,
            on_reload=lambda c: (reloaded.append(c), srv.update_config(c)),
        )
        srv.start()
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{port}/", timeout=5) as r:
                html = r.read().decode("utf-8")
            self.assertIn("微信机器人配置中心", html)
            self.assertIn("@所有人", html)

            with opener.open(f"http://127.0.0.1:{port}/config", timeout=5) as r:
                d = json.loads(r.read().decode("utf-8"))
            self.assertTrue(d["ok"])
            self.assertEqual(d["config"]["bot"]["allowed_chats"], ["家人群"])

            payload = json.dumps(
                {
                    "bot": {"allowed_chats": ["家人群", "开发群"]},
                    "schedules": [
                        {
                            "name": "晚间总结",
                            "cron": "30 18 * * 1-5",
                            "chat": "开发群",
                            "at_all": True,
                            "message": "记得同步今日进展",
                            "enabled": True,
                        }
                    ],
                },
                ensure_ascii=False,
            ).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/config",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=5) as r:
                res = json.loads(r.read().decode("utf-8"))
            self.assertTrue(res["ok"])
            self.assertEqual(len(reloaded), 1)
            self.assertIn("开发群", res["config"]["bot"]["allowed_chats"])
        finally:
            srv.stop()


if __name__ == "__main__":
    unittest.main()
