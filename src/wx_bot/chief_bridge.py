"""wx_bot 侧控制塔双向桥接客户端：上报个人微信群工单 + 本地熔断保护 + 直控控制塔（默认 8099）。"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit
import json
import logging
import threading
import time
import urllib.request
import uuid

from wx_bot.config import ChiefConfig
from wx_bot.event_log import EventLog

logger = logging.getLogger(__name__)

# 连续上报控制塔失败达到阈值后进入退避熔断，防止控制塔不可达时拖慢微信主链路
_BREAKER_FAIL_THRESHOLD = 3
_BREAKER_COOLDOWN_SEC = 120.0


class ChiefOfStaffBridge:
    """将个人微信群来活事件安全投递给本机控制塔 (默认 8099)，并支持微信端反向查询与审批工单。"""

    def __init__(self, cfg: ChiefConfig, event_log: EventLog | None = None) -> None:
        self._cfg = cfg
        self._event_log = event_log
        self._lock = threading.Lock()
        self._last_escalated_at: dict[str, float] = {}
        self._consecutive_failures: int = 0
        self._breaker_open_until: float = 0.0
        self._last_error: str = ""

    @property
    def enabled(self) -> bool:
        return self._cfg.enabled and bool(self._cfg.api_url.strip())

    @property
    def base_url(self) -> str:
        """从 api_url（如 http://127.0.0.1:8099/api/wx_event）自动推导控制塔根地址。"""
        u = urlsplit(self._cfg.api_url.strip())
        if u.scheme and u.netloc:
            return f"{u.scheme}://{u.netloc}"
        return "http://127.0.0.1:8099"

    def breaker_snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            open_rem = max(0, int(self._breaker_open_until - now))
            return {
                "state": "open" if open_rem > 0 else "closed",
                "consecutive_failures": self._consecutive_failures,
                "cooldown_remaining_sec": open_rem,
                "last_error": self._last_error,
            }

    def reset_local_breaker(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._breaker_open_until = 0.0
            self._last_error = ""

    def _http_json(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[bool, dict[str, Any], str]:
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"User-Agent": "wx-bot/0.3"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self._cfg.timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            if not isinstance(parsed, dict):
                parsed = {"ok": True, "data": parsed}
            return True, parsed, ""
        except Exception as exc:
            return False, {}, str(exc)

    def escalate(
        self,
        *,
        chat_name: str,
        sender: str,
        content: str,
        summary: str,
        transcript: str,
        project_hint: str = "",
        mode: str = "investigate",
        cooldown_sec: int = 300,
    ) -> tuple[bool, str]:
        """自动上报微信群工单给幕僚长（带同群冷却 + 连续失败本地熔断防雪崩）。"""
        if not self.enabled:
            return False, "幕僚长联动未启用"

        now = time.time()
        with self._lock:
            if self._breaker_open_until > now:
                rem = int(self._breaker_open_until - now)
                logger.warning("幕僚长上报链路处于本地熔断冷却中（剩余 %ds），跳过上报 [%s]。", rem, chat_name)
                return False, f"上报链路熔断冷却中({rem}s)"
            last_ts = self._last_escalated_at.get(chat_name, 0.0)
            if cooldown_sec > 0 and (now - last_ts) < cooldown_sec:
                rem = int(cooldown_sec - (now - last_ts))
                logger.info("会话 [%s] 幕僚长上报冷却中（剩余 %ds），跳过重复触发。", chat_name, rem)
                return False, f"冷却中({rem}s)"
            self._last_escalated_at[chat_name] = now

        event_id = f"WX-{time.strftime('%m%d%H%M%S')}-{uuid.uuid4().hex[:4]}"
        payload = {
            "event_id": event_id,
            "source": "wx_bot",
            "chat_name": chat_name,
            "sender": sender,
            "content": content,
            "summary": summary or content[:120],
            "transcript": transcript,
            "project_hint": project_hint,
            "mode": mode,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        ok_http, data, err = self._http_json("POST", self._cfg.api_url, payload)
        if ok_http:
            with self._lock:
                self._consecutive_failures = 0
                self._breaker_open_until = 0.0
                self._last_error = ""
            ok = bool(data.get("ok", True))
            msg = str(data.get("message") or data.get("action") or "已转交幕僚长")
            logger.info("已自动将微信群 [%s] 来活上报幕僚长(%s): %s", chat_name, event_id, msg)
            if self._event_log is not None:
                self._event_log.append(
                    "chief.escalated",
                    chat_name=chat_name,
                    sender=sender,
                    summary=f"[{mode}] {summary or content[:100]} -> {msg}",
                    payload={"event_id": event_id, "ok": ok, "project_hint": project_hint},
                )
            return ok, msg

        logger.warning("上报幕僚长失败 (%s): %s", self._cfg.api_url, err)
        tripped_now = False
        with self._lock:
            self._last_escalated_at.pop(chat_name, None)
            self._consecutive_failures += 1
            self._last_error = err[:160]
            if self._consecutive_failures >= _BREAKER_FAIL_THRESHOLD:
                self._breaker_open_until = time.time() + _BREAKER_COOLDOWN_SEC
                tripped_now = True
        if self._event_log is not None:
            self._event_log.append(
                "chief.escalate_failed",
                chat_name=chat_name,
                sender=sender,
                summary=f"上报失败({self._consecutive_failures}次){' [触发熔断]' if tripped_now else ''}: {err[:120]}",
                payload={"event_id": event_id, "tripped": tripped_now},
            )
        return False, err

    # ------------------------------------------------------------------
    # 反向直控控制塔（查工单 / 审批 / 查或复位熔断器）
    # ------------------------------------------------------------------

    def get_hub_summary(self) -> tuple[bool, str]:
        """拉取幕僚长多 Agent 控制塔的工单、演员表与熔断状态，格式化为适合微信阅读的摘要。"""
        if not self.enabled:
            return False, "幕僚长联动未启用。"
        ok_t, t_data, err_t = self._http_json("GET", "/api/jarvis/tickets?status=all")
        if not ok_t:
            return False, f"无法连接幕僚长控制塔 ({self.base_url})：{err_t}"

        ok_a, a_data, _ = self._http_json("GET", "/api/jarvis/agents")
        items = list(t_data.get("items") or [])
        breakers = dict(t_data.get("breakers") or {})
        pending_cnt = int(t_data.get("pending_count") or 0)
        running_cnt = int(t_data.get("running_count") or 0)
        tripped_cnt = int(t_data.get("tripped_count") or 0)

        lines = [
            f"控制塔总览：待审批 {pending_cnt} | 执行中 {running_cnt} | 熔断冻结 {tripped_cnt}",
        ]
        if ok_a:
            avail_agents = [
                f"{a['id']}{'(熔断)' if a.get('breaker_state') == 'open' else ''}"
                for a in (a_data.get("items") or [])
                if a.get("available")
            ]
            if avail_agents:
                lines.append("演员表：" + " / ".join(avail_agents))

        open_brks = [
            f"{k}(剩{v.get('cooldown_remaining_sec', 0)}s)"
            for k, v in breakers.items()
            if isinstance(v, dict) and v.get("state") == "open"
        ]
        if open_brks:
            lines.append("熔断冷却中：" + "、".join(open_brks))

        waiting = [x for x in items if x.get("status") == "awaiting_approval"]
        if waiting:
            lines.append("待拍板工单：")
            for t in waiting[:4]:
                lines.append(
                    f"• {t.get('id')} ({t.get('project_name')}/{t.get('agent')}): "
                    f"{str(t.get('approval_prompt') or t.get('title'))[:70]}"
                )
            lines.append("回复 /approve [工单号] 批准，或 /reject [工单号] 拒绝。")
        elif items:
            lines.append("近期工单：")
            for t in items[:3]:
                lines.append(
                    f"• {t.get('id')} [{t.get('status')}] {t.get('project_name')}/{t.get('agent')}: "
                    f"{str(t.get('result_summary') or t.get('title'))[:65]}"
                )
        else:
            lines.append("暂无近期工单。")
        return True, "\n".join(lines)

    def respond_hub_ticket(
        self,
        *,
        decision: str,
        ticket_id: str = "",
        feedback: str = "",
        new_agent: str = "",
    ) -> tuple[bool, str]:
        """从微信端直接批准、拒绝、重试或回滚控制塔工单。"""
        if not self.enabled:
            return False, "幕僚长联动未启用。"
        ok_http, data, err = self._http_json(
            "POST",
            "/api/jarvis/tickets/action",
            {
                "ticket_id": ticket_id,
                "decision": decision,
                "feedback": feedback,
                "new_agent": new_agent,
            },
        )
        if not ok_http:
            return False, f"操作控制塔失败：{err}"
        ok = bool(data.get("ok", False))
        msg = str(data.get("message") or ("操作成功" if ok else "操作失败"))
        if self._event_log is not None:
            self._event_log.append(
                f"chief.ticket_{decision}",
                summary=f"微信端操作工单 {ticket_id or '(最新)'}: {msg[:120]}",
                payload={"ticket_id": ticket_id, "decision": decision, "ok": ok},
            )
        return ok, msg

    def get_or_reset_breakers(self, *, reset: bool = False, agent: str = "") -> tuple[bool, str]:
        """查询或一键复位幕僚长 Agent 熔断器（同时可复位本地上报熔断器）。"""
        if not self.enabled:
            return False, "幕僚长联动未启用。"
        if reset:
            self.reset_local_breaker()
            ok_http, data, err = self._http_json("POST", "/api/jarvis/breakers/reset", {"agent": agent})
            if not ok_http:
                return False, f"本地上报熔断已复位，但连接控制塔 ({self.base_url}) 失败：{err}"
            msg = str(data.get("message") or "已复位控制塔熔断器。")
            if self._event_log is not None:
                self._event_log.append("chief.breaker_reset", summary=msg)
            return True, msg

        ok_http, data, err = self._http_json("GET", "/api/jarvis/breakers")
        local_brk = self.breaker_snapshot()
        if not ok_http:
            return False, f"本地上报熔断：{local_brk['state']}；连接控制塔 ({self.base_url}) 失败：{err}"
        breakers = dict(data.get("breakers") or {})
        lines = [f"微信上报链路熔断：{local_brk['state']} (连续失败 {local_brk['consecutive_failures']} 次)"]
        if not breakers:
            lines.append("控制塔 Agent 熔断器：全部健康 (CLOSED)")
        else:
            for aid, info in breakers.items():
                st = info.get("state", "closed")
                extra = f" 冷却剩 {info.get('cooldown_remaining_sec', 0)}s" if st == "open" else ""
                lines.append(f"• {aid}: {st}{extra} (连败 {info.get('consecutive_failures', 0)})")
        lines.append("发送 /breakers reset 可一键复位全部熔断器。")
        return True, "\n".join(lines)
