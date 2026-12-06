"""
AKO_cluster_guardian_agent — 健康判定引擎（主动值守 v1.0.0）

依据: WO-HAI-20261005-001 v1.0.2（运维层自动化第一阶段）
协议: 代理探活（proxy probing）——guardian 代查 进程 / 端口 / HTTP / 日志新鲜度 / registry 心跳，
      存量 Agent 本期无需改造（不强求逐个接入健康接口）。
判定: process/port/http 任一 fail → DOWN；log/heartbeat fail → DEGRADED；
      全部 skipped → UNKNOWN；其余 → HEALTHY。

Author: AKO_studio
"""
from __future__ import annotations

import json
import socket
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:  # psutil 在 requirements.txt 已声明；缺失时进程探活降级为 skipped
    import psutil  # type: ignore
except ImportError:  # pragma: no cover
    psutil = None  # type: ignore

BEIJING_TZ = timezone(timedelta(hours=8))

VERDICT_HEALTHY = "HEALTHY"
VERDICT_DEGRADED = "DEGRADED"
VERDICT_DOWN = "DOWN"
VERDICT_UNKNOWN = "UNKNOWN"

STATUS_PASS = "pass"
STATUS_FAIL = "fail"
STATUS_SKIPPED = "skipped"

# 探活类型 → 判定权重：任一 fail 即 DOWN 的强证据类型
_STRONG_CHECK_TYPES = ("process", "port", "http")


def now_beijing() -> datetime:
    """返回当前北京时间（UTC+8）。"""
    return datetime.now(BEIJING_TZ)


def resolve_agent_dir(agents_root: Path, agent_id: str) -> Path:
    """解析 Agent 目录。

    注册名可能与目录名不一致（如 AKO_review_runner_agent → AKO_review_runner），
    依次尝试: 原名 / 去 _agent 后缀 / 加 _agent 后缀。
    """
    root = Path(agents_root)
    exact = root / agent_id
    if exact.is_dir():
        return exact
    if agent_id.endswith("_agent"):
        stripped = root / agent_id[: -len("_agent")]
        if stripped.is_dir():
            return stripped
    with_suffix = root / f"{agent_id}_agent"
    if with_suffix.is_dir():
        return with_suffix
    return exact


# ── 数据结构 ─────────────────────────────────────────────────────────

@dataclass
class CheckSpec:
    """单个探活项规格（由 YAML 配置构建）。"""

    type: str
    match: str = ""
    port: int = 0
    host: str = "127.0.0.1"
    url: str = ""
    max_age_hours: float = 24.0
    max_age_minutes: float = 120.0
    timeout_seconds: float = 5.0

    @classmethod
    def from_dict(cls, d: Dict[str, Any], default_timeout: float = 5.0) -> "CheckSpec":
        return cls(
            type=str(d.get("type", "")),
            match=str(d.get("match", "")),
            port=int(d.get("port", 0)),
            host=str(d.get("host", "127.0.0.1")),
            url=str(d.get("url", "")),
            max_age_hours=float(d.get("max_age_hours", 24.0)),
            max_age_minutes=float(d.get("max_age_minutes", 120.0)),
            timeout_seconds=float(d.get("timeout_seconds", default_timeout)),
        )


@dataclass
class CheckOutcome:
    """单个探活项结果。"""

    check_type: str
    status: str
    detail: str

    def to_dict(self) -> Dict[str, Any]:
        return {"check": self.check_type, "status": self.status, "detail": self.detail}


@dataclass
class AgentHealth:
    """单个 Agent 的健康判定结果。"""

    agent_id: str
    verdict: str
    checks: List[CheckOutcome] = field(default_factory=list)
    checked_at: str = ""
    registry_status: str = ""
    quality_tier: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "verdict": self.verdict,
            "checked_at": self.checked_at,
            "registry_status": self.registry_status,
            "quality_tier": self.quality_tier,
            "checks": [c.to_dict() for c in self.checks],
        }

    def failed_checks(self) -> List[CheckOutcome]:
        return [c for c in self.checks if c.status == STATUS_FAIL]


# ── 单项探活原语 ─────────────────────────────────────────────────────

