"""WO-OPS-20261017-006 端到端验收脚本：INS-008 覆盖态 → Agent logging 消费端。

模式：
  （默认）--isolated
      在临时目录完成「探针判定 → 覆盖态落盘 → 消费端读取 → ERROR 落盘过滤」
      全链路验证；不触碰生产 output/ 与任何 Agent 的 logs/。
  --production-state
      只读列出生产覆盖态中的 degraded Agent（文件缺失时如实打印 STATE_MISSING）。
  --snapshot AGENT_ID
      记录某 Agent 生产 logs/ 的文件清单与行数基线（写 guardian output/state/wo006_baseline_*.json）。
  --evidence AGENT_ID
      与基线对比，输出文件清单/行数增减与 ERROR/非 ERROR 行数（只读生产日志）。

用法：
    D:\\AKO\\ako_agent_env\\Scripts\\python.exe scripts\\e2e_log_quota_consumer.py
    D:\\AKO\\ako_agent_env\\Scripts\\python.exe scripts\\e2e_log_quota_consumer.py --production-state
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, r"D:\AKO\AKO_shared")

import ako_log_quota  # noqa: E402
from src.core.quota_probe import run_quota_probe  # noqa: E402

AGENTS_ROOT = Path(r"D:\AKO")
PRODUCTION_STATE = REPO_ROOT / "output" / "state" / "log_quota_state.json"
BASELINE_DIR = REPO_ROOT / "output" / "state"
NON_ERROR_RE = re.compile(r"\b(DEBUG|INFO|WARNING)\b")
ERROR_RE = re.compile(r"\b(ERROR|CRITICAL)\b")
_BEIJING = timezone(timedelta(hours=8))


def _now_iso() -> str:
    return datetime.now(_BEIJING).isoformat(timespec="seconds")


def _write_sparse(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as handle:
        handle.seek(max(0, size - 1))
        handle.write(b"\0")


def _line_stats(path: Path) -> Dict[str, int]:
    """行数 / ERROR 行 / 非 ERROR 行（只读）。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"lines": 0, "error_lines": 0, "non_error_lines": 0}
    lines = [line for line in text.splitlines() if line.strip()]
    return {
        "lines": len(lines),
        "error_lines": sum(1 for line in lines if ERROR_RE.search(line)),
        "non_error_lines": sum(1 for line in lines if NON_ERROR_RE.search(line)),
    }


def _log_files(agent_id: str) -> List[Path]:
    root = AGENTS_ROOT / agent_id / "logs"
    if not root.is_dir():
        return []
    files: List[Path] = []
    for path in sorted(root.rglob("*")):
        try:
            if path.is_file() and not path.is_symlink():
                files.append(path)
        except OSError:
            continue
    return files


