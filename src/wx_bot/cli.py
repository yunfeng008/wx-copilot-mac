"""命令行入口：支持环境探测、安全单次发消息测试、暂停/恢复与主循环运行。"""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import socket
import sys
import time
import urllib.request

from wx_bot.app import WeChatBotApp
from wx_bot.brain.archive import ChatArchive
from wx_bot.brain.llm import LLMClient
from wx_bot.brain.memory import ConversationMemory
from wx_bot.brain.router import MessageRouter
from wx_bot.brain.script_runner import ScriptRunner
from wx_bot.bridge import MacOSBridge
from wx_bot.config import load_config
from wx_bot.dispatcher import SerialDispatcher
from wx_bot.driver.macos_ui import MacOSWeChatDriver
from wx_bot.event_log import EventLog
from wx_bot.listener.window_ocr_watcher import WindowOCRWatcher
from wx_bot.models import IncomingMessage, OutgoingAction
from wx_bot.safety import SafetyGuard
from wx_bot.voice.jarvis_chat import JarvisDialog
from wx_bot.voice.mac_voice_loop import run_interactive_voice_loop
from wx_bot.voice.tts import DEFAULT_EDGE_VOICE, JarvisTTS


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )


def _cmd_init_config(config_path: Path) -> int:
    example = config_path.parent / "config.example.toml"
    if config_path.exists():
        print(f"配置文件已存在，未覆盖: {config_path}")
        return 0
    if not example.exists():
        print(f"未找到模板文件: {example}", file=sys.stderr)
        return 1
    shutil.copyfile(example, config_path)
    print(f"已生成配置文件: {config_path}\n请按需编辑 self_name、allowed_chats 与大模型配置。")
    return 0


def _cmd_probe(config_path: Path) -> int:
    cfg = load_config(config_path)
    bridge = MacOSBridge(cfg.resolve_path(cfg.listener.bridge_path))
    print("=== 1. 系统权限与微信运行状态 ===")
    auth = bridge.check_auth()
    print(json.dumps(auth, ensure_ascii=False, indent=2))

    print("\n=== 2. WeChat 4.2.0 辅助功能树与通知中心探测 ===")
    probe = bridge.probe()
    print(json.dumps(probe, ensure_ascii=False, indent=2))
    return 0 if probe.get("ok") else 1


def _cmd_test_send(args: argparse.Namespace, config_path: Path) -> int:
    cfg = load_config(config_path)
    if args.live:
        cfg.bot.dry_run = False
    if args.no_wait_idle:
        cfg.safety.min_idle_seconds = 0.0

    data_dir = cfg.resolve_path(cfg.bot.data_dir)
    bridge = MacOSBridge(cfg.resolve_path(cfg.listener.bridge_path))
    safety = SafetyGuard(cfg.bot, cfg.safety, data_dir / "state.json")
    driver = MacOSWeChatDriver(cfg, bridge, safety)
    dispatcher = SerialDispatcher(cfg, driver, safety, bridge.idle_seconds)

    at_users = [u.strip() for u in (args.at or []) if u.strip()]
    action = OutgoingAction(
        chat_name=args.chat,
        text=args.text,
        at_users=at_users,
        at_all=bool(args.at_all),
        priority=1,
        reason="CLI手动测试发送",
        skip_prefix=bool(args.raw),
    )
    res = dispatcher.process_one(action)
    print(json.dumps({"ok": res.ok, "status": res.status, "detail": res.detail}, ensure_ascii=False, indent=2))
    return 0 if res.ok else 1


