# ============================================
# Author: AKO_studio
# Agent: AKO_cluster_guardian_agent
# Tests for: 健康判定引擎（主动值守 v1.0.0）
# ============================================

import json
import os
import socket
import sys
import unittest
import uuid
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).parent.parent
sys.path.insert(0, str(REPO))

from src.core import health_probe as hp  # noqa: E402

T = datetime(2026, 10, 5, 12, 0, 0, tzinfo=hp.BEIJING_TZ)


def _workspace_tmp() -> Path:
    """Windows 沙箱下 %TEMP% 可能不可建子目录，测试统一落到工作区。"""
    path = Path(r"D:\AKO\ako_test_tmp") / f"guardian_hp_{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def make_checkers(process_pass=True, log_pass=True):
    """替身执行器：按探活类型返回 pass/fail。"""
    return {
        "process": lambda spec, ctx: (hp.STATUS_PASS if process_pass else hp.STATUS_FAIL, "fake-process"),
        "log": lambda spec, ctx: (hp.STATUS_PASS if log_pass else hp.STATUS_FAIL, "fake-log"),
        "port": lambda spec, ctx: (hp.STATUS_PASS, "fake-port"),
    }


class TestDecideVerdict(unittest.TestCase):
    def _o(self, ctype, status):
        return hp.CheckOutcome(ctype, status, "d")

    def test_healthy_all_pass(self):
        self.assertEqual(hp.decide_verdict([self._o("process", "pass"), self._o("log", "pass")]),
                         hp.VERDICT_HEALTHY)

    def test_down_on_process_fail(self):
        self.assertEqual(hp.decide_verdict([self._o("process", "fail"), self._o("log", "pass")]),
                         hp.VERDICT_DOWN)

    def test_degraded_when_process_fail_but_port_passes(self):
        """跨会话进程读不到时，端口通过证明服务在线 → DEGRADED。"""
        self.assertEqual(hp.decide_verdict([self._o("process", "fail"), self._o("port", "pass")]),
                         hp.VERDICT_DEGRADED)

    def test_down_on_port_fail(self):
        self.assertEqual(hp.decide_verdict([self._o("port", "fail"), self._o("log", "pass")]),
                         hp.VERDICT_DOWN)

    def test_degraded_on_log_fail_only(self):
        self.assertEqual(hp.decide_verdict([self._o("process", "pass"), self._o("log", "fail")]),
                         hp.VERDICT_DEGRADED)

    def test_unknown_when_all_skipped(self):
        self.assertEqual(hp.decide_verdict([self._o("log", "skipped")]), hp.VERDICT_UNKNOWN)

    def test_unknown_when_no_checks(self):
        self.assertEqual(hp.decide_verdict([]), hp.VERDICT_UNKNOWN)


class TestProbeAgent(unittest.TestCase):
    def test_builds_outcomes_and_verdict(self):
        agent = {"agent_id": "AKO_x_agent", "status": "active", "quality_tier": "A"}
        specs = [{"type": "process"}, {"type": "log", "max_age_hours": 24}]
        h = hp.probe_agent(agent, specs, Path("D:/AKO"), checkers=make_checkers(), now=T)
        self.assertEqual(h.verdict, hp.VERDICT_HEALTHY)
        self.assertEqual(len(h.checks), 2)
        d = h.to_dict()
        for key in ("agent_id", "verdict", "checked_at", "registry_status", "quality_tier", "checks"):
            self.assertIn(key, d)
        self.assertEqual(d["registry_status"], "active")

    def test_down_when_process_fails(self):
        agent = {"agent_id": "AKO_y_agent", "status": "active"}
        specs = [{"type": "process"}, {"type": "log"}]
        h = hp.probe_agent(agent, specs, Path("D:/AKO"),
                           checkers=make_checkers(process_pass=False), now=T)
        self.assertEqual(h.verdict, hp.VERDICT_DOWN)
        self.assertEqual(len(h.failed_checks()), 1)

    def test_unknown_type_skipped(self):
        agent = {"agent_id": "AKO_z_agent"}
        h = hp.probe_agent(agent, [{"type": "telepath"}], Path("D:/AKO"),
                           checkers=make_checkers(), now=T)
        self.assertEqual(h.checks[0].status, hp.STATUS_SKIPPED)
        self.assertEqual(h.verdict, hp.VERDICT_UNKNOWN)


