# -*- coding: utf-8 -*-
"""Guardian → Clinic 预约单投递回归测试（P1）。"""
import json
import shutil
import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import main  # noqa: E402


class TestGuardianClinicHandoff(unittest.TestCase):

    def setUp(self) -> None:
        self.base = (Path(r"D:\AKO\ako_test_tmp")
                     / f"guardian_p1_{uuid.uuid4().hex[:8]}")
        self.base.mkdir(parents=True, exist_ok=True)
        self.inbox = self.base / "clinic" / "interface" / "inbox"
        self.inbox.mkdir(parents=True)
        self.output = self.base / "guardian_output"
        self._original_inbox = main.CLINIC_INBOX_DIR
        main.CLINIC_INBOX_DIR = self.inbox

    def tearDown(self) -> None:
        main.CLINIC_INBOX_DIR = self._original_inbox
        shutil.rmtree(self.base, ignore_errors=True)

    def _request(self) -> dict:
        return {
            "request_id": "REQ-20261019-001",
            "request_type": "scheduled_scan",
            "trigger_source": "test",
            "target": {"agent_name": "AKO_sandbox_probe_agent"},
        }

    def test_default_inbox_uses_clinic_interface_path(self) -> None:
        self.assertEqual(main.CLINIC_INBOX_DIR.parts[-2:], ("interface", "inbox"))

    def test_request_reaches_clinic_inbox(self) -> None:
        alert = {"alert_id": "ALERT-20261019-001", "alert_type": "test", "severity": "info"}
        result = main._write_output([self._request(), alert], self.output)

        self.assertEqual(result, {"requests_written": 1, "alerts_written": 1})
        inbox_file = self.inbox / "REQ-20261019-001.json"
        alert_file = self.output / "alert_queue" / "ALERT-20261019-001.json"
        self.assertTrue(inbox_file.exists())
        self.assertTrue(alert_file.exists())
        self.assertEqual(json.loads(inbox_file.read_text(encoding="utf-8")), self._request())
        self.assertFalse((self.inbox / "ALERT-20261019-001.json").exists())

    def test_missing_inbox_is_non_fatal(self) -> None:
        missing = self.base / "missing" / "inbox"
        main.CLINIC_INBOX_DIR = missing

        result = main._write_output([self._request()], self.output)

        self.assertEqual(result["requests_written"], 1)
        self.assertFalse(missing.exists())
        self.assertTrue((self.output / "request_queue" / "REQ-20261019-001.json").exists())

    def test_repeat_write_is_idempotent(self) -> None:
        main._write_output([self._request()], self.output)
        main._write_output([self._request()], self.output)

        files = list(self.inbox.glob("REQ-*.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(json.loads(files[0].read_text(encoding="utf-8")), self._request())


if __name__ == "__main__":
    unittest.main()
