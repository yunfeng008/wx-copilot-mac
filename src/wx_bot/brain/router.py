"""消息路由器：内置控制指令、静默旁听记忆、人工接管识别、规则引擎、智能裁判、安全脚本与 AI 调度。"""

from __future__ import annotations

import logging
import shlex
import time

from wx_bot.brain.archive import ChatArchive, parse_time_bound
from wx_bot.brain.judge import SmartGroupJudge
from wx_bot.brain.llm import LLMClient
from wx_bot.brain.memory import ConversationMemory
from wx_bot.brain.script_runner import ScriptRunner
from wx_bot.chief_bridge import ChiefOfStaffBridge
from wx_bot.config import AppConfig, ChatPolicyConfig, RuleConfig
from wx_bot.event_log import EventLog
from wx_bot.models import IncomingMessage, OutgoingAction
from wx_bot.safety import SafetyGuard

logger = logging.getLogger(__name__)


class MessageRouter:
    """将标准化入站消息转化为 0~N 条出站动作（支持静默记忆与智能裁判）。"""

    def __init__(
        self,
        cfg: AppConfig,
        safety: SafetyGuard,
        llm: LLMClient,
        scripts: ScriptRunner,
        memory: ConversationMemory | None = None,
        chief: ChiefOfStaffBridge | None = None,
        event_log: EventLog | None = None,
        archive: ChatArchive | None = None,
    ) -> None:
        self._cfg = cfg
        self._safety = safety
        self._llm = llm
        self._scripts = scripts
        self._memory = memory
        self._chief = chief
        self._event_log = event_log
        self._archive = archive or (memory.archive if memory is not None else None)
        self._judge = SmartGroupJudge(
            llm=llm,
            self_name=cfg.bot.self_name,
            max_context_messages=cfg.llm.max_context_messages,
        )
        self._admin_senders = set(cfg.bot.admin_senders)
        if cfg.bot.self_name:
            self._admin_senders.add(cfg.bot.self_name)

    def _is_admin(self, msg: IncomingMessage) -> bool:
        return msg.is_self or msg.sender in self._admin_senders or msg.chat_name == "文件传输助手"

    def handle(self, msg: IncomingMessage) -> list[OutgoingAction]:
        content = msg.content.strip()
        if not content:
            return []

        # 1. 防死循环：过滤机器人自己刚发出去的回声消息
        if self._safety.is_bot_echo(msg.chat_name, content):
            logger.debug("忽略机器人自身回声消息: [%s] %s", msg.chat_name, content[:40])
            return []

        # 2. 静默旁听记录：所有非控制指令的合法消息都默默存入该群记忆与永久归档，供后续上下文与检索总结使用
        if self._memory is not None and not content.startswith("/"):
            self._memory.add_message(
                msg.chat_name,
                msg.sender,
                content,
                is_self=msg.is_self,
                is_bot=False,
                is_at_me=msg.is_at_me,
                source=msg.source,
            )

        # 3. 管理员内置控制指令（暂停、恢复、状态、定时清单、记忆查看、远程群发/@人）
        if self._is_admin(msg) and content.startswith("/"):
            admin_actions = self._handle_admin_command(msg, content)
            if admin_actions is not None:
                return admin_actions

        # 4. 主号本人在普通群里手动发了非指令消息 -> 触发该群人工接管静默期
        prefix = self._cfg.bot.command_prefix
        is_bot_cmd = content.startswith(prefix)
        if msg.is_self and not is_bot_cmd and msg.chat_name != "文件传输助手":
            minutes = self._safety.mark_human_takeover(msg.chat_name)
            if minutes > 0:
                logger.info("检测到主人手动在 [%s] 发言，该群自动进入人工接管静默 %d 分钟。", msg.chat_name, minutes)
                if self._event_log is not None:
                    self._event_log.append(
                        "safety.human_takeover",
                        chat_name=msg.chat_name,
                        sender=msg.sender,
                        summary=f"主人手动发言，触发人工接管静默 {minutes} 分钟",
                    )
            return []

        # 5. 全局暂停拦截（管理员用 /resume 可恢复）
        if self._safety.is_paused():
            logger.debug("机器人当前处于全局暂停状态，忽略消息: [%s]", msg.chat_name)
            return []

        # 6. 群级人工接管拦截（除非主人显式用 /bot 前缀主动唤醒）
        if not (msg.is_self and is_bot_cmd):
            if self._safety.is_blocked_by_takeover(msg.chat_name, is_schedule=False):
                logger.debug("会话 [%s] 处于人工接管期，机器人保持静默。", msg.chat_name)
                return []

        # 7. 主动派任务（/bot ... 或 在“文件传输助手”直接发消息）
        if is_bot_cmd or msg.chat_name == "文件传输助手":
            task_text = content[len(prefix) :].strip() if is_bot_cmd else content
            return self._handle_task_request(msg, task_text)

        # 8. 固定规则引擎（优先级高于智能裁判，支持 require_at 与 use_llm 动态回复）
        rule = self._match_rule(msg)
        if rule is not None:
            reply_text = self._render_rule_reply(msg, rule)
            at_users = [msg.sender] if (rule.at_sender and msg.sender and msg.sender != msg.chat_name) else []
            return [
                OutgoingAction(
                    chat_name=msg.chat_name,
                    text=reply_text,
                    at_users=at_users,
                    priority=10,
                    reason=f"命中规则:{rule.name}",
                )
            ]

        # 9. 群内有人明确 @我 -> 结合群聊静默旁听上下文调用 DeepSeek 回复（若开启幕僚长联动同时检测是否需派单）
        policy = self._cfg.get_chat_policy(msg.chat_name)
        if msg.is_at_me:
            if not self._llm.enabled:
                logger.info("检测到群聊 [%s] 中 %s @了你，但未命中固定规则且大模型未启用，暂不回复。", msg.chat_name, msg.sender)
                return []
            if policy.chief_mode != "off" and self._chief is not None and self._chief.enabled:
                decision = self._judge.evaluate(msg, policy, self._memory)
                if decision.escalate_to_chief:
                    self._escalate_to_chief(msg, policy, decision.chief_summary)
                if decision.should_reply:
                    at_users = [msg.sender] if (decision.at_sender and msg.sender and msg.sender != msg.chat_name) else []
                    return [
                        OutgoingAction(
                            chat_name=msg.chat_name,
                            text=decision.reply,
                            at_users=at_users,
                            priority=10,
                            reason=f"被@触发(幕僚长联动):{decision.reason}",
                        )
                    ]
            reply = self._reply_with_group_context(msg, explicit_at=True)
            at_users = [msg.sender] if (msg.sender and msg.sender != msg.chat_name) else []
            return [
                OutgoingAction(
                    chat_name=msg.chat_name,
                    text=reply,
                    at_users=at_users,
                    priority=10,
                    reason="群内被@触发DeepSeek回复",
                )
            ]

        # 10. 按群智能旁听策略（strict / smart / always_ai）
        if policy.mode == "strict" or not self._llm.enabled:
            return []

        if policy.mode == "always_ai":
            reply = self._reply_with_group_context(msg, explicit_at=False, role_hint=policy.role_hint)
            at_users = [msg.sender] if (policy.at_sender and msg.sender and msg.sender != msg.chat_name) else []
            return [
                OutgoingAction(
                    chat_name=msg.chat_name,
                    text=reply,
                    at_users=at_users,
                    priority=12,
                    reason=f"全群AI托管:{msg.chat_name}",
                )
            ]

        if policy.mode == "smart":
            decision = self._judge.evaluate(msg, policy, self._memory)
            if decision.escalate_to_chief and policy.chief_mode != "off":
                self._escalate_to_chief(msg, policy, decision.chief_summary)
            if not decision.should_reply:
                return []
            # 防抢话防抖：稍等几秒确认主人没有亲自下场回复，再真正推送发送队列
            if policy.smart_debounce_sec > 0:
                time.sleep(policy.smart_debounce_sec)
                if self._safety.is_paused() or self._safety.is_blocked_by_takeover(msg.chat_name, is_schedule=False):
                    logger.info("防抢话防抖期间检测到主人已接管 [%s]，取消插嘴。", msg.chat_name)
                    return []
            at_users = [msg.sender] if (decision.at_sender and msg.sender and msg.sender != msg.chat_name) else []
            return [
                OutgoingAction(
                    chat_name=msg.chat_name,
                    text=decision.reply,
                    at_users=at_users,
                    priority=12,
                    reason=f"智能裁判:{decision.reason}",
                )
            ]

        return []

    def _escalate_to_chief(self, msg: IncomingMessage, policy: ChatPolicyConfig, summary: str) -> None:
        """将识别到的真实业务工单自动上报给本机控制塔（默认 127.0.0.1:8099）。"""
        if self._chief is None or not self._chief.enabled:
            return
        transcript = (
            self._memory.format_transcript(msg.chat_name, limit=20)
            if self._memory is not None
            else f"{msg.sender}: {msg.content}"
        )
        self._chief.escalate(
            chat_name=msg.chat_name,
            sender=msg.sender,
            content=msg.content,
            summary=summary or msg.content[:120],
            transcript=transcript,
            project_hint=policy.chief_project,
            mode=policy.chief_mode,
            cooldown_sec=policy.chief_cooldown_sec,
        )

    # ------------------------------------------------------------------
    # 带群聊静默上下文的 DeepSeek 回复构建
    # ------------------------------------------------------------------

    def _reply_with_group_context(
        self,
        msg: IncomingMessage,
        *,
        explicit_at: bool,
        role_hint: str = "",
    ) -> str:
        policy = self._cfg.get_chat_policy(msg.chat_name)
        effective_role = role_hint or policy.role_hint
        transcript = (
            self._memory.format_transcript(
                msg.chat_name,
                limit=self._cfg.llm.max_context_messages,
                exclude_last=True,
            )
            if self._memory is not None
            else ""
        )

        clean_content = msg.content.strip()
        if self._cfg.bot.self_name:
            clean_content = clean_content.replace(f"@{self._cfg.bot.self_name}", "").strip()

        if explicit_at and (not clean_content or clean_content == "在群聊中@了你"):
            prompt = (
                f"群聊「{msg.chat_name}」最近记录：\n{transcript}\n\n"
                f"成员「{msg.sender}」刚刚在群里 @ 了你（微信通知未附带同行文字）。"
                "请结合上面的最近聊天上下文判断他大概率想问什么；如果上下文有明确未回答的问题就直接帮他解答，"
                "如果上下文看不出问题，就简短自然地回应一句表示你在、问有什么需要帮忙的。"
            )
        else:
            ctx_part = f"群聊「{msg.chat_name}」最近旁听记录：\n{transcript}\n\n" if transcript else ""
            prompt = f"{ctx_part}成员「{msg.sender}」刚说：{clean_content}\n请自然、简洁地回复他。"

        sys_override = self._cfg.llm.system_prompt
        if effective_role:
            sys_override = f"{sys_override}\n\n当前群专属职责与人设：{effective_role}"

        return self._llm.chat(prompt, session_key=None, system_override=sys_override)

    def _render_rule_reply(self, msg: IncomingMessage, rule: RuleConfig) -> str:
        if not rule.use_llm or not self._llm.enabled:
            return rule.reply
        transcript = (
            self._memory.format_transcript(msg.chat_name, limit=15, exclude_last=True)
            if self._memory is not None
            else ""
        )
        prompt = (
            f"群聊「{msg.chat_name}」最近记录：\n{transcript}\n\n"
            f"成员「{msg.sender}」说：{msg.content}\n"
            f"请按以下要求生成简短自然的回复：{rule.reply}"
        )
        return self._llm.chat(prompt, session_key=None)

    # ------------------------------------------------------------------
    # 管理员控制指令
    # ------------------------------------------------------------------

    def _handle_admin_command(self, msg: IncomingMessage, content: str) -> list[OutgoingAction] | None:
        parts = content.split(maxsplit=1)
        cmd = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "/pause":
            self._safety.pause()
            return [
                OutgoingAction(
                    chat_name=msg.chat_name,
                    text="已全局暂停，现在完全由你接管。需要恢复时发送 /resume。",
                    priority=1,
                    reason="指令:pause",
                )
            ]

        if cmd == "/resume":
            self._safety.resume()
            self._safety.clear_human_takeover(msg.chat_name)
            return [
                OutgoingAction(
                    chat_name=msg.chat_name,
                    text="已恢复运行，并解除当前会话的人工接管静默。",
                    priority=1,
                    reason="指令:resume",
                )
            ]

        if cmd == "/takeover":
            minutes = self._cfg.safety.human_takeover_minutes
            if rest.isdigit():
                minutes = int(rest)
            self._safety.mark_human_takeover(msg.chat_name, minutes=minutes)
            return [
                OutgoingAction(
                    chat_name=msg.chat_name,
                    text=f"当前会话已切入人工接管静默 {minutes} 分钟。",
                    priority=1,
                    reason="指令:takeover",
                )
            ]

        if cmd == "/memory":
            target = rest or msg.chat_name
            if self._memory is None:
                text = "当前未启用群聊记忆模块。"
            else:
                text = f"会话「{target}」最近旁听记忆：\n" + self._memory.format_transcript(target, limit=10)
            return [OutgoingAction(chat_name=msg.chat_name, text=text, priority=1, reason="指令:memory")]

        if cmd == "/search":
            if self._archive is None:
                text = "当前未启用永久聊天归档模块。"
            elif not rest:
                text = "用法：/search 群名 | 关键词  或  /search 关键词（默认搜当前群/全部群）"
            else:
                target_chat = ""
                q_str = rest
                if "|" in rest:
                    target_chat, q_str = [x.strip() for x in rest.split("|", 1)]
                else:
                    toks = rest.split(maxsplit=1)
                    if len(toks) == 2 and toks[0] in self._cfg.bot.allowed_chats:
                        target_chat, q_str = toks[0], toks[1].strip()
                    elif msg.chat_name != "文件传输助手":
                        target_chat = msg.chat_name
                hits = self._archive.search(q_str, chat_name=target_chat, limit=12)
                if not hits:
                    scope = f"群「{target_chat}」" if target_chat else "全部归档群"
                    text = f"在{scope}中未检索到包含「{q_str}」的记录。"
                else:
                    hits_asc = list(reversed(hits))
                    lines = [f"[{h.timestamp}] ({h.chat_name}) {h.sender}: {h.content}" for h in hits_asc]
                    text = f"检索「{q_str}」命中 {len(hits_asc)} 条：\n" + "\n".join(lines)
            return [OutgoingAction(chat_name=msg.chat_name, text=text, priority=1, reason="指令:search")]

        if cmd == "/history":
            if self._archive is None:
                text = "当前未启用永久聊天归档模块。"
            else:
                target_chat = msg.chat_name
                since_arg: str | None = "today"
                limit_num = 30
                toks = rest.split()
                if toks:
                    if toks[0] in self._cfg.bot.allowed_chats or len(toks) >= 2:
                        target_chat = toks[0]
                        toks = toks[1:]
                if toks:
                    if toks[0].isdigit():
                        limit_num = max(5, min(100, int(toks[0])))
                        since_arg = None
                    elif parse_time_bound(toks[0]) is not None:
                        since_arg = toks[0]
                entries = self._archive.get_history(target_chat, since=since_arg, limit=limit_num)
                if not entries:
                    text = f"群「{target_chat}」暂无对应归档记录。"
                else:
                    text = f"群「{target_chat}」归档记录（{len(entries)} 条）：\n" + self._archive.format_transcript(
                        entries, max_chars=2400
                    )
            return [OutgoingAction(chat_name=msg.chat_name, text=text, priority=1, reason="指令:history")]

        if cmd == "/summary":
            if self._archive is None:
                text = "当前未启用永久聊天归档模块。"
            else:
                target_chat = msg.chat_name
                since_arg = "today"
                focus_q = ""
                if "|" in rest:
                    segs = [x.strip() for x in rest.split("|")]
                    if segs and segs[0]:
                        target_chat = segs[0]
                    if len(segs) >= 2 and segs[1]:
                        if parse_time_bound(segs[1]) is not None:
                            since_arg = segs[1]
                            focus_q = " ".join(segs[2:]).strip()
                        else:
                            focus_q = " ".join(segs[1:]).strip()
                elif rest:
                    toks = rest.split()
                    if toks[0] in self._cfg.bot.allowed_chats or target_chat == "文件传输助手":
                        target_chat = toks[0]
                        toks = toks[1:]
                    if toks and parse_time_bound(toks[0]) is not None:
                        since_arg = toks[0]
                        toks = toks[1:]
                    focus_q = " ".join(toks).strip()
                res = self._archive.summarize(self._llm, target_chat, since=since_arg, query=focus_q, limit=300)
                text = str(res.get("summary") or res.get("error") or "总结失败")
            return [OutgoingAction(chat_name=msg.chat_name, text=text, priority=1, reason="指令:summary")]

        if cmd == "/clear":
            target = rest or msg.chat_name
            if self._memory is not None:
                self._memory.clear(target)
            self._llm.clear_history(target)
            return [
                OutgoingAction(
                    chat_name=msg.chat_name,
                    text=f"已清空会话「{target}」的旁听记忆与对话历史。",
                    priority=1,
                    reason="指令:clear",
                )
            ]

        if cmd == "/status":
            snap = self._safety.snapshot()
            takeover_str = (
                ", ".join(f"{k}({v}s)" for k, v in snap.active_takeovers.items())
                if snap.active_takeovers
                else "无"
            )
            enabled_jobs = sum(1 for s in self._cfg.schedules if s.enabled)
            llm_info = f"{self._cfg.llm.model}" if self._llm.enabled else "未启用"
            policy = self._cfg.get_chat_policy(msg.chat_name)
            status_text = (
                f"状态：{'已暂停' if snap.paused else '运行中'} | 模式：{'演练' if self._cfg.bot.dry_run else '真实'}\n"
                f"大模型：{llm_info} | 当前会话策略：{policy.mode}\n"
                f"人工接管中：{takeover_str}\n"
                f"已发送：近1分钟 {snap.sends_last_minute}/{self._cfg.safety.max_sends_per_minute}，"
                f"今日 {snap.sends_today}/{self._cfg.safety.max_sends_per_day}\n"
                f"定时任务：{enabled_jobs} 个已启用"
            )
            return [
                OutgoingAction(
                    chat_name=msg.chat_name,
                    text=status_text,
                    priority=1,
                    reason="指令:status",
                )
            ]

        if cmd == "/hub":
            if self._chief is None or not self._chief.enabled:
                text = "当前未启用幕僚长控制塔联动。"
            else:
                _ok, text = self._chief.get_hub_summary()
            return [OutgoingAction(chat_name=msg.chat_name, text=text, priority=1, reason="指令:hub")]

        if cmd in ("/approve", "/reject"):
            if self._chief is None or not self._chief.enabled:
                text = "当前未启用幕僚长控制塔联动。"
            else:
                decision = "approve" if cmd == "/approve" else "reject"
                tid = ""
                fb = ""
                if rest:
                    toks = rest.split(maxsplit=1)
                    if toks[0].upper().startswith("T") and len(toks[0]) >= 8:
                        tid = toks[0]
                        fb = toks[1].strip() if len(toks) > 1 else ""
                    else:
                        fb = rest
                _ok, text = self._chief.respond_hub_ticket(decision=decision, ticket_id=tid, feedback=fb)
            return [OutgoingAction(chat_name=msg.chat_name, text=text, priority=1, reason=f"指令:{cmd.lstrip('/')}")]

        if cmd == "/breakers":
            if self._chief is None or not self._chief.enabled:
                text = "当前未启用幕僚长控制塔联动。"
            else:
                toks = rest.split()
                if toks and toks[0].lower() in ("reset", "clear", "复位"):
                    target_ag = toks[1] if len(toks) > 1 else ""
                    _ok, text = self._chief.get_or_reset_breakers(reset=True, agent=target_ag)
                else:
                    _ok, text = self._chief.get_or_reset_breakers(reset=False)
            return [OutgoingAction(chat_name=msg.chat_name, text=text, priority=1, reason="指令:breakers")]

        if cmd == "/jobs":
            lines = []
            for job in self._cfg.schedules:
                flag = "✅" if job.enabled else "⏸️"
                lines.append(f"{flag} {job.name} | {job.cron} -> {job.chat}")
            text = "定时任务列表：\n" + ("\n".join(lines) if lines else "暂无配置")
            return [OutgoingAction(chat_name=msg.chat_name, text=text, priority=1, reason="指令:jobs")]

        # 远程代发指令：/send 目标群 | 消息正文
        if cmd == "/send" and "|" in rest:
            target_chat, body = [x.strip() for x in rest.split("|", 1)]
            if target_chat and body:
                return [
                    OutgoingAction(
                        chat_name=target_chat,
                        text=body,
                        priority=5,
                        reason=f"主人远程代发:{target_chat}",
                    )
                ]

        # 远程艾特代发指令：/at 目标群 | 成员名(逗号分隔)或all | 消息正文
        if cmd == "/at" and rest.count("|") >= 2:
            target_chat, who, body = [x.strip() for x in rest.split("|", 2)]
            if target_chat and who:
                at_all = who.lower() in ("all", "所有人", "@所有人")
                at_users = [] if at_all else [u.strip() for u in who.split(",") if u.strip()]
                return [
                    OutgoingAction(
                        chat_name=target_chat,
                        text=body,
                        at_users=at_users,
                        at_all=at_all,
                        priority=5,
                        reason=f"主人远程艾特代发:{target_chat}",
                    )
                ]

        if cmd == self._cfg.bot.command_prefix.lower():
            return None
        return None

    # ------------------------------------------------------------------
    # 任务请求处理（白名单脚本 + DeepSeek 对话 + 群总结）
    # ------------------------------------------------------------------

    def _handle_task_request(self, msg: IncomingMessage, task_text: str) -> list[OutgoingAction]:
        if not task_text:
            return [
                OutgoingAction(
                    chat_name=msg.chat_name,
                    text=(
                        "可用指令：\n"
                        f"• {self._cfg.bot.command_prefix} <问题>：调用 DeepSeek 回答（自动带群上下文）\n"
                        f"• {self._cfg.bot.command_prefix} summary [群名]：总结指定群最近聊天要点\n"
                        f"• {self._cfg.bot.command_prefix} scripts：查看本机白名单脚本\n"
                        f"• {self._cfg.bot.command_prefix} run <脚本名>：执行白名单脚本\n"
                        "• /send 群名 | 内容 或 /at 群名 | 人名或all | 内容\n"
                        "• /hub /approve [工单号] /reject [工单号] /breakers [reset]\n"
                        "• /memory [群名] /clear [群名] /pause /resume /status /jobs"
                    ),
                    priority=5,
                    reason="帮助信息",
                )
            ]

        lower = task_text.lower()
        if lower == "scripts":
            items = self._scripts.list_scripts()
            lines = [f"• {s.name}：{s.description or ' '.join(s.command)}" for s in items]
            text = "已授权本机脚本：\n" + ("\n".join(lines) if lines else "暂无可用脚本")
            return [OutgoingAction(chat_name=msg.chat_name, text=text, priority=5, reason="列出脚本")]

        # 一键总结指定群的静默旁听记录（例如：/bot summary 家人）
        if lower == "summary" or lower.startswith("summary "):
            target_chat = task_text[7:].strip() or msg.chat_name
            if self._memory is None:
                return [OutgoingAction(chat_name=msg.chat_name, text="未启用记忆模块，无法总结。", priority=5, reason="总结失败")]
            transcript = self._memory.format_transcript(target_chat, limit=self._cfg.llm.max_context_messages)
            prompt = (
                f"请用 3~5 条简明要点总结微信群「{target_chat}」的最近聊天内容，"
                f"重点标出需要我跟进或回复的事项：\n\n{transcript}"
            )
            reply = self._llm.chat(prompt, session_key=None)
            return [OutgoingAction(chat_name=msg.chat_name, text=reply, priority=6, reason=f"群总结:{target_chat}")]

        if lower.startswith("run "):
            if not self._is_admin(msg):
                return [
                    OutgoingAction(
                        chat_name=msg.chat_name,
                        text="安全拦截：仅限主人或管理员执行本机脚本任务。",
                        priority=5,
                        reason="脚本权限拦截",
                    )
                ]
            try:
                tokens = shlex.split(task_text[4:].strip())
            except ValueError as exc:
                return [
                    OutgoingAction(
                        chat_name=msg.chat_name,
                        text=f"参数解析失败：{exc}",
                        priority=5,
                        reason="脚本参数错误",
                    )
                ]
            if not tokens:
                return [
                    OutgoingAction(
                        chat_name=msg.chat_name,
                        text="请指定要执行的脚本名，例如：/bot run disk",
                        priority=5,
                        reason="缺少脚本名",
                    )
                ]
            script_name, extra = tokens[0], tokens[1:]
            ok, output = self._scripts.run(script_name, extra_args=extra)
            header = f"脚本 [{script_name}] {'成功' if ok else '失败'}：\n"
            return [
                OutgoingAction(
                    chat_name=msg.chat_name,
                    text=header + output,
                    priority=5,
                    reason=f"脚本执行:{script_name}",
                )
            ]

        # 其余交由 DeepSeek 处理（如果在某群里调用，顺带附带该群最近静默上下文）
        prompt = task_text
        if self._memory is not None and msg.chat_name != "文件传输助手":
            transcript = self._memory.format_transcript(msg.chat_name, limit=15, exclude_last=True)
            if "暂无更早" not in transcript:
                prompt = f"以下是群聊「{msg.chat_name}」最近上下文供参考：\n{transcript}\n\n我的请求：{task_text}"
        reply = self._llm.chat(prompt, session_key=msg.chat_name)
        return [
            OutgoingAction(
                chat_name=msg.chat_name,
                text=reply,
                priority=8,
                reason="AI任务回复",
            )
        ]

    # ------------------------------------------------------------------
    # 固定规则匹配（支持 require_at 防误判）
    # ------------------------------------------------------------------

    def _match_rule(self, msg: IncomingMessage) -> RuleConfig | None:
        for rule in self._cfg.rules:
            if not rule.enabled:
                continue
            if rule.require_at and not msg.is_at_me:
                continue
            if rule.chats and msg.chat_name not in rule.chats:
                continue
            if rule.senders and msg.sender not in rule.senders:
                continue
            if rule.keywords:
                if not any(kw in msg.content for kw in rule.keywords):
                    continue
            return rule
        return None