def check_process(pattern: str) -> Tuple[str, str]:
    """进程探活：cmdline 或工作目录中包含 pattern（大小写不敏感）。

    返回 (status, detail)。psutil 不可用时返回 skipped。
    """
    if not pattern:
        return STATUS_SKIPPED, "未配置匹配模式"
    if psutil is None:  # pragma: no cover
        return STATUS_SKIPPED, "psutil 不可用"
    pat = pattern.lower()
    hits: List[int] = []
    denied = 0
    for proc in psutil.process_iter(["pid", "cmdline"]):  # type: ignore[union-attr]
        try:
            cmdline = " ".join(proc.info.get("cmdline") or [])
            combined = cmdline
            try:
                combined = cmdline + " " + (proc.cwd() or "")
            except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):  # type: ignore[union-attr]
                denied += 1
            if pat in combined.lower():
                hits.append(proc.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied):  # type: ignore[union-attr]
            continue
    if hits:
        return STATUS_PASS, f"命中进程 pid={hits}"
    # 2026-12-06 修正：cwd 读取失败时已用 cmdline 兜底（见上方 combined）。
    # 旧文案"（N 个进程工作目录不可读）"把"探测受限"写成"进程不存在"，
    # 误导运维判 DOWN。判定语义保持不变（FAIL 仍 FAIL，避免漏报真下线），
    # 仅中性化 detail，明确 cmdline 已兜底、受限仅作提示待人工核实。
    detail = "cmdline 兜底匹配未命中进程"
    if denied:
        detail += f"（探测受限：{denied} 个进程 cwd 不可读；已按 cmdline 判定，建议人工核实）"
    return STATUS_FAIL, detail


def check_port(port: int, host: str = "127.0.0.1", timeout_seconds: float = 5.0) -> Tuple[str, str]:
    """端口探活：TCP 连接成功即通过。"""
    if not port:
        return STATUS_SKIPPED, "未配置端口"
    try:
        with socket.create_connection((host, port), timeout=timeout_seconds):
            return STATUS_PASS, f"{host}:{port} 可连接"
    except OSError as e:
        return STATUS_FAIL, f"{host}:{port} 不可连接（{e}）"


def check_http(url: str, timeout_seconds: float = 5.0) -> Tuple[str, str]:
    """HTTP 探活：2xx/3xx 视为通过。"""
    if not url:
        return STATUS_SKIPPED, "未配置 URL"
    try:
        with urllib.request.urlopen(url, timeout=timeout_seconds) as resp:  # noqa: S310 (内网探活)
            code = int(resp.getcode() or 0)
            if 200 <= code < 400:
                return STATUS_PASS, f"HTTP {code}"
            return STATUS_FAIL, f"HTTP {code}"
    except Exception as e:  # URLError / socket.timeout / HTTPError ...
        return STATUS_FAIL, f"请求失败（{e}）"


# 占位文件：建库时落盘、永不更新，不得计入日志新鲜度判定。
# 2026-12-06 修正：批次 patrol_20261206_090000_a3be 将 .gitkeep（mtime 2026-07-30）
# 当作"最新日志"，算出 3084.8h 停更 → 误判 image_analyzer DOWN。
_LOG_PLACEHOLDER_NAMES = frozenset({".gitkeep", ".gitempty", ".keep", "readme", "readme.md"})


def _is_placeholder_log(path: Path) -> bool:
    """是否占位文件（按文件名判定，大小写不敏感）。"""
    return path.name.lower() in _LOG_PLACEHOLDER_NAMES or path.name.startswith(".")


def check_log_freshness(agent_dir: Optional[Path], max_age_hours: float,
                        now: Optional[datetime] = None) -> Tuple[str, str]:
    """日志新鲜度：logs/ 目录最新**实际日志**在 max_age_hours 内有更新。

    2026-12-06 修正：
      - 排除 .gitkeep 等占位/隐藏文件（占位文件永不更新，计入必然误报"停更"）。
      - 目录为空或只剩占位文件 → skipped（该 Agent 可能将日志写在他处/按需拉起，
        证据不足不判 fail），避免"logs 目录为空"被当作 DEGRADED/DOWN 证据。
      - 仅当存在真实日志文件且确实超阈值 → fail。
    """
    if agent_dir is None:
        return STATUS_SKIPPED, "未提供 Agent 目录"
    logs_dir = Path(agent_dir) / "logs"
    if not logs_dir.is_dir():
        return STATUS_SKIPPED, "无 logs 目录"
    newest_mtime = 0.0
    newest_name = ""
    for f in logs_dir.rglob("*"):
        try:
            if f.is_file() and not _is_placeholder_log(f):
                mt = f.stat().st_mtime
                if mt > newest_mtime:
                    newest_mtime, newest_name = mt, f.name
        except OSError:
            continue
    if not newest_mtime:
        return STATUS_SKIPPED, "logs 目录为空或仅占位文件（不计入新鲜度判定）"
    ref = now or now_beijing()
    age_hours = (ref.timestamp() - newest_mtime) / 3600.0
    if age_hours <= max_age_hours:
        return STATUS_PASS, f"{newest_name} 更新于 {age_hours:.1f}h 前"
    return STATUS_FAIL, f"最新日志 {newest_name} 已停更 {age_hours:.1f}h（阈值 {max_age_hours}h）"


