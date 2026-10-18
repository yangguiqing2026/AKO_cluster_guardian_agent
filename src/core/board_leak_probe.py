"""
AKO_cluster_guardian_agent — INS-013 看板漏登巡检

法源：WO-LEG-20261019-001-S1 T3（原单④ 看板+漏登）
     《AKO A2A Channel 白皮书 v1.2.0》§6.2 防漏登机制
     ——「月儿收到手机指令后 10 分钟内必须登板；guardian 看门狗巡检：
        月儿有活动（心跳/回执）而板无新行 → 疑似漏登告警挂账。」

判定两条：
1. 消息漏登：通道收件目录内消息落盘超过阈值（默认 10 分钟），
   其 msg_id / wo_id / 文件名未出现在看板台账中；
2. 活动漏登：月儿最近活动时刻（心跳/回执）超过阈值，而看板最新行
   早于该活动时刻。

输入：
- board_path   看板台账（JSONL，每行一行；或 JSON 数组）
- activity_path 月儿活动心跳（JSON：{"last_activity_at": "ISO8601"}）
- message_dirs  通道收件目录列表

输出：审计记录 + 经 AlertDispatcher 复用 netwatch 通道告警。
只读看板与消息文件，不写、不删、不移。

Author: AKO_studio
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

import yaml

from .audit_log import AuditLog
from .health_probe import now_beijing

MOBILE_ROW_FIELDS = ("时间", "来源", "指令摘要", "类型", "状态", "回执/批注")
MOBILE_ROW_TYPES = ("internal_exec", "sop_routine", "卡点待批", "紧急放行")
MOBILE_ROW_STATUSES = ("待执行", "执行中", "已完成", "待补签", "已驳回")
MOBILE_SOURCES = ("y手机", "y_mobile")


def validate_mobile_row(row: Dict[str, Any]) -> List[str]:
    """校验手机指令行六字段；返回缺失/非法字段名列表（空=合规）。"""
    problems: List[str] = []
    for field in MOBILE_ROW_FIELDS:
        if not str(row.get(field, "")).strip():
            problems.append(field)
    if str(row.get("来源", "")).strip() and str(row.get("来源")).strip() not in MOBILE_SOURCES:
        problems.append("来源")
    if str(row.get("类型", "")).strip() and str(row.get("类型")).strip() not in MOBILE_ROW_TYPES:
        problems.append("类型")
    if str(row.get("状态", "")).strip() and str(row.get("状态")).strip() not in MOBILE_ROW_STATUSES:
        problems.append("状态")
    return problems


def _parse_ts(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=now_beijing().tzinfo)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=now_beijing().tzinfo)
        return parsed
    except ValueError:
        return None


def load_board_rows(board_path: Path) -> List[Dict[str, Any]]:
    """载入看板台账；JSONL 或 JSON 数组；缺失/损坏返回空表。"""
    path = Path(board_path)
    if not path.exists():
        return []
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return []
        if raw.startswith("["):
            data = json.loads(raw)
            return [row for row in data if isinstance(row, dict)]
        rows: List[Dict[str, Any]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows
    except (OSError, json.JSONDecodeError):
        return []


def _row_identifiers(row: Dict[str, Any]) -> Set[str]:
    ids: Set[str] = set()
    for key in ("msg_id", "wo_id", "工单号", "id", "file", "path", "文件名"):
        value = row.get(key)
        if value:
            ids.add(str(value).strip())
    return ids


def _message_identifiers(file_path: Path) -> Set[str]:
    ids = {file_path.name, file_path.stem}
    try:
        text = file_path.read_text(encoding="utf-8")
        if text.startswith("---"):
            parts = text.split("---", 2)
            if len(parts) >= 3:
                meta = yaml.safe_load(parts[1]) or {}
                if isinstance(meta, dict):
                    for key in ("msg_id", "wo_id", "id"):
                        if meta.get(key):
                            ids.add(str(meta[key]).strip())
    except (OSError, yaml.YAMLError):
        pass
    return {item for item in ids if item}


def detect_leaks(config: Dict[str, Any], now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """返回漏登事件列表（只读检测，不告警）。"""
    moment = (now or now_beijing()).astimezone(now_beijing().tzinfo)
    threshold = timedelta(minutes=int(config.get("threshold_minutes", 10)))
    rows = load_board_rows(Path(config.get("board_path", "")))
    board_ids: Set[str] = set()
    latest_board_at: Optional[datetime] = None
    for row in rows:
        board_ids |= _row_identifiers(row)
        for key in ("logged_at", "登板时间", "时间", "ts"):
            stamp = _parse_ts(row.get(key))
            if stamp and (latest_board_at is None or stamp > latest_board_at):
                latest_board_at = stamp

    leaks: List[Dict[str, Any]] = []

    # 1) 消息漏登
    for directory in config.get("message_dirs", []) or []:
        path = Path(directory)
        if not path.exists():
            continue
        for file_path in sorted(path.glob("*.md")):
            try:
                mtime = datetime.fromtimestamp(file_path.stat().st_mtime, tz=moment.tzinfo)
            except OSError:
                continue
            if moment - mtime <= threshold:
                continue
            identifiers = _message_identifiers(file_path)
            if identifiers & board_ids:
                continue
            leaks.append({
                "kind": "message",
                "id": sorted(identifiers)[0] if identifiers else file_path.name,
                "file": str(file_path),
                "age_minutes": int((moment - mtime).total_seconds() // 60),
                "threshold_minutes": int(threshold.total_seconds() // 60),
                "detail": "消息落盘超阈值且看板无对应行",
            })

    # 2) 活动漏登（有活动、板无新行）
    activity_path = config.get("activity_path")
    if activity_path and Path(activity_path).exists():
        try:
            activity = json.loads(Path(activity_path).read_text(encoding="utf-8"))
            last_activity = _parse_ts(activity.get("last_activity_at"))
        except (OSError, json.JSONDecodeError):
            last_activity = None
        if last_activity and moment - last_activity > threshold:
            if latest_board_at is None or latest_board_at < last_activity:
                leaks.append({
                    "kind": "activity",
                    "id": "yueyue_activity",
                    "file": str(activity_path),
                    "age_minutes": int((moment - last_activity).total_seconds() // 60),
                    "threshold_minutes": int(threshold.total_seconds() // 60),
                    "detail": "月儿有活动而看板无新行（疑似漏登）",
                    "last_activity_at": last_activity.isoformat(),
                    "latest_board_at": latest_board_at.isoformat() if latest_board_at else "",
                })
    return leaks


def run_board_leak_probe(repo_dir: Path, config: Dict[str, Any],
                         *, audit: AuditLog, dispatcher: Any,
                         clock: Callable[[], datetime] = now_beijing,
                         dry_run: bool = False,
                         patrol_id: str = "") -> Dict[str, Any]:
    """执行一次漏登巡检：检测 → 审计 → 告警。返回摘要。"""
    probe_cfg = config.get("board_leak", {}) or {}
    if not probe_cfg.get("enabled", False):
        return {"probe": "INS-013", "enabled": False, "leaks": [], "alerts": []}

    moment = clock()
    try:
        leaks = detect_leaks(probe_cfg, now=moment)
    except Exception as exc:  # 探针故障不得阻断巡检主流程，但必须留痕
        audit.record("board_leak_probe_error", obj="board", result="failed",
                     detail={"error": f"{type(exc).__name__}: {exc}",
                             "patrol_id": patrol_id})
        return {"probe": "INS-013", "enabled": True,
                "error": f"{type(exc).__name__}: {exc}", "leaks": [], "alerts": []}

    alerts: List[Dict[str, Any]] = []
    for leak in leaks:
        audit.record("board_leak_detected", obj=str(leak.get("id", "")),
                     result="leak", detail={**leak, "patrol_id": patrol_id})
        try:
            alert = dispatcher.dispatch_board_leak(leak, patrol_id, dry_run=dry_run)
        except Exception as exc:
            alert = {"sent": False, "mode": "exception",
                     "error": f"{type(exc).__name__}: {exc}"}
        alert.update({"id": leak.get("id", ""), "kind": leak.get("kind", "")})
        alerts.append(alert)
        audit.record("board_leak_alert", obj=str(leak.get("id", "")),
                     result=("sent" if alert.get("sent") else str(alert.get("mode", ""))),
                     detail={"patrol_id": patrol_id,
                             "error": alert.get("error", ""),
                             "kind": leak.get("kind", "")})

    return {
        "probe": "INS-013",
        "enabled": True,
        "threshold_minutes": int(probe_cfg.get("threshold_minutes", 10)),
        "leaks": leaks,
        "alerts": alerts,
    }