def run_isolated() -> int:
    root = Path(tempfile.mkdtemp(prefix="ako_wo006_e2e_"))
    temp_repo = root / "guardian"
    temp_agents = root / "agents"
    agent_id = "AKO_e2e_agent"
    quota = 1024 * 1024                       # 1MB，隔离小配额
    log_dir = temp_agents / agent_id / "logs"
    _write_sparse(log_dir / "quota_big.log", quota + 4096)

    print(f"TEMP_ROOT={root}")
    print(f"QUOTA_BYTES={quota} TEST_FILE_BYTES={quota + 4096}")

    summary = run_quota_probe(
        repo_dir=temp_repo,
        agents_root=temp_agents,
        config={"patrol": {"alert_silence_minutes": 180}},
        quota_bytes=quota,
        patrol_id="WO006-E2E",
    )
    state_file = temp_repo / "output" / "state" / "log_quota_state.json"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    entry = state["agents"][agent_id]
    print("PROBE_DEGRADED_AGENTS=" + json.dumps(summary["degraded_agents"], ensure_ascii=False))
    print("STATE_ENTRY=" + json.dumps({k: entry.get(k) for k in
                                      ("degraded", "effective_log_level", "last_status")},
                                     ensure_ascii=False))
    assert summary["degraded_agents"] == [agent_id], "探针未产出预期降级态"
    assert entry["degraded"] is True and entry["effective_log_level"] == "ERROR"

    info = ako_log_quota.read_override(agent_id, "INFO", state_file=state_file)
    print(f"CONSUMER_READ degraded={info.degraded} applied={info.applied_level} source={info.source}")
    assert info.degraded is True and info.applied_level == "ERROR"

    missing = root / "no_such_state.json"
    fail_open = ako_log_quota.read_override(agent_id, "INFO", state_file=missing)
    print(f"FAIL_OPEN source={fail_open.source} applied={fail_open.applied_level}")
    assert fail_open.degraded is False and fail_open.applied_level == "INFO"

    # ── 落盘过滤实证（隔离临时文件，不写生产日志）──────────────────
    import logging

    def _emit(tag: str, state_path: Path) -> Tuple[List[str], Dict[str, int]]:
        logger = logging.getLogger(f"ako.wo006.e2e.{tag}")
        logger.handlers.clear()
        logger.propagate = False
        target = root / f"{tag}.log"
        handler = logging.FileHandler(target, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logger.addHandler(handler)
        try:
            ako_log_quota.apply_override(logger, agent_id, "INFO", state_file=state_path)
            logger.debug("debug-line")
            logger.info("info-line")
            logger.warning("warning-line")
            logger.error("error-line")
            logger.critical("critical-line")
        finally:
            logger.removeHandler(handler)
            handler.close()
            logger.setLevel(logging.NOTSET)
        lines = [line for line in target.read_text(encoding="utf-8").splitlines() if line.strip()]
        return lines, _line_stats(target)

    degraded_lines, degraded_stats = _emit("degraded", state_file)
    normal_lines, normal_stats = _emit("normal_fail_open", missing)
    print("DEGRADED_LOG_FILE=" + str(root / "degraded.log"))
    print("DEGRADED_LOG_LINES=" + json.dumps(degraded_stats, ensure_ascii=False))
    print("NORMAL_LOG_LINES=" + json.dumps(normal_stats, ensure_ascii=False))
    for line in degraded_lines:
        print("DEGRADED_LINE " + line)
    assert degraded_stats["lines"] == 2, "降级态应只落 ERROR/CRITICAL 两行"
    assert degraded_stats["non_error_lines"] == 0, "降级态出现非 ERROR 行"
    assert normal_stats["lines"] == 4, "fail-open 正常态应按 INFO 级全量落盘（DEBUG 默认关闭）"

    # ── 真实 Agent setup_logging 运行时接线验证（cwd 指向临时目录）──
    quote_main = AGENTS_ROOT / "AKO_quote_agent" / "src" / "core" / "main.py"
    runner = root / "run_quote_setup.py"
    runner.write_text(
        "import importlib.util, logging, os, sys\n"
        f"os.chdir(os.environ['RUN_CWD'])\n"
        f"spec = importlib.util.spec_from_file_location('ako_quote_template', r'{quote_main}')\n"
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
        "mod.setup_logging('INFO')\n"
        "print('ROOT_LEVEL=' + str(logging.getLogger().level))\n",
        encoding="utf-8",
    )
    run_cwd = root / "quote_runtime_cwd"
    run_cwd.mkdir()
    # 真实模板 Agent 的 agent_id 是 AKO_quote_agent；单独构造一份覆盖态
    quote_state = root / "quote_agent_state.json"
    quote_state.write_text(json.dumps({"agents": {"AKO_quote_agent": {
        "degraded": True, "effective_log_level": "ERROR"}}}, ensure_ascii=False),
        encoding="utf-8")
    for tag, state_arg, expected in (("degraded", quote_state, 40), ("fail_open", missing, 20)):
        env = dict(os.environ)
        env["AKO_LOG_QUOTA_STATE"] = str(state_arg)
        env["RUN_CWD"] = str(run_cwd)
        proc = subprocess.run([sys.executable, "-I", str(runner)], capture_output=True,
                              text=True, env=env, cwd=str(run_cwd), timeout=60)
        output = (proc.stdout or "") + (proc.stderr or "")
        print(f"QUOTE_SETUP_{tag.upper()}_EXIT={proc.returncode} OUTPUT={output.strip()}")
        assert proc.returncode == 0, "模板 Agent setup_logging 子进程失败"
        assert f"ROOT_LEVEL={expected}" in output, f"预期 ROOT_LEVEL={expected}"

    print("E2E_PASS")
    print(f"EVIDENCE_DIR={root}")
    return 0


def production_state() -> int:
    if not PRODUCTION_STATE.exists():
        print(f"STATE_MISSING {PRODUCTION_STATE}")
        print("说明：guardian 尚未在 05:30 心跳执行 INS-008，或尚未重启到含探针的内核。")
        return 0
    state = json.loads(PRODUCTION_STATE.read_text(encoding="utf-8"))
    agents = state.get("agents", {})
    degraded = sorted(k for k, v in agents.items()
                      if isinstance(v, dict) and v.get("degraded") is True)
    print(f"STATE={PRODUCTION_STATE}")
    print(f"UPDATED_AT={state.get('updated_at')} LAST_PATROL={state.get('last_patrol_id')}")
    print(f"AGENTS={len(agents)} DEGRADED={len(degraded)}")
    for agent_id in degraded:
        entry = agents[agent_id]
        print(f"DEGRADED {agent_id} level={entry.get('effective_log_level')} "
              f"total={entry.get('last_total_bytes')} status={entry.get('last_status')}")
    return 0


def snapshot(agent_id: str) -> int:
    files = _log_files(agent_id)
    data = {
        "agent_id": agent_id,
        "captured_at": _now_iso(),
        "files": {str(path): _line_stats(path) | {"size": path.stat().st_size}
                  for path in files},
    }
    BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    out = BASELINE_DIR / f"wo006_baseline_{agent_id}.json"
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"SNAPSHOT_WRITTEN={out} FILES={len(files)}")
    return 0


