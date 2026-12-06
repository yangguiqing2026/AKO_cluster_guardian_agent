# ============================================
# Author: AKO_studio
# Agent: AKO_cluster_guardian_agent
# Tests for: WO-Watcher 外挂心跳探针（WO-OPS-20261019-024）
# ============================================

import json
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).parent.parent
sys.path.insert(0, str(REPO))

from src.core import alert_dispatcher as ad  # noqa: E402
from src.core import watcher_probe as wp  # noqa: E402

BJT = timezone(timedelta(hours=8))
T = datetime(2026, 10, 19, 12, 0, 0, tzinfo=BJT)


class FakeClock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class FakeDispatcher:
    """告警派发替身：记录调用顺序与内容。"""

    def __init__(self, sent=True, mode="live", events=None):
        self.sent = sent
        self.mode = mode
        self.calls = []
        self.events = events if events is not None else []

    def dispatch_watcher_probe(self, evaluation, dry_run=False):
        self.calls.append(dict(evaluation))
        self.events.append("alert")
        return {"sent": self.sent, "mode": self.mode, "error": "",
                "subject": "test-subject"}


class FakeRunner:
    """拉起执行替身：记录命令，不执行任何系统命令。"""

    def __init__(self, ok=True, events=None):
        self.ok = ok
        self.calls = []
        self.events = events if events is not None else []

    def __call__(self, command, timeout):
        self.calls.append(list(command))
        self.events.append("pull")
        return {"ok": self.ok, "returncode": 0 if self.ok else 1,
                "stdout": "fake", "stderr": "", "error": "",
                "duration_ms": 0}


class FakeNotifier:
    """netwatch Notifier 替身（只用于告警正文断言）。"""

    def __init__(self):
        self.config = {"monitor": {"alert_silence_minutes": 180},
                       "notification": {"email": "yangguiqing1970@qq.com"}}
        self.email = "yangguiqing1970@qq.com"
        self.smtp_password = "secret"
        self.sent = []
        self.alert_state = self

    def should_send(self, event_key, silence_minutes):
        return True

    def send_email(self, subject, body, html=False):
        self.sent.append((subject, body))
        return True


def _iso(dt):
    return dt.isoformat()


