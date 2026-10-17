# ============================================
# Author: AKO_studio
# Agent: AKO_cluster_guardian_agent
# Tests for: INS-008 Agent 日志配额探针（WO-OPS-20261017-005 §三）
#   四例：<=80% 不告警 / 80~100% WARN / >=100% critical+降级 / 回落后自动解除
#   边界：400MB（含）归 normal / 500MB（含）归 critical
#   震荡：同一 Agent 连续超限受 180 分钟静默约束
#   回归：配额超限不改变 HEALTHY/DEGRADED/DOWN 判定
# ============================================

import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).parent.parent
sys.path.insert(0, str(REPO))

from src.core import health_probe as hp  # noqa: E402
from src.core import patrol  # noqa: E402
from src.core import quota_probe as qp  # noqa: E402
from src.core.audit_log import AuditLog  # noqa: E402

T = datetime(2026, 10, 17, 5, 30, 0, tzinfo=hp.BEIJING_TZ)
MB = 1024 * 1024


class FakeDispatcher:
    """记录 dispatch_quota 调用的测试替身。"""

    def __init__(self):
        self.calls = []

    def dispatch_quota(self, agent_id, level, message, patrol_id, dry_run=False):
        self.calls.append({"agent_id": agent_id, "level": level, "message": message,
                           "patrol_id": patrol_id, "dry_run": dry_run})
        return {"agent_id": agent_id, "level": level, "event_key": f"k:{agent_id}",
                "subject": f"s:{agent_id}", "sent": True, "mode": "live", "error": ""}


def make_config():
    return {
        "patrol": {"dry_run": True, "alert_silence_minutes": 180},
        "probes": {"defaults": {"checks": [{"type": "process"}, {"type": "log"}]}},
        "tiers": {"auto_action_whitelist": []},
        "remediation": {"circuit_breaker": {"max_restarts_per_24h": 3}},
        "notification": {"subject_prefix": "T", "recipient": "yangguiqing1970@qq.com",
                         "netwatch_dir": "unused", "netwatch_config_json": "none.json"},
        "audit": {"dir": "output/audit", "state_dir": "output/state",
                  "patrol_report_dir": "output/patrol"},
    }


def all_pass_checker(spec, ctx):
    return (hp.STATUS_PASS, f"fake-{spec.type}")


class QuotaTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo = self.tmp / "repo"
        self.agents = self.tmp / "agents"
        self.repo.mkdir(parents=True)
        self.agents.mkdir(parents=True)
        self.state_dir = self.repo / "output" / "state"
        self.audit = AuditLog(self.repo / "output" / "audit", clock=lambda: T)

    # ── helpers ──────────────────────────────────────────────────────
    def write_log(self, agent: str, size: int, name: str = "app.log") -> Path:
        log_dir = self.agents / agent / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as f:
            f.truncate(size)
        return path

    def run_probe(self, now: datetime = T, quota: int = 1000,
                  dispatcher=None, patrol_id: str = "patrol_test"):
        return qp.run_quota_probe(
            self.repo, self.agents, make_config(),
            audit=self.audit, dispatcher=dispatcher, state_dir=self.state_dir,
            clock=lambda: now, quota_bytes=quota, dry_run=True, patrol_id=patrol_id,
        )

    def state(self):
        return json.loads((self.state_dir / qp.STATE_FILENAME).read_text(encoding="utf-8"))

    def audit_actions(self):
        return [e["action"] for e in self.audit.read_all()]


# ── 边界（规格件 §1.2 含等于号归属） ─────────────────────────────────

class TestThresholdBoundaries(unittest.TestCase):
    def test_400mb_exact_is_normal(self):
        self.assertEqual(qp.classify_size(400 * MB), qp.STATUS_NORMAL)

    def test_400mb_plus_one_is_warn(self):
        self.assertEqual(qp.classify_size(400 * MB + 1), qp.STATUS_WARN)

    def test_500mb_minus_one_is_warn(self):
        self.assertEqual(qp.classify_size(500 * MB - 1), qp.STATUS_WARN)

    def test_500mb_exact_is_critical(self):
        self.assertEqual(qp.classify_size(500 * MB), qp.STATUS_CRITICAL)


# ── 四例 ─────────────────────────────────────────────────────────────

