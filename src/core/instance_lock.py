"""
AKO_cluster_guardian_agent — 单实例锁（WO-006）

依据: AKO_guardian_single_instance_lock_whitepaper_v1.0.0.md（WO-006 唯一开发依据）
  §5    仲裁手段唯一：原子排他创建（实现取 os.link 的 EEXIST 语义，等效原子排他，
        不引入 flock/msvcrt 第二套文件锁；不支持硬链接的 FS 降级 O_CREAT|O_EXCL + 整包写入）；
        同进程多线程并发进入启动序列由进程内 threading.Lock 串行化
  §6.1  锁路径映射：Windows=<repo>\\output\\state\\guardian.lock / POSIX=/run/ako/guardian.lock /
        POSIX 无写权限自动降级 ~/.ako/guardian.lock（启动日志注明）
  §6.2  锁文件 JSON 契约 pid/start_time/version/host/mono_ts/wall_ts；
        写入方式：先写 <lock>.tmp.<pid> 再**原子发布**（禁止直接写目标文件、禁止读到半截 JSON）
        实现说明：发布用 os.link（原子且内容整包可见）；白皮书写"原子重命名"，
        因 rename 会"复活"被并发接管者删除的路径 → 双持有，故改链接发布（差异已上报 WO-006 回执 D1）
  §6.3  registry 实例记录 registry_db/instances/AKO_cluster_guardian.json（guardian 直写，不走桥）
  §6.4  事件流 registry_db/events/guardian_lock.jsonl（四类事件，append-only）
  §6.5  心跳周期 60s / TTL 900s；新鲜度判定全走单调时钟（wall 字段仅展示）
  §6.6  进程探活：POSIX os.kill(pid,0) / Windows OpenProcess+GetExitCodeProcess；
        另以进程创建时间做 PID 复用防护，取不到则以 TTL 为最终兜底
  §6.7  退出码 0=正常 / 2=锁获取失败(非撞锁) / 3=撞锁 / 4=拒接管
  §6.8  强接协议：--force-takeover 单用只打印 incumbent dump 并 exit 4，须 --force-takeover --yes
  §6.9  旧格式迁移：解析失败/缺必备字段 → 复制 guardian.lock.bak-<YYYYMMDD-HHmmss> → 接管(orphan_legacy)
  §6.10 双清顺序：实例记录 status=stopping → 删锁 → 删实例记录 → 写 lock_released 事件
  §7    配置契约 instance_lock.{enabled,lock_path,heartbeat_interval_s,ttl_s,
        force_takeover_requires_yes}；读不到按默认值运行，启动日志必须打出实际值
  §8    异常与 Fallback：锁目录不可写 exit 2；registry 写失败改落
        output/state/guardian_lock.fallback.jsonl，每 60s 重试回写，恢复后补写并记事件，
        连续 24h 未恢复按既有告警通道上报

Author: AKO_studio
"""
from __future__ import annotations

import atexit
import errno
import json
import os
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:  # 读配置与 agent card（缺失时配置回退默认值）
    import yaml
except ImportError:  # pragma: no cover - 依赖缺失
    yaml = None  # type: ignore

# 配置/YAML 解析异常集合（PyYAML 的 ParserError 继承自 YAMLError 而非 ValueError）
_CONFIG_ERRORS: Tuple[type, ...] = ((OSError, UnicodeDecodeError, ValueError, yaml.YAMLError)
                                    if yaml is not None
                                    else (OSError, UnicodeDecodeError, ValueError))

LOCK_SCHEMA = "ako.cluster_guardian.instance_lock/v1"
LEGACY_SCHEMA = "legacy-plain-pid/v0"
# §6.2/§6.9 必备字段：缺任一即判旧格式孤儿
REQUIRED_LOCK_FIELDS: Tuple[str, ...] = ("pid", "start_time", "version", "host")

LOCK_BASENAME = "guardian.lock"
INSTANCE_RECORD_BASENAME = "AKO_cluster_guardian.json"
EVENTS_BASENAME = "guardian_lock.jsonl"
FALLBACK_BASENAME = "guardian_lock.fallback.jsonl"

DEFAULT_LOCK_RELATIVE = Path("output") / "state" / LOCK_BASENAME
POSIX_LOCK_PATH = Path("/run/ako") / LOCK_BASENAME
POSIX_FALLBACK_PATH = Path.home() / ".ako" / LOCK_BASENAME
DEFAULT_REGISTRY_RELATIVE = Path("..") / "AKO_registry_agent" / "registry_db"

DEFAULT_HEARTBEAT_S = 60     # §6.5
DEFAULT_TTL_S = 900          # §6.5
DEFAULT_VERSION = "1.1.0"    # AKO_agent_card.yaml 缺 version 时的兜底

# §6.7 退出码契约
EXIT_OK = 0
EXIT_LOCK_FAILURE = 2
EXIT_COLLISION = 3
EXIT_REFUSED = 4

# §6.4 四类事件
EVENT_LOCK_ACQUIRED = "lock_acquired"
EVENT_LOCK_COLLISION = "lock_collision"
EVENT_TAKEOVER = "takeover"
EVENT_LOCK_RELEASED = "lock_released"
LOCK_EVENTS: Tuple[str, ...] = (EVENT_LOCK_ACQUIRED, EVENT_LOCK_COLLISION,
                                EVENT_TAKEOVER, EVENT_LOCK_RELEASED)
# §8 运维事件（非锁四类，用于心跳重启 / registry 降级恢复留痕）
EVENT_HEARTBEAT_RESTART = "heartbeat_restart"
EVENT_REGISTRY_FALLBACK = "registry_fallback"
EVENT_REGISTRY_RECOVERED = "registry_recovered"
EVENT_REGISTRY_OUTAGE = "registry_outage"
EVENT_LOCK_EVICTED = "lock_evicted"          # 锁被他人接管（本进程让位，§3 单实例强保证兜底）
TAKEOVER_REASONS: Tuple[str, ...] = ("ttl_expired", "force", "orphan_legacy")

_BEIJING_TZ = timezone(timedelta(hours=8))   # 与 health_probe 同口径（AKO 统一北京时间）
_PID_REUSE_TOLERANCE_S = 5.0                 # §6.6 创建时间比对容差
_OUTAGE_ESCALATE_S = 24 * 3600               # §8 连续 24h 未恢复 → 既有告警通道
_PROCESS_GUARD = threading.Lock()            # §5 同进程多线程串行化（进程内兜底）

# 硬链接不支持的平台/文件系统错误码（命中则走 O_EXCL+整包写入降级路径）
_LINK_UNSUPPORTED_ERRNOS: Tuple[int, ...] = tuple(
    getattr(errno, name) for name in ("EPERM", "EACCES", "EXDEV", "ENOSYS", "ENOTSUP",
                                      "EOPNOTSUPP")
    if hasattr(errno, name))


# ── 时间 / 主机 / 版本 ──────────────────────────────────────────────────

def now_iso(ts: Optional[float] = None) -> str:
    """wall clock → ISO8601（UTC+8，秒级），如 2026-10-15T11:30:00+08:00。"""
    moment = datetime.fromtimestamp(ts if ts is not None else time.time(), _BEIJING_TZ)
    return moment.isoformat(timespec="seconds")


def parse_iso(text: Optional[str]) -> Optional[float]:
    """ISO8601 → epoch 秒；无时区按 UTC+8 解释；不可解析返回 None。"""
    if not text or not isinstance(text, str):
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_BEIJING_TZ)
    return moment.timestamp()


def local_host() -> str:
    """主机名（锁字段 host / 事件字段 host）。"""
    try:
        return socket.gethostname()
    except OSError:  # pragma: no cover - 主机名不可得（极端环境）
        return "unknown-host"


def guardian_version(card_path: Optional[Path] = None,
                     default: str = DEFAULT_VERSION) -> str:
    """guardian 版本（AKO_agent_card.yaml 的 version，去 v 前缀）；取不到用 default。"""
    repo = Path(__file__).resolve().parent.parent.parent
    path = Path(card_path) if card_path else repo / "AKO_agent_card.yaml"
    if yaml is None:  # pragma: no cover - 依赖缺失
        return default
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except _CONFIG_ERRORS:
        return default
    if not isinstance(raw, dict):
        return default
    value = str(raw.get("version", "") or "").strip()
    if not value:
        return default
    return value[1:] if value.lower().startswith("v") else value


# ── §7 配置契约 ────────────────────────────────────────────────────────

