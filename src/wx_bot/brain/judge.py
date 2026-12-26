"""AI 智能旁听裁判（Smart Judge）：结合群聊上下文判断是否应该插嘴并一次生成回复。"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import re

from wx_bot.brain.llm import LLMClient
from wx_bot.brain.memory import ConversationMemory
from wx_bot.config import ChatPolicyConfig
from wx_bot.models import IncomingMessage

logger = logging.getLogger(__name__)

# 明显不需要劳烦大模型判断的纯媒体/表情/单字寒暄噪声
_MEDIA_ONLY_RE = re.compile(
    r"^(?:\[[^\]]{1,12}\]\s*\d*\"?\s*)+$"
)
_TRIVIAL_ACK_WORDS = {
    "好",
    "好的",
    "好滴",
    "好哒",
    "嗯",
    "嗯嗯",
    "哦",
    "哦哦",
    "行",
    "可以",
    "收到",
    "谢谢",
    "感谢",
    "哈哈",
    "哈哈哈",
    "哈哈哈哈",
    "ok",
    "OK",
    "1",
    "666",
}


@dataclass(slots=True)
class JudgeDecision:
    should_reply: bool
    reply: str = ""
    at_sender: bool = False
    reason: str = ""
    escalate_to_chief: bool = False
    chief_summary: str = ""


class SmartGroupJudge:
    """结合群聊静默旁听记录，调用 DeepSeek JSON Mode 做出高情商插嘴决策。"""

    def __init__(self, llm: LLMClient, self_name: str, max_context_messages: int = 24) -> None:
        self._llm = llm
        self._self_name = self_name or "主人"
        self._max_context_messages = max_context_messages

    @staticmethod
    def is_obvious_noise(content: str) -> bool:
        text = content.strip()
        if not text:
            return True
        if _MEDIA_ONLY_RE.fullmatch(text):
            return True
        normalized = text.rstrip("！!。.~～,，")
        if normalized in _TRIVIAL_ACK_WORDS:
            return True
        return False

    def evaluate(
        self,
        msg: IncomingMessage,
        policy: ChatPolicyConfig,
        memory: ConversationMemory | None,
    ) -> JudgeDecision:
        """判断是否应该出面回复；不确定时保守保持静默。"""
        if not self._llm.enabled:
            return JudgeDecision(should_reply=False, reason="LLM未启用")

        if policy.focus_senders and msg.sender not in policy.focus_senders:
            return JudgeDecision(should_reply=False, reason="发件人不在关注名单")

        if self.is_obvious_noise(msg.content):
            return JudgeDecision(should_reply=False, reason="本地预筛过滤表情/短寒暄")

        transcript = (
            memory.format_transcript(
                msg.chat_name,
                limit=self._max_context_messages,
                exclude_last=True,
            )
            if memory is not None
            else "（无历史上下文）"
        )

        role_desc = (
            policy.role_hint
            if policy.role_hint
            else f"你是「{self._self_name}」在群聊「{msg.chat_name}」里的私人智能助理，负责在明确需要你或询问「{self._self_name}」相关事务时得体协助。"
        )

        chief_enabled = policy.chief_mode != "off"
        chief_schema = (
            ',\n  "escalate_to_chief": true 或 false,\n'
            '  "chief_summary": "若 escalate_to_chief 为 true，用一句话精炼概括需要幕僚长排查/修复的完整需求（结合上下文）；否则为空字符串"'
            if chief_enabled
            else ""
        )
        chief_rules = (
            f"\n\n【幕僚长自动转派规则（当前群关联项目：{policy.chief_project or '自动识别'}）】\n"
            "- 仅当群友/客户反馈了真实的代码 Bug、软件故障、部署问题、功能修改需求、或需要查阅项目代码/本地资料才能回答的重活时，"
            "将 escalate_to_chief 设为 true，并用 chief_summary 汇总完整问题背景；\n"
            "- 如果只是普通生活闲聊、简单常识问答或不需要查项目代码就能直接答完的轻问题，escalate_to_chief 必须为 false；\n"
            "- 当 escalate_to_chief 为 true 时，如果适合先在群里礼貌安抚一句（如“收到，我马上安排排查，有结果第一时间同步您”），可将 should_reply 设为 true 并给出简短安抚语。"
            if chief_enabled
            else ""
        )

        system_prompt = f"""
{role_desc}

你需要严格遵守“高情商、宁可少说绝不乱插嘴”的群聊旁听原则，仅输出一个合法 JSON 对象，字段如下：
{{
  "should_reply": true 或 false,
  "at_sender": true 或 false,
  "reason": "不超过25字说明为什么决定回复或保持沉默",
  "reply": "当 should_reply 为 true 时给出自然简洁的回复正文；否则必须为空字符串"{chief_schema}
}}

【必须返回 should_reply = false 的情况】
1. 群友之间普通闲聊、情绪感叹、寒暄、或发“在吗”但明显不是明确找「{self._self_name}」或你的职责；
2. 明确点名群里其他具体某人（而非「{self._self_name}」或助手）；
3. 刚才「{self._self_name}」本人已经在群里亲自接话处理了；
4. 你对是否该插嘴拿不准——凡是拿不准一律保持沉默。

【应该返回 should_reply = true 的情况】
1. 对方明确向「{self._self_name}」或助手提问、咨询、反馈问题、交代待办，且尚未被回复；
2. 对方正在顺着你（[助手回复]）上一轮的回复继续追问；
3. 消息高度命中你的专属职责描述，主动回复能直接帮上大忙。{chief_rules}

【回复风格要求】
- 口语化、自然真诚、重点清晰，控制在 250 字以内；
- 严禁使用 Markdown 表格或大量星号加粗（微信不渲染 Markdown）。
""".strip()

        user_prompt = (
            f"群聊名称：{msg.chat_name}\n"
            f"最近群聊旁听记录：\n{transcript}\n\n"
            f"最新收到的消息：\n发送人：{msg.sender}\n内容：{msg.content}\n\n"
            "请以 JSON 格式给出你的判断结果。"
        )

        data = self._llm.chat_json(user_prompt, system_prompt=system_prompt, temperature=0.2)
        if not data:
            return JudgeDecision(should_reply=False, reason="裁判解析失败保守静默")

        should_reply = bool(data.get("should_reply", False))
        reply = str(data.get("reply") or "").strip()
        reason = str(data.get("reason") or "").strip()
        at_sender = bool(data.get("at_sender", policy.at_sender))
        escalate = bool(data.get("escalate_to_chief", False)) if chief_enabled else False
        chief_summary = str(data.get("chief_summary") or "").strip() if escalate else ""

        if not should_reply or not reply or reply == "[IGNORE]":
            if escalate:
                logger.info(
                    "智能裁判静默不回群，但识别到重活需上报幕僚长 [%s/%s]: %s",
                    msg.chat_name,
                    msg.sender,
                    chief_summary[:80],
                )
            else:
                logger.info("智能裁判决定静默 [%s/%s]: %s", msg.chat_name, msg.sender, reason or "无需插嘴")
            return JudgeDecision(
                should_reply=False,
                reason=reason or "无需插嘴",
                escalate_to_chief=escalate,
                chief_summary=chief_summary,
            )

        logger.info("智能裁判决定出面回复 [%s/%s]: %s", msg.chat_name, msg.sender, reason or "命中职责")
        return JudgeDecision(
            should_reply=True,
            reply=reply,
            at_sender=at_sender,
            reason=reason or "智能裁判触发",
            escalate_to_chief=escalate,
            chief_summary=chief_summary,
        )
