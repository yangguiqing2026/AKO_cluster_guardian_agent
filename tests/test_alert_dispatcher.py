# ============================================
# Author: AKO_studio
# Agent: AKO_cluster_guardian_agent
# Tests for: 告警派发（netwatch 发件模块复用，P0-3）
# ============================================

import json
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).parent.parent
sys.path.insert(0, str(REPO))

from src.core import alert_dispatcher as ad  # noqa: E402
from src.core import health_probe as hp  # noqa: E402

NETWATCH_DIR = REPO.parent / "AKO_netwatch_agent"
T = datetime(2026, 10, 5, 12, 0, 0, tzinfo=hp.BEIJING_TZ)


def make_config(netwatch_dir):
    return {
        "patrol": {"alert_silence_minutes": 180},
        "notification": {
            "subject_prefix": "AKO-Guardian 值守告警",
            "recipient": "yangguiqing1970@qq.com",
            "netwatch_dir": str(netwatch_dir),
            "netwatch_config_json": "AKO_netwatch_agent_config.json",
        },
        "tiers": {"auto_action_whitelist": []},
        "remediation": {},
    }


def make_health(agent_id="AKO_x_agent", verdict="DOWN"):
    checks = [hp.CheckOutcome("process", "fail", "未发现匹配进程"),
              hp.CheckOutcome("log", "pass", "ok")]
    return hp.AgentHealth(agent_id=agent_id, verdict=verdict, checks=checks,
                          checked_at=T.isoformat(), registry_status="active", quality_tier="B")


def make_decision(action="alert_only", reason="铁律2：不在自动处置白名单，仅告警"):
    return {"agent_id": "AKO_x_agent", "verdict": "DOWN", "action": action, "reason": reason}


class FakeAlertState:
    def __init__(self):
        self._last = {}

    def should_send(self, event_key, silence_minutes):
        now = time.time()
        last = self._last.get(event_key)
        if last is None or (now - last) >= silence_minutes * 60:
            self._last[event_key] = now
            return True
        return False


class FakeNotifier:
    """替代真实 netwatch Notifier 的测试替身（记录调用）。"""

    def __init__(self, email="yangguiqing1970@qq.com", password=""):
        self.config = {"monitor": {"alert_silence_minutes": 180},
                       "notification": {"email": email}}
        self.email = email
        self.smtp_password = password
        self.alert_state = FakeAlertState()
        self.sent = []

    def send_email(self, subject, body, html=False):
        self.sent.append((subject, body))
        return True