class TestEvaluateHeartbeat(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.hb = self.tmp / "watcher_heartbeat.txt"

    def test_healthy(self):
        self.hb.write_text(_iso(T - timedelta(minutes=4)) + "\n", encoding="utf-8")
        out = wp.evaluate_heartbeat(self.hb, 11, now=T)
        self.assertEqual(out["verdict"], wp.VERDICT_HEALTHY)
        self.assertAlmostEqual(out["age_minutes"], 4.0)

    def test_stale_over_threshold(self):
        self.hb.write_text(_iso(T - timedelta(minutes=11, seconds=1)), encoding="utf-8")
        out = wp.evaluate_heartbeat(self.hb, 11, now=T)
        self.assertEqual(out["verdict"], wp.VERDICT_STALE)
        self.assertGreater(out["age_minutes"], 11)

    def test_missing(self):
        out = wp.evaluate_heartbeat(self.hb, 11, now=T)
        self.assertEqual(out["verdict"], wp.VERDICT_MISSING)
        self.assertIsNone(out["age_minutes"])

    def test_unparseable(self):
        self.hb.write_text("not-a-time\n", encoding="utf-8")
        out = wp.evaluate_heartbeat(self.hb, 11, now=T)
        self.assertEqual(out["verdict"], wp.VERDICT_UNPARSEABLE)

    def test_naive_timestamp_treated_as_beijing(self):
        self.hb.write_text("2026-10-19T11:58:00\n", encoding="utf-8")
        out = wp.evaluate_heartbeat(self.hb, 11, now=T)
        self.assertEqual(out["verdict"], wp.VERDICT_HEALTHY)
        self.assertAlmostEqual(out["age_minutes"], 2.0)


class TestApproval(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.approval = self.tmp / "watcher_pull_approval.txt"

    def test_absent(self):
        out = wp.approval_status(self.approval, now=T)
        self.assertFalse(out["present"])

    def test_wrong_date(self):
        self.approval.write_text("APPROVE 2026-10-18\n", encoding="utf-8")
        out = wp.approval_status(self.approval, now=T)
        self.assertFalse(out["present"])

    def test_today_present(self):
        self.approval.write_text("演练用临时确认 2026-10-19\n", encoding="utf-8")
        out = wp.approval_status(self.approval, now=T)
        self.assertTrue(out["present"])


class TestPullCommand(unittest.TestCase):
    def test_command_shape(self):
        self.assertEqual(
            wp.build_pull_command("AKO-YueyueServer-WO-Watcher"),
            ["schtasks", "/Run", "/TN", "AKO-YueyueServer-WO-Watcher"],
        )


class TestWatcherProbeFlow(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.repo, ignore_errors=True))
        self.hb = self.repo / "watcher_heartbeat.txt"
        self.approval = self.repo / "watcher_pull_approval.txt"
        self.state = self.repo / "state" / "watcher_probe_state.json"
        self.clock = FakeClock(T)
        self.events = []
        self.dispatcher = FakeDispatcher(events=self.events)
        self.runner = FakeRunner(events=self.events)
        self.probe = self._probe()

    def _config(self, **overrides):
        section = {
            "enabled": True,
            "interval_seconds": 60,
            "heartbeat_file": str(self.hb),
            "max_age_minutes": 11,
            "approval_file": str(self.approval),
            "task_name": "AKO-YueyueServer-WO-Watcher",
            "pull_enabled": True,
            "require_alert_sent": True,
            "alert_retry_seconds": 300,
            "pull_timeout_seconds": 5,
            "max_pulls_per_24h": 3,
            "state_file": str(self.state),
        }
        section.update(overrides)
        return {"patrol": {"alert_silence_minutes": 180},
                "notification": {"subject_prefix": "T",
                                 "netwatch_dir": str(self.repo / "no_netwatch")},
                "watcher_probe": section}

    def _probe(self, **overrides):
        return wp.WatcherProbe(self.repo, self._config(**overrides),
                               dispatcher=self.dispatcher,
                               pull_runner=self.runner,
                               clock=self.clock)

    def _write_heartbeat(self, dt):
        self.hb.write_text(_iso(dt) + "\n", encoding="utf-8")

    def _write_approval(self, dt):
        self.approval.write_text(f"演练用临时确认 {dt.strftime('%Y-%m-%d')}\n",
                                 encoding="utf-8")

    def test_healthy_does_nothing(self):
        self._write_heartbeat(T - timedelta(minutes=2))
        result = self.probe.run_once()
        self.assertEqual(result["verdict"], wp.VERDICT_HEALTHY)
        self.assertEqual(result["action"], "none")
        self.assertEqual(self.dispatcher.calls, [])
        self.assertEqual(self.runner.calls, [])

    def test_stale_without_approval_alerts_only(self):
        self._write_heartbeat(T - timedelta(minutes=12))
        result = self.probe.run_once()
        self.assertEqual(result["action"], "alert_only_awaiting_approval")
        self.assertEqual(len(self.dispatcher.calls), 1)
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.events, ["alert"])

    def test_alert_before_pull_and_single_pull_per_episode(self):
        self._write_heartbeat(T - timedelta(minutes=12))
        self._write_approval(T)
        result = self.probe.run_once()
        self.assertEqual(result["action"], "pulled")
        self.assertEqual(self.events, ["alert", "pull"])
        self.assertEqual(self.runner.calls,
                         [["schtasks", "/Run", "/TN", "AKO-YueyueServer-WO-Watcher"]])

        # 同一失效周期：再次运行不得重复拉起
        result2 = self.probe.run_once()
        self.assertEqual(result2["action"], "already_pulled")
        self.assertEqual(len(self.runner.calls), 1)

    def test_alert_not_delivered_blocks_pull(self):
        self.dispatcher.sent = False
        self.dispatcher.mode = "channel_unavailable"
        self._write_heartbeat(T - timedelta(minutes=12))
        self._write_approval(T)
        result = self.probe.run_once()
        self.assertEqual(result["action"], "pull_blocked_alert_not_delivered")
        self.assertEqual(self.runner.calls, [])

    def test_recovery_resets_episode(self):
        self._write_heartbeat(T - timedelta(minutes=12))
        self._write_approval(T)
        self.probe.run_once()
        self.assertEqual(len(self.runner.calls), 1)

        self._write_heartbeat(T)
        result = self.probe.run_once()
        self.assertEqual(result["action"], "recovered")

        # 新周期：再次失效应重新告警并可拉起（24h 内第 2 次）
        self.clock.now = T + timedelta(hours=1)
        self._write_heartbeat(self.clock.now - timedelta(minutes=12))
        result = self.probe.run_once()
        self.assertEqual(result["action"], "pulled")
        self.assertEqual(len(self.runner.calls), 2)

    def test_circuit_breaker_blocks_pull(self):
        now = T
        history = [(now - timedelta(minutes=m)).isoformat() for m in (10, 20, 30)]
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps({"pull_history": history}), encoding="utf-8")
        self._write_heartbeat(now - timedelta(minutes=12))
        self._write_approval(now)
        result = self.probe.run_once()
        self.assertEqual(result["action"], "pull_blocked_circuit_breaker")
        self.assertEqual(self.runner.calls, [])

    def test_audit_trail_written(self):
        self._write_heartbeat(T - timedelta(minutes=12))
        self._write_approval(T)
        self.probe.run_once()
        audit_files = list((self.repo / "output" / "audit").glob("guardian_audit_*.jsonl"))
        self.assertEqual(len(audit_files), 1)
        actions = [json.loads(line)["action"]
                   for line in audit_files[0].read_text(encoding="utf-8").splitlines()]
        self.assertIn("watcher_probe_failed", actions)
        self.assertIn("watcher_probe_alert", actions)
        self.assertIn("watcher_probe_pull", actions)

        self._write_heartbeat(T)
        self.probe.run_once()
        actions = [json.loads(line)["action"]
                   for line in audit_files[0].read_text(encoding="utf-8").splitlines()]
        self.assertIn("watcher_probe_recover", actions)