@dataclass(frozen=True)
class LockConfig:
    """instance_lock 配置（§7）。缺失/非法一律回退本表默认值，不阻断启动。"""

    enabled: bool = True
    lock_path: str = "auto"
    heartbeat_interval_s: int = DEFAULT_HEARTBEAT_S
    ttl_s: int = DEFAULT_TTL_S
    force_takeover_requires_yes: bool = True
    registry_dir: str = "auto"
    fallback_retry_s: int = DEFAULT_HEARTBEAT_S   # §8 降级回写重试周期
    source: str = "default"                       # 来源说明（启动日志打实际值）

    @property
    def ttl_seconds(self) -> float:
        return float(max(1, int(self.ttl_s)))

    @property
    def heartbeat_seconds(self) -> float:
        return float(max(1, int(self.heartbeat_interval_s)))


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _replace(cfg: LockConfig, **changes: Any) -> LockConfig:
    """frozen dataclass 局部替换。"""
    data = {name: getattr(cfg, name) for name in cfg.__dataclass_fields__}
    data.update(changes)
    return LockConfig(**data)


def load_lock_config(config_path: Optional[Path] = None, *,
                     env: Optional[Dict[str, str]] = None,
                     repo_dir: Optional[Path] = None) -> LockConfig:
    """读取 instance_lock 配置（§7）。

    优先级：环境变量（灰度/测试隔离）> YAML 的 instance_lock 段 > 默认值。
    配置不存在 / 段缺失 / 值非法 → 回退默认值，绝不阻断启动（§7）。
    """
    env_map = dict(os.environ if env is None else env)
    repo = Path(repo_dir) if repo_dir else Path(__file__).resolve().parent.parent.parent
    path = Path(config_path) if config_path else repo / "config" / "AKO_cluster_guardian_agent_config.yaml"

    raw: Dict[str, Any] = {}
    source = "default(yaml 缺失)"
    if yaml is not None:
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            section = loaded.get("instance_lock", {}) if isinstance(loaded, dict) else {}
            if isinstance(section, dict):
                raw = dict(section)
            source = str(path) if raw else f"default(无 instance_lock 段: {path})"
        except FileNotFoundError:
            source = "default(配置缺失)"
        except _CONFIG_ERRORS:
            source = f"default(配置读取失败: {path})"

    cfg = LockConfig(
        enabled=_as_bool(raw.get("enabled"), True),
        lock_path=str(raw.get("lock_path", "auto") or "auto"),
        heartbeat_interval_s=_as_int(raw.get("heartbeat_interval_s"), DEFAULT_HEARTBEAT_S),
        ttl_s=_as_int(raw.get("ttl_s"), DEFAULT_TTL_S),
        force_takeover_requires_yes=_as_bool(raw.get("force_takeover_requires_yes"), True),
        registry_dir=str(raw.get("registry_dir", "auto") or "auto"),
        fallback_retry_s=_as_int(raw.get("fallback_retry_s"), DEFAULT_HEARTBEAT_S),
        source=source,
    )
    # 环境变量（灰度/测试隔离；生产未设置时零影响）
    env_lock = (env_map.get("AKO_GUARDIAN_LOCK_PATH") or "").strip()
    if env_lock:
        cfg = _replace(cfg, lock_path=env_lock,
                       source=f"{cfg.source} + env:AKO_GUARDIAN_LOCK_PATH")
    env_reg = (env_map.get("AKO_GUARDIAN_REGISTRY_DIR") or "").strip()
    if env_reg:
        cfg = _replace(cfg, registry_dir=env_reg,
                       source=f"{cfg.source} + env:AKO_GUARDIAN_REGISTRY_DIR")
    env_ttl = (env_map.get("AKO_GUARDIAN_LOCK_TTL_S") or "").strip()
    if env_ttl:
        cfg = _replace(cfg, ttl_s=_as_int(env_ttl, cfg.ttl_s),
                       source=f"{cfg.source} + env:AKO_GUARDIAN_LOCK_TTL_S")
    env_hb = (env_map.get("AKO_GUARDIAN_LOCK_HEARTBEAT_S") or "").strip()
    if env_hb:
        cfg = _replace(cfg, heartbeat_interval_s=_as_int(env_hb, cfg.heartbeat_interval_s),
                       source=f"{cfg.source} + env:AKO_GUARDIAN_LOCK_HEARTBEAT_S")
    return cfg


# ── §6.1 路径映射 ──────────────────────────────────────────────────────

def _dir_writable(directory: Path) -> bool:
    """目录可写探测（建目录 + 建/删探针文件）；不可写返回 False。"""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / f".ako_write_probe.{os.getpid()}"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def resolve_lock_path(cfg: LockConfig, repo_dir: Path, *,
                      platform: Optional[str] = None) -> Tuple[Path, str]:
    """§6.1 锁路径映射 → (路径, 说明)；说明进启动日志（含降级注明）。"""
    if cfg.lock_path and cfg.lock_path != "auto":
        return Path(cfg.lock_path), "config:explicit"
    name = os.name if platform is None else platform
    if name == "nt":
        return Path(repo_dir) / DEFAULT_LOCK_RELATIVE, "windows-default(沿用现网位置，零迁移)"
    target = POSIX_LOCK_PATH
    if _dir_writable(target.parent):
        return target, "posix-default(/run/ako)"
    fallback = POSIX_FALLBACK_PATH
    if _dir_writable(fallback.parent):
        return fallback, "posix-fallback(无 /run/ako 写权限 → 降级 ~/.ako)"
    return Path(repo_dir) / DEFAULT_LOCK_RELATIVE, "posix-fallback(均不可写 → 退回仓库 output/state)"


def resolve_registry_dir(cfg: LockConfig, repo_dir: Path) -> Tuple[Path, str]:
    """§6.3 registry_db 定位：显式配置 > 兄弟仓 AKO_registry_agent/registry_db。"""
    if cfg.registry_dir and cfg.registry_dir != "auto":
        return Path(cfg.registry_dir), "config:explicit"
    sibling = (Path(repo_dir).resolve() / DEFAULT_REGISTRY_RELATIVE).resolve()
    return sibling, "sibling(AKO_registry_agent/registry_db)"


# ── §6.6 进程探活（含 PID 复用防护）────────────────────────────────────

if os.name == "nt":  # pragma: no cover - 平台分支（本机 Windows，实测覆盖）
    import ctypes
    from ctypes import wintypes

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _STILL_ACTIVE = 259
    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _EPOCH_DELTA = 11644473600.0   # 1601-01-01 → 1970-01-01 秒

    def _win_creation_time(handle: Any) -> Optional[float]:
        """GetProcessTimes → 进程创建时刻（epoch 秒）；失败返回 None。"""
        creation = wintypes.FILETIME()
        exit_t = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        ok = _KERNEL32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_t),
                                       ctypes.byref(kernel), ctypes.byref(user))
        if not ok:
            return None
        ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        return ticks / 1e7 - _EPOCH_DELTA

    def _probe_alive(pid: int) -> Tuple[bool, Optional[float]]:
        """→ (是否存活, 创建时刻)。句柄打不开 = 死亡（§6.6）。"""
        handle = _KERNEL32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False, None
        try:
            code = wintypes.DWORD()
            if not _KERNEL32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False, None
            if code.value != _STILL_ACTIVE:
                return False, None
            return True, _win_creation_time(handle)
        finally:
            _KERNEL32.CloseHandle(handle)
else:  # pragma: no cover - 平台分支（迁阿里云/Linux 走此路）
    def _posix_creation_time(pid: int) -> Optional[float]:
        """读 /proc/<pid>/stat 第 22 字段（starttime，jiffies）换算创建时刻。"""
        try:
            fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").split()
            hz = float(os.sysconf("SC_CLK_TCK"))
            boot_wall = time.time() - time.monotonic()
            return boot_wall + float(fields[21]) / hz
        except (OSError, ValueError, IndexError):
            return None

    def _probe_alive(pid: int) -> Tuple[bool, Optional[float]]:
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return False, None
        except PermissionError:
            return True, None          # 存活但无权限取创建时间（§6.6）
        except OSError:
            return False, None
        return True, _posix_creation_time(int(pid))


def process_create_time_iso(pid: Optional[int] = None) -> Optional[str]:
    """进程创建时刻 ISO8601（锁字段 start_time 首选值）；取不到返回 None。"""
    target = os.getpid() if pid is None else int(pid)
    alive, created = _probe_alive(target)
    if not alive or created is None:
        return None
    return now_iso(created)


