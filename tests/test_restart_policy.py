# ============================================
# Author: AKO_studio
# Agent: AKO_cluster_guardian_agent
# Tests for: 自动重启与降级策略（P0-5 熔断 / 铁律2 白名单）
# ============================================

import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).parent.parent
sys.path.insert(0, str(REPO))

from src.core import health_probe as hp  # noqa: E402
from src.core import restart_policy as rp  # noqa: E402

T = datetime(2026, 10, 5, 12, 0, 0, tzinfo=hp.BEIJING_TZ)


class FakeClock:
    def __init__(self, dt):
        self.dt = dt

    def __call__(self):
        return self.dt

    def advance(self, **kw):
        self.dt += timedelta(**kw)


def make_health(agent_id, verdict):
    return hp.AgentHealth(agent_id=agent_id, verdict=verdict, checked_at=T.isoformat())


def make_config(whitelist=None, enabled=True):
    return {
        "tiers": {"auto_action_whitelist": list(whitelist or [])},
        "remediation": {
            "circuit_breaker": {"max_restarts_per_24h": 3, "action_on_trip": "alert_only"},
            "restart_targets": {
                "AKO_x_agent": {
                    "enabled": enabled,
                    "command": f'"{sys.executable}" -c "import sys; sys.exit(0)"',
                    "timeout_seconds": 30,
                },
            },
        },
    }


class TestDecide(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def _policy(self, whitelist=None, enabled=True):
        return rp.RestartPolicy(make_config(whitelist, enabled), self.tmp, clock=FakeClock(T))

    def test_healthy_no_action(self):
        d = self._policy().decide(make_health("AKO_x_agent", hp.VERDICT_HEALTHY))
        self.assertEqual(d["action"], rp.ACTION_NONE)

    def test_down_not_whitelisted_alert_only(self):
        d = self._policy().decide(make_health("AKO_x_agent", hp.VERDICT_DOWN))
        self.assertEqual(d["action"], rp.ACTION_ALERT_ONLY)
        self.assertIn("铁律2", d["reason"])

    def test_down_whitelisted_but_disabled_alert_only(self):
        d = self._policy(whitelist=["AKO_x_agent"], enabled=False).decide(
            make_health("AKO_x_agent", hp.VERDICT_DOWN))
        self.assertEqual(d["action"], rp.ACTION_ALERT_ONLY)

    def test_down_whitelisted_allows_restart(self):
        d = self._policy(whitelist=["AKO_x_agent"]).decide(make_health("AKO_x_agent", hp.VERDICT_DOWN))
        self.assertEqual(d["action"], rp.ACTION_RESTART)
        self.assertIn("第 1 次", d["reason"])

    def test_degraded_is_degrade_notice(self):
        d = self._policy().decide(make_health("AKO_x_agent", hp.VERDICT_DEGRADED))
        self.assertEqual(d["action"], rp.ACTION_DEGRADE_NOTICE)

    def test_circuit_breaker_trips_after_three(self):
        policy = self._policy(whitelist=["AKO_x_agent"])
        for _ in range(3):
            policy.ledger.record_restart("AKO_x_agent")
        d = policy.decide(make_health("AKO_x_agent", hp.VERDICT_DOWN))
        self.assertEqual(d["action"], rp.ACTION_RESTART_BLOCKED)
        self.assertIn("熔断", d["reason"])
        self.assertEqual(d["restarts_in_window"], 3)


class TestLedger(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def test_window_purge_and_persistence(self):
        clock = FakeClock(T)
        ledger = rp.RestartLedger(self.tmp / "ledger.json", clock=clock)
        for _ in range(3):
            ledger.record_restart("AKO_x_agent")
        self.assertEqual(ledger.count_last_window("AKO_x_agent"), 3)
        clock.advance(hours=25)
        self.assertEqual(ledger.count_last_window("AKO_x_agent"), 0)
        ledger.record_restart("AKO_x_agent")
        # 新实例从同一文件读取（持久化）
        ledger2 = rp.RestartLedger(self.tmp / "ledger.json", clock=clock)
        self.assertEqual(ledger2.count_last_window("AKO_x_agent"), 1)


class TestExecuteRestart(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def _policy(self):
        return rp.RestartPolicy(make_config(whitelist=["AKO_x_agent"]), self.tmp, clock=FakeClock(T))

    def test_success_records_attempt(self):
        policy = self._policy()
        target = policy.restart_targets["AKO_x_agent"]
        r = policy.execute_restart("AKO_x_agent", target)
        self.assertTrue(r["ok"])
        self.assertEqual(r["returncode"], 0)
        self.assertEqual(r["attempt_in_window"], 1)
        self.assertEqual(policy.ledger.count_last_window("AKO_x_agent"), 1)

    def test_failure_records_attempt_too(self):
        policy = self._policy()
        target = dict(policy.restart_targets["AKO_x_agent"],
                      command=f'"{sys.executable}" -c "import sys; sys.exit(3)"')
        r = policy.execute_restart("AKO_x_agent", target)
        self.assertFalse(r["ok"])
        self.assertEqual(r["returncode"], 3)
        # 失败重试同样计入熔断窗口（防失败循环）
        self.assertEqual(policy.ledger.count_last_window("AKO_x_agent"), 1)


if __name__ == "__main__":
    unittest.main()
