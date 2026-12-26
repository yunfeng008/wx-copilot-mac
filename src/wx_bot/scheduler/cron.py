"""轻量级 5 位 Cron 解析与定时群发调度器（零外部依赖）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
import threading

from wx_bot.brain.llm import LLMClient
from wx_bot.brain.script_runner import ScriptRunner
from wx_bot.config import ScheduleConfig
from wx_bot.models import OutgoingAction

logger = logging.getLogger(__name__)


def _parse_cron_field(expr: str, min_val: int, max_val: int, is_weekday: bool = False) -> set[int]:
    """解析单个 Cron 字段，支持 *、*/n、a-b、a-b/n、a,b。"""
    values: set[int] = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            base, step_str = part.split("/", 1)
            step = int(step_str)
            if step <= 0:
                raise ValueError(f"Cron 步长必须大于 0: {expr}")
        else:
            base = part

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            s_str, e_str = base.split("-", 1)
            start, end = int(s_str), int(e_str)
        else:
            start = end = int(base)

        for v in range(start, end + 1, step):
            if is_weekday and v == 7:
                values.add(0)
            elif min_val <= v <= max_val:
                values.add(v)
            else:
                raise ValueError(f"Cron 数值越界 ({v} 不在 {min_val}..{max_val}): {expr}")
    if not values:
        raise ValueError(f"无效的 Cron 字段: {expr}")
    return values


@dataclass(slots=True)
class CronExpression:
    """标准 5 位 Cron 表达式：分 时 日 月 周（周 0 或 7 均为周日）。"""

    minutes: set[int]
    hours: set[int]
    days: set[int]
    months: set[int]
    weekdays: set[int]

    @classmethod
    def parse(cls, raw: str) -> "CronExpression":
        fields = raw.strip().split()
        if len(fields) != 5:
            raise ValueError(f"Cron 必须为 5 段（分 时 日 月 周），收到: {raw!r}")
        return cls(
            minutes=_parse_cron_field(fields[0], 0, 59),
            hours=_parse_cron_field(fields[1], 0, 23),
            days=_parse_cron_field(fields[2], 1, 31),
            months=_parse_cron_field(fields[3], 1, 12),
            weekdays=_parse_cron_field(fields[4], 0, 7, is_weekday=True),
        )

    def matches(self, dt: datetime) -> bool:
        # Python weekday(): 周一=0 .. 周日=6；标准 Cron: 周日=0, 周一=1 .. 周六=6
        cron_dow = (dt.weekday() + 1) % 7
        return (
            dt.minute in self.minutes
            and dt.hour in self.hours
            and dt.day in self.days
            and dt.month in self.months
            and cron_dow in self.weekdays
        )


class CronScheduler:
    """按分钟粒度触发定时群发任务（支持固定文本、脚本输出或 AI 生成文案）。"""

    def __init__(
        self,
        schedules: list[ScheduleConfig],
        llm: LLMClient,
        scripts: ScriptRunner,
    ) -> None:
        self._llm = llm
        self._scripts = scripts
        self._lock = threading.RLock()
        self._jobs: list[tuple[ScheduleConfig, CronExpression]] = []
        self._fired_minute_keys: set[tuple[str, str]] = set()
        self.reload(schedules)

    def reload(self, schedules: list[ScheduleConfig]) -> None:
        """线程安全地热重载定时群发任务清单。"""
        parsed_jobs: list[tuple[ScheduleConfig, CronExpression]] = []
        for item in schedules:
            if not item.enabled:
                continue
            try:
                expr = CronExpression.parse(item.cron)
                parsed_jobs.append((item, expr))
            except ValueError as exc:
                logger.error("定时任务 [%s] Cron 表达式无效，已跳过: %s", item.name, exc)
        with self._lock:
            self._jobs = parsed_jobs

    def tick(self, now: datetime | None = None) -> list[OutgoingAction]:
        """检查当前分钟是否有到期定时任务，并返回待投递动作列表。"""
        current = now or datetime.now()
        minute_key = current.strftime("%Y-%m-%d %H:%M")

        with self._lock:
            # 清理非当前分钟的历史触发记录，保持内存极小
            self._fired_minute_keys = {k for k in self._fired_minute_keys if k[1] == minute_key}
            jobs_snapshot = list(self._jobs)

        actions: list[OutgoingAction] = []
        for job, expr in jobs_snapshot:
            dedup_key = (job.name, minute_key)
            with self._lock:
                if dedup_key in self._fired_minute_keys:
                    continue
                if not expr.matches(current):
                    continue
                self._fired_minute_keys.add(dedup_key)

            text = self._build_job_message(job)
            if not text and not job.at_users and not job.at_all:
                logger.warning("定时任务 [%s] 生成内容为空，已跳过。", job.name)
                continue

            logger.info("触发定时任务 [%s] -> 会话 [%s]", job.name, job.chat)
            actions.append(
                OutgoingAction(
                    chat_name=job.chat,
                    text=text,
                    at_users=list(job.at_users),
                    at_all=job.at_all,
                    priority=20,
                    is_schedule=True,
                    reason=f"定时任务:{job.name}",
                )
            )
        return actions

    def _build_job_message(self, job: ScheduleConfig) -> str:
        if job.script:
            ok, output = self._scripts.run(job.script)
            prefix = f"{job.message}\n" if job.message else ""
            if ok:
                return f"{prefix}{output}".strip()
            return f"{prefix}定时脚本 [{job.script}] 执行异常：{output}".strip()

        if job.llm_prompt:
            ai_text = self._llm.chat(job.llm_prompt, session_key=None)
            prefix = f"{job.message}\n" if job.message else ""
            return f"{prefix}{ai_text}".strip()

        return job.message.strip()
