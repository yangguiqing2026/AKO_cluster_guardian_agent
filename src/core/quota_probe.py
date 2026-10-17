"""
AKO_cluster_guardian_agent — INS-008「Agent 日志配额检查」探针

依据:
  - E:\\AKOBUILD\\AKO_law_vault\\900_附件层\\AKO_guardian_quota_probe_spec_v1.0.0.md
  - E:\\AKOBUILD\\AKO_law_vault\\400_规范层\\AKO_agent_log_convention_v1.1.0.md 第六章
  - WO-OPS-20261017-005 v1.0.1 §一

度量口径（规格件 §1.1）:
  - 扫描 <agents_root>/<agent>/logs/ 的合计占用；
  - 合计口径 = 活动文件 size + 冷归档 size（保守口径，两者都计入配额）；
  - 冷归档判定：压缩后缀（.gz/.zip/...）、轮转产物（*.log.<date> 形式）或位于
    archive/ cold/ backup/ 等归档子目录下的文件；
  - 诊断字段分列 active_bytes / cold_archive_bytes。

阈值（规格件 §1.2，基线 500MB/agent）:
  - total <= 80%  -> normal   无动作
  - 80% < total < 100% -> warn      告警，不降级
  - total >= 100% -> critical 告警 + 覆盖态将该 Agent 日志级别置 ERROR

挂载:
  - 由 src/core/patrol.py 的 run_patrol() 调用，与既有 24h 巡检同一心跳（每日 05:30）；
  - 配额超限不改变 HEALTHY/DEGRADED/DOWN 判定，不影响 26h 判死规则（规格件 §1.4）。

留痕（规格件 §2.3）:
  - 逐条审计 -> output/audit（由调用方传入 AuditLog，复用 patrol 的 JSONL 落点）
  - 巡检报告 -> output/patrol/guardian_patrol_<id>.json 的 quota 段（patrol.py 汇总）
  - 告警邮件 -> 复用 netwatch 发件通道（AlertDispatcher.dispatch_quota），不可用只留痕
  - 覆盖态   -> output/state/log_quota_state.json（本模块原子写入）

人工覆写:
  - 操作员可创建 output/state/log_quota_manual_override.json（本模块只读不写）:
      {"AKO_some_agent": {"degraded": true, "by": "operator", "at": "2026-10-17T12:00:00+08:00",
                          "note": "人工保持降级"}}
  - 覆写条目存在期间，自动降级/恢复挂起，以覆写值为准；删除条目即恢复自动判定。

震荡保护:
  - 同一 Agent 的配额告警受 patrol.alert_silence_minutes（既有 180 分钟）静默约束；
  - 级别升级（warn -> critical）不受静默约束，保证降级动作必达。

Author: AKO_studio
"""
from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .health_probe import now_beijing

# ── 常量 ─────────────────────────────────────────────────────────────

QUOTA_BYTES_DEFAULT = 500 * 1024 * 1024      # 500MB/agent（规格件 §1.3）
WARN_NUMERATOR = 4                            # 80% = 4/5
WARN_DENOMINATOR = 5

STATUS_NORMAL = "normal"
STATUS_WARN = "warn"
STATUS_CRITICAL = "critical"

STATE_FILENAME = "log_quota_state.json"
MANUAL_OVERRIDE_FILENAME = "log_quota_manual_override.json"
STATE_VERSION = "1.0.0"

LOG_LEVEL_DEFAULT = "INFO"
LOG_LEVEL_DEGRADED = "ERROR"

COLD_ARCHIVE_SUFFIXES = frozenset({
    ".gz", ".bz2", ".xz", ".zip", ".7z", ".tar", ".tgz", ".zst", ".rar", ".lz4", ".lzma",
})
COLD_ARCHIVE_DIR_NAMES = frozenset({
    "archive", "archived", "backup", "archive_cold", "cold", "cold_archive", "cold-archive",
})

_STATUS_RANK = {STATUS_NORMAL: 0, STATUS_WARN: 1, STATUS_CRITICAL: 2}


# ── 数据结构 ─────────────────────────────────────────────────────────

