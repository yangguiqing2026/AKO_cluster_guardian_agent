"""
AKO_cluster_guardian_agent — WO-Watcher 外挂心跳探针（WO-OPS-20261019-024）

依据: WO-OPS-20261019-024 v1.0.0 / k 2026-10-19 12:05 派单
  - 每分钟探测 `_wo/_flags/watcher_heartbeat.txt` 的新鲜度；
  - 判活阈值 ≥ 2 个心跳周期（watcher HEARTBEAT_MS 默认 5 min → 11 min），
    "每分钟探测"是探测频率，不是判死阈值；
  - 失效 → 先经 netwatch 复用通道告警 → 检查人工确认文件（存在且含当日日期）
    → 才执行 `schtasks /Run /TN "AKO-YueyueServer-WO-Watcher"`；
  - 同一连续失效周期最多拉起一次；心跳恢复即重置周期；
  - 24h 内拉起次数受 P0-5 口径上限约束（默认 3 次）；
  - 全部动作落 AuditLog 与 output/state/watcher_probe_state.json。

边界: 不修改 AKO-YueyueServer-WO-Watcher 任务定义、不建包装脚本、不改
      AKO_wo_watcher.mjs、不新建第二套 SMTP、不读写 secrets.env。

Author: AKO_studio
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .alert_dispatcher import AlertDispatcher
from .audit_log import AuditLog
from .health_probe import now_beijing

VERDICT_HEALTHY = "HEALTHY"
VERDICT_STALE = "STALE"
VERDICT_MISSING = "MISSING"
VERDICT_UNPARSEABLE = "UNPARSEABLE"

STATE_VERSION = 1
_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")

DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "interval_seconds": 60,
    "heartbeat_file": r"E:\AKOBUILD\AKO_law_vault\_wo\_flags\watcher_heartbeat.txt",
    # 分通道心跳（watcher claim 模式按通道写文件）：仅在配置显式给出 heartbeat_files
    # 时启用聚合（任一通道活即 HEALTHY）；未给出则回退单文件，保持既有测试与行为兼容。
    "max_age_minutes": 11,
    "approval_file": r"E:\AKOBUILD\AKO_law_vault\_wo\_flags\watcher_pull_approval.txt",
    "task_name": "AKO-YueyueServer-WO-Watcher",
    "pull_enabled": True,
    "require_alert_sent": True,
    "alert_retry_seconds": 300,
    "pull_timeout_seconds": 30,
    "max_pulls_per_24h": 3,
    "state_file": "output/state/watcher_probe_state.json",
}


def _beijing_now() -> datetime:
    """当前北京时间（UTC+8）。"""
    return now_beijing()


def parse_iso_datetime(text: str) -> Optional[datetime]:
    """解析 ISO8601 时刻；无时区按北京时间处理。失败返回 None。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_beijing_now().tzinfo)
    return dt


def read_heartbeat(heartbeat_file: Path) -> Tuple[Optional[datetime], str, str]:
    """读取心跳文件；返回 (时刻, 去空白原文, 错误标记)。

    错误标记: "" / "missing" / "unparseable" / "read_error: ..."
    """
    path = Path(heartbeat_file)
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except FileNotFoundError:
        return None, "", "missing"
    except OSError as exc:
        return None, "", f"read_error: {exc}"
    dt = parse_iso_datetime(raw)
    if dt is None:
        return None, raw, "unparseable"
    return dt, raw, ""


def evaluate_heartbeat(heartbeat_file: Path, max_age_minutes: float,
                       now: Optional[datetime] = None) -> Dict[str, Any]:
    """判定心跳新鲜度。

    返回 {verdict, age_minutes, last_heartbeat, detail, raw, heartbeat_file, threshold_minutes}
    """
    ref = now or _beijing_now()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=_beijing_now().tzinfo)
    dt, raw, error = read_heartbeat(heartbeat_file)
    if dt is None:
        verdict = VERDICT_MISSING if error == "missing" else VERDICT_UNPARSEABLE
        detail = ("心跳文件不存在" if error == "missing"
                  else f"心跳文件不可解析（{error or raw[:80]}）")
        return {
            "verdict": verdict,
            "age_minutes": None,
            "last_heartbeat": "",
            "detail": detail,
            "raw": raw,
            "heartbeat_file": str(heartbeat_file),
            "threshold_minutes": float(max_age_minutes),
        }
    age_minutes = (ref - dt).total_seconds() / 60.0
    if age_minutes > float(max_age_minutes):
        return {
            "verdict": VERDICT_STALE,
            "age_minutes": round(age_minutes, 2),
            "last_heartbeat": dt.isoformat(),
            "detail": (f"心跳停更 {age_minutes:.1f} 分钟（阈值 {max_age_minutes:g} 分钟；"
                       f"最后心跳 {dt.isoformat()}）"),
            "raw": raw,
            "heartbeat_file": str(heartbeat_file),
            "threshold_minutes": float(max_age_minutes),
        }
    return {
        "verdict": VERDICT_HEALTHY,
        "age_minutes": round(age_minutes, 2),
        "last_heartbeat": dt.isoformat(),
        "detail": f"心跳 {age_minutes:.1f} 分钟前（阈值 {max_age_minutes:g} 分钟）",
        "raw": raw,
        "heartbeat_file": str(heartbeat_file),
        "threshold_minutes": float(max_age_minutes),
    }


