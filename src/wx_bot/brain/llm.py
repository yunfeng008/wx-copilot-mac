"""DeepSeek / OpenAI 兼容大模型客户端（纯标准库 urllib 实现，支持 JSON 结构化裁判）。"""

from __future__ import annotations

from collections import defaultdict, deque
from typing import Any
import json
import logging
import re
import urllib.error
import urllib.request

from wx_bot.config import LLMConfig

logger = logging.getLogger(__name__)

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def extract_json_object(raw: str) -> dict[str, Any] | None:
    """容错解析模型返回的 JSON 对象（支持直接 JSON 或 Markdown 代码块包裹）。"""
    text = raw.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    m = _JSON_BLOCK_RE.search(text)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return None


class LLMClient:
    """原生适配 DeepSeek (deepseek-chat / deepseek-reasoner) 与任意 OpenAI 兼容接口。"""

    def __init__(self, cfg: LLMConfig) -> None:
        self._cfg = cfg
        self._histories: dict[str, deque[dict[str, str]]] = defaultdict(
            lambda: deque(maxlen=max(0, cfg.max_history_messages * 2))
        )

    @property
    def enabled(self) -> bool:
        return self._cfg.enabled

    @property
    def config(self) -> LLMConfig:
        return self._cfg

    def _call_once(
        self,
        messages: list[dict[str, str]],
        *,
        base_url: str,
        model: str,
        temperature: float | None = None,
        json_mode: bool = False,
    ) -> tuple[bool, str, int]:
        api_key = self._cfg.resolve_api_key()
        if not api_key and "127.0.0.1" not in base_url and "localhost" not in base_url:
            return (
                False,
                f"未检测到模型 API Key，请设置环境变量 {self._cfg.api_key_env} "
                "、存入 macOS Keychain 或在 config.toml 的 [llm].api_key 中填写。",
                0,
            )

        target_model = model.strip()
        url = f"{base_url.rstrip('/')}/chat/completions"
        payload: dict[str, Any] = {
            "model": target_model,
            "messages": messages,
        }
        # deepseek-reasoner 不接受 temperature 参数，其余模型正常传递
        if "reasoner" not in target_model.lower():
            payload["temperature"] = self._cfg.temperature if temperature is None else temperature
        if json_mode and "reasoner" not in target_model.lower():
            payload["response_format"] = {"type": "json_object"}

        headers = {
            "Content-Type": "application/json",
            "User-Agent": "wx-bot/0.1.5",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._cfg.timeout_sec) as resp:
                raw = resp.read().decode("utf-8")
            data = json.loads(raw)
            msg = data["choices"][0]["message"]
            content = str(msg.get("content") or "").strip()
            return True, content, 200
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="ignore")[:240]
            except Exception:
                pass
            logger.error("DeepSeek/LLM HTTP 错误 %s (%s): %s", exc.code, target_model, err_body)
            return False, f"调用大模型失败（HTTP {exc.code}），请检查 API Key 或余额。", int(exc.code)
        except Exception as exc:
            logger.error("DeepSeek/LLM 请求异常 (%s): %s", target_model, exc)
            return False, f"调用大模型异常：{exc}", 0

    def _call_completions(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float | None = None,
        json_mode: bool = False,
    ) -> tuple[bool, str]:
        primary_model = (model or self._cfg.model).strip()
        ok, content, http_code = self._call_once(
            messages,
            base_url=self._cfg.base_url,
            model=primary_model,
            temperature=temperature,
            json_mode=json_mode,
        )
        if ok:
            return True, content

        # 仅在配置了备用模型且遇到网络/限流/5xx 等可恢复故障时自动降级一次
        fb_model = str(getattr(self._cfg, "fallback_model", "") or "").strip()
        fb_base = str(getattr(self._cfg, "fallback_base_url", "") or "").strip() or self._cfg.base_url
        retryable = http_code == 0 or http_code == 429 or http_code >= 500
        if fb_model and retryable and (fb_model != primary_model or fb_base != self._cfg.base_url):
            logger.warning(
                "主模型 %s 不可用 (code=%s)，自动回退至备用模型 %s",
                primary_model,
                http_code,
                fb_model,
            )
            fb_ok, fb_content, _ = self._call_once(
                messages,
                base_url=fb_base,
                model=fb_model,
                temperature=temperature,
                json_mode=json_mode,
            )
            if fb_ok:
                return True, fb_content
        return False, content

    def chat(
        self,
        prompt: str,
        session_key: str | None = None,
        system_override: str | None = None,
    ) -> str:
        """发送对话请求并返回回复文本。"""
        if not self._cfg.enabled:
            return "大模型功能当前未启用，请在 config.toml 的 [llm] 中将 enabled 设为 true。"

        messages: list[dict[str, str]] = []
        sys_prompt = (system_override or self._cfg.system_prompt).strip()
        if sys_prompt:
            messages.append({"role": "system", "content": sys_prompt})

        if session_key and self._cfg.max_history_messages > 0:
            messages.extend(list(self._histories[session_key]))

        messages.append({"role": "user", "content": prompt})

        ok, content = self._call_completions(messages)
        if not ok:
            return content

        if session_key and self._cfg.max_history_messages > 0 and content:
            hist = self._histories[session_key]
            hist.append({"role": "user", "content": prompt})
            hist.append({"role": "assistant", "content": content})

        return content

    def chat_json(
        self,
        prompt: str,
        *,
        system_prompt: str,
        model_override: str | None = None,
        temperature: float = 0.2,
    ) -> dict[str, Any] | None:
        """调用 DeepSeek JSON Mode 获取结构化决策结果（用于智能旁听裁判）。"""
        if not self._cfg.enabled:
            return None

        messages = [
            {"role": "system", "content": system_prompt.strip()},
            {"role": "user", "content": prompt.strip()},
        ]
        ok, raw = self._call_completions(
            messages,
            model=model_override or self._cfg.effective_judge_model(),
            temperature=temperature,
            json_mode=True,
        )
        if not ok:
            logger.warning("智能裁判请求失败: %s", raw)
            return None

        parsed = extract_json_object(raw)
        if parsed is None:
            logger.warning("智能裁判返回非有效 JSON，保守保持静默: %s", raw[:160])
        return parsed

    def clear_history(self, session_key: str | None = None) -> None:
        if session_key is None:
            self._histories.clear()
        else:
            self._histories.pop(session_key, None)