class TestBridge(unittest.TestCase):
    @unittest.skipUnless((NETWATCH_DIR / "notifier.py").exists(), "netwatch 模块不存在，跳过")
    def test_load_real_module(self):
        cls = ad.NetwatchMailBridge(NETWATCH_DIR).load()
        self.assertIsInstance(cls, type)
        self.assertTrue(callable(getattr(cls, "send_email", None)))

    def test_missing_module_raises(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        with self.assertRaises(FileNotFoundError):
            ad.NetwatchMailBridge(tmp).load()


class TestBuildNotifierConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def test_fallback_when_netwatch_json_missing(self):
        cfg = make_config(NETWATCH_DIR)
        out = ad.build_notifier_config(cfg, self.tmp / "absent.json")
        self.assertEqual(out["notification"]["email"], "yangguiqing1970@qq.com")
        self.assertEqual(out["notification"]["smtp_host"], "smtp.qq.com")
        self.assertEqual(out["notification"]["smtp_port"], 465)
        self.assertEqual(out["notification"]["smtp_password_env"], "SMTP_PASS")
        self.assertEqual(out["monitor"]["alert_silence_minutes"], 180)

    def test_netwatch_json_used_recipient_overridden(self):
        nj = self.tmp / "nw.json"
        nj.write_text(json.dumps({"notification": {
            "email": "other@example.com", "smtp_host": "smtp.exmail.qq.com"}}), encoding="utf-8")
        cfg = make_config(NETWATCH_DIR)
        out = ad.build_notifier_config(cfg, nj)
        self.assertEqual(out["notification"]["smtp_host"], "smtp.exmail.qq.com")  # 同源配置优先
        self.assertEqual(out["notification"]["email"], "other@example.com")  # SMTP 登录账号不收收件覆盖
        self.assertEqual(out["notification"]["recipient"], "yangguiqing1970@qq.com")  # 收件口径覆盖


class TestDispatch(unittest.TestCase):
    def _dispatcher_with_fake(self, **fake_kw):
        cfg = make_config(NETWATCH_DIR)
        d = ad.AlertDispatcher(cfg, netwatch_dir=NETWATCH_DIR, clock=lambda: T)
        d.notifier = FakeNotifier(**fake_kw)
        return d

    def test_build_alert_required_fields(self):
        d = self._dispatcher_with_fake()
        _key, subject, body = d.build_alert(make_health(), make_decision(), "patrol_test")
        self.assertIn("AKO_x_agent", subject)
        self.assertIn("DOWN", subject)
        for token in ("时间:", "Agent: AKO_x_agent", "异常类型:", "guardian处置动作:", "巡查批次:"):
            self.assertIn(token, body)

    def test_dry_run_does_not_send(self):
        d = self._dispatcher_with_fake(password="secret")
        r = d.dispatch(make_health(), make_decision(), "p1", dry_run=True)
        self.assertEqual(r["mode"], "dry_run")
        self.assertFalse(r["sent"])
        self.assertEqual(len(d.notifier.sent), 0)

    def test_live_missing_password_reports_reason(self):
        d = self._dispatcher_with_fake(password="")
        r = d.dispatch(make_health(), make_decision(), "p1", dry_run=False)
        self.assertEqual(r["mode"], "live")
        self.assertFalse(r["sent"])
        self.assertIn("SMTP_PASS", r["error"])
        self.assertEqual(len(d.notifier.sent), 0)

    def test_live_send_success(self):
        d = self._dispatcher_with_fake(password="secret")
        r = d.dispatch(make_health(), make_decision(), "p1", dry_run=False)
        self.assertTrue(r["sent"])
        self.assertEqual(len(d.notifier.sent), 1)
        self.assertIn("AKO_x_agent", d.notifier.sent[0][0])

    def test_silence_window_suppresses_duplicate(self):
        d = self._dispatcher_with_fake(password="secret")
        r1 = d.dispatch(make_health(), make_decision(), "p1", dry_run=True)
        r2 = d.dispatch(make_health(), make_decision(), "p2", dry_run=True)
        self.assertEqual(r1["mode"], "dry_run")
        self.assertEqual(r2["mode"], "suppressed")

    def test_channel_unavailable_when_netwatch_missing(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        d = ad.AlertDispatcher(make_config(tmp), netwatch_dir=tmp, clock=lambda: T)
        r = d.dispatch(make_health(), make_decision(), "p1", dry_run=False)
        self.assertEqual(r["mode"], "channel_unavailable")
        self.assertFalse(r["sent"])

    # ── 批次汇总投递（WO-OPS-20261018-016：SMTP 限流修复） ──
    def test_digest_batches_multiple_alerts_into_one_email(self):
        d = self._dispatcher_with_fake(password="secret")
        items = [(make_health("AKO_a_agent"), make_decision()),
                 (make_health("AKO_b_agent"), make_decision())]
        outs = d.dispatch_digest(items, "p_digest", dry_run=False)
        self.assertEqual(len(outs), 2)
        self.assertTrue(all(o["sent"] for o in outs))
        self.assertEqual(len(d.notifier.sent), 1)
        subject, body = d.notifier.sent[0]
        self.assertIn("汇总", subject)
        self.assertIn("2 条", subject)
        self.assertIn("AKO_a_agent", body)
        self.assertIn("AKO_b_agent", body)

    def test_digest_dry_run_does_not_send(self):
        d = self._dispatcher_with_fake(password="secret")
        items = [(make_health("AKO_a_agent"), make_decision()),
                 (make_health("AKO_b_agent"), make_decision())]
        outs = d.dispatch_digest(items, "p_digest", dry_run=True)
        self.assertEqual(len(outs), 2)
        self.assertTrue(all(o["mode"] == "dry_run" for o in outs))
        self.assertEqual(len(d.notifier.sent), 0)

    def test_digest_failure_marks_all_unsent(self):
        d = self._dispatcher_with_fake(password="secret")
        d.notifier.send_email = lambda subject, body, html=False: False
        items = [(make_health("AKO_a_agent"), make_decision()),
                 (make_health("AKO_b_agent"), make_decision())]
        outs = d.dispatch_digest(items, "p_digest", dry_run=False)
        self.assertTrue(all(not o["sent"] for o in outs))
        self.assertTrue(all(o["mode"] == "live" for o in outs))
        self.assertTrue(all("send_email 返回失败" in o["error"] for o in outs))

    def test_digest_channel_unavailable_marks_each(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        d = ad.AlertDispatcher(make_config(tmp), netwatch_dir=tmp, clock=lambda: T)
        outs = d.dispatch_digest([(make_health(), make_decision())], "p1", dry_run=False)
        self.assertEqual(outs[0]["mode"], "channel_unavailable")
        self.assertFalse(outs[0]["sent"])

    # ── 每周巡检周报（2026-10-20：每周一 09:00 固定一封） ──
    def test_weekly_summary_sends_even_when_no_alerts(self):
        d = self._dispatcher_with_fake(password="secret")
        out = d.dispatch_weekly_summary([], "p_week", {"HEALTHY": 10}, dry_run=False)
        self.assertTrue(out["sent"])
        self.assertEqual(out["verdict"], "WEEKLY_REPORT")
        self.assertEqual(len(d.notifier.sent), 1)
        subject, body = d.notifier.sent[0]
        self.assertIn("周报", subject)
        self.assertIn("HEALTHY=10", body)
        self.assertIn("无异常告警", body)

    def test_weekly_summary_includes_all_alerts_and_bypasses_silence(self):
        d = self._dispatcher_with_fake(password="secret")
        items = [(make_health("AKO_a_agent"), make_decision()),
                 (make_health("AKO_b_agent"), make_decision())]
        first = d.dispatch_weekly_summary(items, "p1", {"DOWN": 2}, dry_run=False)
        second = d.dispatch_weekly_summary(items, "p2", {"DOWN": 2}, dry_run=False)
        self.assertTrue(first["sent"] and second["sent"])
        self.assertEqual(len(d.notifier.sent), 2, "周报不受逐条静默窗口限制")
        body = d.notifier.sent[0][1]
        self.assertIn("AKO_a_agent", body)
        self.assertIn("AKO_b_agent", body)

    def test_weekly_summary_dry_run_does_not_send(self):
        d = self._dispatcher_with_fake(password="secret")
        out = d.dispatch_weekly_summary([], "p_week", {"HEALTHY": 3}, dry_run=True)
        self.assertEqual(out["mode"], "dry_run")
        self.assertFalse(out["sent"])
        self.assertEqual(len(d.notifier.sent), 0)

    # ── INS-008 配额告警（同一通道 / 同一静默窗口） ──
    def test_dispatch_quota_critical_sends_error_notice(self):
        d = self._dispatcher_with_fake(password="secret")
        r = d.dispatch_quota("AKO_x_agent", "critical",
                             "Agent AKO_x_agent 日志目录占用 600.0MB（120.0%），已降级至 ERROR 级",
                             "p1", dry_run=False)
        self.assertTrue(r["sent"])
        self.assertEqual(len(d.notifier.sent), 1)
        subject, body = d.notifier.sent[0]
        self.assertIn("日志配额超限", subject)
        self.assertIn("ERROR", body)
        self.assertEqual(r["level"], "critical")

    def test_dispatch_quota_respects_silence(self):
        d = self._dispatcher_with_fake(password="secret")
        r1 = d.dispatch_quota("AKO_x_agent", "warn", "msg", "p1", dry_run=True)
        r2 = d.dispatch_quota("AKO_x_agent", "warn", "msg", "p2", dry_run=True)
        self.assertEqual(r1["mode"], "dry_run")
        self.assertEqual(r2["mode"], "suppressed")


if __name__ == "__main__":
    unittest.main()