class TestFourCoreCases(QuotaTestCase):
    def test_case1_at_or_below_80pct_no_alert(self):
        """≤80%：不告警、不降级（800=1000*80% 边界含等于）。"""
        self.write_log("AKO_a_agent", 800)
        summary = self.run_probe(dispatcher=FakeDispatcher())
        self.assertEqual(summary["agents"][0]["status"], qp.STATUS_NORMAL)
        self.assertEqual(summary["alerts"], [])
        self.assertFalse(summary["agents"][0]["degraded"])
        self.assertEqual(summary["agents"][0]["effective_log_level"], "INFO")

    def test_case2_between_80_and_100pct_warn_without_degrade(self):
        """80%<size<100%：WARN 告警，不降级。"""
        self.write_log("AKO_b_agent", 801)
        dispatcher = FakeDispatcher()
        summary = self.run_probe(dispatcher=dispatcher)
        item = summary["agents"][0]
        self.assertEqual(item["status"], qp.STATUS_WARN)
        self.assertEqual(item["effective_log_level"], "INFO")
        self.assertFalse(item["degraded"])
        self.assertEqual(len(dispatcher.calls), 1)
        self.assertEqual(dispatcher.calls[0]["level"], "warn")
        self.assertIn("已告警", dispatcher.calls[0]["message"])
        self.assertIn("log_quota_alert", self.audit_actions())
        self.assertNotIn("log_quota_degrade", self.audit_actions())

    def test_case3_at_or_above_100pct_critical_and_degrade(self):
        """>=100%：critical 告警 + 覆盖态置 ERROR。"""
        self.write_log("AKO_c_agent", 1000)
        dispatcher = FakeDispatcher()
        summary = self.run_probe(dispatcher=dispatcher)
        item = summary["agents"][0]
        self.assertEqual(item["status"], qp.STATUS_CRITICAL)
        self.assertTrue(item["degraded"])
        self.assertEqual(item["effective_log_level"], "ERROR")
        self.assertEqual(dispatcher.calls[0]["level"], "critical")
        self.assertIn("已降级至 ERROR 级", dispatcher.calls[0]["message"])
        self.assertIn("degrade", item["events"])
        self.assertIn("log_quota_degrade", self.audit_actions())
        self.assertTrue(self.state()["agents"]["AKO_c_agent"]["degraded"])

    def test_case4_recovery_after_falling_below_80pct(self):
        """回落至 80% 以下经一次巡检确认后自动解除降级。"""
        path = self.write_log("AKO_d_agent", 1000)
        self.run_probe(dispatcher=FakeDispatcher(), patrol_id="p_degrade")
        self.assertTrue(self.state()["agents"]["AKO_d_agent"]["degraded"])

        with open(path, "wb") as f:
            f.truncate(700)          # 70% < 80%
        summary = self.run_probe(now=T + timedelta(days=1), dispatcher=FakeDispatcher(),
                                 patrol_id="p_recover")
        item = summary["agents"][0]
        self.assertFalse(item["degraded"])
        self.assertEqual(item["effective_log_level"], "INFO")
        self.assertIn("recover", item["events"])
        self.assertEqual(summary["recovered_agents"], ["AKO_d_agent"])
        self.assertIn("log_quota_recover", self.audit_actions())
        self.assertFalse(self.state()["agents"]["AKO_d_agent"]["degraded"])

    def test_warn_band_does_not_lift_existing_degrade(self):
        """恢复条件严格 <80%：450MB（warn）不得解除已生效降级。"""
        path = self.write_log("AKO_e_agent", 1000)
        self.run_probe(dispatcher=FakeDispatcher())
        with open(path, "wb") as f:
            f.truncate(900)          # 90% -> warn
        summary = self.run_probe(now=T + timedelta(days=1), dispatcher=FakeDispatcher())
        self.assertTrue(summary["agents"][0]["degraded"])
        self.assertEqual(summary["agents"][0]["status"], qp.STATUS_WARN)


# ── 震荡保护（180 分钟静默） ────────────────────────────────────────

class TestOscillationProtection(QuotaTestCase):
    def test_repeated_overlimit_suppressed_within_silence(self):
        self.write_log("AKO_f_agent", 1000)
        d = FakeDispatcher()
        s1 = self.run_probe(dispatcher=d, patrol_id="p1")
        self.assertEqual(len(d.calls), 1)
        self.assertIn("degrade", s1["agents"][0]["events"])

        s2 = self.run_probe(now=T + timedelta(minutes=60), dispatcher=d, patrol_id="p2")
        self.assertEqual(len(d.calls), 1, "静默窗口内不得重复告警")
        self.assertEqual(s2["alerts_suppressed"], 1)
        self.assertEqual(s2["alerts"], [])
        self.assertNotIn("degrade", s2["agents"][0]["events"])
        self.assertIn("log_quota_alert_suppressed", self.audit_actions())

        s3 = self.run_probe(now=T + timedelta(minutes=181), dispatcher=d, patrol_id="p3")
        self.assertEqual(len(d.calls), 2, "静默窗口过后允许再次告警")
        self.assertEqual(s3["alerts"][0]["level"], "critical")

    def test_escalation_warn_to_critical_bypasses_silence(self):
        path = self.write_log("AKO_g_agent", 801)
        d = FakeDispatcher()
        self.run_probe(dispatcher=d, patrol_id="p1")
        self.assertEqual(d.calls[0]["level"], "warn")
        with open(path, "wb") as f:
            f.truncate(1000)
        s2 = self.run_probe(now=T + timedelta(minutes=10), dispatcher=d, patrol_id="p2")
        self.assertEqual(len(d.calls), 2, "warn->critical 级别升级必须放行")
        self.assertEqual(d.calls[1]["level"], "critical")
        self.assertTrue(s2["agents"][0]["degraded"])


