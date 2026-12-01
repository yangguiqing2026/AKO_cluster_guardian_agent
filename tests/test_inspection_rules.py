# ============================================
# Author: AKO_studio
# Agent: AKO_cluster_guardian_agent
# Tests for: 巡检规则逻辑（INS-001/003/004/007）
# ============================================

import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent.parent))

import main  # noqa: E402

BEIJING_TZ = timezone(timedelta(hours=8))


def _iso(dt):
    return dt.isoformat()


class TestInspectionRules(unittest.TestCase):

    def _ds(self):
        return datetime.now().strftime("%Y%m%d")

    def _now(self):
        return datetime.now(BEIJING_TZ)

    # ── INS-001 体检周期检查 ──────────────────────────────────────

    def test_ins001_active_overdue_triggers(self):
        now = self._now()
        agents = [{
            "agent_id": "A_overdue",
            "status": "active",
            "health": {"last_diagnosis": _iso(now - timedelta(days=10))},
        }]
        results = main._inspect_checkup_period(agents, self._ds(), 0)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["request_type"], "scheduled_scan")
        self.assertLessEqual(len(results[0]["trigger_reason"]), 100)

    def test_ins001_active_recent_no_trigger(self):
        now = self._now()
        agents = [{
            "agent_id": "A_recent",
            "status": "active",
            "health": {"last_diagnosis": _iso(now - timedelta(days=3))},
        }]
        results = main._inspect_checkup_period(agents, self._ds(), 0)
        self.assertEqual(len(results), 0)

    def test_ins001_active_no_diag_triggers_first(self):
        agents = [{"agent_id": "A_no_diag", "status": "active", "health": {}}]
        results = main._inspect_checkup_period(agents, self._ds(), 0)
        self.assertEqual(len(results), 1)

    def test_ins001_non_active_skipped(self):
        agents = [{"agent_id": "A_standby", "status": "standby", "health": {}}]
        results = main._inspect_checkup_period(agents, self._ds(), 0)
        self.assertEqual(len(results), 0)

    def test_ins001_required_fields_and_no_forbidden(self):
        now = self._now()
        agents = [{
            "agent_id": "A_fields",
            "status": "active",
            "health": {"last_diagnosis": _iso(now - timedelta(days=9))},
        }]
        results = main._inspect_checkup_period(agents, self._ds(), 0)
        self.assertEqual(len(results), 1)
        item = results[0]
        for field in ("request_id", "request_type", "trigger_source",
                      "trigger_reason", "target", "requested_at"):
            self.assertIn(field, item)
        for forbidden in ("findings", "severity", "diagnosis", "suggested_fix", "confidence"):
            self.assertNotIn(forbidden, item)
        self.assertTrue(item["request_id"].startswith("REQ-"))

    # ── INS-003 阻断超期检查 ──────────────────────────────────────

    def test_ins003_blocked_over_24h_trigger(self):
        now = self._now()
        agents = [{
            "agent_id": "B_30h",
            "status": "active",
            "health": {"status": "blocked"},
            "blocked_at": _iso(now - timedelta(hours=30)),
        }]
        results = main._inspect_blocked_agents(agents, self._ds(), 0)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["alert_type"], "blocked_overtime")
        self.assertEqual(results[0]["severity"], "critical")

    def test_ins003_blocked_under_24h_no_trigger(self):
        now = self._now()
        agents = [{
            "agent_id": "B_10h",
            "status": "active",
            "health": {"status": "blocked"},
            "blocked_at": _iso(now - timedelta(hours=10)),
        }]
        results = main._inspect_blocked_agents(agents, self._ds(), 0)
        self.assertEqual(len(results), 0)

    def test_ins003_not_blocked_skipped(self):
        agents = [{
            "agent_id": "B_normal",
            "status": "active",
            "health": {"status": "healthy"},
        }]
        results = main._inspect_blocked_agents(agents, self._ds(), 0)
        self.assertEqual(len(results), 0)

    # ── INS-004 隔离超期检查 ──────────────────────────────────────

    def test_ins004_quarantine_over_72h_trigger(self):
        now = self._now()
        agents = [{
            "agent_id": "Q_80h",
            "status": "active",
            "health": {"status": "quarantine"},
            "quarantined_at": _iso(now - timedelta(hours=80)),
        }]
        results = main._inspect_quarantined_agents(agents, self._ds(), 0)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["alert_type"], "quarantine_overtime")
        self.assertEqual(results[0]["severity"], "warning")

    def test_ins004_quarantine_under_72h_no_trigger(self):
        now = self._now()
        agents = [{
            "agent_id": "Q_50h",
            "status": "active",
            "health": {"status": "quarantine"},
            "quarantined_at": _iso(now - timedelta(hours=50)),
        }]
        results = main._inspect_quarantined_agents(agents, self._ds(), 0)
        self.assertEqual(len(results), 0)

    # ── INS-007 待命 Agent 激活到期检查 ──────────────────────────

    def test_ins007_standby_expired_trigger(self):
        agents = [{
            "agent_id": "S_expired",
            "status": "standby",
            "business_cycle": {"expected_activation": "2020-01-01"},
        }]
        results = main._inspect_standby_activation(agents, self._ds(), 0)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["alert_type"], "standby_activation_expired")
        self.assertEqual(results[0]["severity"], "info")

    def test_ins007_standby_ongoing_skipped(self):
        agents = [{
            "agent_id": "S_ongoing",
            "status": "standby",
            "business_cycle": {"expected_activation": "ongoing"},
        }]
        results = main._inspect_standby_activation(agents, self._ds(), 0)
        self.assertEqual(len(results), 0)

    def test_ins007_non_standby_skipped(self):
        agents = [{
            "agent_id": "S_active",
            "status": "active",
            "business_cycle": {"expected_activation": "2020-01-01"},
        }]
        results = main._inspect_standby_activation(agents, self._ds(), 0)
        self.assertEqual(len(results), 0)

    # ── 输出写入 ──────────────────────────────────────────────────

    def test_write_output_partitions_req_and_alert(self):
        import tempfile
        import shutil
        d = Path(tempfile.mkdtemp())
        try:
            items = [
                {
                    "request_id": "REQ-20260101-001",
                    "request_type": "scheduled_scan",
                    "trigger_source": "AKO_cluster_guardian_agent",
                    "trigger_reason": "test",
                    "target": {"agent_name": "a", "scan_scope": "full", "priority": "normal"},
                    "requested_at": "2026-01-01T00:00:00+08:00",
                },
                {
                    "alert_id": "ALERT-20260101-001",
                    "alert_type": "clinic_backlog",
                    "severity": "critical",
                    "message": "test",
                    "action_required": "test",
                },
            ]
            res = main._write_output(items, d)
            self.assertEqual(res["requests_written"], 1)
            self.assertEqual(res["alerts_written"], 1)
            self.assertTrue((d / "request_queue" / "REQ-20260101-001.json").exists())
            self.assertTrue((d / "alert_queue" / "ALERT-20260101-001.json").exists())
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()


class TestSelftestExclusion(unittest.TestCase):
    """2026-12-01: 自测单不计入正式诊断队列统计。"""

    def test_real_diagnosis_files_excludes_selftest(self) -> None:
        import json
        import shutil
        import tempfile
        d = Path(tempfile.mkdtemp(prefix="guardian_selftest_"))
        original = main.CLINIC_DIAGNOSIS_QUEUE_DIR
        try:
            (d / "DS-20261201-901.json").write_text(
                json.dumps({"diagnosis_id": "DS-20261201-901"}), encoding="utf-8")
            (d / "DS-20261201-902.json").write_text(
                json.dumps({"diagnosis_id": "DS-20261201-902", "is_selftest": True}),
                encoding="utf-8")
            main.CLINIC_DIAGNOSIS_QUEUE_DIR = d
            names = {p.name for p in main._real_diagnosis_files()}
            self.assertEqual(names, {"DS-20261201-901.json"})
        finally:
            main.CLINIC_DIAGNOSIS_QUEUE_DIR = original
            shutil.rmtree(d, ignore_errors=True)
