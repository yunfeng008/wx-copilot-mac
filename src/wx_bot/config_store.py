"""TOML 配置安全读写与可视化配置台数据转换（纯 Python 标准库）。

设计原则：
1. 绝不向前端暴露 llm.api_key 明文，保存时完整保留原有 [llm] / [listener] / [chief] / [[scripts]] 配置；
2. 每次写盘前用 tomllib.loads 自检语法合法性，并自动备份 config.toml.bak + 原子替换；
3. 定时任务中引用的新群名自动同步到 bot.allowed_chats，避免配了定时任务却因未加白名单发不出去。
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import tomllib
from typing import Any

from wx_bot.config import AppConfig, load_config
from wx_bot.scheduler.cron import CronExpression


def _toml_str(val: str) -> str:
    """将字符串安全编码为合法 TOML 字符串（含多行文本支持）。"""
    s = str(val or "")
    if "\n" in s and '"""' not in s and not s.endswith('"'):
        escaped = s.replace("\\", "\\\\")
        return f'"""\n{escaped}\n"""'
    return json.dumps(s, ensure_ascii=False)


def _toml_val(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, str):
        return _toml_str(val)
    if isinstance(val, list):
        items = [_toml_val(x) for x in val]
        return "[" + ", ".join(items) + "]"
    return _toml_str(str(val))


def _emit_table(lines: list[str], header: str, mapping: dict[str, Any], key_order: list[str] | None = None) -> None:
    lines.append(f"[{header}]")
    seen: set[str] = set()
    for k in (key_order or []):
        if k in mapping and mapping[k] is not None and not isinstance(mapping[k], dict):
            lines.append(f"{k} = {_toml_val(mapping[k])}")
            seen.add(k)
    for k, v in mapping.items():
        if k in seen or v is None or isinstance(v, dict):
            continue
        lines.append(f"{k} = {_toml_val(v)}")
    lines.append("")


def _emit_array_of_tables(
    lines: list[str],
    header: str,
    items: list[dict[str, Any]],
    key_order: list[str] | None = None,
) -> None:
    for item in items:
        if not isinstance(item, dict):
            continue
        lines.append(f"[[{header}]]")
        seen: set[str] = set()
        for k in (key_order or []):
            if k in item and item[k] is not None and not isinstance(item[k], dict):
                lines.append(f"{k} = {_toml_val(item[k])}")
                seen.add(k)
        for k, v in item.items():
            if k in seen or v is None or isinstance(v, dict):
                continue
            lines.append(f"{k} = {_toml_val(v)}")
        lines.append("")


