# -*- coding: utf-8 -*-
"""P6：巡检异常 → Clinic 病单投递测试。"""
import json
import shutil
import sys
import uuid
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import main as guardian_main  # noqa: E402


def _base() -> Path:
    base = Path(r"D:\AKO\ako_test_tmp") / f"guardian_handoff_{uuid.uuid4().hex[:8]}"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _summary() -> dict:
    return {
        "patrol_id": "guardian_patrol_test_0001",
        "healths": [
            {
                "agent_id": "AKO_hub_intake_agent",
                "verdict": "DEGRADED",
                "checked_at": "2026-10-22T10:00:00+08:00",
                "checks": [
                    {"check": "port", "status": "pass", "detail": "5026 可连接"},
                    {"check": "log", "status": "fail", "detail": "web.log 停更 29h"},
                ],
            },
            {
                "agent_id": "AKO_demo_agent",
                "verdict": "DOWN",
                "checked_at": "2026-10-22T10:00:00+08:00",
                "checks": [{"check": "process", "status": "fail", "detail": "未找到进程"}],
            },
            {
                "agent_id": "AKO_hub_agent",
                "verdict": "HEALTHY",
                "checks": [{"check": "port", "status": "pass"}],
            },
            {
                "agent_id": "AKO_netwatch_agent",
                "verdict": "UNKNOWN",
                "checks": [{"check": "process", "status": "skipped"}],
            },
            {
                "agent_id": "AKO_clinic_agent",
                "verdict": "DEGRADED",
                "checks": [{"check": "log", "status": "fail"}],
            },
        ],
    }


def test_emit_repair_requests_for_abnormal_agents(
        monkeypatch: pytest.MonkeyPatch) -> None:
    base = _base()
    try:
        inbox = base / "inbox"
        inbox.mkdir()
        output = base / "output"
        cases = base / "cases.json"
        monkeypatch.setattr(guardian_main, "CLINIC_INBOX_DIR", inbox)

        stats = guardian_main._emit_repair_requests(
            _summary(), output, {"enabled": True}, cases_path=cases)

        assert stats == {"emitted": 2, "skipped_existing": 0,
                         "skipped_self": 1, "skipped_not_abnormal": 2}
        files = sorted(inbox.glob("REQ-*.json"))
        assert len(files) == 2
        items = {json.loads(p.read_text(encoding="utf-8"))["target"]["agent_name"]:
                 json.loads(p.read_text(encoding="utf-8")) for p in files}
        assert set(items) == {"AKO_hub_intake_agent", "AKO_demo_agent"}
        degraded = items["AKO_hub_intake_agent"]
        assert degraded["request_type"] == "repair_request"
        assert degraded["target"]["priority"] == "normal"
        assert "log:fail" in degraded["trigger_reason"]
        assert degraded["evidence"]["patrol_id"] == "guardian_patrol_test_0001"
        assert items["AKO_demo_agent"]["target"]["priority"] == "high"

        again = guardian_main._emit_repair_requests(
            _summary(), output, {"enabled": True}, cases_path=cases)
        assert again["emitted"] == 0
        assert again["skipped_existing"] == 2
        ledger = json.loads(cases.read_text(encoding="utf-8"))
        assert ledger["AKO_hub_intake_agent"]["state"] == "open"
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_disabled_handoff_emits_nothing(
        monkeypatch: pytest.MonkeyPatch) -> None:
    base = _base()
    try:
        inbox = base / "inbox"
        inbox.mkdir()
        monkeypatch.setattr(guardian_main, "CLINIC_INBOX_DIR", inbox)

        stats = guardian_main._emit_repair_requests(
            _summary(), base / "output", {"enabled": False},
            cases_path=base / "cases.json")

        assert stats["emitted"] == 0
        assert not list(inbox.glob("REQ-*.json"))
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_old_processed_request_does_not_block_today(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """历史病单不应让同一 Agent 永久免送；只按当天去重。"""
    base = _base()
    try:
        inbox = base / "inbox"
        processed = inbox / "processed"
        processed.mkdir(parents=True)
        (processed / "REQ-20260101-001.json").write_text(json.dumps({
            "target": {"agent_name": "AKO_hub_intake_agent"},
        }), encoding="utf-8")
        monkeypatch.setattr(guardian_main, "CLINIC_INBOX_DIR", inbox)

        stats = guardian_main._emit_repair_requests(
            _summary(), base / "output", {"enabled": True},
            cases_path=base / "cases.json")

        assert stats["emitted"] == 2
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_recovered_agent_closes_case_and_updates_registry(
        monkeypatch: pytest.MonkeyPatch) -> None:
    base = _base()
    try:
        cases_path = base / "cases.json"
        cases_path.write_text(json.dumps({
            "AKO_hub_intake_agent": {
                "agent_id": "AKO_hub_intake_agent",
                "req_id": "REQ-20261022-001",
                "state": "open",
                "last_verdict": "DEGRADED",
            },
        }), encoding="utf-8")
        posted: list = []
        monkeypatch.setattr(
            guardian_main, "_post_registry_health",
            lambda agent, patrol_id, status="healthy": posted.append(
                (agent, patrol_id, status)) or True,
        )
        summary = {
            "patrol_id": "patrol_recovery_test",
            "healths": [{"agent_id": "AKO_hub_intake_agent",
                         "verdict": "HEALTHY", "checks": []}],
        }

        stats = guardian_main._close_recovered_cases(summary, path=cases_path)

        assert stats["closed"] == 1
        assert posted == [("AKO_hub_intake_agent", "patrol_recovery_test", "healthy")]
        ledger = json.loads(cases_path.read_text(encoding="utf-8"))
        assert ledger["AKO_hub_intake_agent"]["state"] == "resolved"
        assert ledger["AKO_hub_intake_agent"]["recovery_verified"] is True
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_still_degraded_case_stays_open(
        monkeypatch: pytest.MonkeyPatch) -> None:
    base = _base()
    try:
        cases_path = base / "cases.json"
        cases_path.write_text(json.dumps({
            "AKO_hub_intake_agent": {
                "agent_id": "AKO_hub_intake_agent",
                "state": "open",
            },
        }), encoding="utf-8")
        monkeypatch.setattr(
            guardian_main, "_post_registry_health",
            lambda *args, **kwargs: True,
        )
        summary = {
            "patrol_id": "patrol_still_bad",
            "healths": [{"agent_id": "AKO_hub_intake_agent",
                         "verdict": "DEGRADED", "checks": []}],
        }

        stats = guardian_main._close_recovered_cases(summary, path=cases_path)

        assert stats["closed"] == 0
        assert stats["still_open"] == 1
        ledger = json.loads(cases_path.read_text(encoding="utf-8"))
        assert ledger["AKO_hub_intake_agent"]["state"] == "open"
    finally:
        shutil.rmtree(base, ignore_errors=True)
