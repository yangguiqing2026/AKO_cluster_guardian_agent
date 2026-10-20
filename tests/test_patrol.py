# ============================================
# Author: AKO_studio
# Agent: AKO_cluster_guardian_agent
# Tests for: 值守巡检编排（探活→决策→告警→审计→报告）
# ============================================

import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).parent.parent
sys.path.insert(0, str(REPO))

from src.core import health_probe as hp  # noqa: E402
from src.core import patrol  # noqa: E402

T = datetime(2026, 10, 5, 12, 0, 0, tzinfo=hp.BEIJING_TZ)


def make_config():
    return {
        "patrol": {"dry_run": True, "alert_silence_minutes": 60, "probe_timeout_seconds": 1},
        "probes": {"defaults": {"checks": [{"type": "process"}, {"type": "log"}]}},
        "tiers": {"auto_action_whitelist": []},
        "remediation": {"circuit_breaker": {"max_restarts_per_24h": 3}},
        "notification": {"subject_prefix": "T", "recipient": "yangguiqing1970@qq.com",
                         "netwatch_dir": "unused", "netwatch_config_json": "none.json"},
        "audit": {"dir": "output/audit", "state_dir": "output/state",
                  "patrol_report_dir": "output/patrol"},
    }


def scenario_checkers(spec, ctx):
    """good=全过；bad=进程失败(DOWN)；deg=日志失败(DEGRADED)。"""
    aid = ctx["agent_id"]
    if spec.type == "process":
        ok = not aid.startswith("AKO_bad")
        return (hp.STATUS_PASS if ok else hp.STATUS_FAIL, "fake-process")
    if spec.type == "log":
        ok = not aid.startswith("AKO_deg")
        return (hp.STATUS_PASS if ok else hp.STATUS_FAIL, "fake-log")
    return (hp.STATUS_SKIPPED, "fake-skip")


class TestRunPatrol(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.ako = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.repo, ignore_errors=True))
        self.addCleanup(lambda: shutil.rmtree(self.ako, ignore_errors=True))
        reg = self.ako / "AKO_registry_agent" / "registry_db" / "agents"
        reg.mkdir(parents=True)
        for name in ("AKO_good_agent", "AKO_bad_agent", "AKO_deg_agent"):
            (reg / f"{name}.json").write_text(json.dumps(
                {"agent_id": name, "status": "active", "quality_tier": "B"}), encoding="utf-8")
        self.cfg = make_config()
        self.summary = patrol.run_patrol(
            self.repo, self.cfg, ako_root=self.ako,
            checkers={"process": scenario_checkers, "log": scenario_checkers},
            clock=lambda: T, netwatch_dir=self.repo / "no_netwatch",
        )

    def test_verdict_counts(self):
        self.assertEqual(self.summary["verdict_counts"].get(hp.VERDICT_HEALTHY), 1)
        self.assertEqual(self.summary["verdict_counts"].get(hp.VERDICT_DOWN), 1)
        self.assertEqual(self.summary["verdict_counts"].get(hp.VERDICT_DEGRADED), 1)
        self.assertEqual(self.summary["roster_size"], 3)

    def test_actions_and_alerts(self):
        self.assertEqual(len(self.summary["alerts"]), 2)
        actions = {a["agent_id"]: a["action"] for a in self.summary["actions"]}
        self.assertEqual(actions.get("AKO_bad_agent"), "alert_only")
        self.assertEqual(actions.get("AKO_deg_agent"), "degrade_notice")
        # netwatch 通道不可用时应降级留痕而非中断
        self.assertEqual(self.summary["mail_channel"], "unavailable")
        for a in self.summary["alerts"]:
            self.assertEqual(a["mode"], "channel_unavailable")

    def test_audit_entries_written(self):
        audit_dir = self.repo / "output" / "audit"
        files = list(audit_dir.glob("guardian_audit_*.jsonl"))
        self.assertEqual(len(files), 1)
        entries = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
        actions = [e["action"] for e in entries]
        self.assertIn("patrol_start", actions)
        self.assertEqual(actions.count("probe"), 3)
        self.assertIn("alert_only", actions)
        self.assertIn("degrade_notice", actions)
        self.assertIn("alert_dispatch", actions)
        self.assertIn("patrol_end", actions)
        end = entries[-1]
        self.assertEqual(end["result"], "completed")
        self.assertIn("duration_ms", end)

    def test_report_written(self):
        reports = list((self.repo / "output" / "patrol").glob("guardian_patrol_*.json"))
        self.assertEqual(len(reports), 1)
        data = json.loads(reports[0].read_text(encoding="utf-8"))
        self.assertEqual(data["patrol_id"], self.summary["patrol_id"])
        self.assertEqual(len(data["healths"]), 3)


class TestPatrolSchedule(unittest.TestCase):
    """周度调度（2026-10-20：每周一 09:00；缺省保持每日）。"""

    MONDAY_0900 = datetime(2026, 10, 19, 9, 0, tzinfo=hp.BEIJING_TZ)   # 周一
    TUESDAY_0900 = datetime(2026, 10, 20, 9, 0, tzinfo=hp.BEIJING_TZ)  # 周二

    def test_parse_weekday_names_and_numbers(self):
        self.assertEqual(patrol.parse_schedule_weekday("mon"), 0)
        self.assertEqual(patrol.parse_schedule_weekday("SUN"), 6)
        self.assertEqual(patrol.parse_schedule_weekday("0"), 0)
        self.assertEqual(patrol.parse_schedule_weekday("6"), 6)
        self.assertIsNone(patrol.parse_schedule_weekday(""))
        self.assertIsNone(patrol.parse_schedule_weekday(None))
        self.assertIsNone(patrol.parse_schedule_weekday("funday"))
        self.assertIsNone(patrol.parse_schedule_weekday("9"))

    def test_weekly_due_only_on_configured_weekday(self):
        self.assertTrue(patrol.is_patrol_due(self.MONDAY_0900, "09:00", "mon", False))
        self.assertFalse(patrol.is_patrol_due(self.TUESDAY_0900, "09:00", "mon", False))
        self.assertFalse(patrol.is_patrol_due(self.MONDAY_0900, "09:01", "mon", False))

    def test_daily_when_weekday_absent_or_invalid(self):
        self.assertTrue(patrol.is_patrol_due(self.TUESDAY_0900, "09:00", None, False))
        self.assertTrue(patrol.is_patrol_due(self.TUESDAY_0900, "09:00", "", False))
        self.assertTrue(patrol.is_patrol_due(self.TUESDAY_0900, "09:00", "funday", False))

    def test_already_run_today_blocks_second_dispatch(self):
        self.assertFalse(patrol.is_patrol_due(self.MONDAY_0900, "09:00", "mon", True))


if __name__ == "__main__":
    unittest.main()
