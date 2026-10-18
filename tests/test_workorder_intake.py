# ============================================
# Author: AKO_studio
# Agent: AKO_cluster_guardian_agent
# Tests for: 工单收件通道（WO-OPS-20261018-016）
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

from src.core import workorder_intake as wi  # noqa: E402

T = datetime(2026, 10, 18, 14, 0, 0)


class TestExtractWoNo(unittest.TestCase):
    def test_plain_dispatch_filename(self):
        p = Path("_dispatch_WO-OPS-20261018-016-construction_order.md")
        self.assertEqual(wi.extract_wo_no(p), "WO-OPS-20261018-016")

    def test_sup_suffix_preserved(self):
        p = Path("_dispatch_WO-OPS-20261018-014-SUP-01_change_order.md")
        self.assertEqual(wi.extract_wo_no(p), "WO-OPS-20261018-014-SUP-01")

    def test_body_fallback(self):
        p = Path("_dispatch_no_number.md")
        self.assertEqual(wi.extract_wo_no(p, "正文引用 WO-LEG-20261018-009 修订"),
                         "WO-LEG-20261018-009")

    def test_unparsed_returns_empty(self):
        self.assertEqual(wi.extract_wo_no(Path("_dispatch_unknown.md")), "")


class TestScanWorkorderInbox(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.repo, ignore_errors=True))
        self.state_dir = self.repo / "output" / "state"

    def _write(self, name: str, body: str) -> Path:
        p = self.repo / name
        p.write_text(body, encoding="utf-8")
        return p

    def test_first_scan_receives_then_idempotent(self):
        self._write("_dispatch_WO-OPS-20261018-016-construction_order.md", "# 令文\n")
        first = wi.scan_workorder_inbox(self.repo, clock=lambda: T)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["wo_no"], "WO-OPS-20261018-016")
        self.assertFalse(first[0]["changed"])
        second = wi.scan_workorder_inbox(self.repo, clock=lambda: T)
        self.assertEqual(second, [])
        state = json.loads((self.state_dir / wi.STATE_FILE).read_text(encoding="utf-8"))
        self.assertEqual(len(state["files"]), 1)

    def test_content_change_reports_update(self):
        p = self._write("_dispatch_WO-OPS-20261018-016-construction_order.md", "v1\n")
        wi.scan_workorder_inbox(self.repo, clock=lambda: T)
        p.write_text("v2\n", encoding="utf-8")
        again = wi.scan_workorder_inbox(self.repo, clock=lambda: T)
        self.assertEqual(len(again), 1)
        self.assertTrue(again[0]["changed"])

    def test_non_dispatch_files_ignored(self):
        self._write("README.md", "not a dispatch")
        self._write("_dispatch_without_number.md", "no wo")
        got = wi.scan_workorder_inbox(self.repo, clock=lambda: T)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["wo_no"], "")

    def test_scan_does_not_recurse_into_snapshots(self):
        snap = self.repo / "output" / "snapshots" / "_dispatch_WO-OPS-20261017-001.md"
        snap.parent.mkdir(parents=True)
        snap.write_text("old copy", encoding="utf-8")
        got = wi.scan_workorder_inbox(self.repo, clock=lambda: T)
        self.assertEqual(got, [])


if __name__ == "__main__":
    unittest.main()