def serialize_config_to_toml(raw: dict[str, Any]) -> str:
    """将完整配置字典序列化为规范、可读的 TOML 文本并自检可解析。"""
    lines: list[str] = [
        "# ==============================================================================",
        "# wx_bot 配置文件（支持通过 http://127.0.0.1:8096 可视化网页直接编辑保存）",
        "# ==============================================================================",
        "",
    ]

    if isinstance(raw.get("bot"), dict):
        _emit_table(
            lines,
            "bot",
            raw["bot"],
            [
                "dry_run",
                "self_name",
                "command_prefix",
                "reply_prefix",
                "poll_interval_sec",
                "allowed_chats",
                "admin_senders",
                "data_dir",
            ],
        )

    if isinstance(raw.get("safety"), dict):
        _emit_table(
            lines,
            "safety",
            raw["safety"],
            [
                "min_idle_seconds",
                "max_wait_for_idle_seconds",
                "human_takeover_minutes",
                "takeover_blocks_schedules",
                "min_send_interval_sec",
                "max_send_interval_sec",
                "max_sends_per_minute",
                "max_sends_per_day",
                "restore_previous_app",
                "mouse_abort_threshold_px",
                "append_zero_width_marker",
                "duplicate_send_window_sec",
                "redact_logs",
                "block_sensitive_outgoing",
                "local_api_token",
            ],
        )

    if isinstance(raw.get("listener"), dict):
        _emit_table(
            lines,
            "listener",
            raw["listener"],
            [
                "enable_notifications",
                "enable_wechat_ax",
                "bridge_path",
                "enable_window_ocr",
                "window_ocr_interval_sec",
                "window_ocr_chats",
            ],
        )

    if isinstance(raw.get("llm"), dict):
        _emit_table(
            lines,
            "llm",
            raw["llm"],
            [
                "enabled",
                "base_url",
                "api_key_env",
                "api_key",
                "model",
                "judge_model",
                "fallback_model",
                "fallback_base_url",
                "keychain_service",
                "keychain_account",
                "temperature",
                "timeout_sec",
                "max_history_messages",
                "max_context_messages",
                "system_prompt",
            ],
        )

    if isinstance(raw.get("chief"), dict):
        _emit_table(lines, "chief", raw["chief"], ["enabled", "api_url", "timeout_sec"])

    if isinstance(raw.get("chat_policies"), list):
        _emit_array_of_tables(
            lines,
            "chat_policies",
            raw["chat_policies"],
            [
                "chat",
                "mode",
                "role_hint",
                "at_sender",
                "smart_debounce_sec",
                "focus_senders",
                "chief_mode",
                "chief_project",
                "chief_cooldown_sec",
                "enabled",
            ],
        )

    if isinstance(raw.get("rules"), list):
        _emit_array_of_tables(
            lines,
            "rules",
            raw["rules"],
            [
                "name",
                "chats",
                "senders",
                "keywords",
                "reply",
                "at_sender",
                "require_at",
                "use_llm",
                "enabled",
            ],
        )

    if isinstance(raw.get("scripts"), list):
        _emit_array_of_tables(
            lines,
            "scripts",
            raw["scripts"],
            ["name", "description", "command", "timeout_sec", "enabled"],
        )

    if isinstance(raw.get("schedules"), list):
        _emit_array_of_tables(
            lines,
            "schedules",
            raw["schedules"],
            [
                "name",
                "cron",
                "chat",
                "at_users",
                "at_all",
                "message",
                "script",
                "llm_prompt",
                "enabled",
            ],
        )

    # 保留其它未知顶层表，避免丢失用户自定义扩展字段
    known = {"bot", "safety", "listener", "llm", "chief", "chat_policies", "rules", "scripts", "schedules"}
    for k, v in raw.items():
        if k in known:
            continue
        if isinstance(v, dict):
            _emit_table(lines, k, v)
        elif isinstance(v, list) and all(isinstance(x, dict) for x in v):
            _emit_array_of_tables(lines, k, v)

    text = "\n".join(lines).rstrip() + "\n"
    # 写盘前自检合法性
    tomllib.loads(text)
    return text


def _clean_str_list(items: Any) -> list[str]:
    if isinstance(items, str):
        parts = items.replace("，", ",").replace("\n", ",").split(",")
        return [p.strip() for p in parts if p.strip()]
    if isinstance(items, list):
        out: list[str] = []
        seen: set[str] = set()
        for x in items:
            s = str(x or "").strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return out
    return []


def read_config_for_ui(cfg_path: Path) -> dict[str, Any]:
    """读取 config.toml 并返回面向可视化网页的脱敏结构。"""
    with cfg_path.open("rb") as f:
        raw = tomllib.load(f)

    bot = raw.get("bot") or {}
    safety = raw.get("safety") or {}
    llm = raw.get("llm") or {}
    scripts = raw.get("scripts") or []

    return {
        "config_path": str(cfg_path),
        "bot": {
            "dry_run": bool(bot.get("dry_run", True)),
            "self_name": str(bot.get("self_name", "")),
            "command_prefix": str(bot.get("command_prefix", "/bot")),
            "reply_prefix": str(bot.get("reply_prefix", "[助手] ")),
            "poll_interval_sec": float(bot.get("poll_interval_sec", 0.35)),
            "allowed_chats": _clean_str_list(bot.get("allowed_chats", [])),
            "admin_senders": _clean_str_list(bot.get("admin_senders", [])),
        },
        "safety": {
            "min_idle_seconds": float(safety.get("min_idle_seconds", 5.0)),
            "human_takeover_minutes": int(safety.get("human_takeover_minutes", 15)),
            "takeover_blocks_schedules": bool(safety.get("takeover_blocks_schedules", False)),
            "max_sends_per_minute": int(safety.get("max_sends_per_minute", 6)),
            "max_sends_per_day": int(safety.get("max_sends_per_day", 120)),
            "restore_previous_app": bool(safety.get("restore_previous_app", True)),
        },
        "llm_info": {
            "enabled": bool(llm.get("enabled", False)),
            "model": str(llm.get("model", "")),
            "has_api_key": bool(str(llm.get("api_key", "")).strip() or os.environ.get(str(llm.get("api_key_env", "")).strip(), "")),
        },
        "chat_policies": [
            {
                "chat": str(p.get("chat", "")).strip(),
                "mode": str(p.get("mode", "strict")).strip().lower() or "strict",
                "role_hint": str(p.get("role_hint", "")),
                "at_sender": bool(p.get("at_sender", True)),
                "smart_debounce_sec": float(p.get("smart_debounce_sec", 3.0)),
                "focus_senders": _clean_str_list(p.get("focus_senders", [])),
                "chief_mode": str(p.get("chief_mode", "off")).strip().lower() or "off",
                "chief_project": str(p.get("chief_project", "")),
                "chief_cooldown_sec": int(p.get("chief_cooldown_sec", 300)),
                "enabled": bool(p.get("enabled", True)),
            }
            for p in (raw.get("chat_policies") or [])
            if isinstance(p, dict)
        ],
        "rules": [
            {
                "name": str(r.get("name", "未命名规则")),
                "chats": _clean_str_list(r.get("chats", [])),
                "senders": _clean_str_list(r.get("senders", [])),
                "keywords": _clean_str_list(r.get("keywords", [])),
                "reply": str(r.get("reply", "")),
                "at_sender": bool(r.get("at_sender", False)),
                "require_at": bool(r.get("require_at", False)),
                "use_llm": bool(r.get("use_llm", False)),
                "enabled": bool(r.get("enabled", True)),
            }
            for r in (raw.get("rules") or [])
            if isinstance(r, dict)
        ],
        "schedules": [
            {
                "name": str(s.get("name", "未命名定时任务")),
                "cron": str(s.get("cron", "")).strip(),
                "chat": str(s.get("chat", "")).strip(),
                "at_users": _clean_str_list(s.get("at_users", [])),
                "at_all": bool(s.get("at_all", False)),
                "message": str(s.get("message", "")),
                "script": str(s.get("script", "")).strip(),
                "llm_prompt": str(s.get("llm_prompt", "")),
                "enabled": bool(s.get("enabled", True)),
            }
            for s in (raw.get("schedules") or [])
            if isinstance(s, dict)
        ],
        "available_scripts": [str(x.get("name", "")).strip() for x in scripts if isinstance(x, dict) and str(x.get("name", "")).strip()],
    }