# ── 度量口径与人工覆写 ──────────────────────────────────────────────

class TestMeasurementAndOverride(QuotaTestCase):
    def test_active_vs_cold_archive_fields(self):
        self.write_log("AKO_h_agent", 300, "app.log")
        self.write_log("AKO_h_agent", 200, "old.log.gz")
        self.write_log("AKO_h_agent", 100, "archive/2026/old.log")
        summary = self.run_probe()
        item = summary["agents"][0]
        self.assertEqual(item["active_bytes"], 300)
        self.assertEqual(item["cold_archive_bytes"], 300)
        self.assertEqual(item["total_bytes"], 600)
        self.assertEqual(summary["status_counts"][qp.STATUS_NORMAL], 1)

    def test_manual_override_wins_over_automatic(self):
        self.write_log("AKO_i_agent", 100)       # 自动判定 normal
        (self.state_dir).mkdir(parents=True, exist_ok=True)
        override_path = self.state_dir / qp.MANUAL_OVERRIDE_FILENAME
        override_path.write_text(json.dumps({
            "AKO_i_agent": {"degraded": True, "by": "tester", "note": "人工保持降级"}
        }), encoding="utf-8")
        s1 = self.run_probe(patrol_id="p_override_on")
        self.assertTrue(s1["agents"][0]["degraded"])
        self.assertEqual(s1["agents"][0]["effective_log_level"], "ERROR")

        self.write_log("AKO_i_agent", 1000)      # 自动判定 critical
        override_path.write_text(json.dumps({
            "AKO_i_agent": {"degraded": False, "by": "tester", "note": "人工解除"}
        }), encoding="utf-8")
        s2 = self.run_probe(now=T + timedelta(days=1), patrol_id="p_override_off")
        self.assertFalse(s2["agents"][0]["degraded"])
        self.assertEqual(s2["agents"][0]["effective_log_level"], "INFO")

    def test_empty_agents_root_is_safe(self):
        shutil.rmtree(self.agents)
        summary = self.run_probe()
        self.assertEqual(summary["scanned_agents"], 0)
        self.assertEqual(summary["alerts"], [])

    def test_hidden_dirs_are_not_agents(self):
        hidden = self.agents / ".git" / "logs"
        hidden.mkdir(parents=True)
        (hidden / "HEAD.log").write_bytes(b"x" * 10)
        self.write_log("AKO_j_agent", 100)
        summary = self.run_probe()
        self.assertEqual(summary["scanned_agents"], 1)
        self.assertEqual(summary["agents"][0]["agent_id"], "AKO_j_agent")


# ── 健康判定回归（配额超限不得改变 verdict） ────────────────────────

class TestHealthVerdictRegression(QuotaTestCase):
    def test_quota_critical_does_not_change_healthy_verdict(self):
        reg = self.agents / "AKO_registry_agent" / "registry_db" / "agents"
        reg.mkdir(parents=True)
        (reg / "AKO_ok_agent.json").write_text(json.dumps({
            "agent_id": "AKO_ok_agent", "status": "active", "quality_tier": "B"
        }), encoding="utf-8")
        self.write_log("AKO_ok_agent", 1000)     # 配额 1000 -> critical

        summary = patrol.run_patrol(
            self.repo, make_config(), ako_root=self.agents,
            checkers={"process": all_pass_checker, "log": all_pass_checker},
            clock=lambda: T, netwatch_dir=self.repo / "no_netwatch",
            quota_bytes=1000,
        )
        self.assertEqual(summary["verdict_counts"].get(hp.VERDICT_HEALTHY), 1)
        self.assertNotIn(hp.VERDICT_DOWN, summary["verdict_counts"])
        self.assertEqual(summary["healths"][0]["verdict"], hp.VERDICT_HEALTHY)
        self.assertEqual(summary["quota"]["agents"][0]["status"], qp.STATUS_CRITICAL)
        self.assertTrue(summary["quota"]["agents"][0]["degraded"])

        reports = list((self.repo / "output" / "patrol").glob("guardian_patrol_*.json"))
        self.assertEqual(len(reports), 1)
        report = json.loads(reports[0].read_text(encoding="utf-8"))
        self.assertEqual(report["quota"]["probe"], "INS-008")
        self.assertEqual(report["verdict_counts"], summary["verdict_counts"])


if __name__ == "__main__":
    unittest.main()
