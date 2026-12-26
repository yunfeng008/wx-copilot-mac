"""白名单安全脚本执行器（严禁任意 shell 注入，仅执行配置中显式注册的命令）。"""

from __future__ import annotations

import logging
import subprocess

from wx_bot.config import ScriptConfig

logger = logging.getLogger(__name__)

MAX_OUTPUT_CHARS = 1200


class ScriptRunner:
    """执行配置白名单中预注册的本机脚本或系统查询命令。"""

    def __init__(self, scripts: list[ScriptConfig]) -> None:
        self._scripts: dict[str, ScriptConfig] = {
            s.name: s for s in scripts if s.enabled and s.name
        }

    def list_scripts(self) -> list[ScriptConfig]:
        return list(self._scripts.values())

    def has_script(self, name: str) -> bool:
        return name in self._scripts

    def run(self, name: str, extra_args: list[str] | None = None) -> tuple[bool, str]:
        cfg = self._scripts.get(name)
        if cfg is None:
            available = ", ".join(sorted(self._scripts.keys())) or "无"
            return False, f"未找到已启用的白名单脚本 '{name}'。当前可用：{available}"

        cmd = list(cfg.command)
        if extra_args:
            cmd.extend(extra_args)

        logger.info("执行白名单脚本 %s: %s", name, cmd)
        try:
            proc = subprocess.run(
                cmd,
                shell=False,
                capture_output=True,
                text=True,
                timeout=cfg.timeout_sec,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, f"脚本 '{name}' 执行超时（上限 {cfg.timeout_sec} 秒）。"
        except OSError as exc:
            return False, f"脚本 '{name}' 启动失败：{exc}"

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        output = stdout if stdout else stderr
        if not output:
            output = f"执行完成（退出码 {proc.returncode}，无输出）"
        if len(output) > MAX_OUTPUT_CHARS:
            output = output[:MAX_OUTPUT_CHARS] + "\n…（输出过长已截断）"

        ok = proc.returncode == 0
        if not ok and stdout and stderr:
            output = f"{stdout}\n[stderr] {stderr}"[:MAX_OUTPUT_CHARS]
        return ok, output