def check_heartbeat(agent_record: Dict[str, Any], max_age_minutes: float = 120.0,
                    now: Optional[datetime] = None) -> Tuple[str, str]:
    """registry 心跳：health.last_heartbeat 在 max_age_minutes 内。字段缺失 → skipped。"""
    health = agent_record.get("health", {})
    last = health.get("last_heartbeat", "") if isinstance(health, dict) else ""
    if not last:
        return STATUS_SKIPPED, "registry 无心跳字段"
    try:
        dt = datetime.fromisoformat(str(last))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BEIJING_TZ)
    except (ValueError, TypeError):
        return STATUS_SKIPPED, f"心跳字段不可解析（{last}）"
    ref = now or now_beijing()
    age_min = (ref - dt).total_seconds() / 60.0
    if age_min <= max_age_minutes:
        return STATUS_PASS, f"心跳 {age_min:.0f} 分钟内"
    return STATUS_FAIL, f"心跳已停 {age_min:.0f} 分钟（阈值 {max_age_minutes}）"


# ── 调度原语 ─────────────────────────────────────────────────────────

def default_checkers() -> Dict[str, Callable[[CheckSpec, Dict[str, Any]], Tuple[str, str]]]:
    """默认探活执行器表（单元测试可注入替身）。"""
    return {
        "process": lambda spec, ctx: check_process(spec.match or ctx.get("dir_name", "") or ctx.get("agent_id", "")),
        "port": lambda spec, ctx: check_port(spec.port, spec.host, spec.timeout_seconds),
        "http": lambda spec, ctx: check_http(spec.url, spec.timeout_seconds),
        "log": lambda spec, ctx: check_log_freshness(ctx.get("agent_dir"), spec.max_age_hours, ctx.get("now")),
        "heartbeat": lambda spec, ctx: check_heartbeat(ctx.get("agent_record", {}), spec.max_age_minutes, ctx.get("now")),
    }


def decide_verdict(outcomes: List[CheckOutcome]) -> str:
    """由探活结果推导总判定。

    2026-10-22：跨会话进程可能因 ACL 读不到 cmdline 而误判 process:fail；
    若端口/HTTP 已通过，说明服务实际在线，降为 DEGRADED 而非 DOWN。
    """
    fails = [c for c in outcomes if c.status == STATUS_FAIL]
    passes = [c for c in outcomes if c.status == STATUS_PASS]
    if any(c.check_type in _STRONG_CHECK_TYPES for c in fails):
        service_fail = [c for c in fails if c.check_type in ("port", "http")]
        if service_fail:
            return VERDICT_DOWN
        if any(c.check_type in ("port", "http") for c in passes):
            return VERDICT_DEGRADED
        return VERDICT_DOWN
    if fails:
        return VERDICT_DEGRADED
    if not outcomes or all(c.status == STATUS_SKIPPED for c in outcomes):
        return VERDICT_UNKNOWN
    return VERDICT_HEALTHY