class TestDispatchWatcherProbe(unittest.TestCase):
    def test_body_contains_required_evidence_fields(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        cfg = {
            "patrol": {"alert_silence_minutes": 180},
            "notification": {"subject_prefix": "T",
                             "netwatch_dir": str(tmp),
                             "netwatch_config_json": "none.json"},
        }
        d = ad.AlertDispatcher(cfg, netwatch_dir=tmp, clock=lambda: T)
        notifier = FakeNotifier()
        d.notifier = notifier
        evaluation = {
            "verdict": wp.VERDICT_STALE,
            "detail": "心跳停更 12.0 分钟（阈值 11 分钟）",
            "heartbeat_file": "E:\\x\\watcher_heartbeat.txt",
            "last_heartbeat": _iso(T - timedelta(minutes=12)),
            "pulls_last_24h": 1,
            "max_pulls_per_24h": 3,
        }
        out = d.dispatch_watcher_probe(evaluation)
        self.assertTrue(out["sent"])
        subject, body = notifier.sent[0]
        self.assertIn("WO-Watcher", subject)
        for token in ("心跳判定:", "异常类型:", "心跳文件:", "最后心跳:",
                      "先发本告警", "人工确认文件", "24h 内已拉起: 1 次"):
            self.assertIn(token, body)


if __name__ == "__main__":
    unittest.main()
