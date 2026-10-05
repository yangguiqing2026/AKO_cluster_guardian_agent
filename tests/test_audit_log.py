# ============================================
# Author: AKO_studio
# Agent: AKO_cluster_guardian_agent
# Tests for: 审计留痕（JSONL 落盘）
# ============================================

import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).parent.parent
sys.path.insert(0, str(REPO))

from src.core import audit_log as al  # noqa: E402
from src.core import health_probe as hp  # noqa: E402

T = datetime(2026, 10, 5, 12, 0, 0, tzinfo=hp.BEIJING_TZ)


class TestAuditLog(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def _log(self):
        return al.AuditLog(self.tmp, clock=lambda: T)

    def test_monthly_path(self):
        self.assertEqual(self._log().path_for().name, "guardian_audit_202610.jsonl")

    def test_record_and_read(self):
        log = self._log()
        log.record("patrol_start", obj="fleet", result="running", detail={"patrol_id": "p1"})
        log.record("probe", obj="AKO_a_agent", result="DOWN", duration_ms=12,
                   detail={"checks": [{"check": "process", "status": "fail", "detail": "x"}]})
        entries = log.read_all()
        self.assertEqual(len(entries), 2)
        first = entries[0]
        for key in ("ts", "action", "object", "result", "duration_ms"):
            self.assertIn(key, first)
        self.assertEqual(first["ts"], T.isoformat())
        self.assertEqual(entries[1]["duration_ms"], 12)

    def test_append_across_instances(self):
        self._log().record("patrol_start")
        self._log().record("patrol_end")
        self.assertEqual(len(self._log().read_all()), 2)

    def test_malformed_line_tolerated(self):
        log = self._log()
        log.record("probe")
        with open(log.path_for(), "a", encoding="utf-8") as f:
            f.write("not-json\n\n")
        self.assertEqual(len(log.read_all()), 1)


if __name__ == "__main__":
    unittest.main()
