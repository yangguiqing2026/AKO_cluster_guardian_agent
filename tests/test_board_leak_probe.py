# ============================================
# Author: AKO_studio
# Agent: AKO_cluster_guardian_agent
# Tests for: INS-013 看板漏登巡检（WO-LEG-20261019-001-S1 T3）
# ============================================

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).parent.parent
sys.path.insert(0, str(REPO))

from src.core import board_leak_probe as blp  # noqa: E402
from src.core.audit_log import AuditLog  # noqa: E402

BJT = timezone(timedelta(hours=8))
T = datetime(2026, 10, 19, 12, 0, 0, tzinfo=BJT)


class TestMobileRowSchema(unittest.TestCase):
    def test_valid_row(self):
        row = {
            "时间": "2026-10-19 06:32",
            "来源": "y手机",
            "指令摘要": "③验签按原单施工",
            "类型": "internal_exec",
            "状态": "执行中",
            "回执/批注": "WO-LEG-20261019-001-S1/T2",
        }
        self.assertEqual(blp.validate_mobile_row(row), [])

    def test_missing_and_invalid_fields(self):
        row = {"时间": "", "来源": "未知", "指令摘要": "x", "类型": "bad", "状态": "bad"}
        problems = blp.validate_mobile_row(row)
        for field in ("时间", "来源", "类型", "状态", "回执/批注"):
            self.assertIn(field, problems)


class TestDetectLeaks(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))
        self.board = self.root / "duty_board.jsonl"
        self.board.write_text("", encoding="utf-8")
        self.inbox = self.root / "kimi_to_yueer"
        self.inbox.mkdir()
        self.activity = self.root / "yueyue_activity.json"

    def _config(self):
        return {
            "board_path": str(self.board),
            "activity_path": str(self.activity),
            "message_dirs": [str(self.inbox)],
            "threshold_minutes": 10,
        }

    def _write_message(self, name="msg.md", msg_id="A2A-20261019-001", age_minutes=11):
        path = self.inbox / name
        path.write_text(
            f"---\nmsg_id: {msg_id}\nfrom: k\nto: 月儿\n---\n正文\n",
            encoding="utf-8",
        )
        stamp = T.timestamp() - age_minutes * 60
        os.utime(path, (stamp, stamp))
        return path

    def test_message_leak_detected(self):
        path = self._write_message()
        leaks = blp.detect_leaks(self._config(), now=T)
        self.assertEqual(len(leaks), 1, leaks)
        self.assertEqual(leaks[0]["kind"], "message")
        self.assertEqual(leaks[0]["id"], "A2A-20261019-001")
        self.assertEqual(leaks[0]["file"], str(path))
        self.assertGreaterEqual(leaks[0]["age_minutes"], 10)

    def test_registered_message_not_leak(self):
        self._write_message()
        self.board.write_text(
            json.dumps({"msg_id": "A2A-20261019-001",
                        "logged_at": "2026-10-19T11:55:00+08:00"},
                       ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(blp.detect_leaks(self._config(), now=T), [])

    def test_fresh_message_not_leak(self):
        self._write_message(age_minutes=5)
        self.assertEqual(blp.detect_leaks(self._config(), now=T), [])

    def test_activity_leak_detected(self):
        self.activity.write_text(
            json.dumps({"last_activity_at": "2026-10-19T11:49:00+08:00"}),
            encoding="utf-8",
        )
        self.board.write_text(
            json.dumps({"msg_id": "old", "logged_at": "2026-10-19T11:30:00+08:00"},
                       ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        leaks = blp.detect_leaks(self._config(), now=T)
        self.assertEqual(len(leaks), 1, leaks)
        self.assertEqual(leaks[0]["kind"], "activity")

    def test_activity_with_newer_board_row_not_leak(self):
        self.activity.write_text(
            json.dumps({"last_activity_at": "2026-10-19T11:49:00+08:00"}),
            encoding="utf-8",
        )
        self.board.write_text(
            json.dumps({"msg_id": "new", "logged_at": "2026-10-19T11:52:00+08:00"},
                       ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(blp.detect_leaks(self._config(), now=T), [])


class FakeDispatcher:
    def __init__(self):
        self.calls = []

    def dispatch_board_leak(self, leak, patrol_id, dry_run=False):
        self.calls.append({"leak": leak, "patrol_id": patrol_id, "dry_run": dry_run})
        return {"sent": False, "mode": "dry_run", "error": "演练模式：未实发"}


class TestRunProbe(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))
        self.board = self.root / "duty_board.jsonl"
        self.board.write_text("", encoding="utf-8")
        self.inbox = self.root / "kimi_to_yueer"
        self.inbox.mkdir()
        self.activity = self.root / "yueyue_activity.json"
        self.activity.write_text(
            json.dumps({"last_activity_at": "2026-10-19T11:49:00+08:00"}),
            encoding="utf-8",
        )
        self.audit = AuditLog(self.root / "audit", clock=lambda: T)
        self.dispatcher = FakeDispatcher()

    def test_probe_disabled_is_noop(self):
        summary = blp.run_board_leak_probe(
            self.root, {"board_leak": {"enabled": False}},
            audit=self.audit, dispatcher=self.dispatcher, clock=lambda: T,
        )
        self.assertFalse(summary["enabled"])
        self.assertEqual(summary["leaks"], [])
        self.assertEqual(self.dispatcher.calls, [])

    def test_probe_detects_and_dispatches(self):
        cfg = {"board_leak": {
            "enabled": True,
            "board_path": str(self.board),
            "activity_path": str(self.activity),
            "message_dirs": [str(self.inbox)],
            "threshold_minutes": 10,
        }}
        summary = blp.run_board_leak_probe(
            self.root, cfg, audit=self.audit, dispatcher=self.dispatcher,
            clock=lambda: T, dry_run=True, patrol_id="patrol_test",
        )
        self.assertEqual(summary["probe"], "INS-013")
        self.assertEqual(len(summary["leaks"]), 1)
        self.assertEqual(len(self.dispatcher.calls), 1)
        self.assertEqual(self.dispatcher.calls[0]["leak"]["kind"], "activity")

        actions = [entry["action"] for entry in self.audit.read_all()]
        self.assertIn("board_leak_detected", actions)
        self.assertIn("board_leak_alert", actions)


if __name__ == "__main__":
    unittest.main()
