"""Python 与 macOS 原生 Swift 桥接器 (wx-macos-bridge) 的交互封装。"""

from __future__ import annotations

from pathlib import Path
from typing import Any
import json
import subprocess


class BridgeError(RuntimeError):
    """原生桥接器调用失败。"""


class MacOSBridge:
    """封装对编译后 bin/wx-macos-bridge 的 JSON 协议调用。"""

    def __init__(self, binary_path: Path) -> None:
        self.binary_path = binary_path

    def ensure_exists(self) -> None:
        if not self.binary_path.exists():
            raise BridgeError(
                f"未找到原生桥接二进制文件: {self.binary_path}。"
                "请先执行编译命令生成 bin/wx-macos-bridge。"
            )

    def _run(self, subcommand: str, payload: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
        self.ensure_exists()
        stdin_text = json.dumps(payload, ensure_ascii=False) if payload is not None else None
        try:
            proc = subprocess.run(
                [str(self.binary_path), subcommand],
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return {"ok": False, "status": "error", "detail": f"桥接命令超时 ({subcommand}): {exc}"}
        except OSError as exc:
            return {"ok": False, "status": "error", "detail": f"无法执行桥接二进制: {exc}"}

        stdout = (proc.stdout or "").strip()
        if not stdout:
            stderr = (proc.stderr or "").strip()
            return {"ok": False, "status": "error", "detail": stderr or f"桥接无输出 (code={proc.returncode})"}

        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            return {"ok": False, "status": "error", "detail": f"桥接返回非 JSON: {stdout[:200]}"}

    def check_auth(self) -> dict[str, Any]:
        return self._run("check-auth", timeout=5.0)

    def idle_seconds(self) -> float:
        res = self._run("idle", timeout=3.0)
        if not res.get("ok"):
            return 0.0
        try:
            return float(res.get("idle_seconds", 0.0))
        except (TypeError, ValueError):
            return 0.0

    def probe(self) -> dict[str, Any]:
        return self._run("probe", timeout=15.0)

    def read_wechat_ax(self) -> dict[str, Any]:
        return self._run("read-wechat-ax", timeout=8.0)

    def read_notifications(self) -> dict[str, Any]:
        return self._run("read-notifications", timeout=5.0)

    def read_chat_history(self) -> dict[str, Any]:
        """读取微信当前激活群聊的真实聊天记录快照（用于发送结果回查校验）。"""
        return self._run("read-chat-history", timeout=8.0)

    def read_chat_windows(
        self,
        *,
        target_chats: list[str] | None = None,
        include_main_window: bool = True,
        max_windows: int = 4,
    ) -> dict[str, Any]:
        """后台静默 OCR 扫描所有可见微信聊天窗口（含独立弹出群窗），绝不抢焦点。"""
        payload = {
            "target_chats": list(target_chats or []),
            "include_main_window": bool(include_main_window),
            "max_windows": max(1, int(max_windows)),
        }
        return self._run("read-chat-windows", payload=payload, timeout=12.0)

    def send_message(
        self,
        chat_name: str,
        text: str,
        at_users: list[str] | None = None,
        at_all: bool = False,
        restore_app: bool = True,
        mouse_abort_px: float = 30.0,
        verify: bool = True,
        verify_timeout_sec: float = 3.5,
        verify_interval_sec: float = 0.45,
    ) -> dict[str, Any]:
        payload = {
            "chat_name": chat_name,
            "text": text,
            "at_users": at_users or [],
            "at_all": at_all,
            "restore_app": restore_app,
            "mouse_abort_px": mouse_abort_px,
            "verify": verify,
            "verify_timeout_sec": verify_timeout_sec,
            "verify_interval_sec": verify_interval_sec,
        }
        return self._run("send", payload=payload, timeout=25.0)