def approval_status(approval_file: Path, now: Optional[datetime] = None) -> Dict[str, Any]:
    """人工确认文件检查：存在且含当日日期（北京时间 YYYY-MM-DD）。"""
    ref = now or _beijing_now()
    today = ref.astimezone(_beijing_now().tzinfo).strftime("%Y-%m-%d")
    path = Path(approval_file)
    if not path.exists():
        return {"present": False, "today": today,
                "detail": "确认文件不存在"}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"present": False, "today": today,
                "detail": f"确认文件不可读: {exc}"}
    dates = _DATE_RE.findall(text)
    if today in dates:
        return {"present": True, "today": today,
                "detail": f"确认文件含当日日期 {today}"}
    return {"present": False, "today": today,
            "detail": f"确认文件不含当日日期 {today}（发现 {dates or '无日期'}）"}


def build_pull_command(task_name: str) -> List[str]:
    """构造拉起命令（等价 API 口径；不建包装脚本）。"""
    return ["schtasks", "/Run", "/TN", str(task_name)]


def default_pull_runner(command: List[str],
                        timeout_seconds: float = 30.0) -> Dict[str, Any]:
    """默认拉起执行器：直接调用 schtasks（guardian 运行时执行，shell=False）。"""
    started = time.monotonic()
    kwargs: Dict[str, Any] = {
        "shell": False,
        "capture_output": True,
        "text": True,
        "errors": "replace",
        "timeout": float(timeout_seconds),
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(command, **kwargs)
    except subprocess.TimeoutExpired:
        return {"ok": False, "returncode": None, "stdout": "", "stderr": "",
                "error": f"拉起命令超时（{timeout_seconds}s）",
                "duration_ms": int((time.monotonic() - started) * 1000)}
    except OSError as exc:
        return {"ok": False, "returncode": None, "stdout": "", "stderr": "",
                "error": f"拉起命令执行失败: {exc}",
                "duration_ms": int((time.monotonic() - started) * 1000)}
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": (proc.stdout or "").strip()[:2000],
        "stderr": (proc.stderr or "").strip()[:2000],
        "error": "" if proc.returncode == 0
                 else (proc.stderr or proc.stdout or "").strip()[:500],
        "duration_ms": int((time.monotonic() - started) * 1000),
    }


def recording_pull_runner(command: List[str],
                          timeout_seconds: float = 30.0) -> Dict[str, Any]:
    """演练用执行器：只记录命令，不执行 schtasks（cc 无权限、§8 禁代跑）。"""
    return {
        "ok": True,
        "returncode": None,
        "stdout": "DRILL_RECORD_ONLY: " + " ".join(command),
        "stderr": "",
        "error": "",
        "duration_ms": 0,
        "recorded_command": list(command),
        "executed": False,
    }


def _state_path(repo_dir: Path, raw: str) -> Path:
    """状态文件路径：相对路径按 guardian 仓库根解析。"""
    path = Path(str(raw))
    return path if path.is_absolute() else Path(repo_dir) / path


def _file_path(repo_dir: Path, raw: str) -> Path:
    """配置中的文件路径：相对路径按 guardian 仓库根解析。"""
    path = Path(str(raw))
    return path if path.is_absolute() else Path(repo_dir) / path