@dataclass(frozen=True)
class AgentLogUsage:
    """单个 Agent 日志目录的度量结果。"""

    agent_id: str
    log_dir: Path
    active_bytes: int
    cold_archive_bytes: int
    scan_errors: Tuple[str, ...] = ()

    @property
    def total_bytes(self) -> int:
        return self.active_bytes + self.cold_archive_bytes

    def pct(self, quota_bytes: int) -> float:
        if quota_bytes <= 0:
            return 0.0
        return self.total_bytes / quota_bytes * 100.0

    def to_dict(self, quota_bytes: int) -> Dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "log_dir": str(self.log_dir),
            "active_bytes": self.active_bytes,
            "cold_archive_bytes": self.cold_archive_bytes,
            "total_bytes": self.total_bytes,
            "pct": round(self.pct(quota_bytes), 1),
            "scan_errors": list(self.scan_errors),
        }


# ── 度量 ─────────────────────────────────────────────────────────────

def warn_threshold_bytes(quota_bytes: int = QUOTA_BYTES_DEFAULT) -> int:
    """80% 告警阈值（向下取整；等于该值仍属 normal）。"""
    return quota_bytes * WARN_NUMERATOR // WARN_DENOMINATOR


def classify_size(total_bytes: int, quota_bytes: int = QUOTA_BYTES_DEFAULT) -> str:
    """按规格件 §1.2 双阈值判定（含等于号归属）。

    total <= 400MB -> normal；400MB < total < 500MB -> warn；total >= 500MB -> critical。
    """
    if total_bytes >= quota_bytes:
        return STATUS_CRITICAL
    if total_bytes > warn_threshold_bytes(quota_bytes):
        return STATUS_WARN
    return STATUS_NORMAL


def format_size(num_bytes: int) -> str:
    """人类可读 size（用于告警文案）。"""
    mb = num_bytes / (1024 * 1024)
    if mb >= 1:
        return f"{mb:.1f}MB"
    kb = num_bytes / 1024
    if kb >= 1:
        return f"{kb:.1f}KB"
    return f"{num_bytes}B"


def _is_cold_archive_dir(rel_parts: Tuple[str, ...]) -> bool:
    return any(part.lower() in COLD_ARCHIVE_DIR_NAMES for part in rel_parts)


def _is_cold_archive_file(path: Path) -> bool:
    """压缩件或轮转产物（*.log.<date>）计入冷归档诊断字段。"""
    name = path.name.lower()
    if path.suffix.lower() in COLD_ARCHIVE_SUFFIXES:
        return True
    return ".log." in name


def measure_agent_logs(agent_id: str, log_dir: Path) -> AgentLogUsage:
    """递归度量单个 Agent 的 logs/ 目录（不跟随符号链接，不跟随目录链接）。"""
    root = Path(log_dir)
    active = 0
    cold = 0
    errors: List[str] = []

    def _on_walk_error(exc: OSError) -> None:
        errors.append(f"{getattr(exc, 'filename', root)}: {exc}")

    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False, onerror=_on_walk_error):
        current = Path(dirpath)
        try:
            rel_parts = current.relative_to(root).parts
        except ValueError:
            rel_parts = ()
        cold_dir = _is_cold_archive_dir(rel_parts)
        for filename in filenames:
            path = current / filename
            try:
                st = path.lstat()          # 不跟随符号链接，避免重复计数
            except OSError as exc:
                errors.append(f"{path}: {exc}")
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if cold_dir or _is_cold_archive_file(path):
                cold += int(st.st_size)
            else:
                active += int(st.st_size)

    return AgentLogUsage(agent_id=agent_id, log_dir=root, active_bytes=active,
                         cold_archive_bytes=cold, scan_errors=tuple(errors))


def scan_agents(agents_root: Path) -> List[AgentLogUsage]:
    """扫描 <agents_root>/<agent>/logs/，返回全部有 logs 目录的 Agent（按名排序）。"""
    root = Path(agents_root)
    if not root.is_dir():
        return []
    usages: List[AgentLogUsage] = []
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for entry in entries:
        if entry.name.startswith("."):      # 跳过 .git/logs 等非 Agent 隐藏目录
            continue
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        logs_dir = entry / "logs"
        try:
            if not logs_dir.is_dir():
                continue
        except OSError:
            continue
        usages.append(measure_agent_logs(entry.name, logs_dir))
    return usages


