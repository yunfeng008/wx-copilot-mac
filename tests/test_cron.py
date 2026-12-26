"""Cron 表达式与定时群发调度测试。"""

from datetime import datetime
import unittest

from wx_bot.brain.llm import LLMClient
from wx_bot.brain.script_runner import ScriptRunner
from wx_bot.config import LLMConfig, ScheduleConfig, ScriptConfig
from wx_bot.scheduler.cron import CronExpression, CronScheduler


class TestCron(unittest.TestCase):
    def test_parse_and_match_weekday(self) -> None:
        expr = CronExpression.parse("30 9 * * 1-5")
        # 2026-12-01 是周二
        self.assertTrue(expr.matches(datetime(2026, 12, 1, 9, 30)))
        self.assertFalse(expr.matches(datetime(2026, 12, 1, 9, 31)))
        # 2026-12-05 是周六
        self.assertFalse(expr.matches(datetime(2026, 12, 5, 9, 30)))

    def test_sunday_zero_and_seven(self) -> None:
        expr0 = CronExpression.parse("0 20 * * 0")
        expr7 = CronExpression.parse("0 20 * * 7")
        # 2026-12-06 是周日
        sunday = datetime(2026, 12, 6, 20, 0)
        self.assertTrue(expr0.matches(sunday))
        self.assertTrue(expr7.matches(sunday))

    def test_step_and_list(self) -> None:
        expr = CronExpression.parse("*/15 8,12 * * *")
        self.assertTrue(expr.matches(datetime(2026, 12, 1, 8, 0)))
        self.assertTrue(expr.matches(datetime(2026, 12, 1, 12, 45)))
        self.assertFalse(expr.matches(datetime(2026, 12, 1, 9, 0)))

    def test_scheduler_fires_once_per_minute_and_runs_script(self) -> None:
        llm = LLMClient(LLMConfig(enabled=False))
        scripts = ScriptRunner(
            [ScriptConfig(name="hello", command=["python3", "-c", "print('早报OK')"], enabled=True)]
        )
        jobs = [
            ScheduleConfig(
                name="每日播报",
                cron="0 9 * * *",
                chat="测试小群",
                at_all=True,
                message="今日简报：",
                script="hello",
                enabled=True,
            )
        ]
        sched = CronScheduler(jobs, llm, scripts)
        t = datetime(2026, 12, 1, 9, 0, 5)
        first = sched.tick(t)
        self.assertEqual(len(first), 1)
        self.assertTrue(first[0].at_all)
        self.assertIn("早报OK", first[0].text)

        # 同一分钟内再次 tick 不重复触发
        second = sched.tick(datetime(2026, 12, 1, 9, 0, 45))
        self.assertEqual(len(second), 0)


if __name__ == "__main__":
    unittest.main()