def save_config_from_ui(cfg_path: Path, payload: dict[str, Any]) -> tuple[bool, str, AppConfig | None]:
    """合并前端提交的配置，严格校验后原子写回 config.toml 并返回最新 AppConfig。"""
    if not cfg_path.exists():
        return False, f"配置文件不存在：{cfg_path}", None
    with cfg_path.open("rb") as f:
        base_raw = tomllib.load(f)
    merged = copy.deepcopy(base_raw)

    # 1. 基础 [bot]
    bot_in = payload.get("bot")
    if isinstance(bot_in, dict):
        bot = merged.setdefault("bot", {})
        if "dry_run" in bot_in:
            bot["dry_run"] = bool(bot_in["dry_run"])
        if "self_name" in bot_in:
            bot["self_name"] = str(bot_in["self_name"] or "").strip()
        if "command_prefix" in bot_in:
            bot["command_prefix"] = str(bot_in["command_prefix"] or "/bot").strip() or "/bot"
        if "reply_prefix" in bot_in:
            bot["reply_prefix"] = str(bot_in["reply_prefix"] if bot_in["reply_prefix"] is not None else "")
        if "allowed_chats" in bot_in:
            bot["allowed_chats"] = _clean_str_list(bot_in["allowed_chats"])
        if "admin_senders" in bot_in:
            bot["admin_senders"] = _clean_str_list(bot_in["admin_senders"])

    # 2. 安全 [safety]
    safety_in = payload.get("safety")
    if isinstance(safety_in, dict):
        safety = merged.setdefault("safety", {})
        if "min_idle_seconds" in safety_in:
            safety["min_idle_seconds"] = max(0.0, float(safety_in["min_idle_seconds"]))
        if "human_takeover_minutes" in safety_in:
            safety["human_takeover_minutes"] = max(0, int(safety_in["human_takeover_minutes"]))
        if "takeover_blocks_schedules" in safety_in:
            safety["takeover_blocks_schedules"] = bool(safety_in["takeover_blocks_schedules"])
        if "max_sends_per_minute" in safety_in:
            safety["max_sends_per_minute"] = max(1, int(safety_in["max_sends_per_minute"]))
        if "max_sends_per_day" in safety_in:
            safety["max_sends_per_day"] = max(1, int(safety_in["max_sends_per_day"]))
        if "restore_previous_app" in safety_in:
            safety["restore_previous_app"] = bool(safety_in["restore_previous_app"])

    allowed_chats = _clean_str_list((merged.get("bot") or {}).get("allowed_chats", []))

    # 3. 群聊策略 [[chat_policies]]
    if isinstance(payload.get("chat_policies"), list):
        new_policies: list[dict[str, Any]] = []
        for idx, p in enumerate(payload["chat_policies"], 1):
            if not isinstance(p, dict):
                continue
            chat = str(p.get("chat") or "").strip()
            if not chat:
                return False, f"第 {idx} 个群聊策略缺少群名称", None
            mode = str(p.get("mode") or "strict").strip().lower()
            if mode not in ("strict", "smart", "always_ai"):
                mode = "strict"
            chief_mode = str(p.get("chief_mode") or "off").strip().lower()
            if chief_mode not in ("off", "ask", "investigate", "auto_fix"):
                chief_mode = "off"
            new_policies.append(
                {
                    "chat": chat,
                    "mode": mode,
                    "role_hint": str(p.get("role_hint") or "").strip(),
                    "at_sender": bool(p.get("at_sender", True)),
                    "smart_debounce_sec": max(0.0, float(p.get("smart_debounce_sec", 3.0))),
                    "focus_senders": _clean_str_list(p.get("focus_senders", [])),
                    "chief_mode": chief_mode,
                    "chief_project": str(p.get("chief_project") or "").strip(),
                    "chief_cooldown_sec": max(0, int(p.get("chief_cooldown_sec", 300))),
                    "enabled": bool(p.get("enabled", True)),
                }
            )
            if chat != "*" and chat not in allowed_chats:
                allowed_chats.append(chat)
        merged["chat_policies"] = new_policies

    # 4. 关键词规则 [[rules]]
    if isinstance(payload.get("rules"), list):
        new_rules: list[dict[str, Any]] = []
        for idx, r in enumerate(payload["rules"], 1):
            if not isinstance(r, dict):
                continue
            name = str(r.get("name") or f"规则{idx}").strip()
            reply = str(r.get("reply") or "").strip()
            if not reply:
                return False, f"规则「{name}」缺少回复文案", None
            new_rules.append(
                {
                    "name": name,
                    "chats": _clean_str_list(r.get("chats", [])),
                    "senders": _clean_str_list(r.get("senders", [])),
                    "keywords": _clean_str_list(r.get("keywords", [])),
                    "reply": reply,
                    "at_sender": bool(r.get("at_sender", False)),
                    "require_at": bool(r.get("require_at", False)),
                    "use_llm": bool(r.get("use_llm", False)),
                    "enabled": bool(r.get("enabled", True)),
                }
            )
        merged["rules"] = new_rules

    # 5. 定时群发 [[schedules]]（严格校验 Cron，并自动补进白名单）
    if isinstance(payload.get("schedules"), list):
        new_schedules: list[dict[str, Any]] = []
        for idx, s in enumerate(payload["schedules"], 1):
            if not isinstance(s, dict):
                continue
            name = str(s.get("name") or f"定时任务{idx}").strip()
            cron = str(s.get("cron") or "").strip()
            chat = str(s.get("chat") or "").strip()
            if not chat:
                return False, f"定时任务「{name}」缺少目标群聊名称", None
            try:
                CronExpression.parse(cron)
            except Exception as exc:
                return False, f"定时任务「{name}」时间表达式无效：{exc}", None
            msg = str(s.get("message") or "").strip()
            llm_prompt = str(s.get("llm_prompt") or "").strip()
            script = str(s.get("script") or "").strip()
            at_users = _clean_str_list(s.get("at_users", []))
            at_all = bool(s.get("at_all", False))
            if not (msg or llm_prompt or script or at_users or at_all):
                return False, f"定时任务「{name}」至少需要填写发送文案或 @成员", None
            new_schedules.append(
                {
                    "name": name,
                    "cron": cron,
                    "chat": chat,
                    "at_users": at_users,
                    "at_all": at_all,
                    "message": msg,
                    "script": script,
                    "llm_prompt": llm_prompt,
                    "enabled": bool(s.get("enabled", True)),
                }
            )
            if chat not in allowed_chats:
                allowed_chats.append(chat)
        merged["schedules"] = new_schedules

    merged.setdefault("bot", {})["allowed_chats"] = allowed_chats

    try:
        toml_text = serialize_config_to_toml(merged)
    except Exception as exc:
        return False, f"生成配置文件失败：{exc}", None

    # 备份 + 原子写盘
    bak_path = cfg_path.with_suffix(cfg_path.suffix + ".bak")
    try:
        shutil.copyfile(cfg_path, bak_path)
    except OSError:
        pass

    tmp_path = cfg_path.with_suffix(cfg_path.suffix + ".tmp")
    tmp_path.write_text(toml_text, encoding="utf-8")
    os.replace(tmp_path, cfg_path)

    new_cfg = load_config(cfg_path)
    return True, "配置已保存并立即热生效！", new_cfg
