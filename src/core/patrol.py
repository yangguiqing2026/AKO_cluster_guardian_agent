"""
AKO_cluster_guardian_agent — 值守巡检编排（主动值守 v1.0.0）

依据: WO-HAI-20261005-001 v1.0.2 P1-2 —— 每 24 小时定时拉取全 Agent 健康状态 →
      异常自动邮件告警 → 自动重启/降级（受熔断约束）→ 审计留痕。

流程: 载入名册(registry 只读 + 沙箱附加) → 全量探活 → 异常决策(告警/重启/降级/熔断)
      → 邮件派发(netwatch 通道) → 审计逐条落盘 → 巡检报告落盘。

目录约定: repo_dir = guardian 仓库（输出落盘），ako_root = D:\\AKO（registry 与各 Agent 目录）。

Author: AKO_studio
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

from .alert_dispatcher import AlertDispatcher
from .audit_log import AuditLog
from .board_leak_probe import run_board_leak_probe
from .health_probe import (VERDICT_DEGRADED, VERDICT_DOWN, VERDICT_HEALTHY, VERDICT_UNKNOWN,
                           default_checkers, load_roster, now_beijing, probe_fleet)
from .quota_probe import run_quota_probe
from .restart_policy import ACTION_NONE, RestartPolicy

SOURCE_DIR = Path(__file__).resolve().parent.parent.parent  # guardian 仓库根


def load_active_duty_config(path: Optional[Path] = None) -> Dict[str, Any]:
    """载入主动值守配置（默认 config/guardian_active_duty.yaml）。"""
    cfg_path = Path(path) if path else SOURCE_DIR / "config" / "guardian_active_duty.yaml"
    with open(cfg_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


_WEEKDAY_NAMES = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def parse_schedule_weekday(value: Any) -> Optional[int]:
    """解析 patrol.schedule_weekday。

    支持 mon/tue/.../sun 或 0(周一)~6(周日)；空值/缺省/非法值 → None（按每日调度），
    保持旧配置的向后兼容。
    """
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in _WEEKDAY_NAMES:
        return _WEEKDAY_NAMES[text]
    try:
        number = int(text)
    except ValueError:
        return None
    return number if 0 <= number <= 6 else None


def is_patrol_due(now: datetime, schedule_time: str, schedule_weekday: Any,
                  has_run_today: bool) -> bool:
    """巡检调度判定（纯函数）：每日 HH:MM 或每周指定星期几 HH:MM，当天最多一次。"""
    if has_run_today:
        return False
    try:
        hour, minute = (int(x) for x in str(schedule_time).split(":"))
    except (TypeError, ValueError):
        return False
    if now.hour != hour or now.minute != minute:
        return False
    weekday = parse_schedule_weekday(schedule_weekday)
    return weekday is None or now.weekday() == weekday


def run_patrol(repo_dir: Optional[Path] = None,
               config: Optional[Dict[str, Any]] = None,
               *,
               ako_root: Optional[Path] = None,
               dry_run: Optional[bool] = None,
               checkers: Optional[Dict[str, Callable]] = None,
               clock: Callable[[], datetime] = now_beijing,
               netwatch_dir: Optional[Path] = None,
               quota_bytes: Optional[int] = None) -> Dict[str, Any]:
    """执行一次全舰值守巡检。

    参数:
      repo_dir  — guardian 仓库根（输出/审计落盘处）；默认本文件推导
      config    — 配置字典；默认载入 config/guardian_active_duty.yaml
      ako_root  — D:\\AKO 根（registry 与 Agent 目录）；默认 repo_dir.parent
      dry_run   — 演练模式（不实发邮件）；None 时取配置 patrol.dry_run
      checkers  — 探活执行器替身（单元测试注入）
      clock     — 时钟注入（单元测试）
      netwatch_dir — 发件模块来源目录（单元测试可指向空目录验证降级）
      quota_bytes  — INS-008 配额基线覆盖（单元测试）；默认 500MB

    返回巡检摘要（同时落盘 output/patrol/guardian_patrol_<id>.json）。
    """
    repo = Path(repo_dir) if repo_dir else SOURCE_DIR
    ako = Path(ako_root) if ako_root else repo.parent
    cfg = config if config is not None else load_active_duty_config()
    audit_cfg = cfg.get("audit", {}) or {}
    audit = AuditLog(repo / str(audit_cfg.get("dir", "output/audit")), clock=clock)
    state_dir = repo / str(audit_cfg.get("state_dir", "output/state"))
    report_dir = repo / str(audit_cfg.get("patrol_report_dir", "output/patrol"))

    dry = bool((cfg.get("patrol", {}) or {}).get("dry_run", False)) if dry_run is None else bool(dry_run)
    t0 = time.monotonic()
    patrol_id = f"patrol_{clock().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}"
    audit.record("patrol_start", obj="fleet", result="running",
                 detail={"patrol_id": patrol_id, "dry_run": dry})

    # 1) 名册（registry 只读 + 配置附加目标）
    registry_dir = ako / "AKO_registry_agent" / "registry_db" / "agents"
    roster = load_roster(registry_dir, cfg)

    # 2) 全量探活
    probes = checkers if checkers is not None else default_checkers()
    healths = probe_fleet(roster, cfg, ako, checkers=probes, now=clock())
    for h in healths:
        audit.record("probe", obj=h.agent_id, result=h.verdict,
                     detail={"checks": [c.to_dict() for c in h.checks],
                             "registry_status": h.registry_status})

    # 3) 告警通道（netwatch 复用；不可用时降级为仅留痕，不阻断巡检）
    dispatcher = AlertDispatcher(cfg, netwatch_dir=netwatch_dir, clock=clock)

    # 巡检结果计数（周报正文与报告共用）
    counts: Dict[str, int] = {}
    for h in healths:
        counts[h.verdict] = counts.get(h.verdict, 0) + 1
    patrol_cfg = cfg.get("patrol", {}) or {}
    weekly_report = bool(patrol_cfg.get("weekly_report", False))

    # 4) 决策 + 处置 + 派发
    policy = RestartPolicy(cfg, state_dir, clock=clock)
    pending_alerts: List[Tuple[AgentHealth, Dict[str, Any]]] = []
    alerts: List[Dict[str, Any]] = []
    actions: List[Dict[str, Any]] = []
    for h in healths:
        if h.verdict in (VERDICT_HEALTHY, VERDICT_UNKNOWN):
            continue
        decision = policy.decide(h)
        if decision["action"] != ACTION_NONE:
            actions.append(decision)
        audit.record(decision["action"], obj=h.agent_id, result=h.verdict,
                     detail={"reason": decision.get("reason", "")})
        # 重启执行（熔断已在 decide 内前置判定）
        if decision["action"] == "restart":
            target = policy.restart_targets.get(h.agent_id, {}) or {}
            rr = policy.execute_restart(h.agent_id, target)
            decision["restart_result"] = rr
            audit.record("restart", obj=h.agent_id,
                         result="ok" if rr.get("ok") else "failed",
                         duration_ms=int(rr.get("duration_ms", 0)), detail=rr)
        # 邮件派发延后到批次末尾：逐条静默判定保留，批次合并为一封邮件，
        # 避免 22 条告警连发触发 QQ SMTP 限流断连（WO-OPS-20261018-016）。
        pending_alerts.append((h, decision))

    try:
        if weekly_report:
            # 周报模式：每周一巡检只发一封汇总邮件（无告警也发，作为周度状态回执）。
            alerts = [dispatcher.dispatch_weekly_summary(
                pending_alerts, patrol_id, summary_counts=counts, dry_run=dry)]
        else:
            alerts = dispatcher.dispatch_digest(pending_alerts, patrol_id, dry_run=dry)
    except Exception as e:      # 合并投递异常不得中断巡检与报告落盘
        alerts = [{"agent_id": h.agent_id, "verdict": h.verdict,
                   "action": d.get("action"), "event_key": "", "subject": "", "sent": False,
                   "mode": "exception", "error": f"{type(e).__name__}: {e}"}
                  for h, d in pending_alerts]
    for alert in alerts:
        audit.record("alert_dispatch", obj=alert.get("agent_id", ""),
                     result=("sent" if alert.get("sent") else str(alert.get("mode", ""))),
                     detail={"subject": alert.get("subject", ""), "error": alert.get("error", ""),
                             "action": alert.get("action", "")})

    # 4b) INS-008 日志配额探针（与 24h 巡检同一心跳；不改变健康判定与 26h 判死）
    try:
        quota_summary = run_quota_probe(
            repo, ako, cfg,
            audit=audit, dispatcher=dispatcher, state_dir=state_dir,
            clock=clock, quota_bytes=quota_bytes, dry_run=dry, patrol_id=patrol_id,
        )
    except Exception as e:      # 探针故障不得阻断巡检主流程，但必须留痕
        quota_summary = {"probe": "INS-008", "error": f"{type(e).__name__}: {e}",
                         "agents": [], "alerts": []}
        audit.record("log_quota_probe_error", obj="fleet", result="failed",
                     detail={"error": quota_summary["error"], "patrol_id": patrol_id})

    # 4c) INS-013 看板漏登巡检（WO-LEG-20261019-001-S1 T3；未配置 enabled 时不改变旧行为）
    try:
        board_summary = run_board_leak_probe(
            repo, cfg, audit=audit, dispatcher=dispatcher,
            clock=clock, dry_run=dry, patrol_id=patrol_id,
        )
    except Exception as e:      # 探针故障不得阻断巡检主流程，但必须留痕
        board_summary = {"probe": "INS-013", "error": f"{type(e).__name__}: {e}",
                         "leaks": [], "alerts": []}
        audit.record("board_leak_probe_error", obj="board", result="failed",
                     detail={"error": board_summary["error"], "patrol_id": patrol_id})

    # 5) 巡检报告落盘
    duration_ms = int((time.monotonic() - t0) * 1000)
    summary: Dict[str, Any] = {
        "patrol_id": patrol_id,
        "timestamp": clock().isoformat(),
        "dry_run": dry,
        "roster_size": len(roster),
        "verdict_counts": counts,
        "alerts": alerts,
        "actions": actions,
        "healths": [h.to_dict() for h in healths],
        "mail_channel": "netwatch" if dispatcher.notifier is not None else "unavailable",
        "mail_channel_error": dispatcher.load_error,
        "quota": quota_summary,
        "board_leak": board_summary,
        "duration_ms": duration_ms,
    }
    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / f"guardian_patrol_{patrol_id.split('_', 2)[-1]}.json"
    report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    audit.record("patrol_end", obj="fleet", result="completed", duration_ms=duration_ms,
                 detail={"patrol_id": patrol_id, "verdict_counts": counts,
                         "alerts": len(alerts), "report": str(report_path)})
    summary["report_path"] = str(report_path)
    return summary
