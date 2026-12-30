"""TOML 配置加载与校验模块（纯标准库 tomllib）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import os
import subprocess
import sys
import tomllib


@dataclass(slots=True)
class BotConfig:
    dry_run: bool = True
    self_name: str = ""
    command_prefix: str = "/bot"
    reply_prefix: str = "[助手] "
    poll_interval_sec: float = 1.0
    allowed_chats: list[str] = field(default_factory=list)
    admin_senders: list[str] = field(default_factory=list)
    data_dir: str = "./data"


@dataclass(slots=True)
class SafetyConfig:
    min_idle_seconds: float = 5.0
    max_wait_for_idle_seconds: float = 120.0
    human_takeover_minutes: int = 15
    takeover_blocks_schedules: bool = False
    min_send_interval_sec: float = 1.5
    max_send_interval_sec: float = 3.5
    max_sends_per_minute: int = 6
    max_sends_per_day: int = 120
    restore_previous_app: bool = True
    mouse_abort_threshold_px: float = 30.0
    append_zero_width_marker: bool = True
    # 防重复发送时间窗口（秒），0 表示关闭；阻止短时间内向同一群连发完全相同文案
    duplicate_send_window_sec: int = 300
    # 默认对写入 events.jsonl 的文本自动脱敏（API Key / 手机号 / 密码 / 验证码 / 银行卡等）
    redact_logs: bool = True
    # 出站硬安全门禁：命中高危凭据（私钥 / 长 API Key / 显式密码赋值 / 银行卡号）直接拦截
    block_sensitive_outgoing: bool = True
    # 可选本地控制接口 (127.0.0.1:8096) 鉴权令牌；为空时保持本机直连兼容，也可通过 WXBOT_LOCAL_API_TOKEN 设置
    local_api_token: str = ""


@dataclass(slots=True)
class ListenerConfig:
    enable_notifications: bool = True
    enable_wechat_ax: bool = True
    bridge_path: str = "./bin/wx-macos-bridge"
    # 后台无焦点窗口 OCR 增量巡检（支持微信主窗口与双击弹出的独立群窗，防漏消息/免打扰兜底）
    enable_window_ocr: bool = True
    window_ocr_interval_sec: float = 4.0
    # 可选指定重点巡检群；留空则自动巡检 allowed_chats（不含文件传输助手）
    window_ocr_chats: list[str] = field(default_factory=list)


def _read_keychain_secret(service: str, account: str, timeout_sec: float = 2.0) -> str:
    """从 macOS 登录钥匙串读取密钥（零外部依赖，失败或非 macOS 静默返回空）。"""
    if sys.platform != "darwin" or not service or not account:
        return ""
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
    except Exception:
        pass
    return ""


@dataclass(slots=True)
class LLMConfig:
    enabled: bool = False
    base_url: str = "https://api.deepseek.com/v1"
    api_key_env: str = "DEEPSEEK_API_KEY"
    api_key: str = ""
    model: str = "deepseek-chat"
    judge_model: str = ""
    # 主模型失败（超时 / 429 / 5xx）时的可选备用模型与接口地址
    fallback_model: str = ""
    fallback_base_url: str = ""
    keychain_service: str = "wx_bot"
    keychain_account: str = "llm_api_key"
    temperature: float = 0.6
    timeout_sec: int = 45
    max_history_messages: int = 8
    max_context_messages: int = 24
    system_prompt: str = (
        "你是主人的个人微信智能助手。回答请自然、简洁、口语化、重点清晰，"
        "不要使用 Markdown 表格或复杂星号排版（微信聊天窗口不渲染 Markdown），控制在 300 字以内。"
    )

    def resolve_api_key_with_source(self) -> tuple[str, str]:
        """按 配置文件 -> 环境变量 -> macOS Keychain 顺序解析 API Key 并返回来源。"""
        if self.api_key.strip():
            return self.api_key.strip(), "config"
        if self.api_key_env.strip():
            val = os.environ.get(self.api_key_env.strip(), "").strip()
            if val:
                return val, "env"
        kc_val = _read_keychain_secret(self.keychain_service.strip(), self.keychain_account.strip())
        if kc_val:
            return kc_val, "keychain"
        return "", "missing"

    def resolve_api_key(self) -> str:
        """优先读取配置文件显式 Key，其次读取环境变量，最后回退 macOS Keychain。"""
        key, _ = self.resolve_api_key_with_source()
        return key

    def effective_judge_model(self) -> str:
        return self.judge_model.strip() or self.model


@dataclass(slots=True)
class RuleConfig:
    name: str
    reply: str
    chats: list[str] = field(default_factory=list)
    senders: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    at_sender: bool = False
    require_at: bool = False
    use_llm: bool = False
    enabled: bool = True


@dataclass(slots=True)
class ChiefConfig:
    """与本机控制塔系统（默认 127.0.0.1:8099，如 agent-tower）联动的配置。"""

    enabled: bool = True
    api_url: str = "http://127.0.0.1:8099/api/wx_event"
    timeout_sec: int = 10


@dataclass(slots=True)
class ChatPolicyConfig:
    """按群配置的智能旁听与回复策略（strict / smart / always_ai）。"""

    chat: str
    mode: str = "strict"
    role_hint: str = ""
    at_sender: bool = True
    smart_debounce_sec: float = 3.0
    focus_senders: list[str] = field(default_factory=list)
    # 幕僚长联动：off(不上报) / ask(只推送企微卡片等一字拍板) / investigate(自动只读排查后推企微等拍板) / auto_fix(内部信任群直接修完等拍板发群)
    chief_mode: str = "off"
    chief_project: str = ""
    chief_cooldown_sec: int = 300
    enabled: bool = True


@dataclass(slots=True)
class ScriptConfig:
    name: str
    command: list[str]
    description: str = ""
    timeout_sec: int = 15
    enabled: bool = True


@dataclass(slots=True)
class ScheduleConfig:
    name: str
    cron: str
    chat: str
    at_users: list[str] = field(default_factory=list)
    at_all: bool = False
    message: str = ""
    script: str = ""
    llm_prompt: str = ""
    enabled: bool = True


@dataclass(slots=True)
class AppConfig:
    bot: BotConfig = field(default_factory=BotConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    listener: ListenerConfig = field(default_factory=ListenerConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    chief: ChiefConfig = field(default_factory=ChiefConfig)
    chat_policies: list[ChatPolicyConfig] = field(default_factory=list)
    rules: list[RuleConfig] = field(default_factory=list)
    scripts: list[ScriptConfig] = field(default_factory=list)
    schedules: list[ScheduleConfig] = field(default_factory=list)
    base_dir: Path = field(default_factory=Path.cwd)
    config_path: Path | None = None

    def get_chat_policy(self, chat_name: str) -> ChatPolicyConfig:
        """按群名查找智能策略，未命中时尝试 '*' 兜底，否则默认 strict。"""
        fallback: ChatPolicyConfig | None = None
        for policy in self.chat_policies:
            if not policy.enabled:
                continue
            if policy.chat == chat_name:
                return policy
            if policy.chat == "*":
                fallback = policy
        return fallback or ChatPolicyConfig(chat=chat_name, mode="strict")

    def resolve_path(self, raw_path: str) -> Path:
        """相对路径基于配置文件所在目录解析。"""
        p = Path(raw_path).expanduser()
        if p.is_absolute():
            return p
        return (self.base_dir / p).resolve()


def load_config(path: str | Path) -> AppConfig:
    """从 TOML 文件加载完整应用配置。"""
    cfg_path = Path(path).expanduser().resolve()
    if not cfg_path.exists():
        raise FileNotFoundError(f"配置文件不存在: {cfg_path}")

    with cfg_path.open("rb") as f:
        raw = tomllib.load(f)

    bot_raw = raw.get("bot", {})
    safety_raw = raw.get("safety", {})
    listener_raw = raw.get("listener", {})
    llm_raw = raw.get("llm", {})
    chief_raw = raw.get("chief", {})

    bot = BotConfig(
        dry_run=bool(bot_raw.get("dry_run", True)),
        self_name=str(bot_raw.get("self_name", "")).strip(),
        command_prefix=str(bot_raw.get("command_prefix", "/bot")).strip() or "/bot",
        reply_prefix=str(bot_raw.get("reply_prefix", "[助手] ")),
        poll_interval_sec=max(0.3, float(bot_raw.get("poll_interval_sec", 1.0))),
        allowed_chats=[str(x).strip() for x in bot_raw.get("allowed_chats", []) if str(x).strip()],
        admin_senders=[str(x).strip() for x in bot_raw.get("admin_senders", []) if str(x).strip()],
        data_dir=str(bot_raw.get("data_dir", "./data")),
    )

    min_interval = max(0.2, float(safety_raw.get("min_send_interval_sec", 1.5)))
    max_interval = max(min_interval, float(safety_raw.get("max_send_interval_sec", 3.5)))

    safety = SafetyConfig(
        min_idle_seconds=max(0.0, float(safety_raw.get("min_idle_seconds", 5.0))),
        max_wait_for_idle_seconds=max(0.0, float(safety_raw.get("max_wait_for_idle_seconds", 120.0))),
        human_takeover_minutes=max(0, int(safety_raw.get("human_takeover_minutes", 15))),
        takeover_blocks_schedules=bool(safety_raw.get("takeover_blocks_schedules", False)),
        min_send_interval_sec=min_interval,
        max_send_interval_sec=max_interval,
        max_sends_per_minute=max(1, int(safety_raw.get("max_sends_per_minute", 6))),
        max_sends_per_day=max(1, int(safety_raw.get("max_sends_per_day", 120))),
        restore_previous_app=bool(safety_raw.get("restore_previous_app", True)),
        mouse_abort_threshold_px=max(5.0, float(safety_raw.get("mouse_abort_threshold_px", 30.0))),
        append_zero_width_marker=bool(safety_raw.get("append_zero_width_marker", True)),
        duplicate_send_window_sec=max(0, int(safety_raw.get("duplicate_send_window_sec", 300))),
        redact_logs=bool(safety_raw.get("redact_logs", True)),
        block_sensitive_outgoing=bool(safety_raw.get("block_sensitive_outgoing", True)),
        local_api_token=str(safety_raw.get("local_api_token", "")).strip(),
    )

    listener = ListenerConfig(
        enable_notifications=bool(listener_raw.get("enable_notifications", True)),
        enable_wechat_ax=bool(listener_raw.get("enable_wechat_ax", True)),
        bridge_path=str(listener_raw.get("bridge_path", "./bin/wx-macos-bridge")),
        enable_window_ocr=bool(listener_raw.get("enable_window_ocr", True)),
        window_ocr_interval_sec=max(1.5, float(listener_raw.get("window_ocr_interval_sec", 4.0))),
        window_ocr_chats=[str(x).strip() for x in listener_raw.get("window_ocr_chats", []) if str(x).strip()],
    )

    llm = LLMConfig(
        enabled=bool(llm_raw.get("enabled", False)),
        base_url=str(llm_raw.get("base_url", "https://api.deepseek.com/v1")).rstrip("/"),
        api_key_env=str(llm_raw.get("api_key_env", "DEEPSEEK_API_KEY")),
        api_key=str(llm_raw.get("api_key", "")),
        model=str(llm_raw.get("model", "deepseek-chat")),
        judge_model=str(llm_raw.get("judge_model", "")).strip(),
        fallback_model=str(llm_raw.get("fallback_model", "")).strip(),
        fallback_base_url=str(llm_raw.get("fallback_base_url", "")).strip().rstrip("/"),
        keychain_service=str(llm_raw.get("keychain_service", "wx_bot")).strip() or "wx_bot",
        keychain_account=str(llm_raw.get("keychain_account", "llm_api_key")).strip() or "llm_api_key",
        temperature=float(llm_raw.get("temperature", 0.6)),
        timeout_sec=max(5, int(llm_raw.get("timeout_sec", 45))),
        max_history_messages=max(0, int(llm_raw.get("max_history_messages", 8))),
        max_context_messages=max(5, int(llm_raw.get("max_context_messages", 24))),
        system_prompt=str(llm_raw.get("system_prompt", LLMConfig.system_prompt)).strip(),
    )

    chief = ChiefConfig(
        enabled=bool(chief_raw.get("enabled", True)),
        api_url=str(chief_raw.get("api_url", "http://127.0.0.1:8099/api/wx_event")).strip(),
        timeout_sec=max(3, int(chief_raw.get("timeout_sec", 10))),
    )

    chat_policies: list[ChatPolicyConfig] = []
    for item in raw.get("chat_policies", []):
        mode = str(item.get("mode", "strict")).strip().lower()
        if mode not in ("strict", "smart", "always_ai"):
            mode = "strict"
        chief_mode = str(item.get("chief_mode", "off")).strip().lower()
        if chief_mode not in ("off", "ask", "investigate", "auto_fix"):
            chief_mode = "off"
        chat_policies.append(
            ChatPolicyConfig(
                chat=str(item.get("chat", "")).strip(),
                mode=mode,
                role_hint=str(item.get("role_hint", "")).strip(),
                at_sender=bool(item.get("at_sender", True)),
                smart_debounce_sec=max(0.0, float(item.get("smart_debounce_sec", 3.0))),
                focus_senders=[str(x).strip() for x in item.get("focus_senders", []) if str(x).strip()],
                chief_mode=chief_mode,
                chief_project=str(item.get("chief_project", "")).strip(),
                chief_cooldown_sec=max(0, int(item.get("chief_cooldown_sec", 300))),
                enabled=bool(item.get("enabled", True)),
            )
        )

    rules: list[RuleConfig] = []
    for item in raw.get("rules", []):
        rules.append(
            RuleConfig(
                name=str(item.get("name", "未命名规则")),
                reply=str(item.get("reply", "")),
                chats=[str(x).strip() for x in item.get("chats", []) if str(x).strip()],
                senders=[str(x).strip() for x in item.get("senders", []) if str(x).strip()],
                keywords=[str(x).strip() for x in item.get("keywords", []) if str(x).strip()],
                at_sender=bool(item.get("at_sender", False)),
                require_at=bool(item.get("require_at", False)),
                use_llm=bool(item.get("use_llm", False)),
                enabled=bool(item.get("enabled", True)),
            )
        )

    scripts: list[ScriptConfig] = []
    for item in raw.get("scripts", []):
        cmd = [str(x) for x in item.get("command", [])]
        if not cmd:
            continue
        scripts.append(
            ScriptConfig(
                name=str(item.get("name", "")).strip(),
                command=cmd,
                description=str(item.get("description", "")),
                timeout_sec=max(1, int(item.get("timeout_sec", 15))),
                enabled=bool(item.get("enabled", True)),
            )
        )

    schedules: list[ScheduleConfig] = []
    for item in raw.get("schedules", []):
        schedules.append(
            ScheduleConfig(
                name=str(item.get("name", "未命名定时任务")),
                cron=str(item.get("cron", "")).strip(),
                chat=str(item.get("chat", "")).strip(),
                at_users=[str(x).strip() for x in item.get("at_users", []) if str(x).strip()],
                at_all=bool(item.get("at_all", False)),
                message=str(item.get("message", "")),
                script=str(item.get("script", "")).strip(),
                llm_prompt=str(item.get("llm_prompt", "")).strip(),
                enabled=bool(item.get("enabled", True)),
            )
        )

    return AppConfig(
        bot=bot,
        safety=safety,
        listener=listener,
        llm=llm,
        chief=chief,
        chat_policies=chat_policies,
        rules=rules,
        scripts=scripts,
        schedules=schedules,
        base_dir=cfg_path.parent,
        config_path=cfg_path,
    )