class TestResolveAgentDir(unittest.TestCase):
    def setUp(self):
        self.tmp = _workspace_tmp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def test_exact_match(self):
        (self.tmp / "AKO_hub_intake_agent").mkdir()
        self.assertEqual(hp.resolve_agent_dir(self.tmp, "AKO_hub_intake_agent").name,
                         "AKO_hub_intake_agent")

    def test_strip_agent_suffix(self):
        (self.tmp / "AKO_review_runner").mkdir()
        self.assertEqual(hp.resolve_agent_dir(self.tmp, "AKO_review_runner_agent").name,
                         "AKO_review_runner")

    def test_fallback_nonexistent(self):
        self.assertEqual(hp.resolve_agent_dir(self.tmp, "AKO_missing_agent").name,
                         "AKO_missing_agent")


class TestLoadRoster(unittest.TestCase):
    def setUp(self):
        self.tmp = _workspace_tmp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def test_registry_bom_and_extra_agents(self):
        reg = self.tmp / "registry"
        reg.mkdir()
        (reg / "AKO_a_agent.json").write_text(
            json.dumps({"agent_id": "AKO_a_agent", "status": "active"}), encoding="utf-8-sig")
        (reg / "bad.json").write_text("{not-json", encoding="utf-8")
        (reg / ".hidden.json").write_text(json.dumps({"agent_id": "x"}), encoding="utf-8")
        cfg = {"probes": {"extra_agents": {"AKO_sandbox_probe_agent": {
            "registry_status": "sandbox", "checks": [{"type": "port", "port": 59999}]}}}}
        roster = hp.load_roster(reg, cfg)
        ids = [a["agent_id"] for a in roster]
        self.assertIn("AKO_a_agent", ids)
        self.assertIn("AKO_sandbox_probe_agent", ids)
        self.assertEqual(len(ids), 2)
        sandbox = [a for a in roster if a["agent_id"] == "AKO_sandbox_probe_agent"][0]
        self.assertEqual(sandbox["status"], "sandbox")

    def test_roster_filters_non_active_and_sandbox(self):
        reg = self.tmp / "registry_filter"
        reg.mkdir()
        (reg / "active.json").write_text(json.dumps({
            "agent_id": "AKO_active_agent", "status": "active",
            "lifecycle_state": "production",
        }), encoding="utf-8")
        (reg / "standby.json").write_text(json.dumps({
            "agent_id": "AKO_standby_agent", "status": "standby",
            "lifecycle_state": "staging",
        }), encoding="utf-8")
        (reg / "orphan.json").write_text(json.dumps({
            "agent_id": "AKO_orphan_agent", "status": "orphan",
            "lifecycle_state": "staging",
        }), encoding="utf-8")
        cfg = {"probes": {
            "include_statuses": ["active"],
            "exclude_lifecycle_states": ["staging", "dormant"],
            "include_extra_agents": False,
            "extra_agents": {"AKO_sandbox_probe_agent": {
                "registry_status": "sandbox",
                "checks": [{"type": "port", "port": 59999}],
            }},
        }}
        roster = hp.load_roster(reg, cfg)
        self.assertEqual([a["agent_id"] for a in roster], ["AKO_active_agent"])

    def test_quarantine_health_excluded_from_roster(self):
        """2026-12-06：Clinic 隔离中的 active Agent 不进生产告警名册。"""
        reg = self.tmp / "registry_quarantine"
        reg.mkdir()
        (reg / "ok.json").write_text(json.dumps({
            "agent_id": "AKO_ok_agent", "status": "active", "lifecycle_state": "production",
            "health": {"status": "healthy"},
        }), encoding="utf-8")
        (reg / "quarantined.json").write_text(json.dumps({
            "agent_id": "AKO_sick_agent", "status": "active", "lifecycle_state": "production",
            "health": {"status": "quarantine", "diagnosis_ref": "clinic:DS-test"},
        }), encoding="utf-8")
        cfg = {"probes": {"include_statuses": ["active"], "include_extra_agents": False}}
        roster = hp.load_roster(reg, cfg)
        self.assertEqual([a["agent_id"] for a in roster], ["AKO_ok_agent"])

    def test_exclude_health_statuses_config_override(self):
        """exclude_health_statuses 可覆盖默认隔离态排除集。"""
        reg = self.tmp / "registry_override"
        reg.mkdir()
        (reg / "sick.json").write_text(json.dumps({
            "agent_id": "AKO_sick_agent", "status": "active", "lifecycle_state": "production",
            "health": {"status": "quarantine"},
        }), encoding="utf-8")
        cfg = {"probes": {"include_statuses": ["active"], "include_extra_agents": False,
                          "exclude_health_statuses": []}}  # 不排除 → 应保留
        roster = hp.load_roster(reg, cfg)
        self.assertEqual([a["agent_id"] for a in roster], ["AKO_sick_agent"])