def probe_agent(agent: Dict[str, Any], spec_checks: List[Dict[str, Any]], agents_root: Path,
                checkers: Optional[Dict[str, Callable[[CheckSpec, Dict[str, Any]], Tuple[str, str]]]] = None,
                now: Optional[datetime] = None, default_timeout: float = 5.0) -> AgentHealth:
    """对单个 Agent 执行全部探活项并给出判定。"""
    checkers = checkers or default_checkers()
    ref = now or now_beijing()
    agent_id = str(agent.get("agent_id", "unknown"))
    agent_dir = resolve_agent_dir(agents_root, agent_id)
    ctx: Dict[str, Any] = {
        "agent_id": agent_id,
        "agent_dir": agent_dir,
        "dir_name": agent_dir.name,
        "agent_record": agent,
        "now": ref,
    }
    outcomes: List[CheckOutcome] = []
    for raw in spec_checks:
        spec = CheckSpec.from_dict(raw, default_timeout)
        checker = checkers.get(spec.type)
        if checker is None:
            outcomes.append(CheckOutcome(spec.type, STATUS_SKIPPED, "未知探活类型"))
            continue
        status, detail = checker(spec, ctx)
        outcomes.append(CheckOutcome(spec.type, status, detail))
    return AgentHealth(
        agent_id=agent_id,
        verdict=decide_verdict(outcomes),
        checks=outcomes,
        checked_at=ref.isoformat(),
        registry_status=str(agent.get("status", "")),
        quality_tier=str(agent.get("quality_tier", "")),
    )


# ── 名册与全量探活 ───────────────────────────────────────────────────

def load_roster(registry_dir: Path, config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """从 registry（只读）+ 配置附加目标构建探活名册。"""
    agents: List[Dict[str, Any]] = []
    probes_cfg = config.get("probes", {}) or {}
    include_statuses = probes_cfg.get("include_statuses")
    exclude_lifecycle = set(probes_cfg.get("exclude_lifecycle_states", []) or [])
    # 2026-12-06 修正：health.status=quarantine 的 Agent 由 Clinic 主动隔离，
    # 并非意外下线。生产巡检名册应排除，避免误报 DOWN。
    # 可用 probes.exclude_health_statuses 覆盖/扩展默认排除项。
    exclude_health = set(probes_cfg.get("exclude_health_statuses", ["quarantine"]) or [])
    if registry_dir.is_dir():
        for agent_file in sorted(registry_dir.glob("*.json")):
            if agent_file.name.startswith("."):
                continue
            try:
                content = agent_file.read_text(encoding="utf-8-sig")  # 兼容 PowerShell BOM
                data = json.loads(content)
                if isinstance(data, dict) and data.get("agent_id"):
                    if include_statuses is not None and data.get("status") not in include_statuses:
                        continue
                    if data.get("lifecycle_state") in exclude_lifecycle:
                        continue
                    health = data.get("health", {})
                    health_status = str(health.get("status", "")) if isinstance(health, dict) else ""
                    if health_status and health_status in exclude_health:
                        continue
                    agents.append(data)
            except (json.JSONDecodeError, IOError):
                continue
    seen = {a.get("agent_id") for a in agents}
    if probes_cfg.get("include_extra_agents", True):
        extra = probes_cfg.get("extra_agents", {}) or {}
        for agent_id, meta in extra.items():
            if agent_id in seen:
                continue
            agents.append({
                "agent_id": agent_id,
                "status": str(meta.get("registry_status", "sandbox")),
                "quality_tier": str(meta.get("quality_tier", "sandbox")),
            })
    return agents


def spec_for_agent(agent_id: str, config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """取某 Agent 的探活项（逐名配置优先，否则 defaults）。"""
    probes_cfg = config.get("probes", {})
    per_agent = probes_cfg.get("agents", {}) or {}
    entry = per_agent.get(agent_id)
    if entry and entry.get("checks"):
        return list(entry["checks"])
    extra = probes_cfg.get("extra_agents", {}) or {}
    extra_entry = extra.get(agent_id)
    if extra_entry and extra_entry.get("checks"):
        return list(extra_entry["checks"])
    return list((probes_cfg.get("defaults", {}) or {}).get("checks", []))


def probe_fleet(roster: List[Dict[str, Any]], config: Dict[str, Any], agents_root: Path,
                checkers: Optional[Dict[str, Callable]] = None,
                now: Optional[datetime] = None) -> List[AgentHealth]:
    """对全体名册执行探活，返回逐 Agent 判定。"""
    ref = now or now_beijing()
    default_timeout = float(config.get("patrol", {}).get("probe_timeout_seconds", 5))
    results: List[AgentHealth] = []
    for agent in roster:
        agent_id = str(agent.get("agent_id", "unknown"))
        results.append(probe_agent(
            agent, spec_for_agent(agent_id, config), agents_root,
            checkers=checkers, now=ref, default_timeout=default_timeout,
        ))
    return results