def evidence(agent_id: str) -> int:
    baseline_path = BASELINE_DIR / f"wo006_baseline_{agent_id}.json"
    baseline: Dict[str, Any] = {}
    if baseline_path.exists():
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    base_files = baseline.get("files", {})
    print(f"AGENT={agent_id} BASELINE={baseline_path if baseline else 'NONE'}")
    if baseline:
        print(f"BASELINE_CAPTURED_AT={baseline.get('captured_at')}")
    for path in _log_files(agent_id):
        stats = _line_stats(path)
        old = base_files.get(str(path), {})
        delta_lines = stats["lines"] - int(old.get("lines", 0))
        delta_non_error = stats["non_error_lines"] - int(old.get("non_error_lines", 0))
        print(f"FILE {path} lines={stats['lines']} delta={delta_lines:+d} "
              f"non_error={stats['non_error_lines']} delta_non_error={delta_non_error:+d} "
              f"error={stats['error_lines']}")
    print("判据：降级态且重启后新增行 delta_non_error 必须为 0；delta=0 表示该文件无新写入，不足以证明。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="WO-OPS-20261017-006 端到端验收")
    parser.add_argument("--production-state", action="store_true")
    parser.add_argument("--snapshot", metavar="AGENT_ID")
    parser.add_argument("--evidence", metavar="AGENT_ID")
    args = parser.parse_args()
    if args.production_state:
        return production_state()
    if args.snapshot:
        return snapshot(args.snapshot)
    if args.evidence:
        return evidence(args.evidence)
    return run_isolated()


if __name__ == "__main__":
    raise SystemExit(main())
