"""wx_bot 主应用编排循环。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import fcntl
import logging
import os
import signal
import threading
import time

from wx_bot.brain.archive import ChatArchive
from wx_bot.brain.llm import LLMClient
from wx_bot.brain.memory import ConversationMemory
from wx_bot.brain.router import MessageRouter
from wx_bot.brain.script_runner import ScriptRunner
from wx_bot.bridge import MacOSBridge
from wx_bot.chief_bridge import ChiefOfStaffBridge
from wx_bot.config import AppConfig
from wx_bot.dispatcher import SerialDispatcher
from wx_bot.driver.macos_ui import MacOSWeChatDriver
from wx_bot.event_log import EventLog
from wx_bot.listener.macos_zero_touch import MacOSZeroTouchListener
from wx_bot.listener.window_ocr_watcher import WindowOCRWatcher
from wx_bot.local_api import LocalControlServer
from wx_bot.models import IncomingMessage
from wx_bot.safety import SafetyGuard
from wx_bot.scheduler.cron import CronScheduler

logger = logging.getLogger(__name__)


class WeChatBotApp:
    """组装监听、大脑路由、定时调度与串行发送器。"""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.data_dir = cfg.resolve_path(cfg.bot.data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.bridge = MacOSBridge(cfg.resolve_path(cfg.listener.bridge_path))
        self.safety = SafetyGuard(cfg.bot, cfg.safety, self.data_dir / "state.json")
        self.archive = ChatArchive(self.data_dir / "chat_archive.db")
        self.memory = ConversationMemory(
            self.data_dir / "memory.json",
            # 单群持久化最多保留 200 条热窗记录，全量长期历史由 chat_archive.db (SQLite + FTS5) 无限期归档
            max_entries_per_chat=max(200, cfg.llm.max_context_messages),
            archive=self.archive,
        )
        self.llm = LLMClient(cfg.llm)
        self.scripts = ScriptRunner(cfg.scripts)
        self.event_log = EventLog(self.data_dir / "events.jsonl", redact=cfg.safety.redact_logs)
        self.chief = ChiefOfStaffBridge(cfg.chief, event_log=self.event_log)
        self.router = MessageRouter(
            cfg,
            self.safety,
            self.llm,
            self.scripts,
            memory=self.memory,
            chief=self.chief,
            event_log=self.event_log,
            archive=self.archive,
        )
        self.scheduler = CronScheduler(cfg.schedules, self.llm, self.scripts)
        self.driver = MacOSWeChatDriver(cfg, self.bridge, self.safety)
        self.dispatcher = SerialDispatcher(
            cfg=cfg,
            driver=self.driver,
            safety=self.safety,
            idle_provider=self.bridge.idle_seconds,
            memory=self.memory,
            event_log=self.event_log,
        )
        self.listener = MacOSZeroTouchListener(cfg, self.bridge)
        self.window_ocr = WindowOCRWatcher(
            cfg,
            self.bridge,
            self.archive,
            memory=self.memory,
            safety=self.safety,
        )
        self.local_api = LocalControlServer(
            cfg,
            self.safety,
            self.memory,
            self.dispatcher,
            event_log=self.event_log,
            chief=self.chief,
            on_reload=self.reload_config,
            archive=self.archive,
            llm=self.llm,
        )
        self._stop_event = threading.Event()
        self._lock_file = None
        self._executor: ThreadPoolExecutor | None = None
        self._ocr_lock = threading.Lock()
        self._ocr_inflight = False

    def reload_config(self, new_cfg: AppConfig) -> None:
        """网页配置台保存后原地热重载所有模块的配置，无需重启 WxBot。"""
        self.cfg = new_cfg
        self.safety._bot_cfg = new_cfg.bot
        self.safety._safety_cfg = new_cfg.safety
        self.event_log.set_redact(new_cfg.safety.redact_logs)
        self.router._cfg = new_cfg
        self.driver._cfg = new_cfg
        self.listener._cfg = new_cfg
        self.listener._allowed_chats = set(new_cfg.bot.allowed_chats)
        self.window_ocr.update_config(new_cfg)
        self.dispatcher._cfg = new_cfg
        self.scheduler.reload(new_cfg.schedules)
        self.local_api.update_config(new_cfg)
        logger.info(
            "配置已热重载 | 白名单群=%s | 定时任务=%d | 规则=%d | dry_run=%s",
            new_cfg.bot.allowed_chats,
            sum(1 for j in new_cfg.schedules if j.enabled),
            sum(1 for r in new_cfg.rules if r.enabled),
            new_cfg.bot.dry_run,
        )

    def _acquire_single_instance_lock(self) -> bool:
        """通过 POSIX flock 获取全局单实例锁，彻底杜绝双进程并发操作微信。"""
        lock_path = self.data_dir / "wxbot.lock"
        fh = lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            return False
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n")
        fh.flush()
        self._lock_file = fh
        return True

    def _release_single_instance_lock(self) -> None:
        if self._lock_file is not None:
            try:
                fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
                self._lock_file.close()
            except OSError:
                pass
            self._lock_file = None

    def run_forever(self) -> None:
        """启动消息监听与定时任务主循环。"""
        if not self._acquire_single_instance_lock():
            logger.error("检测到已有另一个 wx_bot 实例正在运行，已自动退出防止重复发送！")
            return

        self._install_signal_handlers()
        mode_str = "演练模式 (DRY-RUN)" if self.cfg.bot.dry_run else "真实发送模式 (LIVE)"
        llm_desc = f"{self.cfg.llm.model} (已启用)" if self.llm.enabled else "未启用"
        smart_chats = [p.chat for p in self.cfg.chat_policies if p.enabled and p.mode == "smart"]
        logger.info("==================================================")
        logger.info("wx_bot V1.5 启动 | %s", mode_str)
        logger.info("白名单会话: %s", self.cfg.bot.allowed_chats or ["(未配置)"])
        logger.info("智能旁听群: %s", smart_chats or ["(无，默认严格模式)"])
        logger.info("大模型: %s | 定时任务数: %d | 白名单脚本数: %d",
                    llm_desc,
                    sum(1 for j in self.cfg.schedules if j.enabled),
                    len(self.scripts.list_scripts()))
        logger.info("随时可按 Ctrl+C 退出，或在微信发送 /pause 一键暂停。")
        logger.info("==================================================")

        auth = self.bridge.check_auth()
        if not auth.get("ok"):
            logger.warning("桥接器状态检测异常: %s", auth.get("detail"))
        elif not auth.get("trusted"):
            logger.warning("尚未授予终端辅助功能权限！请在 系统设置 -> 隐私与安全性 -> 辅助功能 中勾选终端。")

        self.listener.warmup()
        self.dispatcher.start()
        self.local_api.start()
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="wx-worker")
        last_sched_minute = ""
        last_ocr_ts = 0.0

        try:
            while not self._stop_event.is_set():
                loop_start = time.time()

                # 1. 0.35s 极速轮询零入侵入站消息，推理/脚本全部丢给后台线程池避免漏抓横幅
                try:
                    incoming_list = self.listener.poll()
                    for msg in incoming_list:
                        at_tag = " [@我]" if msg.is_at_me else ""
                        logger.info(
                            "收到消息 [%s/%s]%s %s: %s",
                            msg.source,
                            msg.chat_name,
                            at_tag,
                            msg.sender,
                            msg.content[:80],
                        )
                        self._executor.submit(self._handle_incoming_async, msg)
                except Exception as exc:
                    logger.exception("监听轮询异常: %s", exc)

                # 1.5 后台无焦点窗口 OCR 增量归档巡检（绝不阻塞通知中心主循环，也绝不触发自动回复）
                if self.cfg.listener.enable_window_ocr:
                    ocr_interval = max(1.5, float(self.cfg.listener.window_ocr_interval_sec))
                    if loop_start - last_ocr_ts >= ocr_interval:
                        should_submit = False
                        with self._ocr_lock:
                            if not self._ocr_inflight:
                                self._ocr_inflight = True
                                should_submit = True
                        if should_submit:
                            last_ocr_ts = loop_start
                            self._executor.submit(self._run_window_ocr_async)

                # 2. 每分钟最多提交一次异步定时调度检查（避免定时 AI/脚本阻塞通知监听）
                try:
                    cur_minute = time.strftime("%Y-%m-%d %H:%M")
                    if cur_minute != last_sched_minute and not self.safety.is_paused():
                        last_sched_minute = cur_minute
                        self._executor.submit(self._run_schedules_async)
                except Exception as exc:
                    logger.exception("定时调度提交异常: %s", exc)

                elapsed = time.time() - loop_start
                sleep_sec = max(0.15, self.cfg.bot.poll_interval_sec - elapsed)
                self._stop_event.wait(sleep_sec)
        finally:
            logger.info("正在优雅停止 wx_bot…")
            self.local_api.stop()
            if self._executor is not None:
                self._executor.shutdown(wait=False, cancel_futures=True)
            self.dispatcher.stop()
            self.archive.close()
            self._release_single_instance_lock()
            logger.info("wx_bot 已退出。")

    def _run_window_ocr_async(self) -> None:
        try:
            self.window_ocr.poll_once()
        except Exception as exc:
            logger.exception("后台窗口 OCR 巡检异常: %s", exc)
        finally:
            with self._ocr_lock:
                self._ocr_inflight = False

    def _handle_incoming_async(self, msg: IncomingMessage) -> None:
        try:
            actions = self.router.handle(msg)
            for act in actions:
                self.dispatcher.enqueue(act)
        except Exception as exc:
            logger.exception("异步消息处理异常 [%s]: %s", msg.chat_name, exc)

    def _run_schedules_async(self) -> None:
        try:
            for act in self.scheduler.tick():
                self.dispatcher.enqueue(act)
        except Exception as exc:
            logger.exception("异步定时任务执行异常: %s", exc)

    def _install_signal_handlers(self) -> None:
        def _handle(signum: int, _frame: object) -> None:
            logger.info("收到退出信号 (%s)，准备停止…", signum)
            self._stop_event.set()

        def _handle_emergency(_signum: int, _frame: object) -> None:
            # 切到独立线程执行急停，避免在信号上下文中争抢锁引发死锁
            threading.Thread(
                target=self.dispatcher.emergency_stop,
                args=("SIGUSR1",),
                daemon=True,
            ).start()

        signal.signal(signal.SIGINT, _handle)
        signal.signal(signal.SIGTERM, _handle)
        if hasattr(signal, "SIGUSR1"):
            signal.signal(signal.SIGUSR1, _handle_emergency)
