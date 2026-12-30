"""macOS 零入侵双引擎消息监听器（通知中心横幅 + WeChat 4.2.0 辅助功能树）。"""

from __future__ import annotations

from collections import deque
from datetime import datetime
import hashlib
import logging
import re
import time

from wx_bot.bridge import MacOSBridge
from wx_bot.config import AppConfig
from wx_bot.listener.base import MessageListener
from wx_bot.models import IncomingMessage

logger = logging.getLogger(__name__)

# 匹配群聊通知中常见的 "发件人: 内容" 或 "[有人@我] 发件人: 内容"
_GROUP_SENDER_RE = re.compile(r"^(?:\[有人@我\]\s*)?([^:：\n]{1,32})[:：]\s*(.+)$", re.DOTALL)
_AT_ME_HINT_RE = re.compile(r"\[有人@我\]")
# 匹配 WeChat 4.2.0 实测通知格式："张三在群聊中@了你" / "张三在群聊中@了你: 帮我看看"
_WECHAT4_AT_ME_RE = re.compile(r"^(.{1,32}?)在群聊中@了你(?:[:：\s]+(.*))?$", re.DOTALL)


class MacOSZeroTouchListener(MessageListener):
    """结合 macOS 通知中心与 WeChat AX 树的零入侵监听器（不关 SIP、不读内存）。"""

    def __init__(self, cfg: AppConfig, bridge: MacOSBridge) -> None:
        self._cfg = cfg
        self._bridge = bridge
        self._allowed_chats = set(cfg.bot.allowed_chats)
        # 启动基线与近期去重滑窗
        self._seen_notif_keys: deque[tuple[float, str]] = deque()
        self._seen_ax_keys: set[str] = set()
        self._cross_engine_dedup: deque[tuple[float, str]] = deque()
        self._warmed_up = False

    def warmup(self) -> None:
        """采集初始屏幕与通知快照作为基线，不产生任何触发事件。"""
        if self._cfg.listener.enable_notifications:
            for msg in self._poll_notifications(record_only=True):
                self._mark_cross_dedup(msg.chat_name, msg.sender, msg.content)
        if self._cfg.listener.enable_wechat_ax:
            for msg in self._poll_wechat_ax(record_only=True):
                self._mark_cross_dedup(msg.chat_name, msg.sender, msg.content)
        self._warmed_up = True
        logger.info("零入侵监听器冷启动基线采集完成（历史消息已忽略）。")

    def poll(self) -> list[IncomingMessage]:
        if not self._warmed_up:
            self.warmup()
            return []

        results: list[IncomingMessage] = []
        if self._cfg.listener.enable_notifications:
            results.extend(self._poll_notifications(record_only=False))
        if self._cfg.listener.enable_wechat_ax:
            results.extend(self._poll_wechat_ax(record_only=False))

        # 跨引擎去重与白名单过滤（包含 sender，避免不同群友 20 秒内连发“收到”被误杀）
        filtered: list[IncomingMessage] = []
        for msg in results:
            if self._allowed_chats and msg.chat_name not in self._allowed_chats:
                continue
            if self._is_cross_dup(msg.chat_name, msg.sender, msg.content):
                continue
            self._mark_cross_dedup(msg.chat_name, msg.sender, msg.content)
            filtered.append(msg)
        return filtered

    # ------------------------------------------------------------------
    # 引擎 A：macOS 通知中心横幅抓取
    # ------------------------------------------------------------------

    def _poll_notifications(self, record_only: bool) -> list[IncomingMessage]:
        data = self._bridge.read_notifications()
        if not data.get("ok"):
            return []

        now = time.time()
        self._prune_deque(self._seen_notif_keys, now - 60.0)
        seen_set = {k for _, k in self._seen_notif_keys}

        messages: list[IncomingMessage] = []
        for item in data.get("items", []):
            win_title = str(item.get("window_title", "")).strip()
            # 过滤桌面小组件窗口（如 com.apple.weather::...）
            if "::" in win_title:
                continue
            texts = [str(t).strip() for t in item.get("texts", []) if str(t).strip()]
            if len(texts) < 2:
                continue

            for parsed in self.parse_notification_window(texts, window_title=win_title):
                key = self._hash_key("notif", parsed.chat_name, parsed.sender, parsed.content)
                if key in seen_set:
                    continue
                self._seen_notif_keys.append((now, key))
                seen_set.add(key)
                if not record_only:
                    messages.append(parsed)

        return messages

    def parse_notification_window(
        self, texts: list[str], window_title: str = "Notification Center"
    ) -> list[IncomingMessage]:
        """解析 macOS 通知中心窗口中的一条或多条微信通知横幅。

        实测 macOS 27 微信横幅结构：
        ["Notification Center", "微信 <会话名>, <正文>", "<会话名>", "<正文>"]
        当同一时刻堆叠多条通知时，会依次出现多组以 "微信 " / "WeChat " 开头的摘要项。
        """
        ignore_tokens = {"Notification Center", "通知中心", "现在", "刚刚", "回复", "关闭", "选项"}
        cleaned = [t for t in texts if t not in ignore_tokens]
        if not cleaned:
            return []

        results: list[IncomingMessage] = []

        # 模式 1（macOS 27 实测精确格式）：按 "微信 ..." / "WeChat ..." 摘要切分支持多条堆叠
        wx_indices = [
            i
            for i, t in enumerate(cleaned)
            if t.startswith("微信 ") or t.startswith("WeChat ") or t.startswith("微信，")
        ]
        if wx_indices:
            for pos, start_idx in enumerate(wx_indices):
                end_idx = wx_indices[pos + 1] if pos + 1 < len(wx_indices) else len(cleaned)
                chunk = cleaned[start_idx:end_idx]
                summary = chunk[0]
                if len(chunk) >= 3:
                    chat_name = chunk[1]
                    body = " ".join(chunk[2:]).strip()
                else:
                    # 仅拿到了摘要行："微信 小明, [语音] 5\""
                    rest = re.sub(r"^(?:微信|WeChat)[\s，,]+", "", summary, count=1).strip()
                    if "," in rest:
                        chat_name, body = [x.strip() for x in rest.split(",", 1)]
                    elif "，" in rest:
                        chat_name, body = [x.strip() for x in rest.split("，", 1)]
                    else:
                        continue
                msg = self._build_notification_message(chat_name, body)
                if msg is not None:
                    results.append(msg)
            return results

        # 模式 2（兼容旧版 macOS 通知格式）：["微信", "<会话名>", "<正文>"]
        legacy = self.parse_notification_texts(texts)
        if legacy is not None:
            results.append(legacy)
        return results

    def parse_notification_texts(self, texts: list[str]) -> IncomingMessage | None:
        """兼容单条旧格式通知横幅解析。"""
        has_wechat_tag = any(t in ("微信", "WeChat") for t in texts)
        clean = [
            t
            for t in texts
            if t not in ("微信", "WeChat", "Notification Center", "通知中心", "现在", "刚刚", "回复", "关闭")
        ]
        if len(clean) < 2:
            return None

        chat_name = clean[0]
        body = " ".join(clean[1:]).strip()
        if not has_wechat_tag and chat_name not in self._allowed_chats:
            return None
        return self._build_notification_message(chat_name, body)

    def _build_notification_message(self, chat_name: str, body: str) -> IncomingMessage | None:
        chat_name = chat_name.strip()
        body = body.strip()
        if not chat_name or not body:
            return None

        is_at_me = bool(_AT_ME_HINT_RE.search(body))
        self_name = self._cfg.bot.self_name
        if self_name and f"@{self_name}" in body:
            is_at_me = True

        sender = chat_name
        content = body
        m_wx4_at = _WECHAT4_AT_ME_RE.match(body)
        if m_wx4_at:
            is_at_me = True
            sender = m_wx4_at.group(1).strip()
            extra = (m_wx4_at.group(2) or "").strip()
            content = extra if extra else "在群聊中@了你"
        else:
            m = _GROUP_SENDER_RE.match(body)
            if m:
                sender = m.group(1).strip()
                content = m.group(2).strip()
                if self_name and f"@{self_name}" in content:
                    is_at_me = True
            else:
                content = _AT_ME_HINT_RE.sub("", body).strip()

        is_self = bool(self_name and sender == self_name) or chat_name == "文件传输助手"
        return IncomingMessage(
            chat_name=chat_name,
            sender=sender,
            content=content,
            is_at_me=is_at_me,
            is_self=is_self,
            source="notification",
            timestamp=datetime.now(),
            raw_id=self._hash_key("notif", chat_name, sender, content),
        )

    # ------------------------------------------------------------------
    # 引擎 B：WeChat 4.2.0 辅助功能树增量读取
    # ------------------------------------------------------------------

    def _poll_wechat_ax(self, record_only: bool) -> list[IncomingMessage]:
        data = self._bridge.read_wechat_ax()
        if not data.get("ok"):
            return []

        nodes = data.get("nodes", [])
        if not nodes:
            return []

        win_frame = data.get("window_frame") or {}
        win_x = float(win_frame.get("x", 0.0))
        win_w = float(win_frame.get("w", 1000.0))
        # 以窗口左侧约 38% 作为会话列与右侧聊天消息区的粗分界线
        split_x = win_x + win_w * 0.38

        # 推断当前激活的会话名称：优先找右侧顶部标题文本，其次用窗口标题
        active_chat = self._infer_active_chat(nodes, split_x, str(data.get("window_title", "")))
        if not active_chat:
            return []

        messages: list[IncomingMessage] = []
        for node in nodes:
            text = self._extract_node_text(node)
            if not text or len(text) < 1:
                continue
            frame = node.get("frame") or {}
            node_x = float(frame.get("x", 0.0))
            node_y = float(frame.get("y", 0.0))
            # 仅关注右侧聊天区域（避开左侧会话列表和最顶部标题栏）
            if frame and node_x < split_x:
                continue
            if text == active_chat:
                continue
            # 过滤纯时间标签，如 "22:50"、"昨天 14:20"
            if re.fullmatch(r"(?:昨天|前天|星期[一二三四五六日天])?\s*\d{1,2}:\d{2}", text):
                continue

            ax_key = self._hash_key("ax", active_chat, text)
            if ax_key in self._seen_ax_keys:
                continue
            self._seen_ax_keys.add(ax_key)
            # 防止内存无限增长
            if len(self._seen_ax_keys) > 4000:
                self._seen_ax_keys = set(list(self._seen_ax_keys)[-2000:])

            if record_only:
                continue

            # 判断气泡是否靠右（右侧通常为主号本人发出的消息）
            node_w = float(frame.get("w", 0.0))
            bubble_center = node_x + node_w * 0.5 if frame else 0.0
            right_zone_center = split_x + (win_x + win_w - split_x) * 0.55
            is_right_bubble = bool(frame and bubble_center > right_zone_center and node_y > 0)

            is_self = active_chat == "文件传输助手" or is_right_bubble
            self_name = self._cfg.bot.self_name
            is_at_me = bool(self_name and f"@{self_name}" in text) or "[有人@我]" in text
            sender = (self_name or "我") if is_self else active_chat

            messages.append(
                IncomingMessage(
                    chat_name=active_chat,
                    sender=sender,
                    content=text,
                    is_at_me=is_at_me,
                    is_self=is_self,
                    source="wechat_ax",
                    timestamp=datetime.now(),
                    raw_id=ax_key,
                )
            )

        return messages

    def _infer_active_chat(self, nodes: list[dict], split_x: float, window_title: str) -> str:
        """从右侧顶部节点或白名单匹配当前打开的聊天窗口名。"""
        candidates: list[tuple[float, str]] = []
        for node in nodes:
            text = self._extract_node_text(node)
            if not text:
                continue
            frame = node.get("frame") or {}
            x = float(frame.get("x", 0.0))
            y = float(frame.get("y", 99999.0))
            if x >= split_x:
                # 若直接命中白名单会话名，优先采用（剥离群人数后缀如 "测试小群 (5)"）
                base = re.sub(r"\s*\(\d+\)\s*$", "", text).strip()
                if base in self._allowed_chats:
                    return base
                candidates.append((y, base))

        if candidates:
            candidates.sort(key=lambda pair: pair[0])
            top_name = candidates[0][1]
            if top_name and top_name not in ("微信", "WeChat"):
                return top_name

        clean_win = re.sub(r"\s*\(\d+\)\s*$", "", window_title).strip()
        if clean_win and clean_win not in ("微信", "WeChat"):
            return clean_win
        return ""

    @staticmethod
    def _extract_node_text(node: dict) -> str:
        for field in ("value", "title", "description"):
            val = str(node.get(field, "")).strip()
            if val:
                return val
        return ""

    # ------------------------------------------------------------------
    # 跨引擎去重辅助
    # ------------------------------------------------------------------

    @staticmethod
    def _hash_key(*parts: str) -> str:
        raw = "::".join(p.strip() for p in parts)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def _prune_deque(dq: deque[tuple[float, str]], cutoff: float) -> None:
        while dq and dq[0][0] < cutoff:
            dq.popleft()

    def _is_cross_dup(self, chat_name: str, sender: str, content: str) -> bool:
        now = time.time()
        self._prune_deque(self._cross_engine_dedup, now - 20.0)
        key = self._hash_key("cross", chat_name, sender, content)
        return any(k == key for _, k in self._cross_engine_dedup)

    def _mark_cross_dedup(self, chat_name: str, sender: str, content: str) -> None:
        now = time.time()
        self._prune_deque(self._cross_engine_dedup, now - 20.0)
        key = self._hash_key("cross", chat_name, sender, content)
        self._cross_engine_dedup.append((now, key))