# ── 覆盖态 ───────────────────────────────────────────────────────────

def _load_json_file(path: Path) -> Tuple[Dict[str, Any], str]:
    """读取 JSON 对象文件；缺失返回空字典，损坏返回错误说明（不抛出）。"""
    if not path.exists():
        return {}, ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        return {}, f"{type(exc).__name__}: {exc}"
    if not isinstance(data, dict):
        return {}, "状态文件根节点不是 JSON 对象"
    return data, ""


def _load_state(path: Path) -> Tuple[Dict[str, Any], str]:
    data, error = _load_json_file(path)
    agents = data.get("agents")
    if agents is not None and not isinstance(agents, dict):
        return {"version": STATE_VERSION, "quota_bytes": QUOTA_BYTES_DEFAULT, "agents": {}}, \
               (error or "状态文件 agents 段不是 JSON 对象")
    data.setdefault("version", STATE_VERSION)
    data.setdefault("agents", {})
    return data, error


def load_manual_overrides(state_dir: Path) -> Tuple[Dict[str, Dict[str, Any]], str]:
    """读取人工覆写文件（只读）；非法条目忽略并返回错误说明。"""
    path = Path(state_dir) / MANUAL_OVERRIDE_FILENAME
    data, error = _load_json_file(path)
    overrides: Dict[str, Dict[str, Any]] = {}
    for agent_id, item in data.items():
        if not isinstance(item, dict) or not isinstance(item.get("degraded"), bool):
            error = error or f"覆写条目 {agent_id} 非法（需含布尔 degraded）"
            continue
        overrides[str(agent_id)] = item
    return overrides, error


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    """原子写 JSON（tmp + os.replace），避免巡检中断留下半截状态。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ── 告警判定 ─────────────────────────────────────────────────────────

def _parse_dt(value: Any, reference: datetime) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None and reference.tzinfo is not None:
        parsed = parsed.replace(tzinfo=reference.tzinfo)
    return parsed


def should_alert(prev: Dict[str, Any], status: str, now: datetime,
                 silence_minutes: int) -> Tuple[bool, str]:
    """震荡保护判定：静默窗口内同级别不重复告警，级别升级放行。"""
    last_at = _parse_dt(prev.get("last_alert_at"), now)
    if last_at is None:
        return True, "首次告警"
    last_status = str(prev.get("last_alert_status") or "")
    if _STATUS_RANK.get(status, 0) > _STATUS_RANK.get(last_status, 0):
        return True, "告警级别升级"
    try:
        elapsed = now - last_at
    except TypeError:                      # 时区不可比时按窗口内处理（保守）
        return False, f"静默窗口内（{silence_minutes} 分钟）"
    if elapsed >= timedelta(minutes=max(0, silence_minutes)):
        return True, "静默窗口已过"
    return False, f"静默窗口内（{silence_minutes} 分钟）"


def build_quota_message(agent_id: str, status: str, total_bytes: int,
                        quota_bytes: int, degraded: bool = False) -> str:
    """规格件 §2.2 message 模板（degraded=False 时如实标注人工覆写保持不降级）。"""
    pct = total_bytes / quota_bytes * 100.0 if quota_bytes > 0 else 0.0
    if status == STATUS_CRITICAL:
        tail = "已降级至 ERROR 级" if degraded else "已达超限阈值（人工覆写保持不降级）"
    elif status == STATUS_WARN:
        tail = "已告警"
    else:
        tail = "正常"
    return f"Agent {agent_id} 日志目录占用 {format_size(total_bytes)}（{pct:.1f}%），{tail}"


# ── 主流程 ───────────────────────────────────────────────────────────

def run_quota_probe(
    repo_dir: Path,
    agents_root: Path,
    config: Dict[str, Any],
    *,
    audit: Optional[Any] = None,
    dispatcher: Optional[Any] = None,
    state_dir: Optional[Path] = None,
    clock: Callable[[], datetime] = now_beijing,
    quota_bytes: Optional[int] = None,
    dry_run: bool = False,
    patrol_id: str = "",
) -> Dict[str, Any]:
    """执行一次 INS-008 配额巡检，返回摘要（同时写覆盖态）。

    参数:
      repo_dir     — guardian 仓库根（默认状态目录 output/state）
      agents_root  — D:\\AKO 根（各 Agent 目录所在）
      config       — 主动值守配置（读取 patrol.alert_silence_minutes）
      audit        — AuditLog 实例；None 时不落审计
      dispatcher   — AlertDispatcher 实例（需提供 dispatch_quota）；None 时不发邮件
      state_dir    — 覆盖态目录；默认 <repo_dir>/output/state
      clock        — 时钟注入（单元测试）
      quota_bytes  — 配额基线覆盖（单元测试）；默认 500MB
      dry_run      — 演练模式：不实发邮件
      patrol_id    — 巡检批次号（写入审计与告警）
    """
    repo = Path(repo_dir)
    root = Path(agents_root)
    quota = int(quota_bytes) if quota_bytes is not None else QUOTA_BYTES_DEFAULT
    if quota <= 0:
        quota = QUOTA_BYTES_DEFAULT
    sdir = Path(state_dir) if state_dir is not None else repo / "output" / "state"
    now = clock()
    patrol_cfg = config.get("patrol", {}) or {}
    silence = int(patrol_cfg.get("alert_silence_minutes", 180))

    state_path = sdir / STATE_FILENAME
    state, state_error = _load_state(state_path)
    manual, manual_error = load_manual_overrides(sdir)
    state_agents: Dict[str, Any] = dict(state.get("agents", {}) or {})

    usages = scan_agents(root)
    agents_out: List[Dict[str, Any]] = []
    alerts: List[Dict[str, Any]] = []
    suppressed = 0
    degraded_agents: List[str] = []
    recovered_agents: List[str] = []
    status_counts: Dict[str, int] = {STATUS_NORMAL: 0, STATUS_WARN: 0, STATUS_CRITICAL: 0}

    for usage in usages:
        agent_id = usage.agent_id
        prev_raw = state_agents.get(agent_id, {})
        prev = dict(prev_raw) if isinstance(prev_raw, dict) else {}
        prev_degraded = bool(prev.get("degraded", False))
        status = classify_size(usage.total_bytes, quota)
        status_counts[status] = status_counts.get(status, 0) + 1
        override = manual.get(agent_id)
        events: List[str] = []

        # 1) 覆盖态判定：人工覆写优先，否则按双阈值自动降级/恢复
        if override is not None:
            degraded = bool(override.get("degraded"))
            if degraded != prev_degraded:
                events.append("manual_override")
                _audit(audit, "log_quota_manual_override", agent_id, "applied",
                       {"degraded": degraded, "override": override,
                        "patrol_id": patrol_id})
        elif status == STATUS_CRITICAL and not prev_degraded:
            degraded = True
            events.append("degrade")
            _audit(audit, "log_quota_degrade", agent_id, "critical",
                   {"total_bytes": usage.total_bytes,
                    "pct": round(usage.pct(quota), 1),
                    "active_bytes": usage.active_bytes,
                    "cold_archive_bytes": usage.cold_archive_bytes,
                    "effective_log_level": LOG_LEVEL_DEGRADED,
                    "patrol_id": patrol_id})
        elif status == STATUS_NORMAL and prev_degraded:
            degraded = False
            events.append("recover")
            _audit(audit, "log_quota_recover", agent_id, "normal",
                   {"total_bytes": usage.total_bytes,
                    "pct": round(usage.pct(quota), 1),
                    "effective_log_level": LOG_LEVEL_DEFAULT,
                    "patrol_id": patrol_id})
        else:
            degraded = prev_degraded   # warn 且已降级：未回落到 80% 以下，保持降级

        # 2) 告警（warn / critical；受 180 分钟静默约束，级别升级放行）
        alert: Optional[Dict[str, Any]] = None
        if status in (STATUS_WARN, STATUS_CRITICAL):
            should, reason = should_alert(prev, status, now, silence)
            message = build_quota_message(agent_id, status, usage.total_bytes, quota,
                                          degraded=degraded)
            if should:
                if dispatcher is not None:
                    try:
                        alert = dispatcher.dispatch_quota(
                            agent_id, status, message, patrol_id, dry_run=dry_run)
                    except Exception as exc:      # 通道故障不得阻断巡检
                        alert = {"agent_id": agent_id, "level": status,
                                 "sent": False, "mode": "dispatch_error",
                                 "error": f"{type(exc).__name__}: {exc}"}
                else:
                    alert = {"agent_id": agent_id, "level": status,
                             "sent": False, "mode": "disabled",
                             "error": "未配置告警通道"}
                alert.update({"message": message, "reason": reason,
                              "patrol_id": patrol_id})
                alerts.append(alert)
                prev["last_alert_at"] = now.isoformat()
                prev["last_alert_status"] = status
                _audit(audit, "log_quota_alert", agent_id, status,
                       {"message": message, "mode": alert.get("mode", ""),
                        "sent": bool(alert.get("sent")),
                        "error": alert.get("error", ""),
                        "patrol_id": patrol_id})
            else:
                suppressed += 1
                _audit(audit, "log_quota_alert_suppressed", agent_id, status,
                       {"reason": reason, "message": message,
                        "patrol_id": patrol_id})

        # 3) 覆盖态落盘字段（含人工覆写快照，便于诊断）
        if "degrade" in events or ("manual_override" in events and degraded):
            prev["degraded_at"] = now.isoformat()
            prev["recovered_at"] = None
        if "recover" in events or ("manual_override" in events and not degraded):
            prev["recovered_at"] = now.isoformat()
            prev["degraded_at"] = None
        prev.update({
            "degraded": degraded,
            "effective_log_level": LOG_LEVEL_DEGRADED if degraded else LOG_LEVEL_DEFAULT,
            "last_status": status,
            "last_total_bytes": usage.total_bytes,
            "last_active_bytes": usage.active_bytes,
            "last_cold_archive_bytes": usage.cold_archive_bytes,
            "last_seen_at": now.isoformat(),
            "last_patrol_id": patrol_id,
            "manual_override": override,
            "scan_errors": list(usage.scan_errors),
        })
        state_agents[agent_id] = prev

        if degraded:
            degraded_agents.append(agent_id)
        if "recover" in events:
            recovered_agents.append(agent_id)

        item = usage.to_dict(quota)
        item.update({
            "status": status,
            "degraded": degraded,
            "effective_log_level": prev["effective_log_level"],
            "events": events,
            "manual_override": override,
            "alert": alert,
        })
        agents_out.append(item)

    payload = {
        "version": STATE_VERSION,
        "quota_bytes": quota,
        "warn_threshold_bytes": warn_threshold_bytes(quota),
        "updated_at": now.isoformat(),
        "last_patrol_id": patrol_id,
        "agents": state_agents,
    }
    try:
        _atomic_write_json(state_path, payload)
    except OSError as exc:
        state_error = state_error or f"覆盖态写入失败: {type(exc).__name__}: {exc}"
        _audit(audit, "log_quota_probe_error", "fleet", "state_write_failed",
               {"error": str(exc), "patrol_id": patrol_id})

    summary: Dict[str, Any] = {
        "probe": "INS-008",
        "patrol_id": patrol_id,
        "timestamp": now.isoformat(),
        "quota_bytes": quota,
        "warn_threshold_bytes": warn_threshold_bytes(quota),
        "critical_threshold_bytes": quota,
        "scanned_agents": len(usages),
        "status_counts": status_counts,
        "degraded_agents": degraded_agents,
        "recovered_agents": recovered_agents,
        "alerts": alerts,
        "alerts_suppressed": suppressed,
        "agents": agents_out,
        "state_path": str(state_path),
        "manual_override_path": str(sdir / MANUAL_OVERRIDE_FILENAME),
        "state_error": state_error,
        "manual_override_error": manual_error,
    }
    return summary


def _audit(audit: Optional[Any], action: str, obj: str, result: str,
           detail: Dict[str, Any]) -> None:
    """统一审计落点（audit=None 时跳过，便于纯函数测试）。"""
    if audit is None:
        return
    audit.record(action, obj=obj, result=result, detail=detail)
