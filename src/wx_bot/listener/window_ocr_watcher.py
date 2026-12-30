"""后台无焦点微信窗口 OCR 增量巡检器（防漏消息核心引擎）。

工作原理：
1. 调用 Swift 桥接器的 read-chat-windows（基于 macOS ScreenCaptureKit 独立窗口截图 + Vision OCR），
   无需激活微信、不抢鼠标键盘焦点，即使窗口被其他软件遮挡在后台也能稳定抓取；
2. 将带归一化坐标的 OCR 文本块解析为有序聊天气泡（按左右位置区分群友/主人本人，合并多行长文本）；
3. 首次见到某群窗口时将当前一屏静默归档进 ChatArchive（不触发任何自动回复），后续仅增量入库新气泡；
4. 检测到主人自己在群里发了新消息时，同步更新内存记忆并触发人工接管静默，避免机器人抢话。
"""

from __future__ import annotations

from dataclasses import dataclass
from collections import deque
import hashlib
import logging
import re
import time
from typing import Any

from wx_bot.brain.archive import ChatArchive, normalize_for_dedup
from wx_bot.brain.memory import ConversationMemory
from wx_bot.bridge import MacOSBridge
from wx_bot.config import AppConfig
from wx_bot.safety import SafetyGuard

logger = logging.getLogger(__name__)

_TIME_DIVIDER_RE = re.compile(
    r"^(?:"
    r"(?:\d{4}年\d{1,2}月\d{1,2}日\s*)?"
    r"(?:昨天|前天|今天|星期[一二三四五六日天]|周[一二三四五六日天])?\s*"
    r"(?:上午|下午|凌晨|中午|晚上)?\s*\d{1,2}:\d{2}"
    r"|\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?"
    r")$"
)
_SYSTEM_NOTICE_RE = re.compile(
    r"(?:撤回了一条消息|加入了群聊|移出了群聊|修改群名为|拍了拍|以上是打招呼的内容|以下为新消息|开启了朋友验证|已成为好友|邀请.+加入群聊)"
)
_GROUP_COUNT_SUFFIX_RE = re.compile(r"\s*[\(（]\d+[\)）]\s*$")


@dataclass(slots=True)
class OCRBubble:
    """从单帧窗口 OCR 解析出的单条聊天气泡。"""

    sender: str
    content: str
    is_self: bool
    is_at_me: bool = False


def strip_group_count(title: str) -> str:
    return _GROUP_COUNT_SUFFIX_RE.sub("", (title or "").strip()).strip()


def match_allowed_chat(raw_title: str, allowed_chats: list[str]) -> str:
    """将窗口标题或顶部 OCR 群名匹配回白名单中的规范群名。"""
    cleaned = strip_group_count(raw_title)
    if not cleaned:
        return ""
    if cleaned in allowed_chats:
        return cleaned
    norm_title = normalize_for_dedup(cleaned)
    if not norm_title:
        return ""
    for chat in allowed_chats:
        norm_chat = normalize_for_dedup(strip_group_count(chat))
        if not norm_chat:
            continue
        if norm_title == norm_chat:
            return chat
    # 兜底：OCR 偶发丢失末尾 1~2 个符号或截断长群名时做较严格前缀/包含匹配（长度 >= 4）
    if len(norm_title) >= 4:
        for chat in allowed_chats:
            norm_chat = normalize_for_dedup(strip_group_count(chat))
            if len(norm_chat) >= 4 and (norm_title.startswith(norm_chat) or norm_chat.startswith(norm_title)):
                return chat
    return ""


def _is_noise_center_line(text: str, min_x: float, max_x: float) -> bool:
    t = text.strip()
    if not t:
        return True
    if _TIME_DIVIDER_RE.match(t):
        return True
    center_x = (min_x + max_x) * 0.5
    if 0.28 <= center_x <= 0.72 and _SYSTEM_NOTICE_RE.search(t):
        return True
    return False


