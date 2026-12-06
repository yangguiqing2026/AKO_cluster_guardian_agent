"""
AKO_cluster_guardian_agent — 守护进程入口
启动方式: 由 ako_hub 通过 subprocess.Popen 自动拉起
参数: --mode=daemon --parent=ako_hub

Guardian 不独立启动 HTTP 端口，与 ako_hub 通过其心跳服务通信
（复用 AKO_hub 的 HeartbeatClient，POST http://localhost:5000/heartbeat，30 秒一次）。
指令仍通过 IPC 管道文件读取（read 侧，供 hub 写指令）。
"""
import os
import json
import sys
import time
import signal
import argparse
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional

SOURCE_DIR = Path(__file__).resolve().parent
AKO_ROOT = SOURCE_DIR.parent  # D:/AKO
REGISTRY_AGENTS_DIR = AKO_ROOT / "AKO_registry_agent" / "registry_db" / "agents"
CLINIC_DIAGNOSIS_QUEUE_DIR = AKO_ROOT / "AKO_clinic_agent" / "interface" / "diagnosis_queue"
CLINIC_INBOX_DIR = AKO_ROOT / "AKO_clinic_agent" / "interface" / "inbox"
GIT_METADATA_CACHE = AKO_ROOT / "AKO_hub" / "git_metadata_cache.json"
REPAIR_CASES_PATH = SOURCE_DIR / "output" / "state" / "repair_cases.json"
REGISTRY_HEALTH_URL = (
    "http://127.0.0.1:5024/ako/api/v1/registry/agents/{agent_id}/health")

# ── IPC 路径常量 ─────────────────────────────────────────────────────
GUARDIAN_PIPE_PATH = AKO_ROOT / "AKO_hub" / "system" / "pipes" / "guardian_ipc.pipe"
GUARDIAN_SHM_PATH = AKO_ROOT / "AKO_hub" / "system" / "shm" / "guardian_status.json"

# ── Hub 心跳（复用 AKO_hub 官方 HeartbeatClient） ─────────────────────
AKO_HUB_DIR = AKO_ROOT / "AKO_hub"
HUB_HEARTBEAT_URL = "http://localhost:5000/heartbeat"
HUB_HEARTBEAT_INTERVAL = 30

_HEARTBEAT_CLIENT = None  # 模块级心跳客户端（daemon 模式初始化）


def _create_heartbeat_client():
    """按绝对路径加载 AKO_hub 的 HeartbeatClient 并实例化；失败返回 None。"""
    global _HEARTBEAT_CLIENT
    try:
        import importlib.util
        import sys as _sys
        spec = importlib.util.spec_from_file_location(
            "ako_hub_heartbeat_client",
            AKO_HUB_DIR / "heartbeat" / "AKO_heartbeat_client.py",
        )
        if spec is None or spec.loader is None:
            raise ImportError(
                f"无法加载 AKO_hub 心跳模块: {AKO_HUB_DIR / 'heartbeat' / 'AKO_heartbeat_client.py'}"
            )
        module = importlib.util.module_from_spec(spec)
        _sys.modules["ako_hub_heartbeat_client"] = module
        spec.loader.exec_module(module)
        _HEARTBEAT_CLIENT = module.HeartbeatClient(
            agent_id="AKO_cluster_guardian_agent",
            hub_url=HUB_HEARTBEAT_URL,
            heartbeat_interval=HUB_HEARTBEAT_INTERVAL,
        )
    except Exception as e:
        print(f"[Guardian] 警告: 无法加载 Hub 心跳客户端: {e}")
        _HEARTBEAT_CLIENT = None
    return _HEARTBEAT_CLIENT


def _load_yaml_rules() -> Dict[str, Any]:
    import yaml
    rules_path = SOURCE_DIR / "config" / "guardian_inspection_rules.yaml"
    if rules_path.exists():
        with open(rules_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f)
    return {}


