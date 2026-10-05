"""
AKO_cluster_guardian_agent — 自动重启与降级策略（主动值守 v1.0.0）

依据: WO-HAI-20261005-001 v1.0.2
  - P1-2d 自动重启与降级策略
  - P0-5  熔断限流: 同一 Agent 24h 内连续重启 ≥3 次 → 停止自动重启，转纯告警+记录
  - 铁律2  仅 S 级 Agent 可进入全自动候选池 → 白名单为空时全部仅告警（默认安全态）

台账: output/state/restart_ledger.json（24h 滑动窗口，落盘可审计）。

Author: AKO_studio
"""
from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .health_probe import AgentHealth, VERDICT_DEGRADED, VERDICT_DOWN, VERDICT_HEALTHY, VERDICT_UNKNOWN, now_beijing

ACTION_NONE = "none"
ACTION_ALERT_ONLY = "alert_only"
ACTION_RESTART = "restart"
ACTION_RESTART_BLOCKED = "restart_blocked"
ACTION_DEGRADE_NOTICE = "degrade_notice"


def _parse_ts(text: str) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(text))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
        return dt
    except (ValueError, TypeError):
        return None


class RestartLedger:
    """重启台账（JSON 持久化，24h 滑动窗口）。"""

    def __init__(self, path: Path, window_hours: float = 24.0,
                 clock: Callable[[], datetime] = now_beijing) -> None:
        self.path = Path(path)
        self.window_hours = window_hours
        self._clock = clock

    def _load(self) -> Dict[str, List[str]]:
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return {str(k): list(v) for k, v in data.items()}
            except (json.JSONDecodeError, IOError):
                pass
        return {}

    def _save(self, data: Dict[str, List[str]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _in_window(self, stamps: List[str]) -> List[str]:
        cutoff = self._clock() - timedelta(hours=self.window_hours)
        kept: List[str] = []
        for s in stamps:
            dt = _parse_ts(s)
            if dt is not None and dt >= cutoff:
                kept.append(s)
        return kept

    def count_last_window(self, agent_id: str) -> int:
        """24h 窗口内该 Agent 的重启次数。"""
        return len(self._in_window(self._load().get(agent_id, [])))

    def record_restart(self, agent_id: str) -> int:
        """登记一次重启尝试（无论成败都计数——防失败重试循环），返回登记后窗口计数。"""
        data = self._load()
        stamps = self._in_window(data.get(agent_id, []))
        stamps.append(self._clock().isoformat())
        data[agent_id] = stamps
        self._save(data)
        return len(stamps)


class RestartPolicy:
    """分级放行 + 熔断限流的处置决策器。"""

    def __init__(self, config: Dict[str, Any], state_dir: Path,
                 clock: Callable[[], datetime] = now_beijing) -> None:
        self.config = config
        self._clock = clock
        remediation = config.get("remediation", {}) or {}
        breaker = remediation.get("circuit_breaker", {}) or {}
        self.max_restarts = int(breaker.get("max_restarts_per_24h", 3))
        self.restart_targets: Dict[str, Any] = remediation.get("restart_targets", {}) or {}
        self.whitelist: List[str] = list((config.get("tiers", {}) or {}).get("auto_action_whitelist", []) or [])
        self.ledger = RestartLedger(Path(state_dir) / "restart_ledger.json",
                                    window_hours=24.0, clock=clock)

    def decide(self, health: AgentHealth) -> Dict[str, Any]:
        """对单个异常判定给出处置决策（不执行动作）。"""
        agent_id = health.agent_id
        verdict = health.verdict
        base: Dict[str, Any] = {"agent_id": agent_id, "verdict": verdict,
                                "action": ACTION_NONE, "reason": "", "restarts_in_window": 0,
                                "max_restarts": self.max_restarts}
        if verdict in (VERDICT_HEALTHY, VERDICT_UNKNOWN):
            base["reason"] = "无需处置"
            return base

        if verdict == VERDICT_DEGRADED:
            base["action"] = ACTION_DEGRADE_NOTICE
            base["reason"] = "降级判定：记录+告警，不触碰进程（人工兜底）"
            return base

        # verdict == DOWN
        if agent_id not in self.whitelist:
            base["action"] = ACTION_ALERT_ONLY
            base["reason"] = "铁律2：不在自动处置白名单，仅告警"
            return base

        target = self.restart_targets.get(agent_id, {}) or {}
        if not target.get("enabled") or not target.get("command"):
            base["action"] = ACTION_ALERT_ONLY
            base["reason"] = "白名单已含但未启用重启命令（enabled=false）"
            return base

        window_count = self.ledger.count_last_window(agent_id)
        base["restarts_in_window"] = window_count
        if window_count >= self.max_restarts:
            base["action"] = ACTION_RESTART_BLOCKED
            base["reason"] = f"P0-5 熔断：24h 内已重启 {window_count} 次（上限 {self.max_restarts}），停止自动重启转纯告警"
            return base

        base["action"] = ACTION_RESTART
        base["reason"] = f"白名单放行：24h 内第 {window_count + 1} 次重启（上限 {self.max_restarts}）"
        return base

    def execute_restart(self, agent_id: str, target: Dict[str, Any]) -> Dict[str, Any]:
        """执行重启命令（先登记台账再执行——失败重试同样受熔断约束）。"""
        command = str(target.get("command", ""))
        workdir = target.get("workdir") or None
        timeout_s = float(target.get("timeout_seconds", 120))
        attempt = self.ledger.record_restart(agent_id)
        t0 = time.monotonic()
        result: Dict[str, Any] = {"agent_id": agent_id, "command": command,
                                  "attempt_in_window": attempt, "ok": False,
                                  "returncode": None, "error": ""}
        try:
            proc = subprocess.run(command, shell=True, cwd=workdir,
                                  capture_output=True, text=True, timeout=timeout_s)
            result["returncode"] = proc.returncode
            result["ok"] = proc.returncode == 0
            if proc.returncode != 0:
                result["error"] = (proc.stderr or proc.stdout or "").strip()[:500]
        except subprocess.TimeoutExpired:
            result["error"] = f"重启命令超时（{timeout_s}s）"
        except OSError as e:
            result["error"] = f"重启命令执行失败: {e}"
        result["duration_ms"] = int((time.monotonic() - t0) * 1000)
        return result
