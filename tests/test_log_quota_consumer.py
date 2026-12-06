"""WO-OPS-20261017-006：日志配额覆盖态消费端单测。

覆盖铁律 1（fail-open）与降级态强制 ERROR 语义；全部用例只读写 pytest 临时目录，
不触碰生产 ``output/state`` 与任何 Agent 的 ``logs/``。
"""
from __future__ import annotations

import io
import json
import logging
import os
import sys
from pathlib import Path

import pytest

# ── 共享消费端模块（AKO_shared，跨仓单一权威源）──────────────────────
_SHARED_DIR = Path(os.environ.get("AKO_SHARED_DIR", str(Path(__file__).resolve().parents[2] / "AKO_shared")))
if str(_SHARED_DIR) not in sys.path:
    sys.path.insert(0, str(_SHARED_DIR))

import ako_log_quota  # noqa: E402  (路径注入后导入)


def _write_state(path: Path, agents: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": "1.0.0", "agents": agents},
                               ensure_ascii=False), encoding="utf-8")
    return path


def _degraded_state(path: Path, agent_id: str = "AKO_demo_agent",
                    level: str = "ERROR") -> Path:
    return _write_state(path, {agent_id: {"degraded": True,
                                          "effective_log_level": level,
                                          "last_status": "critical"}})


class TestFailOpen:
    """覆盖态缺失/损坏时按正常级别全量记录（铁律 1）。"""

    def test_missing_state_keeps_default(self, tmp_path: Path) -> None:
        info = ako_log_quota.read_override(
            "AKO_demo_agent", "INFO", state_file=tmp_path / "missing.json")
        assert info.degraded is False
        assert info.applied_level == "INFO"
        assert info.source == "fail_open:state_missing"

    def test_missing_state_preserves_explicit_debug(self, tmp_path: Path) -> None:
        level = ako_log_quota.resolve_effective_level(
            "AKO_demo_agent", "DEBUG", state_file=tmp_path / "missing.json")
        assert level == "DEBUG"

    def test_invalid_json_fails_open(self, tmp_path: Path) -> None:
        state = tmp_path / "bad.json"
        state.write_text("{not-json", encoding="utf-8")
        info = ako_log_quota.read_override("AKO_demo_agent", "INFO", state_file=state)
        assert info.degraded is False
        assert info.applied_level == "INFO"
        assert info.source == "fail_open:json_invalid"
        assert info.error

    @pytest.mark.parametrize("payload, source", [
        ([], "fail_open:root_not_object"),
        ({"agents": []}, "fail_open:agents_invalid"),
        ({"agents": {"AKO_demo_agent": "oops"}}, "fail_open:agent_entry_invalid"),
        ({"agents": {"AKO_demo_agent": {"degraded": "true"}}},
         "fail_open:degraded_invalid"),
        ({"agents": {"AKO_demo_agent": {"degraded": True,
                                        "effective_log_level": "LOUD"}}},
         "fail_open:level_invalid"),
    ])
    def test_schema_violations_fail_open(self, tmp_path: Path, payload: object,
                                         source: str) -> None:
        state = tmp_path / "state.json"
        state.write_text(json.dumps(payload), encoding="utf-8")
        info = ako_log_quota.read_override("AKO_demo_agent", "DEBUG", state_file=state)
        assert info.degraded is False
        assert info.applied_level == "DEBUG"
        assert info.source == source

    def test_agent_absent_fails_open(self, tmp_path: Path) -> None:
        state = _write_state(tmp_path / "state.json",
                             {"AKO_other_agent": {"degraded": True,
                                                  "effective_log_level": "ERROR"}})
        info = ako_log_quota.read_override("AKO_demo_agent", "INFO", state_file=state)
        assert info.degraded is False
        assert info.source == "fail_open:agent_absent"

    def test_unreadable_state_fails_open(self, tmp_path: Path) -> None:
        # 传入目录：read_text 抛 OSError（IsADirectoryError），必须 fail-open
        info = ako_log_quota.read_override("AKO_demo_agent", "INFO", state_file=tmp_path)
        assert info.degraded is False
        assert info.applied_level == "INFO"
        assert info.source == "fail_open:state_unreadable"

    def test_invalid_agent_id_fails_open(self, tmp_path: Path) -> None:
        info = ako_log_quota.read_override("", "INFO", state_file=tmp_path / "x.json")
        assert info.degraded is False
        assert info.source == "fail_open:agent_id_invalid"