def _load_output_schema() -> Dict[str, Any]:
    schema_path = SOURCE_DIR / "config" / "guardian_output_schema.json"
    if schema_path.exists():
        with open(schema_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def _generate_request_id(date_str: str, seq: int) -> str:
    return f"REQ-{date_str}-{seq:03d}"


def _generate_alert_id(date_str: str, seq: int) -> str:
    return f"ALERT-{date_str}-{seq:03d}"


def _inspect_checkup_period(agents: List[Dict], date_str: str, seq: int) -> List[Dict]:
    """INS-001: 体检周期检查 — 超过7天未体检 → REQ

    修复记录 (2026-07-25):
    - 字段名修正: last_diagnosis_date -> health.last_diagnosis（嵌套字段）
    - 时区统一: 使用北京时间 (UTC+8) 进行比较
    """
    results = []
    beijing_tz = timezone(timedelta(hours=8))
    now_beijing = datetime.now(beijing_tz)
    threshold = now_beijing - timedelta(days=7)

    for agent in agents:
        # 只检查 active 状态的 Agent（standby/incubating 不触发体检预约）
        if agent.get("status") not in ("active", None):
            continue

        # 修复：从嵌套的 health 对象中读取 last_diagnosis
        health = agent.get("health", {})
        last_diag = health.get("last_diagnosis", "") if isinstance(health, dict) else ""

        if not last_diag:
            # 无诊断记录的 active Agent，视为需要首次体检
            agent_name = agent.get("agent_id", "unknown")
            results.append({
                "request_id": _generate_request_id(date_str, seq + len(results) + 1),
                "request_type": "scheduled_scan",
                "trigger_source": "AKO_cluster_guardian_agent",
                "trigger_reason": f"Agent {agent_name} 尚未进行过诊断，请安排首次体检"[:100],
                "target": {
                    "agent_name": agent_name,
                    "scan_scope": "full",
                    "priority": "normal"
                },
                "requested_at": now_beijing.isoformat()
            })
            continue

        try:
            # 统一使用北京时间解析和比较
            last_diag_dt = datetime.fromisoformat(last_diag)
            # 如果时间无时区信息，假设为北京时间
            if last_diag_dt.tzinfo is None:
                last_diag_dt = last_diag_dt.replace(tzinfo=beijing_tz)

            if last_diag_dt < threshold:
                agent_name = agent.get("agent_id", "unknown")
                days_overdue = (now_beijing - last_diag_dt).days
                results.append({
                    "request_id": _generate_request_id(date_str, seq + len(results) + 1),
                    "request_type": "scheduled_scan",
                    "trigger_source": "AKO_cluster_guardian_agent",
                    "trigger_reason": f"Agent {agent_name} 超过{days_overdue}天未诊断，请安排体检"[:100],
                    "target": {
                        "agent_name": agent_name,
                        "scan_scope": "full",
                        "priority": "normal"
                    },
                    "requested_at": now_beijing.isoformat()
                })
        except (ValueError, TypeError):
            continue
    return results


def _real_diagnosis_files() -> List[Path]:
    """正式诊断书列表：排除 is_selftest 自测单（2026-12-01 口径统一）。

    自测单仍留在队列供追溯，但不计入积压/抽查统计，避免与真病员混淆。
    损坏或不可读的单据按正式单计入，避免漏报积压。
    """
    real: List[Path] = []
    for path in CLINIC_DIAGNOSIS_QUEUE_DIR.glob("DS-*.json"):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and doc.get("is_selftest"):
                continue
        except (OSError, ValueError):
            pass
        real.append(path)
    return real


def _inspect_clinic_backlog(date_str: str, seq: int) -> List[Dict]:
    """INS-002: Clinic 队列积压检查"""
    results = []
    if CLINIC_DIAGNOSIS_QUEUE_DIR.exists():
        queue_files = _real_diagnosis_files()
        pending_count = len(queue_files)
        if pending_count > 5:
            results.append({
                "alert_id": _generate_alert_id(date_str, seq + len(results) + 1),
                "alert_type": "clinic_backlog",
                "severity": "critical",
                "message": f"Clinic诊断队列积压{pending_count}份，可能卡死",
                "action_required": "人工检查Clinic运行状态"
            })
    return results


def _inspect_blocked_agents(agents: List[Dict], date_str: str, seq: int) -> List[Dict]:
    """INS-003: 阻断超期检查

    修复记录 (2026-07-25):
    - 字段名修正: health_status -> health.status（嵌套字段）
    - 时区统一: 使用北京时间 (UTC+8) 进行比较
    """
    results = []
    beijing_tz = timezone(timedelta(hours=8))
    now_beijing = datetime.now(beijing_tz)

    for agent in agents:
        # 修复：从嵌套的 health 对象中读取 status
        health = agent.get("health", {})
        health_status = health.get("status", "") if isinstance(health, dict) else ""

        if health_status != "blocked":
            continue

        blocked_at = agent.get("blocked_at", agent.get("status_changed_at", ""))
        if not blocked_at:
            continue

        try:
            blocked_dt = datetime.fromisoformat(blocked_at)
            if blocked_dt.tzinfo is None:
                blocked_dt = blocked_dt.replace(tzinfo=beijing_tz)

            duration_hours = (now_beijing - blocked_dt).total_seconds() / 3600
            if duration_hours > 24:
                agent_name = agent.get("agent_id", "unknown")
                results.append({
                    "alert_id": _generate_alert_id(date_str, seq + len(results) + 1),
                    "alert_type": "blocked_overtime",
                    "severity": "critical",
                    "message": f"Agent {agent_name} 被阻断超24小时，请人工裁决",
                    "action_required": f"人工裁决 Agent {agent_name}：解除阻断 / 永久下线 / 移交治疗科"
                })
        except (ValueError, TypeError):
            continue
    return results


def _inspect_quarantined_agents(agents: List[Dict], date_str: str, seq: int) -> List[Dict]:
    """INS-004: 隔离超期检查

    修复记录 (2026-07-25):
    - 字段名修正: health_status -> health.status（嵌套字段）
    - 时区统一: 使用北京时间 (UTC+8) 进行比较
    """
    results = []
    beijing_tz = timezone(timedelta(hours=8))
    now_beijing = datetime.now(beijing_tz)

    for agent in agents:
        # 修复：从嵌套的 health 对象中读取 status
        health = agent.get("health", {})
        health_status = health.get("status", "") if isinstance(health, dict) else ""

        if health_status != "quarantine":
            continue

        quarantined_at = agent.get("quarantined_at", agent.get("status_changed_at", ""))
        if not quarantined_at:
            continue

        try:
            quarantined_dt = datetime.fromisoformat(quarantined_at)
            if quarantined_dt.tzinfo is None:
                quarantined_dt = quarantined_dt.replace(tzinfo=beijing_tz)

            duration_hours = (now_beijing - quarantined_dt).total_seconds() / 3600
            if duration_hours > 72:
                agent_name = agent.get("agent_id", "unknown")
                results.append({
                    "alert_id": _generate_alert_id(date_str, seq + len(results) + 1),
                    "alert_type": "quarantine_overtime",
                    "severity": "warning",
                    "message": f"Agent {agent_name} 被隔离超72小时，请人工裁决",
                    "action_required": f"人工裁决 Agent {agent_name}：解除隔离 / 延长隔离 / 转为阻断"
                })
        except (ValueError, TypeError):
            continue
    return results


def _inspect_spot_check(date_str: str, seq: int) -> List[Dict]:
    """INS-005: 诊断书挂牌抽查"""
    import random
    results = []
    if not CLINIC_DIAGNOSIS_QUEUE_DIR.exists():
        return results
    queue_files = _real_diagnosis_files()
    if not queue_files:
        return results
    sample_size = max(1, int(len(queue_files) * 0.05))
    sample = random.sample(queue_files, min(sample_size, len(queue_files)))
    violations = []
    for f in sample:
        stat = f.stat()
        if not f.name.startswith("DS-") or not f.name.endswith(".json"):
            violations.append(f"{f.name} (命名格式违规)")
        if stat.st_size == 0:
            violations.append(f"{f.name} (文件大小为0)")
        elif stat.st_size > 50 * 1024 * 1024:
            violations.append(f"{f.name} (文件超过50MB)")
        if stat.st_mtime < stat.st_ctime - 1:
            violations.append(f"{f.name} (修改时间异常)")
    if violations:
        results.append({
            "alert_id": _generate_alert_id(date_str, seq + len(results) + 1),
            "alert_type": "diagnosis_spot_check",
            "severity": "warning",
            "message": f"Clinic病理科输出命名或元数据违规({len(violations)}项)，请检查",
            "action_required": f"抽查发现违规: {'; '.join(violations[:5])}"
        })
    return results


def _inspect_git_fix_branches(date_str: str, seq: int) -> List[Dict]:
    """INS-006: Git 修复分支残留检查"""
    results = []
    if not GIT_METADATA_CACHE.exists():
        return results
    try:
        with open(GIT_METADATA_CACHE, "r", encoding="utf-8") as f:
            cache = json.load(f)
        branches = cache.get("branches", [])
        now = datetime.now(timezone.utc)
        for branch in branches:
            if not branch.get("name", "").startswith("fix"):
                continue
            if branch.get("merged", True):
                continue
            if branch.get("cleanup_status") == "branch_deleted":
                continue
            created_at = branch.get("created_at", "")
            if not created_at:
                continue
            try:
                created_dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                age_days = (now - created_dt).days
                if age_days > 7:
                    branch_name = branch["name"]
                    results.append({
                        "alert_id": _generate_alert_id(date_str, seq + len(results) + 1),
                        "alert_type": "git_fix_branch_stale",
                        "severity": "warning",
                        "message": f"修复分支 {branch_name} 残留超7天未合并，请清理",
                        "action_required": f"清理分支 {branch_name}：git branch -d {branch_name} 或手动合并后删除"
                    })
            except (ValueError, TypeError):
                continue
    except (json.JSONDecodeError, IOError):
        pass
    return results


def _inspect_standby_activation(agents: List[Dict], date_str: str, seq: int) -> List[Dict]:
    """INS-007: 待命 Agent 激活到期检查

    修复记录 (2026-07-25):
    - Bug修复: 时区比较统一使用北京时间，避免 UTC vs 北京时间导致的误报
    - 说明: expected_activation 字段格式为 "YYYY-MM-DD" 或 "ongoing"，需统一用北京时区解析
    """
    results = []
    beijing_tz = timezone(timedelta(hours=8))
    today_beijing = datetime.now(beijing_tz).date()

    for agent in agents:
        if agent.get("status") != "standby":
            continue

        biz_cycle = agent.get("business_cycle", {})
        expected = biz_cycle.get("expected_activation", "")

        # "ongoing" 表示持续运行，无需检查激活时间
        if not expected or expected == "ongoing":
            continue

        try:
            # expected_activation 格式为 "YYYY-MM-DD"，解析为北京时区的日期
            expected_date = datetime.strptime(expected, "%Y-%m-%d").date()

            if expected_date < today_beijing:
                agent_name = agent.get("agent_id", "unknown")
                results.append({
                    "alert_id": _generate_alert_id(date_str, seq + len(results) + 1),
                    "alert_type": "standby_activation_expired",
                    "severity": "info",
                    "message": f"Agent {agent_name} 预计激活时间已到期，请确认延期或激活",
                    "action_required": f"确认 Agent {agent_name}：延期 / 立即激活 / 移除待命"
                })
        except (ValueError, TypeError):
            continue
    return results


def _write_output(outputs: List[Dict], output_dir: Path) -> Dict[str, int]:
    """将巡检结果写入 request_queue 或 alert_queue。

    修复记录 (2026-07-25):
    - Clinic inbox 目录不存在时跳过同步（而非静默失败）
    """
    request_queue = output_dir / "request_queue"
    alert_queue = output_dir / "alert_queue"
    request_queue.mkdir(parents=True, exist_ok=True)
    alert_queue.mkdir(parents=True, exist_ok=True)

    req_count = 0
    alert_count = 0

    for item in outputs:
        if "request_id" in item:
            filename = f"{item['request_id']}.json"
            filepath = request_queue / filename
            filepath.write_text(json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")
            req_count += 1

            # 同步到 Clinic inbox（如果存在）
            if CLINIC_INBOX_DIR.exists():
                inbox_file = CLINIC_INBOX_DIR / filename
                inbox_file.write_text(json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")

        elif "alert_id" in item:
            filename = f"{item['alert_id']}.json"
            filepath = alert_queue / filename
            filepath.write_text(json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")
            alert_count += 1

    return {"requests_written": req_count, "alerts_written": alert_count}


def _next_clinic_request_seq(date_str: str, output_dir: Path) -> int:
    """当天已用最大 REQ 序号 + 1，避免与定时钩子的预约单撞号。"""
    dirs = [output_dir / "request_queue", CLINIC_INBOX_DIR,
            CLINIC_INBOX_DIR / "processed", CLINIC_INBOX_DIR / "rejected"]
    max_seq = 0
    for directory in dirs:
        if not directory.exists():
            continue
        for path in directory.glob(f"REQ-{date_str}-*.json"):
            try:
                seq = int(path.stem.split("-")[-1])
            except (ValueError, IndexError):
                continue
            max_seq = max(max_seq, seq)
    return max_seq + 1


def _open_clinic_targets(date_str: str) -> set:
    """Clinic inbox（未处置）与当天 processed 中的目标 Agent。"""
    targets: set = set()
    for directory, pattern in (
        (CLINIC_INBOX_DIR, "REQ-*.json"),
        (CLINIC_INBOX_DIR / "processed", f"REQ-{date_str}-*.json"),
    ):
        if not directory.exists():
            continue
        for path in directory.glob(pattern):
            try:
                item = json.loads(path.read_text(encoding="utf-8-sig"))
                name = str((item.get("target") or {}).get("agent_name", "")).strip()
                if name:
                    targets.add(name)
            except (OSError, json.JSONDecodeError, AttributeError):
                continue
    return targets


def _emit_repair_requests(patrol_summary: Dict[str, Any], output_dir: Path,
                          handoff_cfg: Optional[Dict[str, Any]] = None,
                          cases_path: Optional[Path] = None) -> Dict[str, int]:
    """巡检异常 → 病单：DEGRADED/DOWN 直接投递到 Clinic inbox。

    - 只处理 DEGRADED / DOWN；UNKNOWN 视为证据不足，不送诊；
    - 排除巡检自身与 Clinic 自身，避免自诊循环；
    - 同一天同一 Agent 已有病单（inbox/processed/request_queue）则不重复发送。
    """
    cfg = handoff_cfg or {}
    stats = {"emitted": 0, "skipped_existing": 0, "skipped_self": 0,
             "skipped_not_abnormal": 0}
    if not cfg.get("enabled", True):
        return stats

    verdicts = {str(v).upper() for v in (cfg.get("verdicts") or ["DEGRADED", "DOWN"])}
    excluded = set(cfg.get("exclude_agents") or []) | {
        "AKO_cluster_guardian_agent", "AKO_clinic_agent",
    }
    date_str = datetime.now().strftime("%Y%m%d")
    existing = _open_clinic_targets(date_str)
    now_beijing = datetime.now(timezone(timedelta(hours=8)))
    seq = _next_clinic_request_seq(date_str, output_dir)
    requests: List[Dict[str, Any]] = []

    for health in patrol_summary.get("healths", []) or []:
        agent_id = str(health.get("agent_id", "")).strip()
        verdict = str(health.get("verdict", "")).upper()
        if not agent_id or verdict not in verdicts:
            stats["skipped_not_abnormal"] += 1
            continue
        if agent_id in excluded:
            stats["skipped_self"] += 1
            continue
        if agent_id in existing:
            stats["skipped_existing"] += 1
            continue

        failed = [
            f"{check.get('check')}:{check.get('status')}"
            + (f"({check.get('detail')})" if check.get("detail") else "")
            for check in (health.get("checks") or [])
            if str(check.get("status")) in ("fail", "error")
        ]
        reason = f"巡检{verdict}: " + ("；".join(failed) if failed else "探针异常")
        requests.append({
            "request_id": _generate_request_id(date_str, seq),
            "request_type": "repair_request",
            "trigger_source": "AKO_cluster_guardian_agent",
            "trigger_reason": reason[:100],
            "target": {
                "agent_name": agent_id,
                "scan_scope": "focused",
                "priority": "high" if verdict == "DOWN" else "normal",
            },
            "evidence": {
                "patrol_id": patrol_summary.get("patrol_id"),
                "verdict": verdict,
                "registry_status": health.get("registry_status"),
                "checked_at": health.get("checked_at"),
                "checks": health.get("checks", []),
            },
            "requested_at": now_beijing.isoformat(),
        })
        existing.add(agent_id)
        seq += 1

    if requests:
        _write_output(requests, output_dir)
        stats["emitted"] = len(requests)
        cases = _load_repair_cases(cases_path)
        for item in requests:
            agent = item["target"]["agent_name"]
            cases[agent] = {
                "agent_id": agent,
                "req_id": item["request_id"],
                "opened_at": item["requested_at"],
                "opened_patrol": patrol_summary.get("patrol_id"),
                "opened_verdict": item["evidence"]["verdict"],
                "state": "open",
                "last_verdict": item["evidence"]["verdict"],
                "last_seen_at": item["requested_at"],
            }
        _save_repair_cases(cases, cases_path)
    return stats


def _load_repair_cases(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    target = Path(path) if path else REPAIR_CASES_PATH
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_repair_cases(cases: Dict[str, Dict[str, Any]],
                       path: Optional[Path] = None) -> None:
    target = Path(path) if path else REPAIR_CASES_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)


def _post_registry_health(agent_id: str, patrol_id: str,
                          status: str = "healthy") -> bool:
    """把复测结果回写注册中心；失败时由下一次巡检重试。"""
    try:
        import requests
        response = requests.post(
            REGISTRY_HEALTH_URL.format(agent_id=agent_id),
            json={
                "diagnosis_id": datetime.now().strftime("%Y-%m-%d"),
                "diagnosis_ref": f"guardian:{patrol_id}",
                "health_status": status,
            },
            timeout=5,
        )
        return response.status_code == 200
    except Exception:  # noqa: BLE001 - 回写失败不得阻断巡检
        return False


def _close_recovered_cases(patrol_summary: Dict[str, Any],
                           path: Optional[Path] = None) -> Dict[str, int]:
    """巡检复测 HEALTHY 的开放病例 → 结案并回写 healthy。"""
    cases = _load_repair_cases(path)
    stats = {"closed": 0, "still_open": 0}
    patrol_id = str(patrol_summary.get("patrol_id") or "")
    now_iso = datetime.now(timezone(timedelta(hours=8))).isoformat()
    changed = False
    for health in patrol_summary.get("healths", []) or []:
        agent = str(health.get("agent_id", "")).strip()
        case = cases.get(agent)
        if not case or case.get("state") not in ("open", "recovery_pending"):
            continue
        verdict = str(health.get("verdict", "")).upper()
        if verdict == "HEALTHY":
            delivered = _post_registry_health(agent, patrol_id)
            case.update({
                "state": "recovery_pending" if not delivered else "resolved",
                "resolved_at": now_iso,
                "resolved_patrol": patrol_id,
                "recovery_verified": delivered,
            })
            if delivered:
                stats["closed"] += 1
            else:
                stats["still_open"] += 1
        else:
            case["last_verdict"] = verdict
            case["last_seen_at"] = now_iso
            stats["still_open"] += 1
        changed = True
    if changed:
        _save_repair_cases(cases, path)
    return stats


def _load_agents_from_registry() -> List[Dict]:
    """从 Registry 加载 Agent 列表（只读）。

    修复记录 (2026-07-25):
    - Bug修复: Registry 实际结构为扁平化 JSON 文件（registry_db/agents/*.json）
              而非原代码期望的子目录结构（{agent_id}/agent_info.json）
    - 现直接遍历 registry_db/agents/*.json 文件加载
    - 修复: 支持 UTF-8 BOM 格式的 JSON 文件（PowerShell ConvertTo-Json 默认带 BOM）
    """
    agents = []
    if REGISTRY_AGENTS_DIR.exists():
        # 修复：遍历所有 *.json 文件（扁平化结构）
        for agent_file in REGISTRY_AGENTS_DIR.glob("*.json"):
            # 跳过 .gitkeep 等非 Agent 文件
            if agent_file.name.startswith("."):
                continue
            try:
                # 修复: 支持 UTF-8 BOM（PowerShell 输出）和普通 UTF-8
                content = agent_file.read_text(encoding="utf-8-sig")
                agent_data = json.loads(content)
                # 确保有 agent_id 字段
                if isinstance(agent_data, dict) and agent_data.get("agent_id"):
                    agents.append(agent_data)
            except (json.JSONDecodeError, IOError) as e:
                # 记录解析错误但不中断加载
                print(f"[Guardian] 警告: 无法解析 {agent_file.name}: {e}")
                pass
    return agents


def run_full_inspection(output_dir: Path) -> Dict[str, Any]:
    """执行全量巡检（7 条规则）。"""
    date_str = datetime.now().strftime("%Y%m%d")
    all_outputs: List[Dict] = []
    seq = 0
    agents = _load_agents_from_registry()

    # INS-001: 体检周期检查
    reqs = _inspect_checkup_period(agents, date_str, seq)
    all_outputs.extend(reqs)
    seq += len(reqs)

    # INS-002: Clinic 队列积压
    alerts = _inspect_clinic_backlog(date_str, seq)
    all_outputs.extend(alerts)
    seq += len(alerts)

    # INS-003: 阻断超期
    alerts = _inspect_blocked_agents(agents, date_str, seq)
    all_outputs.extend(alerts)
    seq += len(alerts)

    # INS-004: 隔离超期
    alerts = _inspect_quarantined_agents(agents, date_str, seq)
    all_outputs.extend(alerts)
    seq += len(alerts)

    # INS-005: 诊断书挂牌抽查
    alerts = _inspect_spot_check(date_str, seq)
    all_outputs.extend(alerts)
    seq += len(alerts)

    # INS-006: Git 分支残留
    alerts = _inspect_git_fix_branches(date_str, seq)
    all_outputs.extend(alerts)
    seq += len(alerts)

    # INS-007: 待命 Agent 激活到期
    alerts = _inspect_standby_activation(agents, date_str, seq)
    all_outputs.extend(alerts)
    seq += len(alerts)

    counts = _write_output(all_outputs, output_dir)

    summary = {
        "timestamp": datetime.now(timezone(timedelta(hours=8))).isoformat(),
        "agent_id": "AKO_cluster_guardian_agent",
        "version": "1.1",
        "inspections_run": 7,
        "requests_generated": counts["requests_written"],
        "alerts_generated": counts["alerts_written"],
        "registry_agents_scanned": len(agents),
    }

    # 通过 Hub 心跳上报本次巡检任务状态
    if _HEARTBEAT_CLIENT is not None:
        _HEARTBEAT_CLIENT.report_task(
            task_id=f"inspection_{date_str}",
            status="completed",
            meta=summary,
        )

    summary_file = output_dir / f"guardian_run_{date_str}.json"
    summary_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    return summary


# ── IPC 通信层 ───────────────────────────────────────────────────────

def _ensure_ipc_dirs():
    """确保 IPC 目录存在。"""
    GUARDIAN_PIPE_PATH.parent.mkdir(parents=True, exist_ok=True)
    GUARDIAN_SHM_PATH.parent.mkdir(parents=True, exist_ok=True)


def _write_status_shm(status: Dict[str, Any]):
    """写入共享状态到 JSON 文件（模拟共享内存）。"""
    _ensure_ipc_dirs()
    GUARDIAN_SHM_PATH.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")


def _read_command() -> Optional[str]:
    """从管道文件读取 hub 发出的指令。"""
    if GUARDIAN_PIPE_PATH.exists():
        try:
            raw = GUARDIAN_PIPE_PATH.read_text(encoding="utf-8").strip()
            return raw if raw else None
        except Exception:
            return None
    return None


def _clear_command():
    """清除指令文件。"""
    if GUARDIAN_PIPE_PATH.exists():
        GUARDIAN_PIPE_PATH.write_text("", encoding="utf-8")


# ── 调度器 ───────────────────────────────────────────────────────────

# 定时任务配置：
# - discovery_scan:  cron(hour=0, minute=30)     ← 调整：每日 00:30
# - hook_0100:       cron(hour=1, minute=0)       ← 不变
# - hook_0200:       cron(hour=2, minute=0)       ← 不变
# - hook_0300:       cron(hour=3, minute=0)       ← 不变
# - hook_0400:       cron(hour=4, minute=0)       ← 不变
# - hook_sunday_0200: cron(day=周日, hour=2, minute=0) ← 不变
# - idle_heartbeat:  每 30 秒（日间空闲 IPC 心跳）

HOOK_SCHEDULE = [
    {"name": "discovery_scan",    "hour": 0,  "minute": 30, "day_of_week": None},
    {"name": "hook_0100",         "hour": 1,  "minute": 0,  "day_of_week": None},
    {"name": "hook_0200",         "hour": 2,  "minute": 0,  "day_of_week": None},
    {"name": "hook_0300",         "hour": 3,  "minute": 0,  "day_of_week": None},
    {"name": "hook_0400",         "hour": 4,  "minute": 0,  "day_of_week": None},
    {"name": "hook_sunday_0200",  "hour": 2,  "minute": 0,  "day_of_week": 6},  # Sunday=6
]


def _should_run_hook(hook: Dict, now: datetime) -> bool:
    """判断当前是否应该触发某个钩子。"""
    if hook["day_of_week"] is not None:
        if now.weekday() != hook["day_of_week"]:
            return False
    return now.hour == hook["hour"] and now.minute == hook["minute"]


def _hook_last_run_file(hook_name: str) -> Path:
    return AKO_ROOT / "AKO_hub" / "system" / "guardian_state" / f"{hook_name}_last.txt"


def _has_run_today(hook_name: str, today_str: str) -> bool:
    """检查今天是否已经运行过该钩子。"""
    f = _hook_last_run_file(hook_name)
    if f.exists():
        return f.read_text(encoding="utf-8").strip() == today_str
    return False


def _mark_run_today(hook_name: str, today_str: str):
    """标记今天已运行该钩子。"""
    f = _hook_last_run_file(hook_name)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(today_str, encoding="utf-8")


# ── 主循环 ───────────────────────────────────────────────────────────

def _daemon_run(parent_name: str = "ako_hub", patrol_interval_seconds: int = 0,
                dry_run: bool = False, active_duty_config: str = "",
                lock: Optional[Any] = None) -> int:
    """守护进程主循环（获锁后的值守主体）。

    单实例锁由 `daemon_loop` 在同一进程内先获取（§5 判定链），本函数只负责值守；
    退出双清（§6.10）由 `daemon_loop` 的 try/finally + 锁自身 atexit/信号三重保证。

    扩展（WO-HAI-20261005-001）: 主动值守巡检 —— 24h 定时全舰探活 → 告警 → 处置 → 审计；
    验收演练可经 patrol_interval_seconds 临时调为分钟级。
    """
    from src.core.instance_lock import EXIT_LOCK_FAILURE, EXIT_OK

    running = True

    # 信号处理：优雅退出。须在获锁后、任何慢初始化之前注册——
    # 否则启动窗口内收到 SIGTERM/SIGINT/CTRL_BREAK 会按默认处置直接终止，
    # 锁与实例记录来不及双清，留下孤儿锁（集成测试按「锁就绪」即刻投递信号会命中）。
    def _shutdown(signum, frame):
        nonlocal running
        print(f"[Guardian] 收到信号 {signum}，正在退出...")
        running = False

    for _sig_name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        _sig = getattr(signal, _sig_name, None)
        if _sig is None:
            continue
        try:
            signal.signal(_sig, _shutdown)
        except (OSError, ValueError):   # 受限环境（非主线程等）
            continue
    # WO-006 §6.10：单实例锁退出保险（atexit + 信号链式：先跑上述停机开关，再执行双清）
    if lock is not None:
        lock.install_exit_cleanup()

    print(f"[Guardian] 守护进程启动 (parent={parent_name}, pid={os.getpid()})")
    # WO-OPS-20261018-016：启动即写一条含时刻/pid 的恢复记录，供停摆复盘与
    # 回执复算；由守护进程自身 stdout 落盘，避免人工补登与 stdout 文件位置竞态。
    print(f"[Guardian] 恢复记录: start_at={datetime.now().isoformat()} pid={os.getpid()} "
          f"note=WO-OPS-20261018-016 guardian recovery")
    _ensure_ipc_dirs()

    # 启动 Hub 官方心跳客户端（HTTP 心跳）
    hb = _create_heartbeat_client()
    if hb is not None:
        hb.start()
        print(f"[Guardian] 已连接 Hub 心跳: {HUB_HEARTBEAT_URL} (interval={HUB_HEARTBEAT_INTERVAL}s)")
    else:
        print("[Guardian] 心跳客户端不可用，本次运行不上报心跳")

    output_dir = SOURCE_DIR / "output"
    output_dir.mkdir(parents=True, exist_ok=True)

    # ── 工单收件通道 + 空闲心跳日志（WO-OPS-20261018-016）──────────────
    # 台账 §十三⑥：guardian 无工单收件代码路径，_dispatch_*.md 仅留痕不读取。
    # 这里补最小收件通道（只收件、不认领不执行），并以 10 分钟一行的低噪音
    # 空闲心跳日志消除"日志停更＝停摆"的误读。
    from src.core.audit_log import AuditLog
    from src.core.workorder_intake import scan_workorder_inbox
    intake_audit = AuditLog(output_dir / "audit")
    last_wo_scan = 0.0
    last_idle_log = time.monotonic()
    WO_SCAN_INTERVAL_S = 60
    IDLE_HEARTBEAT_LOG_S = 600
    # 测试/演练隔离开关：集成测试会用真实仓库跑 daemon，避免它写入生产 output。
    WO_INTAKE_ENABLED = os.getenv("AKO_GUARDIAN_DISABLE_WO_INTAKE", "").strip().lower() \
        not in ("1", "true", "yes")

    # ── 主动值守巡检调度（WO-HAI-20261005-001：24h 定时，验收可分钟级覆盖） ──
    from src.core.patrol import is_patrol_due, load_active_duty_config, run_patrol
    active_cfg = load_active_duty_config(Path(active_duty_config) if active_duty_config else None)
    patrol_cfg = active_cfg.get("patrol", {}) or {}

    # ── WO-Watcher 外挂心跳探针（WO-OPS-20261019-024：每 60s，先告警后拉起）──
    from src.core.watcher_probe import WatcherProbe
    watcher_probe = WatcherProbe(SOURCE_DIR, active_cfg,
                                 audit=AuditLog(output_dir / "audit"))
    last_watcher_probe_at = 0.0
    patrol_time = str(patrol_cfg.get("schedule_time", "05:30"))
    patrol_weekday = patrol_cfg.get("schedule_weekday")
    interval_override = max(0, int(patrol_interval_seconds))
    last_patrol_at = time.monotonic()
    if interval_override > 0:
        print(f"[Guardian] 主动值守调度: 间隔覆盖 {interval_override}s")
    else:
        weekday_label = str(patrol_weekday).strip().lower() if patrol_weekday else "每天"
        print(f"[Guardian] 主动值守调度: {weekday_label} {patrol_time}")

    exit_code = EXIT_OK
    while running:
        if lock is not None:
            if lock.evicted:      # §3 单实例强保证兜底：锁被他人接管 → 让位停机（exit 2）
                print(f"[Guardian] CRITICAL: 单实例锁已被他人接管 → 停止值守并退出"
                      f"（exit {EXIT_LOCK_FAILURE}）")
                exit_code = EXIT_LOCK_FAILURE
                running = False
                break
            lock.ensure_heartbeat_alive()   # §8 主进程探活心跳线程：死亡即自重启并记事件
        try:
            now = datetime.now()
            today_str = now.strftime("%Y%m%d")
            timestamp = now.isoformat()

            # 1. 检查定时钩子
            for hook in HOOK_SCHEDULE:
                if _should_run_hook(hook, now) and not _has_run_today(hook["name"], today_str):
                    print(f"[Guardian] 触发钩子: {hook['name']} at {timestamp}")
                    summary = run_full_inspection(output_dir)
                    _mark_run_today(hook["name"], today_str)
                    print(f"[Guardian] {hook['name']} 完成: 预约单{summary.get('requests_generated', 0)}, "
                          f"告警{summary.get('alerts_generated', 0)}")

            # 1b. 主动值守巡检（异常 → 告警 → 重启/降级 → 审计）
            if interval_override > 0:
                patrol_due = (time.monotonic() - last_patrol_at) >= interval_override
            else:
                patrol_due = is_patrol_due(now, patrol_time, patrol_weekday,
                                           _has_run_today("active_duty_patrol", today_str))
            if patrol_due:
                print(f"[Guardian] 主动值守巡检触发 at {timestamp}")
                p_summary = run_patrol(SOURCE_DIR, active_cfg,
                                       dry_run=True if dry_run else None)
                if dry_run:
                    recovery_stats = {"closed": 0, "skipped_dry_run": True}
                    handoff_stats = {"emitted": 0, "skipped_dry_run": True}
                else:
                    recovery_stats = _close_recovered_cases(p_summary)
                    handoff_stats = _emit_repair_requests(
                        p_summary, output_dir, active_cfg.get("clinic_handoff"))
                p_summary["clinic_recovery"] = recovery_stats
                p_summary["clinic_handoff"] = handoff_stats
                last_patrol_at = time.monotonic()
                if interval_override <= 0:
                    _mark_run_today("active_duty_patrol", today_str)
                print(f"[Guardian] 值守巡检完成: {p_summary.get('verdict_counts')} "
                      f"告警{len(p_summary.get('alerts', []))} "
                      f"送诊{handoff_stats.get('emitted', 0)} "
                      f"结案{recovery_stats.get('closed', 0)} 通道={p_summary.get('mail_channel')}")
                if hb is not None:
                    hb.report_task(
                        task_id=f"active_duty_{today_str}",
                        status="completed",
                        meta={"patrol_id": p_summary.get("patrol_id"),
                              "verdict_counts": p_summary.get("verdict_counts"),
                              "clinic_handoff": handoff_stats},
                    )

            # 1c. WO-Watcher 外挂心跳探针（WO-OPS-20261019-024，每 60s）
            watcher_now = time.monotonic()
            if (watcher_probe.enabled
                    and watcher_now - last_watcher_probe_at >= watcher_probe.interval_seconds):
                last_watcher_probe_at = watcher_now
                try:
                    wp_result = watcher_probe.run_once()
                    if wp_result.get("action") not in ("none", "disabled"):
                        print(f"[Guardian] WO-Watcher 探针: verdict={wp_result.get('verdict')} "
                              f"action={wp_result.get('action')}")
                except Exception as e:
                    print(f"[Guardian] WO-Watcher 探针异常: {type(e).__name__}: {e}")

            # 2. 检查 Hub 指令（IPC 管道）
            cmd = _read_command()
            if cmd:
                _clear_command()
                if cmd == "inspect":
                    print("[Guardian] 收到 Hub 指令: inspect")
                    run_full_inspection(output_dir)
                elif cmd == "status":
                    print("[Guardian] 收到 Hub 指令: status")
                elif cmd == "shutdown":
                    print("[Guardian] 收到 Hub 指令: shutdown")
                    running = False
                    break

            # 2b. 工单收件扫描（60s 一次，sha256 幂等；只收件、不认领不执行）
            now_mono = time.monotonic()
            if WO_INTAKE_ENABLED and now_mono - last_wo_scan >= WO_SCAN_INTERVAL_S:
                last_wo_scan = now_mono
                try:
                    for wo in scan_workorder_inbox(SOURCE_DIR):
                        print(f"[Guardian] 收到工单: {wo['wo_no'] or 'UNPARSED'} "
                              f"path={wo['path']} sha256={wo['sha256']}")
                        intake_audit.record("workorder_received",
                                            obj=wo["wo_no"] or "UNPARSED",
                                            result="updated" if wo["changed"] else "received",
                                            detail={"path": wo["path"], "sha256": wo["sha256"]})
                except Exception as e:
                    print(f"[Guardian] 工单收件扫描异常: {type(e).__name__}: {e}")

            # 2c. 空闲心跳日志（10 分钟一行；消除"日志停更＝停摆"的误读）
            if now_mono - last_idle_log >= IDLE_HEARTBEAT_LOG_S:
                last_idle_log = now_mono
                print(f"[Guardian] 值守心跳: alive pid={os.getpid()} "
                      f"at {datetime.now().isoformat()}")

            # 3. 睡眠 (1 秒轮询粒度，达到 cron 级别精度)
            time.sleep(1)

        except KeyboardInterrupt:
            print("[Guardian] 键盘中断，退出")
            running = False
            break
        except Exception as e:
            print(f"[Guardian] 循环异常: {e}")
            time.sleep(5)

    # 停止 Hub 心跳线程
    if hb is not None:
        hb.stop()

    if lock is not None:
        lock.set_exit_reason("evicted" if lock.evicted else "shutdown")

    # 退出前写入本地状态快照（兜底诊断信息，非 Hub 心跳通道）
    _write_status_shm({
        "agent_id": "AKO_cluster_guardian_agent",
        "status": "stopped",
        "pid": os.getpid(),
        "timestamp": datetime.now().isoformat(),
    })
    print("[Guardian] 守护进程已退出")
    return exit_code


# ── 单实例锁接线（WO-006 / 白皮书 v1.0.0：§7 配置、§6.7 退出码、§8 降级上报）────


def _lock_config_path() -> Path:
    """instance_lock 配置载体：config/AKO_cluster_guardian_agent_config.yaml（§7）。"""
    return SOURCE_DIR / "config" / "AKO_cluster_guardian_agent_config.yaml"


def _escalate_registry_outage(payload: Dict[str, Any], *, dry_run: bool = False) -> None:
    """§8 registry 连续 24h 不可写 → 按既有告警通道（复用 netwatch 发件模块）上报。"""
    subject = "[AKO-Guardian] 单实例锁 registry 降级超 24h 未恢复"
    body = (
        "【AKO-Guardian 单实例锁告警】\n"
        f"时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} (本地)\n"
        "异常类型: registry 数据面连续不可写（锁事件改落 fallback 文件）\n"
        f"降级时长: {payload.get('outage_s')}s（第 {payload.get('escalation')} 次上报）\n"
        f"registry 目录: {payload.get('registry_dir')}\n"
        f"fallback 文件: {payload.get('fallback')}\n"
        "guardian处置动作: 锁仍由本实例持有，未退出；恢复后自动补写事件\n"
        "\n—— 本邮件由 AKO_cluster_guardian_agent 单实例锁自动发出（复用 netwatch 发件通道）"
    )
    try:
        from src.core.alert_dispatcher import NetwatchMailBridge, build_notifier_config
        from src.core.patrol import load_active_duty_config
        cfg = load_active_duty_config()
        notif = cfg.get("notification", {}) or {}
        netwatch_dir = Path(str(notif.get("netwatch_dir", "")))
        notifier_cls = NetwatchMailBridge(netwatch_dir).load()
        notifier = notifier_cls(build_notifier_config(
            cfg, netwatch_dir / str(notif.get("netwatch_config_json",
                                              "AKO_netwatch_agent_config.json"))))
        if dry_run:
            print("[Guardian] 演练模式：registry 降级上报未实发")
            return
        if not getattr(notifier, "email", "") or not getattr(notifier, "smtp_password", ""):
            print("[Guardian] WARNING: 告警通道未配置（收件人/SMTP_PASS 缺失），降级仅留痕")
            return
        ok = bool(notifier.send_email(subject, body))
        print(f"[Guardian] registry 降级上报: {'已发送' if ok else '发送失败'}")
    except Exception as e:   # 通道不可用不得影响值守（§8）
        print(f"[Guardian] WARNING: registry 降级上报通道不可用: {type(e).__name__}: {e}")


def _run_daemon_with_lock(parent_name: str, patrol_interval_seconds: int, dry_run: bool,
                          active_duty_config: str, force_takeover: bool, yes: bool) -> int:
    """§5 启动判定链：读 config → 原子创建锁 → （获锁）值守 / 未获锁按 §6.7 退出码退出。"""
    from src.core.instance_lock import EXIT_OK, InstanceLock, load_lock_config
    lock_cfg = load_lock_config(_lock_config_path(), repo_dir=SOURCE_DIR)
    lock = InstanceLock(lock_cfg, SOURCE_DIR,
                        escalate=lambda p: _escalate_registry_outage(p, dry_run=dry_run))
    lock.log_startup()                       # §7：启动日志必须打出所用实际值
    result = lock.acquire(force_takeover=force_takeover, yes=yes)
    if not result.ok:
        print(f"[Guardian] ERROR: 单实例锁未获得（exit={result.exit_code} reason={result.reason}）: "
              f"{result.message}", file=sys.stderr, flush=True)
        return result.exit_code
    lock.start_heartbeat()                   # §6.5：60s 心跳 renew
    try:
        return _daemon_run(parent_name=parent_name,
                           patrol_interval_seconds=patrol_interval_seconds,
                           dry_run=dry_run, active_duty_config=active_duty_config,
                           lock=lock)
    finally:
        # §6.10 双清（异常/正常/信号统一出口；atexit 为第三重保险）
        lock.release(reason=lock.exit_reason or "normal")
    return EXIT_OK


def daemon_loop(parent_name: str = "ako_hub", patrol_interval_seconds: int = 0,
                dry_run: bool = False, active_duty_config: str = "",
                force_takeover: bool = False, yes: bool = False) -> int:
    """daemon 入口（WO-006 §5）：先取单实例锁；未获锁按 §6.7 退出码返回（2/3/4）。"""
    return _run_daemon_with_lock(parent_name, patrol_interval_seconds, dry_run,
                                 active_duty_config, force_takeover, yes)


# ── 入口 ─────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="AKO_cluster_guardian_agent 守护进程")
    parser.add_argument("--mode", default="daemon",
                        choices=["daemon", "once", "patrol", "watcher-probe"],
                        help="运行模式: daemon (守护进程) / once (单次巡检) / "
                             "patrol (单次主动值守巡检) / watcher-probe (WO-Watcher 心跳探针单次)")
    parser.add_argument("--parent", default="ako_hub",
                        help="父进程名称")
    parser.add_argument("--action", default="inspect",
                        help="单次模式下的操作")
    parser.add_argument("--dry-run", action="store_true",
                        help="主动值守演练模式：不实发邮件")
    parser.add_argument("--patrol-interval-seconds", type=int, default=0,
                        help="覆盖巡检间隔（秒）；0=按配置定时（验收演练可临时调小）")
    parser.add_argument("--active-duty-config", default="",
                        help="主动值守配置路径（默认 config/guardian_active_duty.yaml）")
    parser.add_argument("--force-takeover", action="store_true",
                        help="单实例锁强接（§6.8）：单独使用只打印 incumbent dump 并 exit 4，须配 --yes")
    parser.add_argument("--yes", action="store_true",
                        help="配合 --force-takeover：显式确认执行强接（§6.8）")
    parser.add_argument("--check-lock", action="store_true",
                        help="单实例锁只读诊断（§6.7）：空闲/本进程持有 exit 0，被他人持有 exit 3")
    parser.add_argument("--json", action="store_true",
                        help="配合 --check-lock：以 JSON 输出预检结果")
    parser.add_argument("--watcher-probe-drill", action="store_true",
                        help="配合 --mode watcher-probe：只记录拉起命令，不执行 schtasks（演练用）")
    args = parser.parse_args()

    if args.check_lock:
        from src.core.instance_lock import check_lock, load_lock_config
        cfg = load_lock_config(_lock_config_path(), repo_dir=SOURCE_DIR)
        sys.exit(check_lock(config=cfg, repo_dir=SOURCE_DIR, as_json=args.json))

    if args.mode == "once":
        output_dir = SOURCE_DIR / "output"
        output_dir.mkdir(parents=True, exist_ok=True)
        result = run_full_inspection(output_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.mode == "patrol":
        from src.core.patrol import load_active_duty_config, run_patrol
        cfg = load_active_duty_config(Path(args.active_duty_config) if args.active_duty_config else None)
        result = run_patrol(SOURCE_DIR, cfg, dry_run=True if args.dry_run else None)
        if args.dry_run:
            # 演练只验证探活与告警口径，不生成病单（避免真实 LLM 费用与案件）
            recovery_stats = {"closed": 0, "skipped_dry_run": True}
            result["clinic_handoff"] = {"emitted": 0, "skipped_dry_run": True}
        else:
            recovery_stats = _close_recovered_cases(result)
            result["clinic_handoff"] = _emit_repair_requests(
                result, SOURCE_DIR / "output", cfg.get("clinic_handoff"))
        result["clinic_recovery"] = recovery_stats
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.mode == "watcher-probe":
        from src.core.patrol import load_active_duty_config
        from src.core.watcher_probe import WatcherProbe, recording_pull_runner
        cfg = load_active_duty_config(Path(args.active_duty_config) if args.active_duty_config else None)
        runner = recording_pull_runner if args.watcher_probe_drill else None
        probe = WatcherProbe(SOURCE_DIR, cfg, pull_runner=runner)
        result = probe.run_once()
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        sys.exit(daemon_loop(parent_name=args.parent,
                             patrol_interval_seconds=args.patrol_interval_seconds,
                             dry_run=args.dry_run,
                             active_duty_config=args.active_duty_config,
                             force_takeover=args.force_takeover,
                             yes=args.yes))


if __name__ == "__main__":
    main()