def _cmd_watch_notif(args: argparse.Namespace, config_path: Path) -> int:
    """实时监听 macOS 通知中心横幅 N 秒，方便实测微信弹窗文本格式。"""
    import time

    cfg = load_config(config_path)
    bridge = MacOSBridge(cfg.resolve_path(cfg.listener.bridge_path))
    duration = max(5, int(args.seconds))
    print(f"开始实时抓取 macOS 通知中心（持续 {duration} 秒，请现在往测试群发条消息或让别人给你发消息）...")
    seen: set[str] = set()
    end_ts = time.time() + duration
    found = 0
    while time.time() < end_ts:
        data = bridge.read_notifications()
        if data.get("ok"):
            for item in data.get("items", []):
                key = json.dumps(item, ensure_ascii=False, sort_keys=True)
                if key not in seen:
                    seen.add(key)
                    found += 1
                    print(f"\n[捕获通知 #{found}]")
                    print(json.dumps(item, ensure_ascii=False, indent=2))
        time.sleep(0.25)
    print(f"\n监听结束，共捕获 {found} 条不同通知窗口内容。")
    return 0


def _cmd_local_command(args: argparse.Namespace, config_path: Path) -> int:
    """在本机直接以主人身份向机器人派发指令（支持 /bot、/send、/at、/status、/jobs）。"""
    cfg = load_config(config_path)
    if args.live:
        cfg.bot.dry_run = False
    if args.no_wait_idle:
        cfg.safety.min_idle_seconds = 0.0

    data_dir = cfg.resolve_path(cfg.bot.data_dir)
    bridge = MacOSBridge(cfg.resolve_path(cfg.listener.bridge_path))
    safety = SafetyGuard(cfg.bot, cfg.safety, data_dir / "state.json")
    archive = ChatArchive(data_dir / "chat_archive.db")
    memory = ConversationMemory(
        data_dir / "memory.json",
        max_entries_per_chat=max(200, cfg.llm.max_context_messages),
        archive=archive,
    )
    llm = LLMClient(cfg.llm)
    scripts = ScriptRunner(cfg.scripts)
    router = MessageRouter(cfg, safety, llm, scripts, memory=memory, archive=archive)
    driver = MacOSWeChatDriver(cfg, bridge, safety)
    dispatcher = SerialDispatcher(cfg, driver, safety, bridge.idle_seconds, memory=memory)

    msg = IncomingMessage(
        chat_name=args.chat,
        sender=cfg.bot.self_name or "主人",
        content=args.message,
        is_self=True,
        source="local",
    )
    actions = router.handle(msg)
    if not actions:
        print("该指令未触发发送动作。")
        return 0

    for act in actions:
        if args.print_only:
            print(f"[目标={act.chat_name} at={act.at_users} at_all={act.at_all}]\n{act.text}")
        else:
            res = dispatcher.process_one(act)
            print(json.dumps({"chat": act.chat_name, "ok": res.ok, "status": res.status, "text": act.text}, ensure_ascii=False, indent=2))
    return 0