def _load_state(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(path: Path, state: Dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class WatcherProbe:
    """WO-Watcher 外挂心跳探针（先告警、后确认、再拉起）。"""

    def __init__(self, repo_dir: Path, config: Dict[str, Any], *,
                 audit: Optional[AuditLog] = None,
                 dispatcher: Optional[Any] = None,
                 clock: Callable[[], datetime] = _beijing_now,
                 pull_runner: Optional[Callable[[List[str], float], Dict[str, Any]]] = None,
                 dry_run: bool = False) -> None:
        self.repo_dir = Path(repo_dir)
        self.full_config = config or {}
        section = dict(DEFAULT_CONFIG)
        section.update(self.full_config.get("watcher_probe", {}) or {})
        self.config = section
        self.enabled = bool(section.get("enabled", True))
        self.interval_seconds = max(1, int(section.get("interval_seconds", 60)))
        self.heartbeat_file = _file_path(self.repo_dir, str(section.get("heartbeat_file", "")))
        explicit_files = section.get("heartbeat_files") or []
        self.heartbeat_files = (
            [_file_path(self.repo_dir, str(p)) for p in explicit_files] or [self.heartbeat_file]
        )
        self.approval_file = _file_path(self.repo_dir, str(section.get("approval_file", "")))
        self.max_age_minutes = float(section.get("max_age_minutes", 11))
        self.task_name = str(section.get("task_name", "AKO-YueyueServer-WO-Watcher"))
        self.pull_enabled = bool(section.get("pull_enabled", True))
        self.require_alert_sent = bool(section.get("require_alert_sent", True))
        self.alert_retry_seconds = max(1, int(section.get("alert_retry_seconds", 300)))
        self.pull_timeout_seconds = float(section.get("pull_timeout_seconds", 30))
        self.max_pulls_per_24h = max(1, int(section.get("max_pulls_per_24h", 3)))
        self.state_file = _state_path(self.repo_dir, str(
            section.get("state_file", "output/state/watcher_probe_state.json")))
        self._clock = clock
        self.dry_run = bool(dry_run)
        self.audit = audit or AuditLog(self.repo_dir / "output" / "audit", clock=clock)
        self.dispatcher = dispatcher if dispatcher is not None else AlertDispatcher(
            self.full_config, clock=clock)
        self._pull_runner = pull_runner or default_pull_runner

    # ── 主流程 ───────────────────────────────────────────

    def run_once(self) -> Dict[str, Any]:
        """执行一次探测；异常不得中断 guardian 主循环。"""
        try:
            return self._run_once()
        except Exception as exc:  # 探针故障只留痕，不抛出
            self._safe_audit("watcher_probe_error", obj="AKO_wo_watcher",
                             result="failed",
                             detail={"error": f"{type(exc).__name__}: {exc}"})
            return {"probe": "WO-Watcher-Heartbeat", "verdict": "ERROR",
                    "action": "error", "error": f"{type(exc).__name__}: {exc}"}

    def _evaluate_channels(self, now: datetime) -> Dict[str, Any]:
        """多通道心跳聚合：任一通道 HEALTHY 即整体 HEALTHY；全失效取最轻异常级别。

        级别序：STALE（有历史但停更）> MISSING/UNPARSEABLE/READ_ERROR（文件侧异常）。
        返回结构与 evaluate_heartbeat 保持同构，另附 channels 明细。
        """
        files = self.heartbeat_files or [self.heartbeat_file]
        per = [evaluate_heartbeat(f, self.max_age_minutes, now) for f in files]
        healthy = [e for e in per if e.get("verdict") == VERDICT_HEALTHY]
        channels = [{"file": str(e.get("heartbeat_file", "")),
                     "verdict": e.get("verdict"),
                     "age_minutes": e.get("age_minutes"),
                     "detail": e.get("detail")} for e in per]
        if healthy:
            worst_age = max((e.get("age_minutes") or 0.0) for e in healthy)
            return {
                "verdict": VERDICT_HEALTHY,
                "age_minutes": round(worst_age, 2),
                "last_heartbeat": healthy[-1].get("last_heartbeat", ""),
                "detail": (f"{len(healthy)}/{len(per)} 通道心跳健康"
                           f"（最旧 {worst_age:.1f} 分钟前；阈值 {self.max_age_minutes:g} 分钟）"),
                "raw": "",
                "heartbeat_file": "",
                "threshold_minutes": float(self.max_age_minutes),
                "channels": channels,
            }
        rank = {VERDICT_STALE: 0}
        per.sort(key=lambda e: rank.get(str(e.get("verdict")), 1))
        agg = dict(per[0])
        agg["channels"] = channels
        return agg

    def _run_once(self) -> Dict[str, Any]:
        now = self._clock()
        result: Dict[str, Any] = {
            "probe": "WO-Watcher-Heartbeat",
            "checked_at": now.isoformat(),
            "verdict": "",
            "action": "",
            "alert": None,
            "approval": None,
            "pull": None,
        }
        if not self.enabled:
            result["verdict"] = "DISABLED"
            result["action"] = "disabled"
            return result

        evaluation = self._evaluate_channels(now)
        verdict = str(evaluation.get("verdict", ""))
        result["verdict"] = verdict
        result["heartbeat"] = evaluation

        state = _load_state(self.state_file)
        state["version"] = STATE_VERSION
        state["last_check_at"] = now.isoformat()
        state["last_verdict"] = verdict

        # 1) 健康 / 恢复
        if verdict == VERDICT_HEALTHY:
            if state.get("episode_active"):
                started = parse_iso_datetime(str(state.get("episode_started_at", "")))
                duration = (now - started).total_seconds() if started else None
                self._safe_audit("watcher_probe_recover", obj="AKO_wo_watcher",
                                 result="recovered",
                                 detail={"episode_started_at": state.get("episode_started_at", ""),
                                         "recovered_at": now.isoformat(),
                                         "duration_seconds": duration,
                                         "pulled": bool(state.get("pulled"))})
                result["action"] = "recovered"
            else:
                result["action"] = "none"
            state.update({
                "episode_active": False,
                "recovered_at": now.isoformat(),
                "alert_sent": False,
                "pulled": False,
                "last_pull_result": {},
                "blocked_no_alert_logged": False,
                "blocked_circuit_logged": False,
            })
            state.pop("episode_started_at", None)
            self._safe_save(state)
            result["state_file"] = str(self.state_file)
            return result

        # 2) 失效：开启新周期（保留 24h pull_history）
        if not state.get("episode_active"):
            state.update({
                "episode_active": True,
                "episode_started_at": now.isoformat(),
                "alert_sent": False,
                "last_alert_attempt_at": "",
                "last_alert_mode": "",
                "pulled": False,
                "last_pull_result": {},
                "blocked_no_alert_logged": False,
                "blocked_circuit_logged": False,
                "last_approval_audit_at": "",
            })
            self._safe_audit("watcher_probe_failed", obj="AKO_wo_watcher",
                             result=verdict,
                             detail={"heartbeat_file": str(self.heartbeat_file),
                                     "age_minutes": evaluation.get("age_minutes"),
                                     "last_heartbeat": evaluation.get("last_heartbeat", ""),
                                     "threshold_minutes": self.max_age_minutes,
                                     "detail": evaluation.get("detail", "")})

        pulls_24h = self._pulls_last_24h(state, now)

        # 3) 先告警：每周期成功一次；通道失败按 alert_retry_seconds 重试
        if not state.get("alert_sent") and self._alert_due(state, now):
            alert = self._dispatch_alert(evaluation, pulls_24h)
            result["alert"] = alert
            state["last_alert_attempt_at"] = now.isoformat()
            state["last_alert_mode"] = str(alert.get("mode", ""))
            delivered = bool(alert.get("sent")) or str(alert.get("mode", "")) == "suppressed"
            if delivered:
                state["alert_sent"] = True
            self._safe_audit("watcher_probe_alert", obj="AKO_wo_watcher",
                             result=("sent" if alert.get("sent") else str(alert.get("mode", ""))),
                             detail={"subject": alert.get("subject", ""),
                                     "mode": alert.get("mode", ""),
                                     "error": alert.get("error", ""),
                                     "verdict": verdict,
                                     "pulls_last_24h": pulls_24h})
        elif state.get("alert_sent"):
            result["alert"] = {"sent": True, "mode": "already_sent", "error": ""}

        # 4) 人工确认文件
        approval = approval_status(self.approval_file, now)
        result["approval"] = approval
        if not approval.get("present"):
            result["action"] = "alert_only_awaiting_approval"
            self._audit_approval_wait(state, now, approval, verdict)
            self._safe_save(state)
            result["state_file"] = str(self.state_file)
            return result

        # 5) 先告警后执行：告警未送达不得拉起
        if self.require_alert_sent and not state.get("alert_sent"):
            result["action"] = "pull_blocked_alert_not_delivered"
            if not state.get("blocked_no_alert_logged"):
                state["blocked_no_alert_logged"] = True
                self._safe_audit("watcher_probe_pull_blocked", obj="AKO_wo_watcher",
                                 result="alert_not_delivered",
                                 detail={"approval": approval.get("detail", ""),
                                         "last_alert_mode": state.get("last_alert_mode", "")})
            self._safe_save(state)
            result["state_file"] = str(self.state_file)
            return result

        # 6) 同一失效周期只拉起一次
        if state.get("pulled"):
            result["action"] = "already_pulled"
            self._safe_save(state)
            result["state_file"] = str(self.state_file)
            return result

        # 7) P0-5 口径：24h 拉起上限
        if pulls_24h >= self.max_pulls_per_24h:
            result["action"] = "pull_blocked_circuit_breaker"
            if not state.get("blocked_circuit_logged"):
                state["blocked_circuit_logged"] = True
                self._safe_audit("watcher_probe_pull_blocked", obj="AKO_wo_watcher",
                                 result="circuit_breaker",
                                 detail={"pulls_last_24h": pulls_24h,
                                         "max_pulls_per_24h": self.max_pulls_per_24h})
            self._safe_save(state)
            result["state_file"] = str(self.state_file)
            return result

        if not self.pull_enabled:
            result["action"] = "pull_disabled"
            self._safe_save(state)
            result["state_file"] = str(self.state_file)
            return result

        # 8) 执行拉起（告警之后）
        command = build_pull_command(self.task_name)
        pull = self._pull_runner(command, self.pull_timeout_seconds)
        state["pulled"] = True
        state["last_pull_at"] = now.isoformat()
        state["last_pull_result"] = pull
        history = [s for s in state.get("pull_history", [])
                   if self._timestamp_in_window(s, now)]
        history.append(now.isoformat())
        state["pull_history"] = history
        self._safe_audit("watcher_probe_pull", obj="AKO_wo_watcher",
                         result=("ok" if pull.get("ok") else "failed"),
                         duration_ms=int(pull.get("duration_ms", 0)),
                         detail={"command": command,
                                 "returncode": pull.get("returncode"),
                                 "stdout": pull.get("stdout", ""),
                                 "stderr": pull.get("stderr", ""),
                                 "error": pull.get("error", ""),
                                 "executed": pull.get("executed", True),
                                 "approval": approval.get("detail", "")})
        self._safe_save(state)
        result["pull"] = pull
        result["action"] = "pulled" if pull.get("ok") else "pull_failed"
        result["state_file"] = str(self.state_file)
        return result

    # ── 内部工具 ─────────────────────────────────────────

    def _dispatch_alert(self, evaluation: Dict[str, Any], pulls_24h: int) -> Dict[str, Any]:
        """先告警：经既有 netwatch 通道派发。"""
        payload = dict(evaluation)
        payload["pulls_last_24h"] = pulls_24h
        payload["max_pulls_per_24h"] = self.max_pulls_per_24h
        try:
            return self.dispatcher.dispatch_watcher_probe(payload, dry_run=self.dry_run)
        except Exception as exc:
            return {"sent": False, "mode": "exception",
                    "error": f"{type(exc).__name__}: {exc}"}

    def _alert_due(self, state: Dict[str, Any], now: datetime) -> bool:
        last = parse_iso_datetime(str(state.get("last_alert_attempt_at", "")))
        if last is None:
            return True
        return (now - last).total_seconds() >= self.alert_retry_seconds

    def _audit_approval_wait(self, state: Dict[str, Any], now: datetime,
                             approval: Dict[str, Any], verdict: str) -> None:
        last = parse_iso_datetime(str(state.get("last_approval_audit_at", "")))
        if last is not None and (now - last).total_seconds() < 600:
            return
        state["last_approval_audit_at"] = now.isoformat()
        self._safe_audit("watcher_probe_awaiting_approval", obj="AKO_wo_watcher",
                         result="waiting",
                         detail={"approval_file": str(self.approval_file),
                                 "approval": approval.get("detail", ""),
                                 "verdict": verdict,
                                 "alert_sent": bool(state.get("alert_sent"))})

    def _pulls_last_24h(self, state: Dict[str, Any], now: datetime) -> int:
        return sum(1 for stamp in state.get("pull_history", [])
                   if self._timestamp_in_window(stamp, now))

    @staticmethod
    def _timestamp_in_window(stamp: Any, now: datetime) -> bool:
        dt = parse_iso_datetime(str(stamp))
        if dt is None:
            return False
        return dt >= now - timedelta(hours=24)

    def _safe_audit(self, action: str, obj: str = "", result: str = "",
                    duration_ms: int = 0,
                    detail: Optional[Dict[str, Any]] = None) -> None:
        try:
            self.audit.record(action, obj=obj, result=result,
                              duration_ms=duration_ms, detail=detail)
        except Exception:
            pass

    def _safe_save(self, state: Dict[str, Any]) -> None:
        try:
            _save_state(self.state_file, state)
        except Exception:
            pass