def process_alive(pid: int, expected_start_iso: Optional[str] = None) -> bool:
    """§6.6 进程探活。

    expected_start_iso 为锁内 start_time：能取到进程创建时间即比对（不一致判 PID 复用 → 死亡）；
    取不到创建时间则以 TTL 为最终兜底（PID 复用残余风险写入运维 README）。
    本进程 pid 同样走创建时间比对：锁内 start_time 与本进程创建时刻不符 → 旧命残留（pid 复用）。
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if pid == os.getpid():
        alive, created = True, _probe_alive(pid)[1]
    else:
        alive, created = _probe_alive(pid)
        if not alive:
            return False
    expected = parse_iso(expected_start_iso)
    if expected is None or created is None:
        return True
    return abs(created - expected) <= _PID_REUSE_TOLERANCE_S


# ── §6.3 / §6.4 / §8 registry 数据面 ───────────────────────────────────

class RegistryStore:
    """registry_db 写入（实例记录 + 事件流），含 §8 降级回写与 24h 上报。

    §6.3 写权限裁定：guardian 进程直写 registry_db，不走任何桥。
    """

    def __init__(self, registry_dir: Path, repo_dir: Path, *,
                 host: Optional[str] = None,
                 clock_mono: Callable[[], float] = time.monotonic,
                 clock_wall: Callable[[], float] = time.time,
                 stderr: Optional[Callable[[str], None]] = None) -> None:
        self.registry_dir = Path(registry_dir)
        self.instances_dir = self.registry_dir / "instances"
        self.events_dir = self.registry_dir / "events"
        self.instance_path = self.instances_dir / INSTANCE_RECORD_BASENAME
        self.events_path = self.events_dir / EVENTS_BASENAME
        self.fallback_path = Path(repo_dir) / "output" / "state" / FALLBACK_BASENAME
        self.host = host or local_host()
        self._clock_mono = clock_mono
        self._clock_wall = clock_wall
        self._stderr = stderr or (lambda text: print(text, file=sys.stderr, flush=True))
        self._outage_started_mono: Optional[float] = None
        self._escalations = 0
        self.fallback_pending = 0          # 尚未补写的事件行数

    # ── 实例记录（§6.3）──────────────────────────────────────────

    def instance_record(self, *, pid: int, version: str, start_time: str,
                        lock_path: str, status: str = "active",
                        last_beat_mono: Optional[float] = None) -> Dict[str, Any]:
        """构造 §6.3 实例记录（字段名与白皮书逐字对齐）。"""
        beat = self._clock_mono() if last_beat_mono is None else last_beat_mono
        return {
            "agent": "AKO_cluster_guardian",
            "pid": int(pid),
            "host": self.host,
            "version": version,
            "start_time": start_time,
            "last_beat_wall": now_iso(self._clock_wall()),
            "last_beat_mono": round(float(beat), 3),
            "lock_path": str(lock_path),
            "status": status,
        }

    def write_instance(self, record: Dict[str, Any]) -> bool:
        """原子写实例记录（tmp + rename）；失败标记降级，不抛异常。"""
        text = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
        if self._atomic_write(self.instance_path, text):
            return True
        self._note_outage(f"实例记录写入失败: {self.instance_path}")
        return False

    def read_instance(self) -> Optional[Dict[str, Any]]:
        """读实例记录（challenger 判新鲜度首选数据源）；不可用返回 None。"""
        try:
            data = json.loads(self.instance_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def set_status(self, status: str, pid: int) -> bool:
        """仅当实例记录仍属本进程时改 status（§6.10 第 1 步）。"""
        record = self.read_instance()
        if not record or record.get("pid") != pid:
            return False
        record["status"] = status
        record["last_beat_wall"] = now_iso(self._clock_wall())
        record["last_beat_mono"] = round(float(self._clock_mono()), 3)
        return self.write_instance(record)

    def renew(self, pid: int, *, beat_mono: Optional[float] = None) -> bool:
        """心跳 renew（§6.5）：更新实例记录 last_beat_wall / last_beat_mono。"""
        record = self.read_instance()
        if not record or record.get("pid") != pid:
            return False
        record["last_beat_wall"] = now_iso(self._clock_wall())
        beat = self._clock_mono() if beat_mono is None else beat_mono
        record["last_beat_mono"] = round(float(beat), 3)
        record["status"] = "active"
        return self.write_instance(record)

    def delete_instance(self, pid: int) -> bool:
        """仅当实例记录仍属本进程时删除（§6.10 第 3 步）；不存在视为成功。"""
        record = self.read_instance()
        if record is None:
            return True
        if record.get("pid") != pid:
            return False
        try:
            self.instance_path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            return False

    # ── 事件流（§6.4）──────────────────────────────────────────

    def append_event(self, event_type: str, payload: Dict[str, Any], *,
                     pid: Optional[int] = None) -> bool:
        """追加一条事件；registry 不可写时改落 fallback（§8），返回 False。"""
        line = json.dumps(self._entry(event_type, payload, pid=pid), ensure_ascii=False)
        if self._append_line(self.events_path, line):
            return True
        self._note_outage(f"事件流写入失败: {self.events_path}")
        if self._append_line(self.fallback_path, line):
            self.fallback_pending += 1
        else:
            self._stderr(f"[guardian-lock] ERROR: fallback 事件亦无法落盘: {self.fallback_path}")
        return False

    def _entry(self, event_type: str, payload: Dict[str, Any],
               pid: Optional[int] = None) -> Dict[str, Any]:
        """§6.4 事件行结构（type/ts/mono/pid/host/payload）。"""
        return {
            "type": event_type,
            "ts": now_iso(self._clock_wall()),
            "mono": round(float(self._clock_mono()), 3),
            "pid": int(os.getpid() if pid is None else pid),
            "host": self.host,
            "payload": payload,
        }

    # ── §8 降级回写 / 24h 上报 ───────────────────────────────────

    @property
    def outage_seconds(self) -> float:
        if self._outage_started_mono is None:
            return 0.0
        return max(0.0, self._clock_mono() - self._outage_started_mono)

    def retry_fallback(self, escalate: Optional[Callable[[Dict[str, Any]], None]] = None) -> int:
        """每 60s 重试回写（§8）：恢复后补写 pending 行 + 记 recovered 事件。"""
        if self._outage_started_mono is None:
            return 0
        pending = self._read_fallback_lines()
        written = 0
        for line in pending:
            if not self._append_line(self.events_path, line):
                break
            written += 1
        if written < len(pending):
            self._rewrite_fallback(pending[written:])
            self.fallback_pending = len(pending) - written
            self._maybe_escalate(escalate)
            return 0
        duration = self.outage_seconds
        if not pending and not self._append_line(self.events_path, json.dumps(
                self._entry(EVENT_REGISTRY_RECOVERED,
                            {"duration_s": round(duration, 3), "replayed": 0}),
                ensure_ascii=False)):
            self._maybe_escalate(escalate)   # 实例记录型故障：探写失败即仍未恢复
            return 0
        self._clear_fallback()
        self._outage_started_mono = None
        self._escalations = 0
        self.fallback_pending = 0
        if pending:
            self._append_line(self.events_path, json.dumps(
                self._entry(EVENT_REGISTRY_RECOVERED,
                            {"duration_s": round(duration, 3), "replayed": written}),
                ensure_ascii=False))
        return written

    def _note_outage(self, message: str) -> None:
        """登记降级首刻（供 24h 计时）；首个降级记录落 fallback。"""
        if self._outage_started_mono is None:
            self._outage_started_mono = self._clock_mono()
            self._append_line(self.fallback_path, json.dumps(
                self._entry(EVENT_REGISTRY_FALLBACK,
                            {"reason": message, "registry_dir": str(self.registry_dir)}),
                ensure_ascii=False))
        self._stderr(f"[guardian-lock] WARNING: registry 降级（{message}）→ "
                     f"改落 fallback: {self.fallback_path}")

    def _maybe_escalate(self, escalate: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        """连续 24h 未恢复 → 按既有告警通道上报（§8）；每满 24h 再报一次。"""
        outage = self.outage_seconds
        if outage < (self._escalations + 1) * _OUTAGE_ESCALATE_S:
            return
        self._escalations += 1
        payload = {"outage_s": round(outage, 1), "escalation": self._escalations,
                   "registry_dir": str(self.registry_dir),
                   "fallback": str(self.fallback_path)}
        self._append_line(self.fallback_path, json.dumps(
            self._entry(EVENT_REGISTRY_OUTAGE, payload), ensure_ascii=False))
        self._stderr(f"[guardian-lock] ERROR: registry 连续 {outage / 3600:.1f}h 不可写，"
                     f"按既有告警通道上报（第 {self._escalations} 次）")
        if escalate is not None:
            try:
                escalate(payload)
            except Exception as e:   # 上报通道自身故障不得影响值守（§8）
                self._stderr(f"[guardian-lock] WARNING: 上报回调异常: {type(e).__name__}: {e}")

    # ── 底层 IO ─────────────────────────────────────────────────

    @staticmethod
    def _atomic_write(path: Path, text: str) -> bool:
        """tmp + 原子重命名（§6.2 同法，禁止直接写目标文件）。"""
        tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
            return True
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            return False

    # 事件流跨进程互斥（§6.4）：旁车锁文件 + O_CREAT|O_EXCL 自旋，
    # 与 §5 单实例锁仲裁同一手段（不引入第二套锁机制）。Windows 上多进程
    # 并发 append 同一 jsonl 会偶发丢行（lock_collision 3→2 的 flaky 根因）：
    # stdout 打了 3 条 COLLISION、事件文件只落 2 条，故追加前须排他。
    _APPEND_LOCK_TIMEOUT_S = 5.0
    _APPEND_LOCK_STALE_S = 30.0

    @classmethod
    def _acquire_append_lock(cls, path: Path):
        """O_CREAT|O_EXCL 抢旁车锁；超时强拆 stale 锁，返回锁路径。失败返回 None。"""
        lock = path.with_name(path.name + ".append.lock")
        deadline = time.monotonic() + cls._APPEND_LOCK_TIMEOUT_S
        while True:
            try:
                fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
                os.write(fd, str(os.getpid()).encode("ascii"))
                os.close(fd)
                return lock
            except FileExistsError:
                try:
                    age = time.time() - lock.stat().st_mtime
                except OSError:
                    age = 0.0
                if age > cls._APPEND_LOCK_STALE_S:   # 持锁进程崩了 → 强拆
                    try:
                        lock.unlink()
                    except OSError:
                        pass
                if time.monotonic() >= deadline:
                    return None
                time.sleep(0.005)
            except OSError:
                return None

    @staticmethod
    def _release_append_lock(lock) -> None:
        try:
            lock.unlink()
        except OSError:
            pass

    @classmethod
    def _append_line(cls, path: Path, line: str) -> bool:
        """追加一行事件：旁车锁排他 → O_APPEND + 单次 write → 释放锁。"""
        data = (line.rstrip("\n") + "\n").encode("utf-8")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock = cls._acquire_append_lock(path)
            if lock is None:
                # 锁机制自身故障不阻断审计事件：退化为无锁追加（极小概率竞态，
                # 但保证不因锁卡死而丢整条事件）。
                return cls._append_line_unlocked(path, data)
            try:
                return cls._append_line_unlocked(path, data)
            finally:
                cls._release_append_lock(lock)
        except OSError:
            return False

    @staticmethod
    def _append_line_unlocked(path: Path, data: bytes) -> bool:
        fd = None
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            return os.write(fd, data) == len(data)
        finally:
            if fd is not None:
                os.close(fd)

    def _read_fallback_lines(self) -> List[str]:
        try:
            raw = self.fallback_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return []
        return [line for line in raw.splitlines() if line.strip()]

    def _rewrite_fallback(self, lines: List[str]) -> None:
        self._atomic_write(self.fallback_path, "\n".join(lines) + "\n" if lines else "")

    def _clear_fallback(self) -> None:
        try:
            self.fallback_path.unlink()
        except (FileNotFoundError, OSError):
            pass


# ── 单实例锁主体（§5 判定链）────────────────────────────────────────────

@dataclass
class LockResult:
    """一次启动判定结果（exit_code 语义见 §6.7）。"""

    exit_code: int
    reason: str
    message: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)
    dump: Dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.exit_code == EXIT_OK


class InstanceLock:
    """guardian 单实例锁。

    §5 仲裁手段唯一：O_CREAT|O_EXCL 原子排他创建（不引入 flock/msvcrt 第二套文件锁）。
    生命周期：acquire() → start_heartbeat() →（值守）→ release()。
    """

    def __init__(self, config: Optional[LockConfig] = None,
                 repo_dir: Optional[Path] = None, *,
                 lock_path: Optional[Path] = None,
                 registry: Optional[RegistryStore] = None,
                 host: Optional[str] = None,
                 version: Optional[str] = None,
                 is_alive: Optional[Callable[[int, Optional[str]], bool]] = None,
                 clock_mono: Callable[[], float] = time.monotonic,
                 clock_wall: Callable[[], float] = time.time,
                 out: Optional[Callable[[str], None]] = None,
                 err: Optional[Callable[[str], None]] = None,
                 escalate: Optional[Callable[[Dict[str, Any]], None]] = None,
                 platform: Optional[str] = None) -> None:
        self.repo_dir = Path(repo_dir) if repo_dir else Path(__file__).resolve().parent.parent.parent
        self.config = config or load_lock_config(repo_dir=self.repo_dir)
        resolved, note = resolve_lock_path(self.config, self.repo_dir, platform=platform)
        self.lock_path = Path(lock_path) if lock_path is not None else resolved
        self.lock_path_note = note if lock_path is None else "explicit(注入)"
        self.registry_dir, self.registry_note = resolve_registry_dir(self.config, self.repo_dir)
        self.host = host or local_host()
        self.version = version or guardian_version()
        self._is_alive = is_alive or (lambda pid, start: process_alive(pid, start))
        self._clock_mono = clock_mono
        self._clock_wall = clock_wall
        self._out = out or (lambda text: print(text, flush=True))
        self._err = err or (lambda text: print(text, file=sys.stderr, flush=True))
        self.escalate = escalate
        self.registry = registry if registry is not None else RegistryStore(
            self.registry_dir, self.repo_dir, host=self.host,
            clock_mono=clock_mono, clock_wall=clock_wall, stderr=self._err)
        self.result: Optional[LockResult] = None
        self.failure_reason = ""
        self.payload: Dict[str, Any] = {}
        self.held = False
        self.released = False
        self.attempts = 0
        self.acquired_mono = 0.0
        self.heartbeat_thread: Optional[threading.Thread] = None
        self._heartbeat_stopped = False
        self.cleanup_installed = False
        self.exit_reason = "normal"
        self._force_takeover = False       # 本轮启动判定链的强接开关（供复核分支复用）
        self._yes = False
        self._takeover_rounds = 0
        self.evicted = False               # 锁被他人接管（fail-safe：让位并停止值守）
        self._eviction_noted = False
        self.claim_settle_s = self.CLAIM_SETTLE_S   # 获锁复核静默窗（测试可置 0 加速）

    # ── 启动日志（§7：必须打出所用实际值）────────────────────────

    def config_summary(self) -> str:
        return ("instance_lock: "
                f"enabled={self.config.enabled} lock_path={self.lock_path} "
                f"[{self.lock_path_note}] heartbeat={self.config.heartbeat_interval_s}s "
                f"ttl={self.config.ttl_s}s registry={self.registry_dir} [{self.registry_note}] "
                f"force_takeover_requires_yes={self.config.force_takeover_requires_yes} "
                f"source={self.config.source}")

    def log_startup(self) -> str:
        line = f"[guardian-lock] CONFIG {self.config_summary()}"
        self._out(line)
        return line

    # ── §6.2 锁文件载荷 / §5 原子创建 ─────────────────────────────

    def build_payload(self) -> Dict[str, Any]:
        """§6.2 锁文件 JSON 契约（start_time 优先取本进程创建时刻，供 PID 复用比对）。"""
        return {
            "pid": os.getpid(),
            "start_time": process_create_time_iso() or now_iso(self._clock_wall()),
            "version": self.version,
            "host": self.host,
            "mono_ts": round(float(self._clock_mono()), 3),
            "wall_ts": now_iso(self._clock_wall()),
        }

    def _write_lock_tmp(self, payload: Dict[str, Any]) -> Optional[Path]:
        """§6.2 先写 <lock>.tmp.<pid>（禁止直接写目标文件，防读到半截 JSON）。"""
        tmp = self.lock_path.with_name(f"{self.lock_path.name}.tmp.{os.getpid()}")
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
            return tmp
        except OSError:
            return None

    def _try_claim(self, tmp: Path) -> Tuple[bool, str]:
        """§5 原子排他创建 + §6.2 完整内容同刻可见。→ (是否成功, 模式/状态)。

        首选 `os.link(tmp, lock_path)`：EEXIST 即已被占用（原子排他），且锁内容一次性完整可见
        —— 不存在"先建空文件、稍后补内容"的空窗；该空窗会让并发挑战者按 §6.9 把在岗实例
        误判为孤儿并接管，形成双持有（已由 §10 场景①20× 复跑实测捕获，故在此结构性关闭）。
        文件系统不支持硬链接时降级 `O_CREAT|O_EXCL` + 同 fd 整包写入。
        """
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self.failure_reason = f"lock-dir-unwritable({e.errno})"
            return False, "unusable"
        try:
            os.link(str(tmp), str(self.lock_path))
            return True, "link"
        except FileExistsError:
            self.failure_reason = "lock-held"
            return False, "exists"
        except OSError as e:
            if e.errno in _LINK_UNSUPPORTED_ERRNOS:      # 平台/文件系统不支持硬链接 → 降级
                return self._claim_write_in_place(tmp)
            self.failure_reason = f"lock-dir-unwritable({e.errno})"
            return False, "unusable"

    def _claim_write_in_place(self, tmp: Path) -> Tuple[bool, str]:
        """降级路径（无硬链接支持）：O_CREAT|O_EXCL 建锁 + 同 fd 整包写入（单次 write + fsync）。"""
        try:
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            self.failure_reason = "lock-held"
            return False, "exists"
        except OSError as e:
            self.failure_reason = f"lock-dir-unwritable({e.errno})"
            return False, "unusable"
        try:
            os.write(fd, tmp.read_bytes())
            os.fsync(fd)
        except OSError:
            pass      # 内容未写完的极端情形：内容不全 → 由 challenger 按 §6.9 判孤儿
        finally:
            os.close(fd)
        return True, "excl-write"

    @staticmethod
    def _unlink_quiet(path: Path) -> None:
        try:
            path.unlink()
        except (FileNotFoundError, OSError):
            pass

    def acquire(self, *, force_takeover: bool = False, yes: bool = False) -> LockResult:
        """§5 启动判定链（顺序不可乱）。返回 LockResult，exit_code 语义见 §6.7。"""
        if self.held:
            return self.result or LockResult(EXIT_OK, "already-held")
        with _PROCESS_GUARD:      # §5 同进程多线程并发进入启动序列 → 串行化
            result = self._acquire_locked(force_takeover=force_takeover, yes=yes)
        self.result = result
        return result

    def _acquire_locked(self, *, force_takeover: bool, yes: bool) -> LockResult:
        if not self.config.enabled:
            self._out("[guardian-lock] WARN: instance_lock.enabled=false → 跳过单实例锁（不推荐）")
            return LockResult(EXIT_OK, "disabled")
        self._force_takeover = force_takeover
        self._yes = yes
        self.attempts += 1
        payload = self.build_payload()
        tmp = self._write_lock_tmp(payload)
        if tmp is None:
            self.failure_reason = "lock-dir-unwritable"
            self._err(f"[guardian-lock] ERROR: 锁目录不可写: {self.lock_path.parent}（§8 → exit 2）")
            return LockResult(EXIT_LOCK_FAILURE, self.failure_reason,
                              f"锁目录不可写: {self.lock_path.parent}")
        claimed, state = self._try_claim(tmp)
        self._unlink_quiet(tmp)                  # link 模式：临时名随即移除（锁内容已落 lock）
        if claimed:
            return self._finish_acquire(payload, migrated_from="", claim_mode=state)
        if state == "unusable":
            self._err(f"[guardian-lock] ERROR: 锁文件不可用（{self.failure_reason}）: "
                      f"{self.lock_path}（§8 → exit 2）")
            return LockResult(EXIT_LOCK_FAILURE, self.failure_reason,
                              f"锁文件不可用: {self.lock_path}")
        return self._resolve_existing(force_takeover=force_takeover, yes=yes)

    def _finish_acquire(self, payload: Dict[str, Any], *, migrated_from: str,
                        claim_mode: str = "link") -> LockResult:
        """获锁后收尾：**先复核持锁** → §6.3 写实例记录 → §6.4 写 lock_acquired 事件。

        锁内容已由 §5 原子排他创建 + §6.2 原子发布一次性落地（无"空文件"中间态）；
        复核（含静默窗）用于关闭"并发挑战者在同一瞬间对该锁执行接管"的极窄竞窗：
        复核发现锁文件已非本进程所有 → 让位（不删他人锁），避免双持有。
        """
        if not self._confirm_hold(payload):
            self.failure_reason = "evicted-on-claim"
            self._err("[guardian-lock] ERROR: 获锁复核未通过（锁已被并发接管者替换）→ 让位 exit 2")
            return LockResult(EXIT_LOCK_FAILURE, self.failure_reason,
                              "获锁复核未通过：锁已被并发接管者替换 → 让位")
        self.payload = payload
        self.held = True
        self.acquired_mono = self._clock_mono()
        self.failure_reason = ""
        self._register_instance(payload)
        self.registry.append_event(EVENT_LOCK_ACQUIRED, {
            "pid": payload["pid"], "version": payload["version"],
            "lock_path": str(self.lock_path), "migrated_from": migrated_from})
        self._out(f"[guardian-lock] ACQUIRED pid={payload['pid']}@{self.host} "
                  f"lock={self.lock_path} claim={claim_mode} ttl={self.config.ttl_s}s "
                  f"migrated_from={migrated_from or '-'}")
        return LockResult(EXIT_OK, "acquired", payload=payload)

    def _verify_own_lock(self, payload: Optional[Dict[str, Any]] = None) -> bool:
        """锁文件是否仍属本进程（pid + mono_ts 双比对）；缺失/易主 → False。"""
        mine = payload if payload is not None else self.payload
        current, _reason, complete = self._read_lock_once()
        if not complete or not current:
            return False
        return (current.get("pid") == os.getpid()
                and current.get("mono_ts") == mine.get("mono_ts"))

    def _confirm_hold(self, payload: Dict[str, Any]) -> bool:
        """获锁复核：静默窗后锁文件仍属本进程（pid + mono_ts 双比对）才算真正持锁。"""
        if self.claim_settle_s > 0:
            time.sleep(float(self.claim_settle_s))
        return self._verify_own_lock(payload)

    def _register_instance(self, payload: Dict[str, Any]) -> bool:
        """§6.3 写 registry 实例记录（status=active）。"""
        record = self.registry.instance_record(
            pid=int(payload["pid"]), version=str(payload["version"]),
            start_time=str(payload["start_time"]), lock_path=self.lock_path)
        return self.registry.write_instance(record)

    # ── §6.9 读锁 / 旧格式判定 ───────────────────────────────────

    # 非 JSON 内容的稳定复核（防把「他进程正在创建/发布」的中间态误判为孤儿 §6.9）
    READ_SETTLE_TRIES = 3
    READ_SETTLE_SLEEP = 0.05
    # 接管复核连续冲突上限（TOCTOU 闭合的有界重试，防活锁）
    TAKEOVER_MAX_ROUNDS = 2
    # 获锁后复核静默窗：give 并发挑战者（可能正基于陈旧孤儿判定执行接管）足够时间落地，
    # 之后复核锁文件是否仍属本进程；不属则让位（防"两进程都自认持锁"的双持有）
    CLAIM_SETTLE_S = 0.3
    # 接管意图锁（序列化接管临界区；同一原子排他机制的第二把具名锁）
    TAKEOVER_INTENT_SUFFIX = ".takeover"
    TAKEOVER_INTENT_STALE_S = 30.0     # 意图锁持有者崩溃 → 视为陈旧可清理
    TAKEOVER_INTENT_WAIT_S = 1.0       # 等待并发接管完成的窗口

    def read_lock(self) -> Tuple[Optional[Dict[str, Any]], str, bool]:
        """读锁 → (载荷, 原因, 是否必备字段齐全)。

        原因: "no-lock-file" | "unreadable" | "corrupt" | "legacy" | "ok"。
        解析失败/缺必备字段 → 判旧格式孤儿（§6.9）；但先做有限次稳定复核：
        §5「原子创建」后需 §6.2「原子发布」，两者之间的极短窗口内可能读到空/半截内容，
        复核后再判孤儿，避免把在岗实例的正常发布瞬间误夺（双持有防线）。
        """
        payload, reason, complete = self._read_lock_once()
        if complete or reason in ("no-lock-file", "unreadable"):
            return payload, reason, complete
        for _ in range(max(0, self.READ_SETTLE_TRIES - 1)):
            time.sleep(self.READ_SETTLE_SLEEP)
            payload, reason, complete = self._read_lock_once()
            if complete or reason in ("no-lock-file", "unreadable"):
                return payload, reason, complete
        return payload, reason, complete

    def _read_lock_once(self) -> Tuple[Optional[Dict[str, Any]], str, bool]:
        try:
            raw = self.lock_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None, "no-lock-file", False
        except OSError as e:
            if e.errno == errno.ENOENT:
                return None, "no-lock-file", False
            return None, "unreadable", False
        except UnicodeDecodeError:
            return None, "corrupt", False
        return self._parse_lock(raw)

    def read_lock_once(self) -> Tuple[Optional[Dict[str, Any]], str, bool]:
        """单次读锁（无稳定复核窗口；--check-lock 等只读诊断用）。"""
        return self._read_lock_once()

    @staticmethod
    def _parse_lock(raw: str) -> Tuple[Optional[Dict[str, Any]], str, bool]:
        text = (raw or "").strip()
        if not text:
            return None, "corrupt", False
        payload: Optional[Dict[str, Any]] = None
        if text.startswith("{"):
            try:
                candidate = json.loads(text)
            except json.JSONDecodeError:
                return None, "corrupt", False
            payload = candidate if isinstance(candidate, dict) else None
        else:                                   # 纯文本 pid（现网旧格式）
            try:
                payload = {"schema": LEGACY_SCHEMA, "pid": int(text), "version": "",
                           "host": "", "start_time": ""}
            except ValueError:
                payload = None
        if payload is None:
            return None, "corrupt", False
        missing = [f for f in REQUIRED_LOCK_FIELDS if payload.get(f) in (None, "")]
        if missing or not isinstance(payload.get("pid"), int) or isinstance(payload.get("pid"), bool):
            return payload, "legacy", False
        return payload, "ok", True

    # ── §5 判定链分支 ───────────────────────────────────────────

    def _resolve_existing(self, *, force_takeover: bool, yes: bool) -> LockResult:
        """EEXIST 分支：旧格式孤儿 → 接管；incumbent 存活 → 撞锁 exit 3；死亡 → 新鲜度判定。"""
        payload, reason, complete = self.read_lock()
        if reason == "no-lock-file":          # 竞态：读之前对方已释放 → 回到原子创建
            return self._retry_claim_once(migrated_from="")
        if not complete:
            return self._takeover_and_retry(payload, reason="orphan_legacy",
                                            expect_key=self._snapshot_key(payload, reason),
                                            note=f"锁内容不可解析或缺必备字段({reason})")
        pid = int(payload["pid"])
        if pid == os.getpid():
            self._out("[guardian-lock] NOTE: 锁内容 pid == 本进程 → 由 start_time 比对判 pid 复用")
        if bool(self._is_alive(pid, payload.get("start_time"))):
            return self._collision(payload)
        return self._resolve_dead_incumbent(payload, force_takeover=force_takeover, yes=yes)

    def _collision(self, payload: Dict[str, Any]) -> LockResult:
        """§6.4 撞锁：写 lock_collision 事件 + stdout 标准文案（一行，不多不少）+ exit 3。"""
        incumbent_pid = int(payload.get("pid"))
        host = str(payload.get("host") or "?")
        line = (f"[guardian-lock] COLLISION incumbent={incumbent_pid}@{host} "
                f"challenger={os.getpid()} ts={now_iso(self._clock_wall())} "
                f"audit=registry_db/events/{EVENTS_BASENAME}")
        self.registry.append_event(EVENT_LOCK_COLLISION,
                                   {"incumbent_pid": incumbent_pid, "challenger_pid": os.getpid()},
                                   pid=os.getpid())
        self._out(line)
        self.failure_reason = "live-incumbent"
        return LockResult(EXIT_COLLISION, "collision", line, payload=payload)

    def _resolve_dead_incumbent(self, payload: Dict[str, Any], *,
                                force_takeover: bool, yes: bool) -> LockResult:
        """incumbent 死亡 → §6.5 新鲜度判定：未过期默认拒接管 exit 4；过期自动接管。"""
        age = self.incumbent_age(payload)
        dump = self.dump_incumbent(payload)
        expired = age is not None and age > self.config.ttl_seconds
        forced = force_takeover and (yes or not self.config.force_takeover_requires_yes)
        if expired:
            return self._takeover_and_retry(payload, reason="ttl_expired", dump=dump,
                                            note=f"age={age:.1f}s > ttl={self.config.ttl_s}s")
        if forced:
            return self._takeover_and_retry(payload, reason="force", dump=dump,
                                            note=f"显式强接 age={age if age is not None else 'unknown'}s")
        return self._refuse(payload, dump=dump, age=age, asked_force=force_takeover)

    def _refuse(self, payload: Dict[str, Any], *, dump: Dict[str, Any],
                age: Optional[float], asked_force: bool) -> LockResult:
        """§6.7 exit 4：incumbent 死亡但 TTL 内且未显式强接；--force-takeover 单用时附 dump。"""
        pid = payload.get("pid")
        host = payload.get("host") or "?"
        detail = "无新鲜度数据（锁内无 mono_ts 且实例记录缺失）→ 保守拒接管" if age is None else \
            f"age={age:.1f}s ≤ ttl={self.config.ttl_s}s"
        if age is not None and age < 0:
            detail += "（mono 值大于当前值：疑似主机重启/时钟纪元复位，请人工确认）"
        hint = ("已给 --force-takeover 但缺 --yes（§6.8 须显式双参）"
                if asked_force else "如确认需强接：--force-takeover --yes")
        line = (f"[guardian-lock] REFUSED incumbent={pid}@{host} dead_but_fresh {detail}；{hint}")
        self._out(line)
        if asked_force:                      # §6.8 --force-takeover 单用：打印 dump 后退出
            self._out(f"[guardian-lock] INCUMBENT-DUMP {json.dumps(dump, ensure_ascii=False)}")
        self.failure_reason = "refused-within-ttl"
        return LockResult(EXIT_REFUSED, "refused_within_ttl", line, payload=payload, dump=dump)

    # ── §6.5 新鲜度 / §6.8 dump / §6.9 备份 / 接管 ────────────────

    def incumbent_age(self, payload: Optional[Dict[str, Any]] = None) -> Optional[float]:
        """§6.5 新鲜度（秒）= now_mono - last_beat_mono；实例记录优先，锁内 mono_ts 兜底。

        WO-OPS-20261025-001：mono 年龄为负（mono 值大于当前值 = 主机重启/时钟纪元复位）
        时，单调时钟已不可信 → 改用 wall 时钟年龄兜底（实例记录 last_beat_wall 优先，
        退锁内 wall_ts）。wall 年龄取不到时维持原返回（None → 保守拒接管语义不变）。
        """
        target = payload
        if target is None:
            target = self.read_lock_once()[0] or {}
        record = self.registry.read_instance()
        beat: Optional[float] = None
        if isinstance(record, dict) and record.get("pid") in (None, target.get("pid")):
            value = record.get("last_beat_mono")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                beat = float(value)
        if beat is None:
            value = target.get("mono_ts")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                beat = float(value)
        if beat is None:
            return None
        age = float(self._clock_mono()) - beat
        if age >= 0:
            return age
        # ── mono 纪元复位兜底（WO-OPS-20261025-001）───────────────
        wall_text: Optional[str] = None
        if isinstance(record, dict) and record.get("pid") in (None, target.get("pid")):
            value = record.get("last_beat_wall")
            if isinstance(value, str) and value.strip():
                wall_text = value
        if wall_text is None:
            value = target.get("wall_ts")
            if isinstance(value, str) and value.strip():
                wall_text = value
        if wall_text is None:
            return age                      # 无 wall 数据 → 维持负年龄（保守拒接管）
        beat_wall = parse_iso(wall_text)
        if beat_wall is None:
            return age
        wall_age = float(self._clock_wall()) - beat_wall
        return wall_age if wall_age >= 0 else age

    def dump_incumbent(self, payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """§6.8 dump：prev_pid/host/alive/version/start_time/last_beat 距今秒数/锁文件距今秒数。"""
        data = payload or {}
        pid = data.get("pid")
        alive = False
        if isinstance(pid, int) and not isinstance(pid, bool):
            alive = bool(self._is_alive(pid, data.get("start_time")))
        try:
            lock_age: Optional[float] = round(float(self._clock_wall() - self.lock_path.stat().st_mtime), 1)
        except OSError:
            lock_age = None
        age = self.incumbent_age(data)
        return {
            "prev_pid": pid,
            "host": data.get("host", ""),
            "alive": alive,
            "version": data.get("version", ""),
            "start_time": data.get("start_time", ""),
            "last_beat_age_s": None if age is None else round(age, 1),
            "lock_age_s": lock_age,
        }

    def _backup_lock(self, reason: str) -> Optional[Path]:
        """§6.9 复制旧锁为 guardian.lock.bak-<YYYYMMDD-HHmmss>（禁止直接覆盖旧文件）。"""
        stamp = datetime.fromtimestamp(self._clock_wall(), _BEIJING_TZ).strftime("%Y%m%d-%H%M%S")
        base = self.lock_path.with_name(f"{self.lock_path.name}.bak-{stamp}")
        target = base
        index = 0
        while target.exists():
            index += 1
            target = base.with_name(f"{base.name}.{index}")
        try:
            data = self.lock_path.read_bytes()
        except OSError:
            return None
        try:
            target.write_bytes(data)
            return target
        except OSError:
            return None

    def _takeover_and_retry(self, payload: Optional[Dict[str, Any]], *, reason: str,
                            expect_key: Optional[Tuple[Any, ...]] = None,
                            dump: Optional[Dict[str, Any]] = None,
                            note: str = "") -> LockResult:
        """§5/§6.8/§6.9 接管：**取得接管意图锁** → 复核易主即让位 → 备份旧锁 → 写 takeover 事件
        → 回到原子创建（仅一次重试）。

        双保险（比 §5 明文更严，理由：并发挑战者同时接管同一孤儿锁会双持有，违反 §3 目标）：
          1. 接管临界区由 `<lock>.takeover` 意图锁串行化（同一原子排他机制，非第二套锁机制）；
          2. 删除旧锁前复核内容快照未变，易主即让位、绝不误删他人新锁（WO-CENSUS-20261013-001）。
        """
        data = payload or {}
        expected = expect_key if expect_key is not None else self._snapshot_key(data, "ok")
        self._takeover_rounds += 1
        if self._takeover_rounds > self.TAKEOVER_MAX_ROUNDS:
            self.failure_reason = "takeover-aborted"
            self._err(f"[guardian-lock] ERROR: 接管复核连续冲突超过 {self.TAKEOVER_MAX_ROUNDS} 轮 → "
                      f"放弃接管（exit 2），请人工确认")
            return LockResult(EXIT_LOCK_FAILURE, self.failure_reason, "接管复核连续冲突，放弃接管")
        if not self._acquire_takeover_intent():
            self.failure_reason = "takeover-busy"
            self._out("[guardian-lock] WAIT: 检测到并发接管进行中 → 交回判定链重判（不并行接管）")
            return self._resolve_existing(force_takeover=self._force_takeover, yes=self._yes)
        try:
            current, current_reason, current_complete = self.read_lock()
            if self._snapshot_key(current, current_reason) != expected:
                self.failure_reason = "content-changed"
                self._out("[guardian-lock] YIELD: 接管前复核发现锁内容易主 → 让位（不误删他人锁）")
                return self._after_content_changed(current, current_reason, current_complete)
            detail = dump if dump is not None else self.dump_incumbent(data)
            backup = self._backup_lock(reason)
            if backup is None:
                self.failure_reason = "backup-failed"
                self._err(f"[guardian-lock] ERROR: 旧锁备份失败，放弃接管（禁止直接覆盖旧文件）: "
                          f"{self.lock_path}（§8 → exit 2）")
                return LockResult(EXIT_LOCK_FAILURE, self.failure_reason,
                                  f"旧锁备份失败: {self.lock_path}", payload=data, dump=detail)
            self.registry.append_event(EVENT_TAKEOVER, {"reason": reason,
                                                        "prev_pid": data.get("pid"),
                                                        "dump": detail})
            self._unlink_quiet(self.lock_path)
            self._out(f"[guardian-lock] TAKEOVER reason={reason} prev_pid={data.get('pid')} "
                      f"backup={backup}" + (f" {note}" if note else ""))
            return self._retry_claim_once(migrated_from=reason)
        finally:
            self._release_takeover_intent()

    # ── 接管意图锁（序列化接管临界区）────────────────────────────

    def _takeover_intent_path(self) -> Path:
        return self.lock_path.with_name(self.lock_path.name + self.TAKEOVER_INTENT_SUFFIX)

    def _acquire_takeover_intent(self) -> bool:
        """以同一原子排他机制（O_CREAT|O_EXCL）取得接管意图锁；含陈旧意图清理。"""
        intent = self._takeover_intent_path()
        deadline = time.monotonic() + self.TAKEOVER_INTENT_WAIT_S
        while True:
            try:
                fd = os.open(str(intent), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    age = time.time() - intent.stat().st_mtime
                except OSError:                       # 竞态消失：立刻重试
                    continue
                if age > self.TAKEOVER_INTENT_STALE_S:   # 意图锁持有者已崩溃 → 清理后重抢
                    self._err("[guardian-lock] WARNING: 接管意图锁陈旧（>"
                              f"{self.TAKEOVER_INTENT_STALE_S:.0f}s）→ 清理并重抢")
                    self._unlink_quiet(intent)
                    continue
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)
                continue
            except OSError:
                return False
            try:
                os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
            except OSError:
                pass
            finally:
                os.close(fd)
            return True

    def _release_takeover_intent(self) -> None:
        self._unlink_quiet(self._takeover_intent_path())

    @staticmethod
    def _snapshot_key(payload: Optional[Dict[str, Any]], reason: str) -> Tuple[Any, ...]:
        """锁内容快照键（复核易主用）：解析原因 + 身份性字段。"""
        data = payload or {}
        return (reason, data.get("pid"), data.get("start_time"), data.get("mono_ts"))

    def _after_content_changed(self, current: Optional[Dict[str, Any]], reason: str,
                               complete: bool) -> LockResult:
        """复核发现锁已易主：活的 → 撞锁让位（exit 3）；死的 → 交回判定链；读不到 → 保守 exit 2。"""
        if complete and current is not None:
            pid = int(current.get("pid", 0))
            if pid == os.getpid() or bool(self._is_alive(pid, current.get("start_time"))):
                return self._collision(current)
            return self._resolve_dead_incumbent(current, force_takeover=self._force_takeover,
                                                yes=self._yes)
        self._err("[guardian-lock] WARNING: 复核时锁文件不存在/不可解析（他方正处接管窗口）→ "
                  "保守让位 exit 2")
        return LockResult(EXIT_LOCK_FAILURE, "content-changed",
                          f"锁内容在接管窗口内易主（{reason}）→ 让位")

    def _retry_claim_once(self, *, migrated_from: str) -> LockResult:
        """§5 接管后回到原子创建，仅一次重试；再败 exit 2。"""
        payload = self.build_payload()
        tmp = self._write_lock_tmp(payload)
        if tmp is None:
            self.failure_reason = "lock-dir-unwritable"
            return LockResult(EXIT_LOCK_FAILURE, self.failure_reason,
                              f"锁目录不可写: {self.lock_path.parent}")
        claimed, state = self._try_claim(tmp)
        self._unlink_quiet(tmp)
        if not claimed:
            self.failure_reason = f"retry-claim-failed({state})"
            self._err(f"[guardian-lock] ERROR: 接管后原子创建仍失败（{state}）→ exit 2")
            return LockResult(EXIT_LOCK_FAILURE, self.failure_reason,
                              f"接管后原子创建仍失败（{state}）")
        return self._finish_acquire(payload, migrated_from=migrated_from, claim_mode=state)

    # ── §6.5 心跳 renew / §6.10 双清 ─────────────────────────────

    def renew(self) -> bool:
        """心跳：更新实例记录 last_beat（§6.5）；锁被他人接管则判被驱逐并让位。

        所有权校验是 §3「单机单实例强保证」的最后一道兜底：任何并发接管/误删若在获锁复核
        之后才落地，最多 60s（一个心跳周期）内收敛为单实例值守。
        """
        if self.held and not self._verify_own_lock():
            self._note_eviction()
            return False
        pid = os.getpid()
        if self.registry.renew(pid):
            return True
        if not self.held:
            return False
        payload = self.payload or self.build_payload()
        self._register_instance(payload)
        return self.registry.renew(pid)

    def _note_eviction(self) -> None:
        """锁被接管留痕（事件 + CRITICAL），供运维与看门狗判读。"""
        self.evicted = True
        if self._eviction_noted:
            return
        self._eviction_noted = True
        self.registry.append_event(EVENT_LOCK_EVICTED,
                                   {"pid": os.getpid(), "lock_path": str(self.lock_path),
                                    "reason": "lock-file-no-longer-ours"})
        self._err("[guardian-lock] CRITICAL: 锁文件已非本进程所有（被并发接管）→ "
                  "让位停止值守，绝不删除他人锁")

    def tick(self) -> Dict[str, Any]:
        """一次心跳节拍：renew + §8 fallback 回写重试；返回节拍摘要（测试/观测用）。"""
        renewed = self.renew()
        replayed = self.registry.retry_fallback(self.escalate)
        return {"renewed": renewed, "replayed": replayed,
                "outage_s": round(self.registry.outage_seconds, 3)}

    def start_heartbeat(self) -> Optional[threading.Thread]:
        """§6.5 心跳通道：独立守护线程（线程退出与主进程生命周期绑定）。"""
        if not self.config.enabled:
            return None
        if self.heartbeat_thread is not None and self.heartbeat_thread.is_alive():
            return self.heartbeat_thread
        self._heartbeat_stopped = False
        thread = threading.Thread(target=self._heartbeat_loop, name="ako-guardian-lock-beat",
                                  daemon=True)
        self.heartbeat_thread = thread
        thread.start()
        self._out(f"[guardian-lock] HEARTBEAT started interval={self.config.heartbeat_interval_s}s")
        return thread

    def stop_heartbeat(self) -> None:
        self._heartbeat_stopped = True

    def _heartbeat_loop(self) -> None:
        interval = self.config.heartbeat_seconds
        while not self._heartbeat_stopped:
            time.sleep(interval)
            if self._heartbeat_stopped:
                return
            try:
                self.tick()
            except Exception as e:   # 心跳单拍异常不得打死线程（§8）
                self._err(f"[guardian-lock] WARNING: 心跳单拍异常: {type(e).__name__}: {e}")

    def ensure_heartbeat_alive(self) -> bool:
        """§8 主进程探活心跳线程：死亡即自重启线程并记事件。"""
        if not self.config.enabled:
            return False
        thread = self.heartbeat_thread
        if thread is not None and thread.is_alive() and not self._heartbeat_stopped:
            return False
        self._heartbeat_stopped = False
        self.registry.append_event(EVENT_HEARTBEAT_RESTART,
                                   {"reason": "heartbeat-thread-dead" if thread is not None else "not-started",
                                    "pid": os.getpid()})
        self._err("[guardian-lock] WARNING: 心跳线程不在位 → 已自重启并记事件（§8）")
        self.start_heartbeat()
        return True

    # ── §6.10 双清 / 退出保险 ───────────────────────────────────

    def release(self, reason: str = "normal") -> LockResult:
        """§6.10 双清：status=stopping → 删除锁文件 → 删除实例记录 → 写 lock_released 事件。

        幂等：try/finally、atexit、信号三条退出路径重复调用安全。
        """
        self.exit_reason = reason
        if self.released:
            return LockResult(EXIT_OK, "already-released")
        self.released = True
        self.stop_heartbeat()
        pid = os.getpid()
        uptime = 0.0
        if self.acquired_mono:
            uptime = round(max(0.0, self._clock_mono() - self.acquired_mono), 3)
        if not self.held:
            return LockResult(EXIT_OK, "not-held")
        self.registry.set_status("stopping", pid)          # 1
        self._remove_own_lock()                            # 2
        self.registry.delete_instance(pid)                 # 3
        self.registry.retry_fallback(self.escalate)        # 停机前尽力补写（§8）
        self.registry.append_event(EVENT_LOCK_RELEASED,    # 4
                                   {"pid": pid, "uptime_s": uptime, "reason": reason})
        self._out(f"[guardian-lock] RELEASED pid={pid} uptime={uptime}s reason={reason} "
                  f"lock_removed={not self.lock_path.exists()}")
        self.held = False
        return LockResult(EXIT_OK, "released")

    def _remove_own_lock(self) -> bool:
        """仅当锁内容仍属本进程时删除（防误删他人新锁，延续 TOCTOU 判定的谨慎）。"""
        payload, _reason, _complete = self.read_lock()
        if payload is not None and payload.get("pid") != os.getpid():
            self._err("[guardian-lock] WARNING: 锁已易主 → 释放时跳过删除（不误删他人锁）")
            return False
        self._unlink_quiet(self.lock_path)
        return True

    def set_exit_reason(self, reason: str) -> None:
        """登记真实退出原因（供 atexit 兜底双清时留痕）。"""
        self.exit_reason = reason

    def install_exit_cleanup(self, *, handle_signals: bool = True) -> None:
        """退出三重保险（§6.10）：调用方 try/finally + atexit 兜底 + 信号处理器。

        信号处理器会**链式**调用安装时已存在的处理器（如 main.py 的 daemon 停机开关），
        再执行双清并以 exit 0 结束——保证「正常退出现场干净」。
        """
        if self.cleanup_installed:
            return
        self.cleanup_installed = True
        atexit.register(self._atexit_release)
        if not handle_signals:
            return
        previous: Dict[int, Any] = {}
        for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                previous[sig] = signal.getsignal(sig)
            except (OSError, ValueError):   # pragma: no cover - 非主线程等受限场景
                continue

        def _handler(signum: int, frame: Any) -> None:
            prev = previous.get(signum)
            if callable(prev):
                try:
                    prev(signum, frame)
                except SystemExit:
                    pass
                except Exception:   # 既有处理器异常不得阻断双清
                    pass
            self.release(reason=f"signal:{signum}")
            raise SystemExit(EXIT_OK)

        for sig in previous:
            try:
                signal.signal(sig, _handler)
            except (OSError, ValueError):   # pragma: no cover - 受限环境
                continue

    def _atexit_release(self) -> None:
        """atexit 兜底双清（含异常路径 exit 非 0 的场景）。"""
        try:
            if self.held and not self.released:
                self.release(reason=self.exit_reason or "atexit")
        except Exception as e:
            self._err(f"[guardian-lock] ERROR: atexit 双清失败: {type(e).__name__}: {e}")

    # ── §6.7 --check-lock 只读诊断 ───────────────────────────────

    def status(self) -> Dict[str, Any]:
        """只读预检（不创建、不修改、不加锁）：空闲/持有者信息/新鲜度。

        exit_code：锁空闲或本进程持有 → 0；被他人（存活）持有 → 3（看门狗据此不重复拉起）。
        """
        payload, reason, complete = self.read_lock_once()
        base: Dict[str, Any] = {"lock_path": str(self.lock_path), "schema": LOCK_SCHEMA,
                                "readonly": True, "reason": reason}
        if reason == "no-lock-file":
            return {**base, "state": "free", "active": False, "exit_code": EXIT_OK}
        if reason == "unreadable":
            # 读不到（权限/占用）→ 保守视为活跃，宁可不让位（不重复拉起）
            return {**base, "state": "unreadable", "active": True,
                    "exit_code": EXIT_COLLISION,
                    "note": "锁文件不可读，保守判为活跃"}
        if not complete:
            return {**base, "state": "orphan", "active": False, "exit_code": EXIT_OK,
                    "note": "旧格式/损坏内容 → 下次启动按 orphan_legacy 备份接管",
                    "holder": payload}
        pid = int(payload["pid"])
        age = self.incumbent_age(payload)
        alive = bool(self._is_alive(pid, payload.get("start_time")))
        holder = {
            "pid": pid,
            "host": payload.get("host", ""),
            "version": payload.get("version", ""),
            "start_time": payload.get("start_time", ""),
            "wall_ts": payload.get("wall_ts", ""),
            "alive": alive,
            "last_beat_age_s": None if age is None else round(age, 1),
            "within_ttl": (age is not None and age <= self.config.ttl_seconds),
        }
        if pid == os.getpid():
            return {**base, "state": "held-by-self", "active": True, "holder": holder,
                    "exit_code": EXIT_OK}
        if alive:
            return {**base, "state": "held", "active": True, "holder": holder,
                    "exit_code": EXIT_COLLISION,
                    "note": "incumbent 存活：challenger 让位（exit 3）"}
        return {**base, "state": "stale", "active": True, "holder": holder,
                "exit_code": EXIT_OK,
                "note": "incumbent 已死亡：TTL 内需 --force-takeover --yes，过期自动接管"}


def check_lock(lock_path: Optional[Path] = None, *,
               config: Optional[LockConfig] = None,
               repo_dir: Optional[Path] = None,
               is_alive: Optional[Callable[[int, Optional[str]], bool]] = None,
               as_json: bool = False,
               out: Optional[Callable[[str], None]] = None) -> int:
    """`main.py --check-lock` 入口（§6.7）：打印锁状态并返回退出码（0=可拉起 / 3=被持有）。"""
    lock = InstanceLock(config=config, repo_dir=repo_dir, lock_path=lock_path,
                        is_alive=is_alive, out=out)
    state = lock.status()
    if as_json:
        lock._out(json.dumps(state, ensure_ascii=False))   # noqa: SLF001 - CLI 输出通道
    else:
        holder = state.get("holder") or {}
        lock._out(f"[guardian-lock] CHECK state={state['state']} lock={state['lock_path']} "
                  f"pid={holder.get('pid', '-')} host={holder.get('host', '-')} "
                  f"alive={holder.get('alive', '-')} age={holder.get('last_beat_age_s', '-')} "
                  f"ttl={lock.config.ttl_s}s note={state.get('note', '')}")
    return int(state["exit_code"])