class TestDegraded:
    """degraded=true 时强制 ERROR，非 ERROR 不落盘。"""

    def test_degraded_returns_error(self, tmp_path: Path) -> None:
        state = _degraded_state(tmp_path / "state.json")
        info = ako_log_quota.read_override("AKO_demo_agent", "INFO", state_file=state)
        assert info.degraded is True
        assert info.effective_log_level == "ERROR"
        assert info.applied_level == "ERROR"
        assert info.source == "state:degraded"

    def test_degraded_lower_level_is_clamped_to_error(self, tmp_path: Path) -> None:
        state = _degraded_state(tmp_path / "state.json", level="WARNING")
        info = ako_log_quota.read_override("AKO_demo_agent", "INFO", state_file=state)
        assert info.degraded is True
        assert info.effective_log_level == "WARNING"
        assert info.applied_level == "ERROR"      # 规格件 §1.4 硬语义

    def test_normal_state_keeps_caller_default(self, tmp_path: Path) -> None:
        state = _write_state(tmp_path / "state.json", {
            "AKO_demo_agent": {"degraded": False, "effective_log_level": "INFO"}})
        level = ako_log_quota.resolve_effective_level(
            "AKO_demo_agent", "DEBUG", state_file=state)
        assert level == "DEBUG"

    def test_int_default_type_is_preserved(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing.json"
        assert ako_log_quota.resolve_effective_level(
            "AKO_demo_agent", logging.DEBUG, state_file=missing) == logging.DEBUG
        state = _degraded_state(tmp_path / "state.json")
        assert ako_log_quota.resolve_effective_level(
            "AKO_demo_agent", logging.INFO, state_file=state) == logging.ERROR

    def test_is_degraded(self, tmp_path: Path) -> None:
        state = _degraded_state(tmp_path / "state.json")
        assert ako_log_quota.is_degraded("AKO_demo_agent", state_file=state) is True
        assert ako_log_quota.is_degraded("AKO_other", state_file=state) is False


class TestApplyOverride:
    def test_degraded_logger_drops_non_error_records(self, tmp_path: Path) -> None:
        state = _degraded_state(tmp_path / "state.json")
        logger = logging.getLogger("ako.test.wo006.consumer")
        logger.handlers.clear()
        logger.propagate = False
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger.addHandler(handler)
        try:
            info = ako_log_quota.apply_override(
                logger, "AKO_demo_agent", "INFO", state_file=state)
            assert info.degraded is True
            logger.debug("debug-line")
            logger.info("info-line")
            logger.warning("warning-line")
            logger.error("error-line")
            logger.critical("critical-line")
            output = stream.getvalue()
            assert "error-line" in output
            assert "critical-line" in output
            assert "debug-line" not in output
            assert "info-line" not in output
            assert "warning-line" not in output
        finally:
            logger.removeHandler(handler)
            logger.setLevel(logging.NOTSET)

    def test_normal_state_keeps_info_records(self, tmp_path: Path) -> None:
        state = _write_state(tmp_path / "state.json", {
            "AKO_demo_agent": {"degraded": False, "effective_log_level": "INFO"}})
        logger = logging.getLogger("ako.test.wo006.consumer.normal")
        logger.handlers.clear()
        logger.propagate = False
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger.addHandler(handler)
        try:
            ako_log_quota.apply_override(logger, "AKO_demo_agent", "INFO",
                                         state_file=state)
            logger.info("info-line")
            assert "info-line" in stream.getvalue()
        finally:
            logger.removeHandler(handler)
            logger.setLevel(logging.NOTSET)


class TestStatePath:
    def test_env_state_override(self, monkeypatch: pytest.MonkeyPatch,
                                tmp_path: Path) -> None:
        target = tmp_path / "custom_state.json"
        monkeypatch.setenv(ako_log_quota.STATE_ENV, str(target))
        assert ako_log_quota.state_path() == target

    def test_guardian_home_env(self, monkeypatch: pytest.MonkeyPatch,
                               tmp_path: Path) -> None:
        monkeypatch.delenv(ako_log_quota.STATE_ENV, raising=False)
        monkeypatch.setenv(ako_log_quota.GUARDIAN_HOME_ENV, str(tmp_path))
        assert ako_log_quota.state_path() == tmp_path / "output" / "state" / "log_quota_state.json"

    def test_reader_does_not_write_state_file(self, tmp_path: Path) -> None:
        state = _degraded_state(tmp_path / "state.json")
        before = state.read_bytes()
        ako_log_quota.read_override("AKO_demo_agent", state_file=state)
        assert state.read_bytes() == before


class TestProbeToConsumer:
    """真实探针写出的覆盖态可被消费端读取（隔离临时目录，不碰生产）。"""

    def test_probe_degraded_state_is_consumed(self, tmp_path: Path) -> None:
        from src.core.quota_probe import run_quota_probe

        agents_root = tmp_path / "agents"
        log_dir = agents_root / "AKO_probe_e2e_agent" / "logs"
        log_dir.mkdir(parents=True)
        quota = 1024 * 1024                      # 1MB（单测用小配额）
        (log_dir / "big.log").write_bytes(b"x" * (quota + 4096))

        summary = run_quota_probe(
            repo_dir=tmp_path,
            agents_root=agents_root,
            config={"patrol": {"alert_silence_minutes": 180}},
            quota_bytes=quota,
            patrol_id="PYTEST-WO006",
        )
        assert summary["degraded_agents"] == ["AKO_probe_e2e_agent"]

        state = tmp_path / "output" / "state" / "log_quota_state.json"
        info = ako_log_quota.read_override(
            "AKO_probe_e2e_agent", "INFO", state_file=state)
        assert info.degraded is True
        assert info.applied_level == "ERROR"