def _merge_same_visual_row(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将处于同一视觉水平线的多个 OCR 碎片按从左到右拼合为单行。"""
    valid: list[dict[str, Any]] = []
    for b in blocks:
        text = str(b.get("text", "")).strip()
        if not text:
            continue
        valid.append(
            {
                "text": text,
                "min_x": float(b.get("min_x", 0.0)),
                "max_x": float(b.get("max_x", 0.0)),
                "mid_y": float(b.get("mid_y", 0.0)),
                "height": max(0.008, float(b.get("height", 0.024))),
            }
        )
    if not valid:
        return []

    # Vision 坐标系 mid_y 越大越靠上，按从上到下排序
    valid.sort(key=lambda item: (-item["mid_y"], item["min_x"]))
    rows: list[list[dict[str, Any]]] = []
    for item in valid:
        placed = False
        if rows:
            last_row = rows[-1]
            ref_y = sum(x["mid_y"] for x in last_row) / len(last_row)
            ref_h = max(x["height"] for x in last_row)
            if abs(item["mid_y"] - ref_y) <= max(ref_h, item["height"]) * 0.55:
                # 避免把同一高度上分别在极左和极右的不同元素错拼在一起
                if item["min_x"] - last_row[-1]["max_x"] <= 0.28:
                    last_row.append(item)
                    placed = True
        if not placed:
            rows.append([item])

    merged: list[dict[str, Any]] = []
    for row in rows:
        row.sort(key=lambda x: x["min_x"])
        text = " ".join(x["text"] for x in row).strip()
        merged.append(
            {
                "text": text,
                "min_x": min(x["min_x"] for x in row),
                "max_x": max(x["max_x"] for x in row),
                "mid_y": sum(x["mid_y"] for x in row) / len(row),
                "height": max(x["height"] for x in row),
            }
        )
    return merged


def _classify_side(min_x: float, max_x: float) -> str:
    """根据水平归一化坐标区分左气泡（群友）与右气泡（主人本人）。"""
    # 微信右气泡靠右侧头像左侧对齐，通常 max_x 在 0.80~0.93 之间；左气泡 min_x 在 0.06~0.20 之间
    if min_x >= 0.42:
        return "right"
    if max_x >= 0.82 and min_x >= 0.20:
        return "right"
    if min_x <= 0.30:
        return "left"
    center_x = (min_x + max_x) * 0.5
    return "right" if center_x >= 0.56 else "left"


def _looks_like_group_sender_line(first: dict[str, Any], second: dict[str, Any]) -> bool:
    """启发式判断左侧气泡第一行是否为群成员昵称标签。"""
    t = first["text"].strip()
    if not t or len(t) > 22:
        return False
    if any(ch in t for ch in ("。", "！", "？", "!", "?", "；", ";", "\n")):
        return False
    # 群昵称通常紧贴左气泡左缘、宽度较窄，且字号小于或略小于正文
    if first["max_x"] > 0.56:
        return False
    if abs(first["min_x"] - second["min_x"]) > 0.10:
        return False
    smaller_font = first["height"] <= second["height"] * 0.92
    much_narrower = second["max_x"] >= first["max_x"] + 0.07
    return smaller_font or much_narrower


def parse_ocr_blocks_to_bubbles(
    blocks: list[dict[str, Any]],
    *,
    chat_name: str,
    self_name: str = "",
) -> list[OCRBubble]:
    """将单个微信窗口的一帧 OCR 坐标块解析为从上到下有序的聊天气泡列表。"""
    rows = _merge_same_visual_row(blocks)
    if not rows:
        return []

    filtered: list[dict[str, Any]] = []
    for row in rows:
        if _is_noise_center_line(row["text"], row["min_x"], row["max_x"]):
            continue
        row["side"] = _classify_side(row["min_x"], row["max_x"])
        filtered.append(row)

    if not filtered:
        return []

    # 按归属边与垂直行距将紧密相邻的行聚成气泡组
    groups: list[list[dict[str, Any]]] = []
    for row in filtered:
        if not groups:
            groups.append([row])
            continue
        prev = groups[-1][-1]
        gap_y = prev["mid_y"] - row["mid_y"]
        line_h = max(prev["height"], row["height"], 0.022)
        same_side = prev["side"] == row["side"]
        # 同一气泡的多行正文（或昵称 + 首行正文）通常间距 <= 2.15 倍行高；跨气泡会拉开明显空白
        if same_side and 0.0 <= gap_y <= line_h * 2.15:
            groups[-1].append(row)
        else:
            groups.append([row])

    bubbles: list[OCRBubble] = []
    owner_name = (self_name or "").strip() or "我"
    for grp in groups:
        side = grp[0]["side"]
        is_self = side == "right"
        if is_self:
            sender = owner_name
            content = "\n".join(x["text"] for x in grp).strip()
        else:
            if len(grp) >= 2 and _looks_like_group_sender_line(grp[0], grp[1]):
                sender = grp[0]["text"].strip()
                content = "\n".join(x["text"] for x in grp[1:]).strip()
            else:
                sender = chat_name
                content = "\n".join(x["text"] for x in grp).strip()

        if not content:
            continue
        is_at_me = bool(self_name and f"@{self_name}" in content) or "[有人@我]" in content
        bubbles.append(
            OCRBubble(
                sender=sender,
                content=content,
                is_self=is_self,
                is_at_me=is_at_me,
            )
        )
    return bubbles


class WindowOCRWatcher:
    """后台静默扫描微信可见窗口，增量归档不漏消息（绝不触发自动回复，绝不抢焦点）。"""

    def __init__(
        self,
        cfg: AppConfig,
        bridge: MacOSBridge,
        archive: ChatArchive,
        memory: ConversationMemory | None = None,
        safety: SafetyGuard | None = None,
    ) -> None:
        self._cfg = cfg
        self._bridge = bridge
        self._archive = archive
        self._memory = memory
        self._safety = safety
        self._warmed_chats: set[str] = set()
        # 每个群维护近期已见气泡指纹滑窗，避免同一屏反复触发内存写盘
        self._seen_by_chat: dict[str, deque[str]] = {}
        self._last_error_log_ts: float = 0.0

    def update_config(self, new_cfg: AppConfig) -> None:
        self._cfg = new_cfg

    def target_chats(self) -> list[str]:
        configured = [c.strip() for c in self._cfg.listener.window_ocr_chats if c.strip()]
        if configured:
            return configured
        return [c.strip() for c in self._cfg.bot.allowed_chats if c.strip() and c.strip() != "文件传输助手"]

    @staticmethod
    def _bubble_sig(chat_name: str, bubble: OCRBubble) -> str:
        norm = normalize_for_dedup(bubble.content)
        side = "R" if bubble.is_self else "L"
        raw = f"{chat_name}::{side}::{norm}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def poll_once(self) -> dict[str, int]:
        """执行一次无焦点后台窗口扫描并返回本次扫描与入库统计。"""
        if not self._cfg.listener.enable_window_ocr:
            return {"windows": 0, "archived": 0}

        targets = self.target_chats()
        if not targets:
            return {"windows": 0, "archived": 0}

        res = self._bridge.read_chat_windows(
            target_chats=targets,
            include_main_window=True,
            max_windows=max(4, min(8, len(targets) + 1)),
        )
        if not res.get("ok"):
            status = str(res.get("status", ""))
            now = time.time()
            # 锁屏或无权限时降频提示，不刷屏日志
            if status not in ("screen_locked", "no_windows") and now - self._last_error_log_ts > 120.0:
                self._last_error_log_ts = now
                logger.warning("后台窗口 OCR 巡检暂不可用 (%s): %s", status, res.get("detail", ""))
            return {"windows": 0, "archived": 0}

        windows = res.get("windows") or []
        archived_count = 0
        scanned = 0
        self_name = self._cfg.bot.self_name

        for win in windows:
            raw_title = str(win.get("chat_title") or win.get("window_title") or "").strip()
            matched_chat = match_allowed_chat(raw_title, targets)
            if not matched_chat:
                continue
            scanned += 1
            blocks = win.get("blocks") or []
            bubbles = parse_ocr_blocks_to_bubbles(blocks, chat_name=matched_chat, self_name=self_name)
            if not bubbles:
                continue

            seen_dq = self._seen_by_chat.setdefault(matched_chat, deque(maxlen=200))
            seen_set = set(seen_dq)
            is_warmup = matched_chat not in self._warmed_chats

            for bubble in bubbles:
                # 忽略机器人自己的回声（已由 dispatcher 精确入库）
                if self._safety is not None and self._safety.is_bot_echo(matched_chat, bubble.content):
                    continue
                sig = self._bubble_sig(matched_chat, bubble)
                if sig in seen_set:
                    continue
                seen_dq.append(sig)
                seen_set.add(sig)

                added, _ = self._archive.record(
                    matched_chat,
                    bubble.sender,
                    bubble.content,
                    is_self=bubble.is_self,
                    is_bot=False,
                    is_at_me=bubble.is_at_me,
                    source="window_ocr",
                    dedup_window_sec=120.0,
                )
                if added:
                    archived_count += 1
                    # 仅对实时新增（非冷启动历史屏）同步写入内存热窗口与人工接管状态
                    if not is_warmup:
                        if self._memory is not None:
                            self._memory.add_message_memory_only(
                                matched_chat,
                                bubble.sender,
                                bubble.content,
                                is_self=bubble.is_self,
                                is_bot=False,
                                is_at_me=bubble.is_at_me,
                            )
                        if bubble.is_self and self._safety is not None:
                            self._safety.mark_human_takeover(matched_chat)

            self._warmed_chats.add(matched_chat)

        if archived_count > 0:
            logger.info("后台静默窗口 OCR 增量归档 %d 条消息（扫描窗口=%d）。", archived_count, scanned)
        return {"windows": scanned, "archived": archived_count}
