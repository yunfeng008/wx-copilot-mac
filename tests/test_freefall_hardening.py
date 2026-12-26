"""针对 Freefall 借鉴项的加固能力单元测试。"""

from __future__ import annotations

from pathlib import Path
import json
import tempfile
import threading
import unittest
from unittest.mock import patch

from wx_bot.brain.llm import LLMClient
from wx_bot.cli import main as cli_main
from wx_bot.config import AppConfig, BotConfig, LLMConfig, SafetyConfig
from wx_bot.dispatcher import SerialDispatcher
from wx_bot.event_log import EventLog
from wx_bot.models import OutgoingAction, SendResult
from wx_bot.safety import (
    SafetyGuard,
    detect_sensitive_outgoing,
    redact_payload,
    redact_sensitive_text,
)


class _StubDriver:
    def __init__(self, safety: SafetyGuard, results: list[SendResult] | None = None) -> None:
        self._safety = safety
        self._results = list(results or [])
        self.calls: list[OutgoingAction] = []

    def send(self, action: OutgoingAction) -> SendResult:
        self.calls.append(action)
        res = self._results.pop(0) if self._results else SendResult(ok=True, status="sent", detail="ok")
        if res.ok:
            final_text = self._safety.prepare_outgoing_text(action.text, skip_prefix=action.skip_prefix)
            self._safety.record_bot_sent(action.chat_name, final_text)
            self._safety.consume_send_quota()
        return res


