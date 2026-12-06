"""
AKO_cluster_guardian_agent — 审计留痕（主动值守 v1.0.0）

依据: WO-HAI-20261005-001 v1.0.2 P1-2e —— 每一次巡检 / 告警 / 重启 / 降级均落盘留痕，
      字段: 时间、对象、动作、结果、耗时。
落盘: output/audit/guardian_audit_YYYYMM.jsonl（JSONL，逐行追加，按月分卷）。

Author: AKO_studio
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .health_probe import now_beijing

AUDIT_ACTIONS = (
    "patrol_start", "probe", "alert_dispatch",
    "restart", "restart_blocked", "degrade_notice", "alert_only",
    "patrol_end",
    # INS-008 日志配额探针（WO-OPS-20261017-005）
    "log_quota_alert", "log_quota_alert_suppressed", "log_quota_degrade",
    "log_quota_recover", "log_quota_manual_override", "log_quota_probe_error",
    # 工单收件通道（WO-OPS-20261018-016）
    "workorder_received",
    # 看板漏登巡检（WO-LEG-20261019-001-S1 T3 / INS-013）
    "board_leak_detected", "board_leak_alert", "board_leak_probe_error",
    # WO-Watcher 外挂心跳探针（WO-OPS-20261019-024）
    "watcher_probe_failed", "watcher_probe_alert", "watcher_probe_awaiting_approval",
    "watcher_probe_pull", "watcher_probe_pull_blocked", "watcher_probe_recover",
    "watcher_probe_error",
)


class AuditLog:
    """JSONL 审计日志（append-only，按月分卷）。"""

    def __init__(self, audit_dir: Path, clock: Callable[[], datetime] = now_beijing) -> None:
        self.audit_dir = Path(audit_dir)
        self.audit_dir.mkdir(parents=True, exist_ok=True)
        self._clock = clock

    def path_for(self, dt: Optional[datetime] = None) -> Path:
        ref = dt or self._clock()
        return self.audit_dir / f"guardian_audit_{ref.strftime('%Y%m')}.jsonl"

    def record(self, action: str, obj: str = "", result: str = "",
               duration_ms: int = 0, detail: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """写入一条审计记录，返回该记录。"""
        ref = self._clock()
        entry: Dict[str, Any] = {
            "ts": ref.isoformat(),
            "action": action,
            "object": obj,
            "result": result,
            "duration_ms": int(duration_ms),
        }
        if detail:
            entry["detail"] = detail
        path = self.path_for(ref)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def read_all(self) -> List[Dict[str, Any]]:
        """读取当前分卷全部记录（测试与报告用）。"""
        path = self.path_for()
        if not path.exists():
            return []
        entries: List[Dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return entries
