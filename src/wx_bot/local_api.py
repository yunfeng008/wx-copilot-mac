"""wx_bot 内部轻量 HTTP 协作接口（仅监听 127.0.0.1:8096）。

用途：
让跑在 launchd 下的幕僚长体系无需触碰 ~/Documents（彻底规避 macOS TCC 权限拦截），
也无需独立申请辅助功能权限，直接通过本机回环端口委托 WxBot.app 完成：
- 查询状态与白名单群
- 读取群聊静默旁听记忆
- 暂停 / 恢复贾维斯
- 投递拟人化发送 / @人动作到 WxBot.app 自身的串行发送队列
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse
import hmac
import json
import logging
import os
import threading

from wx_bot.brain.archive import ChatArchive
from wx_bot.brain.llm import LLMClient
from wx_bot.brain.memory import ConversationMemory
from wx_bot.chief_bridge import ChiefOfStaffBridge
from wx_bot.config import AppConfig
from wx_bot.config_store import read_config_for_ui, save_config_from_ui
from wx_bot.dispatcher import SerialDispatcher
from wx_bot.event_log import EventLog
from wx_bot.models import OutgoingAction
from wx_bot.safety import SafetyGuard

logger = logging.getLogger(__name__)

DEFAULT_LOCAL_API_PORT = 8096


class LocalControlServer:
    """挂在 WxBot.app 引擎内部的轻量本地控制服务。"""

    def __init__(
        self,
        cfg: AppConfig,
        safety: SafetyGuard,
        memory: ConversationMemory,
        dispatcher: SerialDispatcher,
        port: int = DEFAULT_LOCAL_API_PORT,
        event_log: EventLog | None = None,
        chief: ChiefOfStaffBridge | None = None,
        on_reload: Callable[[AppConfig], None] | None = None,
        archive: ChatArchive | None = None,
        llm: LLMClient | None = None,
    ) -> None:
        self._cfg = cfg
        self._safety = safety
        self._memory = memory
        self._dispatcher = dispatcher
        self._port = port
        self._event_log = event_log
        self._chief = chief
        self._on_reload = on_reload
        self._archive = archive or memory.archive
        self._llm = llm
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def update_config(self, new_cfg: AppConfig) -> None:
        """热重载后刷新本地控制接口持有的配置引用。"""
        self._cfg = new_cfg

    def _resolve_config_path(self) -> Path:
        if self._cfg.config_path is not None:
            return self._cfg.config_path
        return (self._cfg.base_dir / "config.toml").resolve()

    def _dispatch_sync_send(self, action: OutgoingAction, *, timeout_sec: float) -> dict[str, Any]:
        """同步提交发送动作并等待真实回查结果，返回统一结构化回执。"""
        res = self._dispatcher.submit_and_wait(action, timeout=timeout_sec)
        payload: dict[str, Any] = {
            "ok": res.ok,
            "queued": False,
            "verified": bool(res.ok and res.status == "sent"),
            "status": res.status,
            "detail": res.detail,
            "chat_name": action.chat_name,
        }
        if not res.ok:
            payload["error"] = res.detail or f"发送失败 ({res.status})"
        return payload

    def start(self) -> None:
        outer = self
        safety = self._safety
        memory = self._memory
        dispatcher = self._dispatcher
        event_log = self._event_log
        chief = self._chief
        archive = self._archive
        llm = self._llm
        web_ui_path = Path(__file__).resolve().parent / "web_ui.html"

        class Handler(BaseHTTPRequestHandler):
            def _json(self, obj: dict[str, Any], code: int = 200) -> None:
                data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _html(self, content: bytes, code: int = 200) -> None:
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def _check_auth(self) -> bool:
                expected = (
                    str(getattr(outer._cfg.safety, "local_api_token", "") or "").strip()
                    or os.environ.get("WXBOT_LOCAL_API_TOKEN", "").strip()
                )
                if not expected:
                    return True
                supplied = (self.headers.get("X-WxBot-Token") or "").strip()
                if not supplied:
                    auth_hdr = (self.headers.get("Authorization") or "").strip()
                    if auth_hdr.lower().startswith("bearer "):
                        supplied = auth_hdr[7:].strip()
                return hmac.compare_digest(supplied, expected)

            def do_GET(self) -> None:
                cfg = outer._cfg
                u = urlparse(self.path)
                if u.path in ("/", "/ui", "/index.html"):
                    if web_ui_path.is_file():
                        self._html(web_ui_path.read_bytes())
                    else:
                        self._json({"ok": False, "error": "web_ui.html 缺失"}, code=404)
                    return

                if not self._check_auth():
                    self._json({"ok": False, "error": "unauthorized"}, code=401)
                    return

                if u.path == "/config":
                    try:
                        data = read_config_for_ui(outer._resolve_config_path())
                        self._json({"ok": True, "config": data})
                    except Exception as exc:
                        self._json({"ok": False, "error": str(exc)}, code=500)
                    return

                if u.path == "/status":
                    snap = safety.snapshot()
                    self._json(
                        {
                            "ok": True,
                            "installed": True,
                            "running": True,
                            "dry_run": cfg.bot.dry_run,
                            "paused": snap.paused,
                            "takeovers": len(snap.active_takeovers),
                            "active_takeovers_sec": snap.active_takeovers,
                            "sends_last_minute": snap.sends_last_minute,
                            "sends_today": snap.sends_today,
                            "allowed_chats": list(cfg.bot.allowed_chats),
                            "archive_enabled": archive is not None,
                            "window_ocr_enabled": bool(cfg.listener.enable_window_ocr),
                            "chief_breaker": chief.breaker_snapshot() if chief is not None else {"state": "disabled"},
                        }
                    )
                    return

                if u.path == "/archive/chats":
                    if archive is None:
                        self._json({"ok": False, "error": "永久归档模块未启用"}, code=503)
                        return
                    self._json({"ok": True, "chats": archive.list_chats()})
                    return

                if u.path == "/archive/history":
                    if archive is None:
                        self._json({"ok": False, "error": "永久归档模块未启用"}, code=503)
                        return
                    qs = parse_qs(u.query)
                    chat = (qs.get("chat") or [""])[0].strip()
                    since = (qs.get("since") or [""])[0].strip() or None
                    until = (qs.get("until") or [""])[0].strip() or None
                    sender = (qs.get("sender") or [""])[0].strip()
                    try:
                        limit = int((qs.get("limit") or ["200"])[0] or 200)
                    except ValueError:
                        limit = 200
                    if not chat:
                        self._json({"ok": False, "error": "缺少 chat 参数"}, code=400)
                        return
                    entries = archive.get_history(chat, since=since, until=until, sender=sender, limit=limit)
                    self._json(
                        {
                            "ok": True,
                            "chat": chat,
                            "count": len(entries),
                            "items": [e.to_dict() for e in entries],
                        }
                    )
                    return

                if u.path == "/archive/search":
                    if archive is None:
                        self._json({"ok": False, "error": "永久归档模块未启用"}, code=503)
                        return
                    qs = parse_qs(u.query)
                    query_str = (qs.get("q") or qs.get("query") or [""])[0].strip()
                    chat = (qs.get("chat") or [""])[0].strip()
                    sender = (qs.get("sender") or [""])[0].strip()
                    since = (qs.get("since") or [""])[0].strip() or None
                    until = (qs.get("until") or [""])[0].strip() or None
                    try:
                        limit = int((qs.get("limit") or ["100"])[0] or 100)
                    except ValueError:
                        limit = 100
                    entries = archive.search(
                        query_str,
                        chat_name=chat,
                        sender=sender,
                        since=since,
                        until=until,
                        limit=limit,
                    )
                    self._json(
                        {
                            "ok": True,
                            "query": query_str,
                            "chat": chat,
                            "count": len(entries),
                            "items": [e.to_dict() for e in entries],
                        }
                    )
                    return

                if u.path == "/events":
                    qs = parse_qs(u.query)
                    limit = int((qs.get("limit") or ["50"])[0] or 50)
                    today_only = (qs.get("today") or ["0"])[0] in ("1", "true", "yes")
                    ev_type = (qs.get("type") or [""])[0].strip()
                    items = event_log.recent(limit=limit, today_only=today_only, event_type=ev_type) if event_log is not None else []
                    self._json({"ok": True, "items": items})
                    return

                if u.path == "/memory":
                    qs = parse_qs(u.query)
                    chat = (qs.get("chat") or [""])[0].strip()
                    limit = int((qs.get("limit") or ["120"])[0])
                    sender = (qs.get("sender") or [""])[0].strip()
                    entries = memory.get_recent(chat, limit=limit) if chat else []
                    if sender:
                        filtered = [e for e in entries if sender in e.sender]
                        entries = filtered
                    items = [
                        {
                            "timestamp": e.timestamp,
                            "sender": e.sender,
                            "content": e.content,
                            "is_self": e.is_self,
                            "is_bot": e.is_bot,
                            "is_at_me": e.is_at_me,
                        }
                        for e in entries
                    ]
                    self._json({"ok": True, "chat": chat, "items": items})
                    return

                self._json({"ok": False, "error": "not found"}, code=404)

            def do_POST(self) -> None:
                cfg = outer._cfg
                u = urlparse(self.path)
                if not self._check_auth():
                    self._json({"ok": False, "error": "unauthorized"}, code=401)
                    return
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n).decode("utf-8", "replace") if n > 0 else "{}"
                try:
                    body = json.loads(raw) if raw.strip() else {}
                except Exception:
                    body = {}

                if u.path == "/config":
                    ok, msg, new_cfg = save_config_from_ui(outer._resolve_config_path(), body)
                    if not ok or new_cfg is None:
                        self._json({"ok": False, "error": msg}, code=400)
                        return
                    if outer._on_reload is not None:
                        try:
                            outer._on_reload(new_cfg)
                        except Exception as exc:
                            logger.exception("热重载配置失败: %s", exc)
                            self._json({"ok": False, "error": f"已保存但热重载异常：{exc}"}, code=500)
                            return
                    else:
                        outer.update_config(new_cfg)
                    refreshed = read_config_for_ui(outer._resolve_config_path())
                    self._json({"ok": True, "message": msg, "config": refreshed})
                    return

                if u.path == "/schedule/test":
                    chat_name = str(body.get("chat_name", "")).strip()
                    text = str(body.get("text", "")).strip()
                    at_users = [str(x).strip() for x in (body.get("at_users") or []) if str(x).strip()]
                    at_all = bool(body.get("at_all", False))
                    if not chat_name:
                        self._json({"ok": False, "error": "缺少目标群聊名称"}, code=400)
                        return
                    action = OutgoingAction(
                        chat_name=chat_name,
                        text=text,
                        at_users=at_users,
                        at_all=at_all,
                        priority=5,
                        is_schedule=True,
                        reason="配置台手动试发定时任务",
                        skip_prefix=False,
                        max_wait_for_idle_sec=min(cfg.safety.max_wait_for_idle_seconds, 8.0),
                    )
                    # 同步等待真实发送与聊天记录回查结果，杜绝“入队即假成功”
                    self._json(outer._dispatch_sync_send(action, timeout_sec=15.0))
                    return

                if u.path == "/pause":
                    safety.pause()
                    self._json({"ok": True, "paused": True})
                    return

                if u.path == "/emergency-stop":
                    stats = dispatcher.emergency_stop(reason="local_api")
                    self._json({"ok": True, "paused": True, **stats})
                    return

                if u.path == "/resume":
                    safety.resume()
                    safety.clear_human_takeover()
                    self._json({"ok": True, "paused": False})
                    return

                if u.path == "/archive/summarize":
                    if archive is None:
                        self._json({"ok": False, "error": "永久归档模块未启用"}, code=503)
                        return
                    chat_name = str(body.get("chat") or body.get("chat_name") or "").strip()
                    since = body.get("since", "today")
                    until = body.get("until") or None
                    query_str = str(body.get("query") or "").strip()
                    try:
                        limit = int(body.get("limit", 300))
                    except (TypeError, ValueError):
                        limit = 300
                    if not chat_name:
                        self._json({"ok": False, "error": "缺少 chat 参数"}, code=400)
                        return
                    result = archive.summarize(
                        llm,
                        chat_name,
                        since=since,
                        until=until,
                        query=query_str,
                        limit=limit,
                    )
                    self._json(result, code=200 if result.get("ok") else 400)
                    return

                if u.path == "/archive/import":
                    if archive is None:
                        self._json({"ok": False, "error": "永久归档模块未启用"}, code=503)
                        return
                    chat_name = str(body.get("chat") or body.get("chat_name") or "").strip()
                    raw_text = str(body.get("text") or "")
                    if not chat_name or not raw_text.strip():
                        self._json({"ok": False, "error": "缺少 chat 或 text 参数"}, code=400)
                        return
                    stats = archive.import_text(chat_name, raw_text, self_name=cfg.bot.self_name)
                    self._json({"ok": True, "chat": chat_name, **stats})
                    return

                if u.path == "/send":
                    chat_name = str(body.get("chat_name", "")).strip()
                    text = str(body.get("text", "")).strip()
                    at_users = [str(x).strip() for x in (body.get("at_users") or []) if str(x).strip()]
                    at_all = bool(body.get("at_all", False))
                    skip_prefix = bool(body.get("skip_prefix", True))
                    try:
                        raw_timeout = float(body.get("timeout_sec", 14.0))
                    except (TypeError, ValueError):
                        raw_timeout = 14.0
                    # 默认 14.0s，为息屏唤醒 + 拟人化切群 + 发送前后 OCR 聊天记录回查留足窗口，避免假超时
                    wait_timeout = max(2.0, min(60.0, raw_timeout))
                    if not chat_name:
                        self._json({"ok": False, "error": "缺少 chat_name"}, code=400)
                        return
                    if cfg.bot.allowed_chats and chat_name not in cfg.bot.allowed_chats:
                        self._json({"ok": False, "error": f"会话 {chat_name} 不在白名单内"}, code=403)
                        return
                    action = OutgoingAction(
                        chat_name=chat_name,
                        text=text,
                        at_users=at_users,
                        at_all=at_all,
                        priority=3,
                        reason="幕僚长遥控发送",
                        skip_prefix=skip_prefix,
                        max_wait_for_idle_sec=min(cfg.safety.max_wait_for_idle_seconds, max(1.0, wait_timeout - 6.0)),
                    )
                    # 同步等待串行发送与聊天记录回查确认，只有真实发出才返回 ok=True
                    self._json(outer._dispatch_sync_send(action, timeout_sec=wait_timeout))
                    return

                self._json({"ok": False, "error": "not found"}, code=404)

            def log_message(self, *args: object) -> None:
                pass

        try:
            class _QuietHTTPServer(ThreadingHTTPServer):
                def handle_error(self, request: object, client_address: object) -> None:
                    # 忽略本地端口探测/客户端提前断开产生的 BrokenPipeError，避免日志刷屏
                    pass

            self._server = _QuietHTTPServer(("127.0.0.1", self._port), Handler)
            self._thread = threading.Thread(
                target=self._server.serve_forever,
                name="wx-local-api",
                daemon=True,
            )
            self._thread.start()
            logger.info("本地协作接口已启动: http://127.0.0.1:%d", self._port)
        except OSError as exc:
            logger.warning("本地协作接口启动失败（端口 %d 可能被占用）: %s", self._port, exc)

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