class TestFreefallHardening(unittest.TestCase):
    def test_redaction_and_sensitive_detection(self) -> None:
        # 使用合成测试数据（非真实密钥/卡号）
        fake_key = "sk-" + "a1B2c3D4e5F6g7H8i9J0"
        raw = f"你好，key={fake_key}，手机号13812345678，验证码: 482910，密码：mySecret99，卡号 4532015112830366"
        redacted, changed = redact_sensitive_text(raw)
        self.assertTrue(changed)
        self.assertNotIn(fake_key, redacted)
        self.assertNotIn("13812345678", redacted)
        self.assertNotIn("482910", redacted)
        self.assertNotIn("mySecret99", redacted)
        self.assertNotIn("4532015112830366", redacted)
        self.assertIn("138****5678", redacted)
        self.assertIn("[REDACTED_API_KEY]", redacted)

        # 递归 payload 脱敏
        pl, pl_changed = redact_payload({"nested": [{"note": f"Bearer {fake_key}"}], "count": 3})
        self.assertTrue(pl_changed)
        self.assertNotIn(fake_key, json.dumps(pl, ensure_ascii=False))

        # 高危出站检测
        self.assertEqual(detect_sensitive_outgoing(f"请保存 {fake_key}"), (True, "api_key"))
        self.assertEqual(detect_sensitive_outgoing("密码: abcdef123"), (True, "password_or_secret"))
        self.assertEqual(detect_sensitive_outgoing("4532015112830366"), (True, "bank_card"))
        self.assertEqual(detect_sensitive_outgoing("-----BEGIN RSA PRIVATE KEY-----\nabc"), (True, "private_key"))
        # 正常日常回复绝不误伤
        self.assertEqual(detect_sensitive_outgoing("收到，工单 W1210123456 已派发，预计 15:30 同步进度。"), (False, ""))

    def test_event_log_redacts_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "events.jsonl"
            ev_log = EventLog(log_path, redact=True)
            fake_key = "sk-" + "Z9y8X7w6V5u4T3s2R1q0"
            ev_log.append("wx.send_ok", chat_name="测试群", summary=f"发送测试 {fake_key}", payload={"raw": fake_key})
            raw_line = log_path.read_text(encoding="utf-8")
            self.assertNotIn(fake_key, raw_line)
            rec = json.loads(raw_line.splitlines()[0])
            self.assertTrue(rec["payload"].get("redacted"))
            self.assertGreater(rec["payload"].get("original_len", 0), 0)

    def test_safety_persistence_and_duplicate_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            bot_cfg = BotConfig(reply_prefix="[助手] ")
            safety_cfg = SafetyConfig(max_sends_per_minute=2, max_sends_per_day=5, duplicate_send_window_sec=300)

            s1 = SafetyGuard(bot_cfg, safety_cfg, state_file)
            final_text = s1.prepare_outgoing_text("下午三点开会")
            s1.record_bot_sent("产品群", final_text)
            s1.consume_send_quota()

            # 模拟重启：新实例读取磁盘 state.json 应保留配额和防重指纹
            s2 = SafetyGuard(bot_cfg, safety_cfg, state_file)
            snap = s2.snapshot()
            self.assertEqual(snap.sends_last_minute, 1)
            self.assertEqual(snap.sends_today, 1)

            dup, reason = s2.check_duplicate_outgoing("产品群", final_text)
            self.assertTrue(dup)
            self.assertIn("防重复拦截", reason)

            other_dup, _ = s2.check_duplicate_outgoing("技术群", final_text)
            self.assertFalse(other_dup)

    def test_dispatcher_sensitive_and_duplicate_gates_and_timings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            cfg = AppConfig(
                bot=BotConfig(dry_run=True, self_name="我", reply_prefix="[助手] "),
                safety=SafetyConfig(
                    duplicate_send_window_sec=300,
                    block_sensitive_outgoing=True,
                    redact_logs=True,
                ),
            )
            safety = SafetyGuard(cfg.bot, cfg.safety, data_dir / "state.json")
            ev_log = EventLog(data_dir / "events.jsonl", redact=True)
            driver = _StubDriver(safety)
            disp = SerialDispatcher(cfg, driver, safety, lambda: 10.0, event_log=ev_log)

            # 1. 高危凭据被出站门禁直接拦住，绝不调驱动且日志无明文
            fake_key = "sk-" + "M1n2B3v4C5x6Z7l8K9j0"
            r_sec = disp.process_one(OutgoingAction(chat_name="产品群", text=f"key 是 {fake_key}", reason="AI回复"))
            self.assertFalse(r_sec.ok)
            self.assertEqual(r_sec.status, "sensitive_blocked")
            self.assertEqual(len(driver.calls), 0)
            self.assertNotIn(fake_key, ev_log.path.read_text(encoding="utf-8"))

            # 2. 正常消息首次放行并写入分阶段耗时 Trace
            r1 = disp.process_one(OutgoingAction(chat_name="产品群", text="今日构建已通过", reason="定时播报"))
            self.assertTrue(r1.ok)
            # 3. 紧接重复发送相同内容给同群应被拦截
            r2 = disp.process_one(OutgoingAction(chat_name="产品群", text="今日构建已通过", reason="定时播报重试"))
            self.assertFalse(r2.ok)
            self.assertEqual(r2.status, "duplicate_blocked")
            self.assertEqual(len(driver.calls), 1)

            recent = ev_log.recent(limit=10)
            ok_ev = next(ev for ev in recent if ev["type"] == "wx.send_ok")
            self.assertIn("timings_ms", ok_ev["payload"])
            self.assertIn("total_ms", ok_ev["payload"]["timings_ms"])
            self.assertTrue(ok_ev.get("trace_id"))

    def test_dispatcher_emergency_stop_cancels_timers_and_queue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            cfg = AppConfig(bot=BotConfig(dry_run=True), safety=SafetyConfig())
            safety = SafetyGuard(cfg.bot, cfg.safety, data_dir / "state.json")
            ev_log = EventLog(data_dir / "events.jsonl")
            driver = _StubDriver(safety, results=[SendResult(ok=False, status="aborted_by_user", detail="动鼠标")])
            disp = SerialDispatcher(cfg, driver, safety, lambda: 10.0, event_log=ev_log)

            # 触发一次鼠标急刹以产生待触发重试 Timer
            res = disp.process_one(OutgoingAction(chat_name="测试群", text="消息A", reason="测试"), allow_abort_retry=True)
            self.assertEqual(res.status, "aborted_by_user")

            # 入队一条带同步等待方的任务（未启动 worker，模拟积压）
            done_ev = threading.Event()
            holder: list[SendResult] = []
            from wx_bot.dispatcher import _QueuedItem

            disp._queue.put(
                _QueuedItem(
                    priority=5,
                    seq=99,
                    action=OutgoingAction(chat_name="测试群", text="排队消息B", reason="排队"),
                    done=done_ev,
                    state_lock=threading.Lock(),
                    result_holder=holder,
                )
            )

            stats = disp.emergency_stop(reason="unit_test")
            self.assertEqual(stats["cancelled_timers"], 1)
            self.assertEqual(stats["cleared_queue"], 1)
            self.assertTrue(safety.is_paused())
            self.assertTrue(done_ev.is_set())
            self.assertEqual(holder[0].status, "emergency_stop")

    def test_llm_fallback_on_retryable_error(self) -> None:
        llm_cfg = LLMConfig(
            enabled=True,
            base_url="https://primary.example/v1",
            api_key="dummy-key",
            model="primary-model",
            fallback_model="backup-model",
            fallback_base_url="https://backup.example/v1",
        )
        client = LLMClient(llm_cfg)
        calls: list[tuple[str, str]] = []

        def fake_call_once(messages, *, base_url, model, temperature=None, json_mode=False):
            calls.append((base_url, model))
            if model == "primary-model":
                return False, "服务忙", 503
            return True, "来自备用模型的回复", 200

        with patch.object(client, "_call_once", side_effect=fake_call_once):
            reply = client.chat("你好")
        self.assertEqual(reply, "来自备用模型的回复")
        self.assertEqual(
            calls,
            [("https://primary.example/v1", "primary-model"), ("https://backup.example/v1", "backup-model")],
        )

    def test_cli_replay_and_key_source_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_path = base / "config.toml"
            cfg_path.write_text(
                '[bot]\ndry_run = true\ndata_dir = "./data"\nallowed_chats = ["测试群"]\n\n[llm]\nenabled = false\n',
                encoding="utf-8",
            )
            ev_log = EventLog(base / "data" / "events.jsonl")
            ev_log.append(
                "wx.send_ok",
                chat_name="测试群",
                summary="[测试] hi",
                trace_id="T001",
                payload={"timings_ms": {"queue_wait_ms": 5, "idle_wait_ms": 100, "send_ms": 20, "total_ms": 125}},
            )
            rc = cli_main(["-c", str(cfg_path), "replay", "--limit", "5", "--json"])
            self.assertEqual(rc, 0)

        # 验证 api_key_with_source 优先级：config > env > keychain
        c1 = LLMConfig(api_key="from-cfg", api_key_env="WXBOT_TEST_ENV_KEY")
        with patch.dict("os.environ", {"WXBOT_TEST_ENV_KEY": "from-env"}):
            self.assertEqual(c1.resolve_api_key_with_source(), ("from-cfg", "config"))

        c2 = LLMConfig(api_key="", api_key_env="WXBOT_TEST_ENV_KEY")
        with patch.dict("os.environ", {"WXBOT_TEST_ENV_KEY": "from-env"}):
            self.assertEqual(c2.resolve_api_key_with_source(), ("from-env", "env"))

        c3 = LLMConfig(api_key="", api_key_env="WXBOT_NON_EXIST_ENV_KEY")
        with patch("wx_bot.config._read_keychain_secret", return_value="from-kc"):
            self.assertEqual(c3.resolve_api_key_with_source(), ("from-kc", "keychain"))


if __name__ == "__main__":
    unittest.main()