class TestSpecForAgent(unittest.TestCase):
    def test_per_agent_override_beats_defaults(self):
        cfg = {"probes": {
            "defaults": {"checks": [{"type": "process"}]},
            "agents": {"AKO_hub": {"checks": [{"type": "port", "port": 8080}]}},
        }}
        self.assertEqual(hp.spec_for_agent("AKO_hub", cfg), [{"type": "port", "port": 8080}])
        self.assertEqual(hp.spec_for_agent("AKO_other_agent", cfg), [{"type": "process"}])


class TestRealChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = _workspace_tmp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def test_check_port_open_then_closed(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        status, _ = hp.check_port(port, timeout_seconds=1)
        self.assertEqual(status, hp.STATUS_PASS)
        srv.close()
        status, _ = hp.check_port(port, timeout_seconds=1)
        self.assertEqual(status, hp.STATUS_FAIL)

    def test_check_log_freshness(self):
        logs = self.tmp / "logs"
        logs.mkdir()
        f = logs / "main.log"
        f.write_text("hello", encoding="utf-8")
        status, _ = hp.check_log_freshness(self.tmp, 24, now=T)
        self.assertEqual(status, hp.STATUS_PASS)
        old_ts = (T - timedelta(hours=48)).timestamp()
        os.utime(f, (old_ts, old_ts))
        status, _ = hp.check_log_freshness(self.tmp, 24, now=T)
        self.assertEqual(status, hp.STATUS_FAIL)
        status, _ = hp.check_log_freshness(self.tmp / "nonexistent", 24, now=T)
        self.assertEqual(status, hp.STATUS_SKIPPED)

    def test_check_log_freshness_empty_dir(self):
        """2026-12-06：空目录/仅占位文件证据不足 → skipped，不再判 fail。"""
        logs = (self.tmp / "logs")
        logs.mkdir()
        status, detail = hp.check_log_freshness(self.tmp, 24, now=T)
        self.assertEqual(status, hp.STATUS_SKIPPED)
        self.assertIn("占位", detail)

    def test_check_log_freshness_ignores_gitkeep(self):
        """占位 .gitkeep 的 mtime 不得被当作'最新日志'算出停更误报。"""
        logs = self.tmp / "logs"
        logs.mkdir()
        gk = logs / ".gitkeep"
        gk.write_text("", encoding="utf-8")
        old_ts = (T - timedelta(hours=3084.8)).timestamp()
        os.utime(gk, (old_ts, old_ts))
        status, detail = hp.check_log_freshness(self.tmp, 24, now=T)
        self.assertEqual(status, hp.STATUS_SKIPPED)
        self.assertNotIn("3084", detail)

    def test_check_log_freshness_real_log_still_counts(self):
        """真实日志超阈值仍须判 fail —— 排除占位不得放水漏报真 DOWN。"""
        logs = self.tmp / "logs"
        logs.mkdir()
        (logs / ".gitkeep").write_text("", encoding="utf-8")
        f = logs / "main.log"
        f.write_text("hello", encoding="utf-8")
        old_ts = (T - timedelta(hours=48)).timestamp()
        os.utime(f, (old_ts, old_ts))
        status, detail = hp.check_log_freshness(self.tmp, 24, now=T)
        self.assertEqual(status, hp.STATUS_FAIL)
        self.assertIn("main.log", detail)

    def test_check_heartbeat(self):
        fresh = {"health": {"last_heartbeat": (T - timedelta(minutes=10)).isoformat()}}
        self.assertEqual(hp.check_heartbeat(fresh, 120, now=T)[0], hp.STATUS_PASS)
        stale = {"health": {"last_heartbeat": (T - timedelta(hours=5)).isoformat()}}
        self.assertEqual(hp.check_heartbeat(stale, 120, now=T)[0], hp.STATUS_FAIL)
        self.assertEqual(hp.check_heartbeat({}, 120, now=T)[0], hp.STATUS_SKIPPED)
        bad = {"health": {"last_heartbeat": "not-a-date"}}
        self.assertEqual(hp.check_heartbeat(bad, 120, now=T)[0], hp.STATUS_SKIPPED)

    @unittest.skipUnless(hp.psutil is not None, "psutil 不可用，跳过进程探活测试")
    def test_check_process(self):
        status, _ = hp.check_process("python")
        self.assertEqual(status, hp.STATUS_PASS)
        status, detail = hp.check_process("zzz_no_such_process_zzz")
        self.assertEqual(status, hp.STATUS_FAIL)
        # 2026-12-06：文案须中性，不得把探测受限写成"进程不存在"
        self.assertIn("cmdline", detail)
        self.assertNotIn("未发现匹配进程", detail)


if __name__ == "__main__":
    unittest.main()