def _cmd_say(args: argparse.Namespace, config_path: Path) -> int:
    cfg = load_config(config_path)
    tts = JarvisTTS(cfg.base_dir, edge_voice=args.voice or DEFAULT_EDGE_VOICE)
    out_path = Path(args.out).expanduser().resolve() if args.out else None
    if out_path and args.no_play:
        res = tts.synthesize(args.text, out_path)
    else:
        res = tts.speak(args.text, save_to=out_path, block=True)
    print(
        json.dumps(
            {
                "ok": res.ok,
                "engine": res.engine,
                "audio_path": str(res.audio_path) if res.audio_path else "",
                "detail": res.detail,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if res.ok else 1


def _cmd_ask(args: argparse.Namespace, config_path: Path) -> int:
    cfg = load_config(config_path)
    data_dir = cfg.resolve_path(cfg.bot.data_dir)
    archive = ChatArchive(data_dir / "chat_archive.db")
    memory = ConversationMemory(
        data_dir / "memory.json",
        max_entries_per_chat=max(200, cfg.llm.max_context_messages),
        archive=archive,
    )
    llm = LLMClient(cfg.llm)
    dialog = JarvisDialog(cfg, llm, memory, data_dir / "jarvis_dialog.json")
    reply = dialog.ask(args.question)

    audio_file = ""
    engine = ""
    if args.save_audio or not args.no_speak:
        tts = JarvisTTS(cfg.base_dir, edge_voice=args.voice or DEFAULT_EDGE_VOICE)
        target = Path(args.save_audio).expanduser().resolve() if args.save_audio else None
        if target and args.no_speak:
            res = tts.synthesize(reply, target)
        else:
            res = tts.speak(reply, save_to=target, block=not args.async_speak)
        if res.ok and res.audio_path:
            audio_file = str(res.audio_path)
            engine = res.engine

    if args.json:
        print(
            json.dumps(
                {"ok": True, "reply": reply, "audio_path": audio_file, "engine": engine},
                ensure_ascii=False,
            )
        )
    else:
        print(reply)
    return 0


def _cmd_talk(args: argparse.Namespace, config_path: Path) -> int:
    cfg = load_config(config_path)
    data_dir = cfg.resolve_path(cfg.bot.data_dir)
    archive = ChatArchive(data_dir / "chat_archive.db")
    memory = ConversationMemory(
        data_dir / "memory.json",
        max_entries_per_chat=max(200, cfg.llm.max_context_messages),
        archive=archive,
    )
    llm = LLMClient(cfg.llm)
    dialog = JarvisDialog(cfg, llm, memory, data_dir / "jarvis_dialog.json")
    tts = JarvisTTS(cfg.base_dir, edge_voice=args.voice or DEFAULT_EDGE_VOICE)
    run_interactive_voice_loop(
        dialog,
        tts,
        shengwen_url=args.shengwen_url,
        audio_device=args.mic_device,
    )
    return 0


def _check_tcp_port(host: str, port: int, timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _percentile(values: list[int], pct: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _cmd_stop(config_path: Path) -> int:
    """触发全局硬急停：优先通知 8096，其次向 lock PID 发 SIGUSR1，最后落盘暂停状态。"""
    cfg = load_config(config_path)
    data_dir = cfg.resolve_path(cfg.bot.data_dir)
    safety = SafetyGuard(cfg.bot, cfg.safety, data_dir / "state.json")

    token = cfg.safety.local_api_token.strip() or os.environ.get("WXBOT_LOCAL_API_TOKEN", "").strip()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-WxBot-Token"] = token

    req = urllib.request.Request(
        "http://127.0.0.1:8096/emergency-stop",
        data=b"{}",
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        print(json.dumps({"ok": True, "via": "local_api", **body}, ensure_ascii=False, indent=2))
        return 0
    except Exception:
        pass

    lock_file = data_dir / "wxbot.lock"
    if lock_file.exists() and hasattr(signal, "SIGUSR1"):
        try:
            pid = int(lock_file.read_text(encoding="utf-8").strip().splitlines()[0])
            os.kill(pid, signal.SIGUSR1)
            safety.pause()
            print(json.dumps({"ok": True, "via": "SIGUSR1", "pid": pid, "paused": True}, ensure_ascii=False, indent=2))
            return 0
        except Exception:
            pass

    safety.pause()
    print(json.dumps({"ok": True, "via": "state_file", "paused": True}, ensure_ascii=False, indent=2))
    return 0


def _cmd_doctor(args: argparse.Namespace, config_path: Path) -> int:
    """一键自检：配置、凭据来源、原生桥接、权限、关联端口与可选 LLM 连通性测试。"""
    cfg = load_config(config_path)
    data_dir = cfg.resolve_path(cfg.bot.data_dir)
    bridge_path = cfg.resolve_path(cfg.listener.bridge_path)
    safety = SafetyGuard(cfg.bot, cfg.safety, data_dir / "state.json")
    snap = safety.snapshot()

    checks: list[dict[str, object]] = []

    def _add(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    # 1. 配置与安全策略
    mode_label = "DRY-RUN" if cfg.bot.dry_run else "LIVE"
    _add(
        "config",
        "ok",
        f"模式={mode_label} | 白名单={len(cfg.bot.allowed_chats)}群 | 脱敏={cfg.safety.redact_logs} | 防重窗={cfg.safety.duplicate_send_window_sec}s | 敏感门禁={cfg.safety.block_sensitive_outgoing}",
    )

    # 2. 原生桥接二进制与权限
    if not bridge_path.exists():
        _add("bridge", "fail", f"缺失桥接器: {bridge_path}")
    else:
        bridge = MacOSBridge(bridge_path)
        auth = bridge.check_auth()
        if not auth.get("ok"):
            _add("bridge", "fail", str(auth.get("detail") or "桥接调用失败"))
        else:
            trusted = bool(auth.get("trusted"))
            wechat_running = bool(auth.get("wechat_running", False))
            _add("accessibility", "ok" if trusted else "warn", "已授权辅助功能" if trusted else "未授予辅助功能权限")
            _add("wechat", "ok" if wechat_running else "warn", "WeChat 运行中" if wechat_running else "未检测到 WeChat 进程")

    # 3. API Key 来源检查
    api_key, key_source = cfg.llm.resolve_api_key_with_source()
    if not cfg.llm.enabled:
        _add("llm_key", "warn", "LLM 未启用")
    elif api_key:
        _add("llm_key", "ok", f"来源={key_source} | model={cfg.llm.model}" + (f" | fallback={cfg.llm.fallback_model}" if cfg.llm.fallback_model else ""))
    elif "127.0.0.1" in cfg.llm.base_url or "localhost" in cfg.llm.base_url:
        _add("llm_key", "ok", f"本地端点免 Key | model={cfg.llm.model}")
    else:
        _add("llm_key", "fail", f"未找到 API Key（env={cfg.llm.api_key_env} 或 macOS Keychain）")

    # 4. 本地联动服务端口
    from urllib.parse import urlparse

    chief_port = urlparse(cfg.chief.api_url).port or 8099
    for label, port, required in (
        ("wx_bot_api(8096)", 8096, False),
        (f"agent_tower({chief_port})", chief_port, False),
        ("shengwen_tts(8765)", 8765, False),
    ):
        alive = _check_tcp_port("127.0.0.1", port)
        _add(label, "ok" if alive else ("fail" if required else "warn"), "可达" if alive else "未监听")

    # 5. 运行态与风控配额
    _add(
        "runtime_state",
        "warn" if snap.paused else "ok",
        f"paused={snap.paused} | 接管群={len(snap.active_takeovers)} | 近1分钟={snap.sends_last_minute}/{cfg.safety.max_sends_per_minute} | 今日={snap.sends_today}/{cfg.safety.max_sends_per_day}",
    )

    # 6. 可选真实 ping LLM
    if args.ping and cfg.llm.enabled:
        llm = LLMClient(cfg.llm)
        t0 = time.time()
        ok, content = llm._call_completions(
            [{"role": "user", "content": "请只回复 OK"}],
            model=cfg.llm.model,
            temperature=0.0,
        )
        cost_ms = max(0, int((time.time() - t0) * 1000))
        if ok and content:
            _add("llm_ping", "ok", f"{cost_ms}ms | 返回 {len(content)} 字符: {content[:30]!r}")
        else:
            _add("llm_ping", "fail", f"{cost_ms}ms | {content[:120]}")

    has_fail = any(c["status"] == "fail" for c in checks)
    if args.json:
        print(json.dumps({"ok": not has_fail, "checks": checks}, ensure_ascii=False, indent=2))
    else:
        print("=== wx-bot 健康体检 ===")
        tag_map = {"ok": "[OK]  ", "warn": "[WARN]", "fail": "[FAIL]"}
        for c in checks:
            print(f"{tag_map.get(str(c['status']), '[INFO]')} {c['name']:<20} {c['detail']}")
    return 1 if has_fail else 0


def _cmd_replay(args: argparse.Namespace, config_path: Path) -> int:
    """回放 events.jsonl 中的事件轨迹与分阶段耗时统计（中位数 / p95）。"""
    cfg = load_config(config_path)
    data_dir = cfg.resolve_path(cfg.bot.data_dir)
    ev_log = EventLog(data_dir / "events.jsonl", redact=cfg.safety.redact_logs)
    items = ev_log.recent(limit=args.limit, today_only=bool(args.today), event_type=args.type)
    items = list(reversed(items))

    total_samples: list[int] = []
    send_samples: list[int] = []
    idle_samples: list[int] = []
    for ev in items:
        timings = (ev.get("payload") or {}).get("timings_ms")
        if isinstance(timings, dict):
            if "total_ms" in timings:
                total_samples.append(int(timings["total_ms"]))
            if "send_ms" in timings:
                send_samples.append(int(timings["send_ms"]))
            if "idle_wait_ms" in timings:
                idle_samples.append(int(timings["idle_wait_ms"]))

    summary = {
        "count": len(items),
        "total_ms_p50": _percentile(total_samples, 50),
        "total_ms_p95": _percentile(total_samples, 95),
        "send_ms_p50": _percentile(send_samples, 50),
        "send_ms_p95": _percentile(send_samples, 95),
        "idle_ms_p50": _percentile(idle_samples, 50),
        "idle_ms_p95": _percentile(idle_samples, 95),
    }

    if args.json:
        print(json.dumps({"ok": True, "summary": summary, "items": items}, ensure_ascii=False, indent=2))
        return 0

    if not items:
        print("暂无匹配的事件记录。")
        return 0

    print(f"{'时间':<19} {'类型':<24} {'群聊':<14} {'Q/I/S/Tot(ms)':<18} 摘要")
    print("-" * 105)
    for ev in items:
        tm = (ev.get("payload") or {}).get("timings_ms") or {}
        if isinstance(tm, dict) and tm:
            timing_str = f"{tm.get('queue_wait_ms', '-')}/{tm.get('idle_wait_ms', '-')}/{tm.get('send_ms', '-')}/{tm.get('total_ms', '-')}"
        else:
            timing_str = "-"
        chat = str(ev.get("chat_name") or "-")[:12]
        ev_type = str(ev.get("type") or "")[:22]
        ev_time = str(ev.get("time") or "")
        ev_sum = str(ev.get("summary") or "").replace("\n", " ")[:48]
        print(f"{ev_time:<19} {ev_type:<24} {chat:<14} {timing_str:<18} {ev_sum}")

    if total_samples:
        print("-" * 105)
        print(
            f"耗时统计（{len(total_samples)} 条含 Trace）: "
            f"total p50={summary['total_ms_p50']}ms p95={summary['total_ms_p95']}ms | "
            f"send p50={summary['send_ms_p50']}ms p95={summary['send_ms_p95']}ms | "
            f"idle p50={summary['idle_ms_p50']}ms p95={summary['idle_ms_p95']}ms"
        )
    return 0
    cfg = load_config(config_path)
    data_dir = cfg.resolve_path(cfg.bot.data_dir)
    safety = SafetyGuard(cfg.bot, cfg.safety, data_dir / "state.json")
    if action == "pause":
        safety.pause()
        print("已切换为【全局暂停】，机器人停止一切自动回复与定时发送。")
    elif action == "resume":
        safety.resume()
        safety.clear_human_takeover()
        print("已恢复运行，并清空全部人工接管静默状态。")
    elif action == "status":
        snap = safety.snapshot()
        print(
            json.dumps(
                {
                    "paused": snap.paused,
                    "dry_run": cfg.bot.dry_run,
                    "active_takeovers_sec": snap.active_takeovers,
                    "sends_last_minute": snap.sends_last_minute,
                    "sends_today": snap.sends_today,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    return 0


def _cmd_archive(args: argparse.Namespace, config_path: Path) -> int:
    """永久聊天归档查询、检索、AI 总结、导入与后台窗口即时扫描。"""
    cfg = load_config(config_path)
    data_dir = cfg.resolve_path(cfg.bot.data_dir)
    archive = ChatArchive(data_dir / "chat_archive.db")
    # 触发一次 memory.json 存量自动迁移（若库为空）
    memory = ConversationMemory(
        data_dir / "memory.json",
        max_entries_per_chat=max(200, cfg.llm.max_context_messages),
        archive=archive,
    )
    action = args.archive_action
    try:
        if action == "chats":
            chats = archive.list_chats()
            if args.json:
                print(json.dumps({"ok": True, "chats": chats}, ensure_ascii=False, indent=2))
            else:
                if not chats:
                    print("暂无已归档群聊记录。")
                else:
                    for c in chats:
                        print(
                            f"- {c['chat_name']} | 共 {c['count']} 条 | "
                            f"{c['first_timestamp']} ~ {c['last_timestamp']}"
                        )
            return 0

        if action == "history":
            entries = archive.get_history(
                args.chat,
                since=args.since or None,
                until=args.until or None,
                sender=args.sender or "",
                limit=args.limit,
            )
            if args.json:
                print(
                    json.dumps(
                        {"ok": True, "chat": args.chat, "count": len(entries), "items": [e.to_dict() for e in entries]},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(archive.format_transcript(entries, max_chars=0))
            return 0

        if action == "search":
            entries = archive.search(
                args.q or "",
                chat_name=args.chat or "",
                sender=args.sender or "",
                since=args.since or None,
                until=args.until or None,
                limit=args.limit,
            )
            if args.json:
                print(
                    json.dumps(
                        {"ok": True, "query": args.q, "count": len(entries), "items": [e.to_dict() for e in entries]},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                if not entries:
                    print("未检索到匹配记录。")
                else:
                    for e in reversed(entries):
                        print(f"[{e.timestamp}] ({e.chat_name}) {e.sender}: {e.content}")
            return 0

        if action == "summary":
            llm = LLMClient(cfg.llm)
            res = archive.summarize(
                llm,
                args.chat,
                since=args.since or "today",
                until=args.until or None,
                query=args.query or "",
                limit=args.limit,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(res.get("summary") or res.get("error") or "")
            return 0 if res.get("ok") else 1

        if action == "import":
            if args.file:
                raw_text = Path(args.file).expanduser().read_text(encoding="utf-8")
            else:
                raw_text = sys.stdin.read()
            stats = archive.import_text(args.chat, raw_text, self_name=cfg.bot.self_name)
            print(json.dumps({"ok": True, "chat": args.chat, **stats}, ensure_ascii=False, indent=2))
            return 0

        if action == "scan":
            bridge = MacOSBridge(cfg.resolve_path(cfg.listener.bridge_path))
            safety = SafetyGuard(cfg.bot, cfg.safety, data_dir / "state.json")
            watcher = WindowOCRWatcher(cfg, bridge, archive, memory=memory, safety=safety)
            stats = watcher.poll_once()
            print(json.dumps({"ok": True, "targets": watcher.target_chats(), **stats}, ensure_ascii=False, indent=2))
            return 0
    finally:
        archive.close()
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wxbot",
        description="macOS 个人微信零入侵人机协同自动化助手（V1）",
    )
    parser.add_argument(
        "-c",
        "--config",
        default="config.toml",
        help="配置文件路径（默认 ./config.toml）",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="打印详细调试日志")

    sub = parser.add_subparsers(dest="subcommand", required=True)
    sub.add_parser("init-config", help="从 config.example.toml 初始化 config.toml")
    sub.add_parser("probe", help="探测 macOS 辅助功能权限、WeChat 4.2.0 控件树与通知中心")
    wn = sub.add_parser("watch-notif", help="实时抓取 macOS 通知中心横幅，用于实测微信通知文本结构")
    wn.add_argument("--seconds", type=int, default=20, help="持续监听秒数（默认 20 秒）")
    sub.add_parser("run", help="启动微信机器人主循环（消息监听 + 定时群发）")
    sub.add_parser("pause", help="全局暂停正在运行的机器人（由主人接管）")
    sub.add_parser("resume", help="恢复机器人运行")
    sub.add_parser("stop", help="全局硬急停（暂停 + 取消重试 Timer + 清空队列）")
    sub.add_parser("status", help="查看机器人运行状态、接管群与发送配额")

    dr = sub.add_parser("doctor", help="一键健康体检（权限、桥接、端口、凭据来源与可选 LLM ping）")
    dr.add_argument("--ping", action="store_true", help="真实发送一次极简 LLM 请求验证连通性")
    dr.add_argument("--json", action="store_true", help="以 JSON 格式输出体检结果")

    rp = sub.add_parser("replay", help="回放 events.jsonl 事件轨迹与分阶段耗时（p50 / p95）")
    rp.add_argument("--limit", type=int, default=20, help="回放最近 N 条事件（默认 20）")
    rp.add_argument("--type", default="", help="按事件类型前缀过滤（例如 wx. 或 safety.）")
    rp.add_argument("--today", action="store_true", help="仅查看今日事件")
    rp.add_argument("--json", action="store_true", help="以 JSON 格式输出回放数据")

    ar = sub.add_parser("archive", help="永久聊天归档查询、检索、AI 总结、导入与后台无焦点窗口扫描")
    ar_sub = ar.add_subparsers(dest="archive_action", required=True)

    ar_chats = ar_sub.add_parser("chats", help="列出已归档群聊与消息数统计")
    ar_chats.add_argument("--json", action="store_true", help="JSON 格式输出")

    ar_hist = ar_sub.add_parser("history", help="按时间范围拉取某群完整聊天记录")
    ar_hist.add_argument("--chat", required=True, help="群名")
    ar_hist.add_argument("--since", default="today", help="开始时间（today/yesterday/24h/7d/YYYY-MM-DD）")
    ar_hist.add_argument("--until", default="", help="结束时间（可选）")
    ar_hist.add_argument("--sender", default="", help="按发言人过滤（可选）")
    ar_hist.add_argument("--limit", type=int, default=200, help="最多条数（默认 200）")
    ar_hist.add_argument("--json", action="store_true", help="JSON 格式输出")

    ar_search = ar_sub.add_parser("search", help="全文检索已归档聊天记录")
    ar_search.add_argument("--q", default="", help="检索关键词（空格分隔多词 AND）")
    ar_search.add_argument("--chat", default="", help="限定群名（留空搜全部群）")
    ar_search.add_argument("--sender", default="", help="按发言人过滤（可选）")
    ar_search.add_argument("--since", default="", help="开始时间（可选）")
    ar_search.add_argument("--until", default="", help="结束时间（可选）")
    ar_search.add_argument("--limit", type=int, default=50, help="最多条数（默认 50）")
    ar_search.add_argument("--json", action="store_true", help="JSON 格式输出")

    ar_sum = ar_sub.add_parser("summary", help="调用大模型对某群指定时段归档记录生成结构化总结")
    ar_sum.add_argument("--chat", required=True, help="群名")
    ar_sum.add_argument("--since", default="today", help="开始时间（默认 today，支持 24h/7d/YYYY-MM-DD）")
    ar_sum.add_argument("--until", default="", help="结束时间（可选）")
    ar_sum.add_argument("--query", default="", help="可选聚焦问题/主题")
    ar_sum.add_argument("--limit", type=int, default=300, help="最多纳入总结的消息条数")
    ar_sum.add_argument("--json", action="store_true", help="JSON 格式输出")

    ar_imp = ar_sub.add_parser("import", help="将手动复制或合并转发的历史聊天文本导入归档库")
    ar_imp.add_argument("--chat", required=True, help="目标群名")
    ar_imp.add_argument("--file", default="", help="文本文件路径（省略则从标准输入读取）")

    ar_sub.add_parser("scan", help="立即执行一次后台无焦点微信窗口 OCR 扫描并归档")

    ts = sub.add_parser("test-send", help="单次安全测试发送（默认演练模式，加 --live 真实发送）")
    ts.add_argument("--chat", required=True, help="目标会话名（推荐先用 文件传输助手 测试）")
    ts.add_argument("--text", default="", help="消息正文内容")
    ts.add_argument("--at", action="append", help="需要 @ 的群成员昵称，可多次传入")
    ts.add_argument("--at-all", action="store_true", help="是否 @所有人（需主号为群主或管理员）")
    ts.add_argument("--live", action="store_true", help="忽略配置中的 dry_run，真实操作微信发送")
    ts.add_argument("--no-wait-idle", action="store_true", help="跳过空闲等待直接执行（仅用于手动测试）")
    ts.add_argument("--raw", action="store_true", help="不附加配置中的 reply_prefix")

    cm = sub.add_parser("cmd", help="以主人身份直接下达指令（支持 AI 问答、跑脚本、/send、/at）")
    cm.add_argument("message", help="指令内容，例如 '/bot run disk' 或 '/at 测试小群 | all | 三点开会'")
    cm.add_argument("--chat", default="文件传输助手", help="默认回报会话名（默认 文件传输助手）")
    cm.add_argument("--live", action="store_true", help="真实发送到微信（否则遵循配置 dry_run）")
    cm.add_argument("--no-wait-idle", action="store_true", help="跳过空闲等待直接执行")
    cm.add_argument("--print-only", action="store_true", help="仅在终端打印执行结果，不发送到微信")

    sp = sub.add_parser("say", help="让贾维斯开口朗读一段话（优先 edge-tts 磁性男声，离线自动降级原生 say）")
    sp.add_argument("text", help="要朗读的内容")
    sp.add_argument("--voice", default=DEFAULT_EDGE_VOICE, help=f"edge-tts 音色（默认 {DEFAULT_EDGE_VOICE}）")
    sp.add_argument("--out", default="", help="可选：保存合成音频到指定 mp3 路径")
    sp.add_argument("--no-play", action="store_true", help="仅合成音频文件，不在本机扬声器播放")

    ak = sub.add_parser("ask", help="与贾维斯进行多轮自由对话并开口读出回答（自动感知微信群记忆）")
    ak.add_argument("question", help="你想问贾维斯的话")
    ak.add_argument("--voice", default=DEFAULT_EDGE_VOICE, help=f"edge-tts 音色（默认 {DEFAULT_EDGE_VOICE}）")
    ak.add_argument("--save-audio", default="", help="可选：保存回答语音到指定 mp3 路径")
    ak.add_argument("--no-speak", action="store_true", help="不在 Mac 扬声器播放（配合 --save-audio 可仅合成）")
    ak.add_argument("--async-speak", action="store_true", help="后台异步播放语音")
    ak.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")

    tk = sub.add_parser("talk", help="Mac 本地免提语音多轮对话（录音 → 本地声文识别 → DeepSeek → 贾维斯开口回答）")
    tk.add_argument("--voice", default=DEFAULT_EDGE_VOICE, help=f"edge-tts 音色（默认 {DEFAULT_EDGE_VOICE}）")
    tk.add_argument("--shengwen-url", default="http://127.0.0.1:8765", help="本机声文服务地址")
    tk.add_argument("--mic-device", default=":0", help="ffmpeg avfoundation 麦克风设备号（默认 :0）")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)

    config_path = Path(args.config).expanduser().resolve()
    cmd = args.subcommand

    if cmd == "init-config":
        return _cmd_init_config(config_path)

    # 若未创建 config.toml，回退提醒用户先 init-config
    if not config_path.exists():
        example = config_path.parent / "config.example.toml"
        if cmd in ("probe", "watch-notif") and example.exists():
            config_path = example
        else:
            print(
                f"未找到配置文件 {config_path}。请先运行：PYTHONPATH=src python3 -m wx_bot init-config",
                file=sys.stderr,
            )
            return 1

    if cmd == "probe":
        return _cmd_probe(config_path)
    if cmd == "watch-notif":
        return _cmd_watch_notif(args, config_path)
    if cmd == "test-send":
        return _cmd_test_send(args, config_path)
    if cmd == "cmd":
        return _cmd_local_command(args, config_path)
    if cmd == "say":
        return _cmd_say(args, config_path)
    if cmd == "ask":
        return _cmd_ask(args, config_path)
    if cmd == "talk":
        return _cmd_talk(args, config_path)
    if cmd == "stop":
        return _cmd_stop(config_path)
    if cmd == "doctor":
        return _cmd_doctor(args, config_path)
    if cmd == "replay":
        return _cmd_replay(args, config_path)
    if cmd == "archive":
        return _cmd_archive(args, config_path)
    if cmd in ("pause", "resume", "status"):
        return _cmd_control(cmd, config_path)
    if cmd == "run":
        cfg = load_config(config_path)
        app = WeChatBotApp(cfg)
        app.run_forever()
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
