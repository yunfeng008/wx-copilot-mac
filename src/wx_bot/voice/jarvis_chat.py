"""多轮自由对话大脑（支持跨终端 / 控制塔 / 企微共享持久对话记忆）。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import json
import threading
import time

from wx_bot.brain.llm import LLMClient
from wx_bot.brain.memory import ConversationMemory
from wx_bot.config import AppConfig

_WEEKDAYS_ZH = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]


class JarvisDialog:
    """持久化多轮自由对话引擎，且自动感知个人微信群旁听记忆。"""

    def __init__(
        self,
        cfg: AppConfig,
        llm: LLMClient,
        group_memory: ConversationMemory,
        store_file: Path,
        max_turns: int = 20,
    ) -> None:
        self._cfg = cfg
        self._llm = llm
        self._group_memory = group_memory
        self._store_file = store_file
        self._max_messages = max(4, max_turns * 2)
        self._lock = threading.RLock()
        self._messages: list[dict[str, str]] = []
        self._store_file.parent.mkdir(parents=True, exist_ok=True)
        self._load()

    def _load(self) -> None:
        if not self._store_file.exists():
            return
        try:
            data = json.loads(self._store_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                self._messages = [
                    {"role": str(m["role"]), "content": str(m["content"])}
                    for m in data[-self._max_messages :]
                    if isinstance(m, dict) and m.get("role") in ("user", "assistant")
                ]
        except Exception:
            pass

    def _save(self) -> None:
        tmp = self._store_file.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self._messages[-self._max_messages :], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self._store_file)

    def clear(self) -> None:
        with self._lock:
            self._messages = []
            self._save()

    def history(self, limit: int = 12) -> list[dict[str, str]]:
        with self._lock:
            self._load()
            return list(self._messages[-limit:])

    def _inject_group_context_if_mentioned(self, user_text: str) -> str:
        """如果用户提到了某个白名单个人微信群名，自动附带该群真实归档/旁听聊天记录。"""
        blocks: list[str] = []
        archive = self._group_memory.archive
        for chat in self._cfg.bot.allowed_chats:
            if chat == "文件传输助手":
                continue
            if chat in user_text:
                if archive is not None:
                    entries = archive.get_history(chat, limit=150)
                    if entries:
                        transcript = archive.format_transcript(entries, max_chars=6000)
                        blocks.append(f"【个人微信群「{chat}」归档聊天记录（共 {len(entries)} 条）】\n{transcript}")
                        continue
                transcript = self._group_memory.format_transcript(chat, limit=60)
                if "暂无更早" not in transcript:
                    blocks.append(f"【个人微信群「{chat}」最近旁听记录】\n{transcript}")
        if not blocks:
            return ""
        return "\n\n".join(blocks)

    def ask(self, user_text: str) -> str:
        """与贾维斯进行一轮多轮上下文对话并返回适合口语朗读的回答。"""
        text = user_text.strip()
        if not text:
            return "我在，请说。"

        if text in ("清空对话", "重置对话", "忘记刚才", "clear", "reset"):
            self.clear()
            return "好的，之前的对话上下文已清空，我们重新开始。"

        with self._lock:
            self._load()
            history_snapshot = list(self._messages[-self._max_messages :])

        group_ctx = self._inject_group_context_if_mentioned(text)
        now = datetime.now()
        now_desc = f"{now.strftime('%Y年%m月%d日')} {_WEEKDAYS_ZH[now.weekday()]} {now.strftime('%H:%M')}"
        sys_prompt = self._build_system_prompt(now_desc)

        # 把最近多轮对话整理成干净上下文交给 DeepSeek（优先启用实时工具箱）
        messages: list[dict[str, str]] = [{"role": "system", "content": sys_prompt}]
        messages.extend(history_snapshot)
        user_payload = f"{group_ctx}\n\n主人说：{text}" if group_ctx else text
        messages.append({"role": "user", "content": user_payload})

        if not self._llm.enabled:
            return "大模型当前未启用，请在 config.toml 中启用 DeepSeek。"

        ok, reply = self._call_with_tools_if_available(messages)
        if not ok or not reply:
            return reply or "抱歉，刚刚连接大脑有点慢，请再说一次。"

        with self._lock:
            self._load()
            self._messages.append({"role": "user", "content": text})
            self._messages.append({"role": "assistant", "content": reply})
            self._messages = self._messages[-self._max_messages :]
            self._save()

        return reply

    def _build_system_prompt(self, now_desc: str) -> str:
        """可选挂载外部工具模块（WXBOT_JARVIS_TOOLS_DIR），默认使用内置独立提示词。"""
        import os
        import sys

        owner = self._cfg.bot.self_name.strip() or "主人"
        tools_dir = os.environ.get("WXBOT_JARVIS_TOOLS_DIR", "").strip()
        if tools_dir and Path(tools_dir, "jarvis_tools.py").is_file():
            try:
                if tools_dir not in sys.path:
                    sys.path.insert(0, tools_dir)
                import jarvis_tools

                return jarvis_tools.build_jarvis_system_prompt(
                    now_desc, allowed_chats=self._cfg.bot.allowed_chats
                )
            except Exception:
                pass
        return (
            f"你是「{owner}」的个人语音与微信智能助手。\n"
            f"当前真实时间：{now_desc}。\n"
            "你的回答会被语音引擎直接大声读出来，请自然口语化、不使用 Markdown 符号，控制在 120~200 字左右。"
        )

    def _call_with_tools_if_available(self, messages: list[dict[str, str]]) -> tuple[bool, str]:
        """若通过 WXBOT_JARVIS_TOOLS_DIR 挂载了外部工具集则启用 Function Calling，否则走内置对话。"""
        import os
        import sys

        llm_cfg = getattr(self._llm, "config", None)
        api_key = llm_cfg.resolve_api_key() if llm_cfg is not None else ""
        tools_dir = os.environ.get("WXBOT_JARVIS_TOOLS_DIR", "").strip()
        if llm_cfg is not None and api_key and tools_dir and Path(tools_dir, "jarvis_tools.py").is_file():
            try:
                if tools_dir not in sys.path:
                    sys.path.insert(0, tools_dir)
                import jarvis_tools

                def _read_group(chat: str, sender: str) -> str:
                    entries = self._group_memory.get_recent(chat, limit=120)
                    if sender:
                        entries = [e for e in entries if sender in e.sender]
                    if not entries:
                        return f"「{chat}」群暂无旁听聊天记录。"
                    return "\n".join(f"[{e.timestamp}] {e.sender}: {e.content}" for e in entries)

                return jarvis_tools.run_deepseek_with_tools(
                    api_base=llm_cfg.base_url,
                    api_key=api_key,
                    model=llm_cfg.model,
                    messages=messages,
                    allowed_chats=self._cfg.bot.allowed_chats,
                    group_reader=_read_group,
                    temperature=llm_cfg.temperature,
                    timeout=llm_cfg.timeout_sec,
                )
            except Exception:
                pass
        return self._llm._call_completions(messages)
