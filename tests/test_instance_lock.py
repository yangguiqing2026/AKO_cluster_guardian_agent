# ============================================
# Author: AKO_studio
# Agent: AKO_cluster_guardian_agent
# Tests for: 单实例锁（WO-006）
# 依据: AKO_guardian_single_instance_lock_whitepaper_v1.0.0 §5~§10
# 覆盖: 既有 9 例（含 TOCTOU 闭合，择优并入）+ 锁 JSON 契约 / registry 实例记录 /
#       事件流 / TTL 与单调时钟 / 强接协议 / 旧格式迁移 / 心跳 / §8 降级回写 / §6.7 退出码
# ============================================

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).parent.parent
sys.path.insert(0, str(REPO))

from src.core.instance_lock import (  # noqa: E402
    EVENT_LOCK_ACQUIRED, EVENT_LOCK_COLLISION, EVENT_LOCK_RELEASED, EVENT_REGISTRY_FALLBACK,
    EVENT_REGISTRY_OUTAGE, EVENT_REGISTRY_RECOVERED, EVENT_TAKEOVER, EXIT_COLLISION,
    EXIT_LOCK_FAILURE, EXIT_OK, EXIT_REFUSED, INSTANCE_RECORD_BASENAME, LOCK_SCHEMA,
    REQUIRED_LOCK_FIELDS, InstanceLock, LockConfig, RegistryStore, check_lock,
    load_lock_config, now_iso, parse_iso, process_alive, process_create_time_iso,
    resolve_lock_path, resolve_registry_dir,
)


def read_jsonl(path: Path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


class LockTestBase(unittest.TestCase):
    """隔离工作区：锁文件 / registry / fallback 全落临时目录，不触碰仓库 output。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ako_wo006_"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo = self.tmp / "repo"
        self.repo.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.repo / "output" / "state" / "guardian.lock"
        self.registry_dir = self.tmp / "registry_db"
        self.clock = [1000.0]                    # 可控单调时钟（TTL 判定走它）

    def make_lock(self, *, ttl=900, heartbeat=60, is_alive=None, escalate=None,
                  version="9.9.9", enabled=True, force_takeover_requires_yes=True,
                  clock_mono=None, out=None) -> InstanceLock:
        cfg = LockConfig(enabled=enabled, lock_path=str(self.lock_path), ttl_s=ttl,
                         heartbeat_interval_s=heartbeat, registry_dir=str(self.registry_dir),
                         force_takeover_requires_yes=force_takeover_requires_yes,
                         source="test")
        lock = InstanceLock(cfg, self.repo, version=version,
                            is_alive=is_alive or (lambda pid, start: False),
                            clock_mono=clock_mono or (lambda: self.clock[0]),
                            escalate=escalate, out=out)
        lock.claim_settle_s = 0.0          # 单测不等待复核静默窗（集成测试走真实默认值）
        return lock

    @property
    def events_path(self) -> Path:
        return self.registry_dir / "events" / "guardian_lock.jsonl"

    @property
    def instance_path(self) -> Path:
        return self.registry_dir / "instances" / INSTANCE_RECORD_BASENAME

    def events(self):
        return read_jsonl(self.events_path)

    def events_of(self, event_type):
        return [e for e in self.events() if e["type"] == event_type]

    def payload(self):
        return json.loads(self.lock_path.read_text(encoding="utf-8"))

    def write_lock(self, data) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
        self.lock_path.write_text(text, encoding="utf-8")

    def write_instance(self, record) -> None:
        self.instance_path.parent.mkdir(parents=True, exist_ok=True)
        self.instance_path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")

    # ── 真实子进程探针（与 main.py 同套锁内核）────────────────────
    PROBE = REPO / "tests" / "_lock_probe.py"

    def spawn_probe(self, *, ttl=900, hold=0.0, force=False, yes=False, assume_dead=False,
                    stop_file=None, heartbeat=60):
        cmd = [sys.executable, str(self.PROBE), "--lock", str(self.lock_path),
               "--registry", str(self.registry_dir), "--repo", str(self.repo),
               "--ttl", str(ttl), "--heartbeat", str(heartbeat), "--hold", str(hold)]
        if force:
            cmd.append("--force-takeover")
        if yes:
            cmd.append("--yes")
        if assume_dead:
            cmd.append("--assume-dead")
        if stop_file:
            cmd += ["--stop-file", str(stop_file)]
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}     # 子进程输出统一 UTF-8（含中文告警）
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", env=env)

    @staticmethod
    def probe_result(proc, timeout=180):
        """→ (退出码, 末行 JSON, stdout, stderr)。"""
        out, err = proc.communicate(timeout=timeout)
        lines = [line for line in out.splitlines() if line.startswith("{")]
        payload = json.loads(lines[-1]) if lines else {}
        return proc.returncode, payload, out, err

    @staticmethod
    def fresh_record(pid: int, beat_mono: float, **extra):
        record = {"agent": "AKO_cluster_guardian", "pid": pid, "host": "H", "version": "9.9.9",
                  "start_time": now_iso(), "last_beat_wall": now_iso(),
                  "last_beat_mono": beat_mono, "lock_path": "x", "status": "active"}
        record.update(extra)
        return record


# ── §7 配置契约 / §6.1 路径映射 ────────────────────────────────────────

class TestLockConfig(LockTestBase):

    def test_missing_config_uses_defaults(self):
        cfg = load_lock_config(self.repo / "nope.yaml", env={}, repo_dir=self.repo)
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.lock_path, "auto")
        self.assertEqual(cfg.ttl_s, 900)
        self.assertEqual(cfg.heartbeat_interval_s, 60)
        self.assertTrue(cfg.force_takeover_requires_yes)
        self.assertIn("配置缺失", cfg.source)

    def test_config_section_loaded(self):
        cfg_path = self.repo / "config" / "AKO_cluster_guardian_agent_config.yaml"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(
            "instance_lock:\n  enabled: false\n  lock_path: C:/x/g.lock\n  ttl_s: 30\n"
            "  heartbeat_interval_s: 5\n  force_takeover_requires_yes: false\n",
            encoding="utf-8")
        cfg = load_lock_config(cfg_path, env={}, repo_dir=self.repo)
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.lock_path, "C:/x/g.lock")
        self.assertEqual(cfg.ttl_s, 30)
        self.assertEqual(cfg.heartbeat_interval_s, 5)
        self.assertFalse(cfg.force_takeover_requires_yes)

    def test_missing_section_falls_back(self):
        cfg_path = self.repo / "c.yaml"
        cfg_path.write_text("agent:\n  id: x\n", encoding="utf-8")
        cfg = load_lock_config(cfg_path, env={}, repo_dir=self.repo)
        self.assertEqual(cfg.ttl_s, 900)
        self.assertIn("无 instance_lock 段", cfg.source)

    def test_invalid_values_fall_back(self):
        cfg_path = self.repo / "c.yaml"
        cfg_path.write_text("instance_lock:\n  ttl_s: abc\n  enabled: 'no'\n"
                            "  heartbeat_interval_s: null\n", encoding="utf-8")
        cfg = load_lock_config(cfg_path, env={}, repo_dir=self.repo)
        self.assertEqual(cfg.ttl_s, 900)
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.heartbeat_interval_s, 60)

    def test_corrupt_yaml_falls_back(self):
        cfg_path = self.repo / "c.yaml"
        cfg_path.write_text("instance_lock: [unclosed\n", encoding="utf-8")
        cfg = load_lock_config(cfg_path, env={}, repo_dir=self.repo)
        self.assertEqual(cfg.ttl_s, 900)
        self.assertIn("配置读取失败", cfg.source)

    def test_env_overrides(self):
        env = {"AKO_GUARDIAN_LOCK_PATH": "D:/tmp/g.lock",
               "AKO_GUARDIAN_REGISTRY_DIR": "D:/tmp/registry_db",
               "AKO_GUARDIAN_LOCK_TTL_S": "11", "AKO_GUARDIAN_LOCK_HEARTBEAT_S": "3"}
        cfg = load_lock_config(self.repo / "nope.yaml", env=env, repo_dir=self.repo)
        self.assertEqual(cfg.lock_path, "D:/tmp/g.lock")
        self.assertEqual(cfg.registry_dir, "D:/tmp/registry_db")
        self.assertEqual(cfg.ttl_s, 11)
        self.assertEqual(cfg.heartbeat_interval_s, 3)
        self.assertEqual(cfg.ttl_seconds, 11.0)
        self.assertEqual(cfg.heartbeat_seconds, 3.0)

    def test_resolve_lock_path_windows_and_explicit(self):
        path, note = resolve_lock_path(LockConfig(), self.repo, platform="nt")
        self.assertEqual(path, self.repo / "output" / "state" / "guardian.lock")
        self.assertIn("windows-default", note)
        path2, note2 = resolve_lock_path(LockConfig(lock_path="D:/x/g.lock"), self.repo,
                                         platform="nt")
        self.assertEqual(path2, Path("D:/x/g.lock"))
        self.assertEqual(note2, "config:explicit")

    def test_resolve_lock_path_posix_branches(self):
        import src.core.instance_lock as mod
        original = mod._dir_writable
        try:
            mod._dir_writable = lambda directory: True
            path, note = resolve_lock_path(LockConfig(), self.repo, platform="posix")
            self.assertEqual(path, Path("/run/ako/guardian.lock"))
            self.assertIn("posix-default", note)

            mod._dir_writable = lambda directory: str(directory).endswith(".ako")  # 仅 ~/.ako 可写
            path, note = resolve_lock_path(LockConfig(), self.repo, platform="posix")
            self.assertIn(".ako", str(path))
            self.assertIn("降级", note)

            mod._dir_writable = lambda directory: False
            path, note = resolve_lock_path(LockConfig(), self.repo, platform="posix")
            self.assertEqual(path, self.repo / "output" / "state" / "guardian.lock")
            self.assertIn("退回仓库", note)
        finally:
            mod._dir_writable = original

    def test_resolve_registry_dir_sibling_default(self):
        path, note = resolve_registry_dir(LockConfig(), self.repo)
        self.assertEqual(path, self.repo.resolve().parent / "AKO_registry_agent" / "registry_db")
        self.assertIn("sibling", note)
        path2, note2 = resolve_registry_dir(LockConfig(registry_dir="D:/r"), self.repo)
        self.assertEqual(path2, Path("D:/r"))
        self.assertEqual(note2, "config:explicit")

    def test_time_helpers(self):
        self.assertIsNone(parse_iso(None))
        self.assertIsNone(parse_iso("not-a-time"))
        self.assertIsNotNone(parse_iso("2026-10-15T11:30:00"))
        self.assertTrue(now_iso().startswith("20"))


# ── §6.6 进程探活 ─────────────────────────────────────────────────────

class TestProcessProbe(LockTestBase):

    def test_self_is_alive(self):
        self.assertTrue(process_alive(os.getpid()))
        self.assertIsNotNone(process_create_time_iso())
        # 本进程 + 正确 start_time → 存活
        self.assertTrue(process_alive(os.getpid(), process_create_time_iso()))

    def test_dead_pid_not_alive(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=30)
        self.assertFalse(process_alive(proc.pid))

    def test_invalid_pid(self):
        self.assertFalse(process_alive(0))
        self.assertFalse(process_alive(-5))
        self.assertFalse(process_alive(True))       # bool 不是 pid

    def test_pid_reuse_detection(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            self.assertTrue(process_alive(proc.pid))
            self.assertTrue(process_alive(proc.pid, process_create_time_iso(proc.pid)))
            # 创建时刻与锁内 start_time 差 >5s → 判 PID 复用（死亡）
            self.assertFalse(process_alive(proc.pid, "2000-01-01T00:00:00+08:00"))
        finally:
            proc.kill()
            proc.wait(timeout=30)


# ── §5 判定链：既有 9 例在新契约下的对应实现 ───────────────────────────

class TestInstanceLockCore(LockTestBase):

    def test_fresh_acquire(self):                      # 例1 首抢
        lock = self.make_lock()
        res = lock.acquire()
        self.assertEqual(res.exit_code, EXIT_OK)
        self.assertTrue(lock.held)
        payload = self.payload()
        for field in REQUIRED_LOCK_FIELDS:
            self.assertIn(field, payload)
        self.assertEqual(payload["pid"], os.getpid())
        self.assertEqual(payload["version"], "9.9.9")
        self.assertIsInstance(payload["mono_ts"], float)
        self.assertIn("wall_ts", payload)
        record = json.loads(self.instance_path.read_text(encoding="utf-8"))
        self.assertEqual(record["agent"], "AKO_cluster_guardian")   # §6.3
        self.assertEqual(record["status"], "active")
        self.assertEqual(record["pid"], os.getpid())
        self.assertEqual(record["last_beat_mono"], payload["mono_ts"])
        self.assertEqual([e["type"] for e in self.events()], [EVENT_LOCK_ACQUIRED])
        self.assertEqual(self.events()[0]["payload"]["lock_path"], str(self.lock_path))
        lock.release()

    def test_second_instance_exit3_when_incumbent_alive(self):   # 例2 让位
        a = self.make_lock(is_alive=lambda pid, start: True)
        self.assertEqual(a.acquire().exit_code, EXIT_OK)
        b = self.make_lock(is_alive=lambda pid, start: True)
        res = b.acquire()
        self.assertEqual(res.exit_code, EXIT_COLLISION)
        self.assertEqual(b.failure_reason, "live-incumbent")
        self.assertFalse(b.held)
        self.assertTrue(self.lock_path.exists())
        self.assertRegex(res.message,
                         r"^\[guardian-lock\] COLLISION incumbent=\d+@\S+ challenger=\d+ ts=\S+ "
                         r"audit=registry_db/events/guardian_lock\.jsonl$")
        collisions = [e for e in self.events() if e["type"] == EVENT_LOCK_COLLISION]
        self.assertEqual(len(collisions), 1)
        self.assertEqual(collisions[0]["payload"],
                         {"incumbent_pid": os.getpid(), "challenger_pid": os.getpid()})
        a.release()

    def test_legacy_plain_pid_taken_over_as_orphan(self):        # 例3 旧格式自愈
        self.write_lock("999999")
        lock = self.make_lock()
        res = lock.acquire()
        self.assertEqual(res.exit_code, EXIT_OK)
        takeover = [e for e in self.events() if e["type"] == EVENT_TAKEOVER]
        self.assertEqual(len(takeover), 1)
        self.assertEqual(takeover[0]["payload"]["reason"], "orphan_legacy")
        self.assertEqual(takeover[0]["payload"]["prev_pid"], 999999)
        backups = sorted(self.lock_path.parent.glob("guardian.lock.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "999999")   # 原文件复制
        self.assertEqual(self.payload()["pid"], os.getpid())
        lock.release()

    def test_damaged_and_empty_content_taken_over_as_orphan(self):   # 例4 损坏自愈
        for broken in ("{not json", "", "not-a-pid"):
            with self.subTest(broken=broken):
                shutil.rmtree(self.registry_dir, ignore_errors=True)
                self.registry_dir.mkdir(parents=True, exist_ok=True)
                self.write_lock(broken)
                lock = self.make_lock(is_alive=lambda pid, start: True)
                self.assertEqual(lock.acquire().exit_code, EXIT_OK)
                takeover = [e for e in self.events() if e["type"] == EVENT_TAKEOVER]
                self.assertEqual(takeover[0]["payload"]["reason"], "orphan_legacy")
                lock.release()

    def test_missing_required_field_is_orphan(self):              # §6.9 缺必备字段
        self.write_lock({"pid": 4242, "wall_ts": now_iso()})
        lock = self.make_lock()
        self.assertEqual(lock.acquire().exit_code, EXIT_OK)
        takeover = [e for e in self.events() if e["type"] == EVENT_TAKEOVER]
        self.assertEqual(takeover[0]["payload"]["reason"], "orphan_legacy")
        lock.release()

    def test_release_then_reacquire(self):                        # 例5 释放复抢
        a = self.make_lock()
        a.acquire()
        self.assertEqual(a.release().exit_code, EXIT_OK)
        self.assertFalse(self.lock_path.exists())
        self.assertFalse(self.instance_path.exists())
        self.assertEqual([e["type"] for e in self.events()],
                         [EVENT_LOCK_ACQUIRED, EVENT_LOCK_RELEASED])
        released = self.events()[-1]["payload"]
        self.assertEqual(released["reason"], "normal")
        self.assertEqual(released["pid"], os.getpid())
        self.assertIn("uptime_s", released)
        b = self.make_lock()
        self.assertEqual(b.acquire().exit_code, EXIT_OK)
        b.release()

    def test_release_only_by_holder(self):                        # 例6 不得误删他人锁
        a = self.make_lock()
        a.acquire()
        foreign = dict(self.payload())
        foreign["pid"] = 424242
        self.write_lock(foreign)
        self.assertEqual(a.release().exit_code, EXIT_OK)
        self.assertTrue(self.lock_path.exists())
        self.assertEqual(self.payload()["pid"], 424242)

    def test_release_idempotent_and_without_hold(self):
        a = self.make_lock()
        self.assertEqual(a.release().reason, "not-held")
        a.acquire()
        self.assertEqual(a.release().exit_code, EXIT_OK)
        self.assertEqual(a.release().reason, "already-released")

    def test_concurrent_threads_single_winner(self):              # 例7 线程并发
        results = []
        barrier = threading.Barrier(8)

        def worker():
            lk = self.make_lock(is_alive=lambda pid, start: True)
            barrier.wait()
            results.append(lk.acquire().exit_code)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(results.count(EXIT_OK), 1)
        self.assertEqual(results.count(EXIT_COLLISION), 7)

    def test_concurrent_processes_single_winner(self):            # 例8 多进程并发
        procs = [self.spawn_probe(hold=5.0) for _ in range(4)]
        results = [self.probe_result(p) for p in procs]
        codes = [rc for rc, _payload, _out, _err in results]
        self.assertEqual(codes.count(EXIT_OK), 1, codes)
        self.assertEqual(codes.count(EXIT_COLLISION), 3, codes)
        winner = [p["pid"] for rc, p, _o, _e in results if rc == EXIT_OK][0]
        collisions = [e for e in self.events() if e["type"] == EVENT_LOCK_COLLISION]
        self.assertEqual(len(collisions), 3)
        self.assertTrue(all(e["payload"]["incumbent_pid"] == winner for e in collisions))

    def test_toctou_two_challengers_single_takeover(self):        # 例9 TOCTOU（择优并入）
        """TOCTOU 回归（WO-CENSUS-20261013-001）：两进程同时对【过期孤儿锁】接管，
        恰一进程真正持锁（禁双持有）；败者让位，且不得误删胜者的新锁。"""
        self.write_lock("999999")                                  # 旧格式孤儿锁
        self.write_instance(self.fresh_record(999999, time.monotonic() - 2000))   # 已过期
        procs = [self.spawn_probe(hold=6.0) for _ in range(2)]
        payload = self.wait_payload()                              # 胜者锁在位且为完整 JSON
        results = [self.probe_result(p) for p in procs]
        codes = [rc for rc, _payload, _out, _err in results]
        self.assertEqual(codes.count(EXIT_OK), 1, codes)           # 恰一进程持锁
        self.assertIn(codes[1 - codes.index(EXIT_OK)],
                      (EXIT_LOCK_FAILURE, EXIT_COLLISION, EXIT_REFUSED), codes)
        self.assertIsInstance(payload.get("pid"), int)
        self.assertNotEqual(payload["pid"], 999999)
        # 真正完成的获锁只有一次（复核未通过的进程不会留下 lock_acquired）
        self.assertEqual(len(self.events_of(EVENT_LOCK_ACQUIRED)), 1)
        self.assertEqual(self.events_of(EVENT_LOCK_ACQUIRED)[0]["payload"]["pid"],
                         payload["pid"])
        backups = list(self.lock_path.parent.glob("guardian.lock.bak-*"))
        self.assertTrue(backups)
        self.assertTrue(all(b.read_text(encoding="utf-8") == "999999" for b in backups))

    def wait_payload(self, timeout: float = 60.0):
        """等到锁文件出现且为**完整 JSON 整包**（旧格式纯 pid 或发布瞬间半截读不算）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                data = self.payload()
            except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
                data = None
            if isinstance(data, dict):
                return data
            time.sleep(0.05)
        self.fail("锁文件未在超时内出现为完整 JSON")


# ── §6.5 TTL 新鲜度 / §6.8 强接协议 / §8 异常退出码 ────────────────────

def foreign_payload(pid=424242, mono_ts=1000.0, host="FAR", version="1.0.0"):
    return {"pid": pid, "start_time": now_iso(), "version": version, "host": host,
            "mono_ts": mono_ts, "wall_ts": now_iso()}


class TestTtlAndTakeover(LockTestBase):

    def test_dead_incumbent_within_ttl_refused(self):
        self.write_lock(foreign_payload(mono_ts=self.clock[0]))
        self.write_instance(self.fresh_record(424242, self.clock[0]))
        self.clock[0] += 10                                   # 远小于 ttl=900
        out = []
        lock = self.make_lock(out=out.append)
        res = lock.acquire()
        self.assertEqual(res.exit_code, EXIT_REFUSED)
        self.assertEqual(lock.failure_reason, "refused-within-ttl")
        self.assertEqual(self.payload()["pid"], 424242)       # 锁未被夺
        self.assertEqual([e for e in self.events() if e["type"] == EVENT_TAKEOVER], [])
        self.assertEqual(list(self.lock_path.parent.glob("guardian.lock.bak-*")), [])
        self.assertTrue(any("REFUSED" in line for line in out), out)
        self.assertTrue(any("--force-takeover --yes" in line for line in out), out)

    def test_dead_incumbent_expired_auto_takeover(self):
        self.write_lock(foreign_payload(mono_ts=self.clock[0]))
        self.write_instance(self.fresh_record(424242, self.clock[0]))
        self.clock[0] += 901                                  # > ttl=900 → 过期
        lock = self.make_lock()
        res = lock.acquire()
        self.assertEqual(res.exit_code, EXIT_OK)
        takeover = [e for e in self.events() if e["type"] == EVENT_TAKEOVER]
        self.assertEqual(len(takeover), 1)
        self.assertEqual(takeover[0]["payload"]["reason"], "ttl_expired")
        self.assertEqual(takeover[0]["payload"]["prev_pid"], 424242)
        dump = takeover[0]["payload"]["dump"]
        for field in ("prev_pid", "host", "alive", "version", "start_time",
                      "last_beat_age_s", "lock_age_s"):
            self.assertIn(field, dump)
        self.assertEqual(dump["prev_pid"], 424242)
        self.assertFalse(dump["alive"])
        self.assertEqual(dump["version"], "1.0.0")
        self.assertEqual(self.payload()["pid"], os.getpid())
        acquired = [e for e in self.events() if e["type"] == EVENT_LOCK_ACQUIRED][0]
        self.assertEqual(acquired["payload"]["migrated_from"], "ttl_expired")
        self.assertEqual(len(list(self.lock_path.parent.glob("guardian.lock.bak-*"))), 1)
        lock.release()

    def test_freshness_falls_back_to_lock_mono_ts(self):
        """§6.5 实例记录缺失 → 兜底用锁内 mono_ts。"""
        self.write_lock(foreign_payload(mono_ts=self.clock[0] - 1000))
        lock = self.make_lock()
        self.assertEqual(lock.acquire().exit_code, EXIT_OK)
        self.assertEqual([e for e in self.events() if e["type"] == EVENT_TAKEOVER][0]
                         ["payload"]["reason"], "ttl_expired")
        lock.release()

    def test_no_freshness_data_refused(self):
        payload = foreign_payload()
        payload.pop("mono_ts")                                # 无 mono_ts，且无实例记录
        self.write_lock(payload)
        out = []
        lock = self.make_lock(out=out.append)
        self.assertEqual(lock.acquire().exit_code, EXIT_REFUSED)
        self.assertTrue(any("无新鲜度数据" in line for line in out), out)
        self.assertEqual(self.payload()["pid"], 424242)

    def test_negative_mono_age_stale_wall_auto_takeover(self):
        """WO-OPS-20261025-001 事故场景：mono 纪元复位（mono_ts 在未来）但 wall 时间戳
        陈旧（>ttl）→ 以 wall 年龄判定过期，自动接管（不再永久拒接管）。"""
        stale_wall = now_iso(time.time() - 2 * 86400)          # 2 天前
        payload = foreign_payload(mono_ts=self.clock[0] + 5000)  # mono 在未来 = 纪元复位
        payload["wall_ts"] = stale_wall
        self.write_lock(payload)
        self.write_instance(self.fresh_record(424242, self.clock[0] + 5000,
                                              last_beat_wall=stale_wall))
        lock = self.make_lock()
        self.assertEqual(lock.acquire().exit_code, EXIT_OK)
        self.assertEqual([e for e in self.events() if e["type"] == EVENT_TAKEOVER][0]
                         ["payload"]["reason"], "ttl_expired")
        lock.release()

    def test_negative_mono_age_fresh_wall_refused_normally(self):
        """mono 纪元复位但 wall 心跳确实新鲜（≤ttl）→ 仍按 dead_but_fresh 拒接管，
        且年龄已转为正值，不再出现『主机重启』提示。"""
        self.write_lock(foreign_payload(mono_ts=self.clock[0] + 5000))
        self.write_instance(self.fresh_record(424242, self.clock[0] + 5000))
        out = []
        lock = self.make_lock(out=out.append)
        self.assertEqual(lock.acquire().exit_code, EXIT_REFUSED)
        self.assertTrue(any("dead_but_fresh" in line for line in out), out)
        self.assertFalse(any("主机重启" in line for line in out), out)
        self.assertEqual(self.payload()["pid"], 424242)         # 未接管

    def test_negative_age_no_wall_data_keeps_reboot_note(self):
        """mono 纪元复位且完全无 wall 数据 → 维持负年龄保守拒接管 + 提示人工确认。"""
        payload = foreign_payload(mono_ts=self.clock[0] + 5000)
        payload.pop("wall_ts")
        self.write_lock(payload)
        self.write_instance(self.fresh_record(424242, self.clock[0] + 5000,
                                              last_beat_wall=""))
        out = []
        lock = self.make_lock(out=out.append)
        self.assertEqual(lock.acquire().exit_code, EXIT_REFUSED)
        self.assertTrue(any("主机重启" in line for line in out), out)

    def test_force_takeover_alone_prints_dump_and_refuses(self):
        self.write_lock(foreign_payload(mono_ts=self.clock[0]))
        self.write_instance(self.fresh_record(424242, self.clock[0]))
        out = []
        lock = self.make_lock(out=out.append)
        res = lock.acquire(force_takeover=True)
        self.assertEqual(res.exit_code, EXIT_REFUSED)
        self.assertIn("prev_pid", res.dump)
        self.assertTrue(any("INCUMBENT-DUMP" in line for line in out), out)
        self.assertTrue(any("缺 --yes" in line for line in out), out)
        self.assertEqual(self.payload()["pid"], 424242)        # 未接管

    def test_force_takeover_with_yes_takes_over(self):
        self.write_lock(foreign_payload(mono_ts=self.clock[0]))
        self.write_instance(self.fresh_record(424242, self.clock[0]))
        lock = self.make_lock()
        res = lock.acquire(force_takeover=True, yes=True)
        self.assertEqual(res.exit_code, EXIT_OK)
        takeover = [e for e in self.events() if e["type"] == EVENT_TAKEOVER][0]
        self.assertEqual(takeover["payload"]["reason"], "force")
        self.assertEqual(takeover["payload"]["prev_pid"], 424242)
        self.assertEqual(self.payload()["pid"], os.getpid())
        lock.release()

    def test_force_takeover_single_flag_when_yes_not_required(self):
        self.write_lock(foreign_payload(mono_ts=self.clock[0]))
        self.write_instance(self.fresh_record(424242, self.clock[0]))
        lock = self.make_lock(force_takeover_requires_yes=False)
        self.assertEqual(lock.acquire(force_takeover=True).exit_code, EXIT_OK)
        self.assertEqual([e for e in self.events() if e["type"] == EVENT_TAKEOVER][0]
                         ["payload"]["reason"], "force")
        lock.release()

    def test_alive_incumbent_never_taken_over_even_forced(self):
        self.write_lock(foreign_payload(mono_ts=self.clock[0] - 5000))
        self.write_instance(self.fresh_record(424242, self.clock[0] - 5000))
        lock = self.make_lock(is_alive=lambda pid, start: True)
        self.assertEqual(lock.acquire(force_takeover=True, yes=True).exit_code, EXIT_COLLISION)
        self.assertEqual(self.payload()["pid"], 424242)

    def test_lock_dir_unwritable_exit2(self):
        from unittest import mock
        err = []
        lock = self.make_lock()
        lock._err = err.append
        with mock.patch.object(lock, "_write_lock_tmp", return_value=None):
            res = lock.acquire()
        self.assertEqual(res.exit_code, EXIT_LOCK_FAILURE)
        self.assertTrue(any("锁目录不可写" in line for line in err), err)

    def test_claim_unusable_exit2(self):
        """锁文件不可用（注入 _try_claim 打不开）→ exit 2，不静默续跑。"""
        from unittest import mock
        lock = self.make_lock()
        with mock.patch.object(lock, "_try_claim", return_value=(False, "unusable")):
            res = lock.acquire()
        self.assertEqual(res.exit_code, EXIT_LOCK_FAILURE)
        self.assertIn("锁文件不可用", res.message)

    def test_claim_falls_back_when_hardlink_unsupported(self):
        """文件系统不支持硬链接 → 降级 O_EXCL + 整包写入，仍原子排他。"""
        import errno as _errno
        from unittest import mock
        lock = self.make_lock()
        real_link = os.link

        def no_link(src, dst, **kwargs):
            raise OSError(_errno.EPERM, "hardlink unsupported")

        with mock.patch("src.core.instance_lock.os.link", side_effect=no_link):
            res = lock.acquire()
        self.assertEqual(res.exit_code, EXIT_OK)
        self.assertEqual(self.payload()["pid"], os.getpid())     # 内容整包可见
        self.assertTrue(real_link is not None)
        lock.release()

    def test_no_tmp_residue_after_acquire(self):
        """获锁后锁目录不得残留 <lock>.tmp.<pid> 中间文件。"""
        lock = self.make_lock()
        lock.acquire()
        residue = [p.name for p in self.lock_path.parent.iterdir()
                   if ".tmp." in p.name]
        self.assertEqual(residue, [])
        lock.release()

    def test_takeover_yields_when_lock_content_changed(self):
        """TOCTOU 闭合：判定后锁内容易主（他人已接管且健在）→ 让位撞锁，绝不误删他人新锁。"""
        self.write_lock("999999")
        lock = self.make_lock(is_alive=lambda pid, start: True)
        foreign = {"pid": 777001, "start_time": now_iso(), "version": "x", "host": "H2",
                   "mono_ts": self.clock[0], "wall_ts": now_iso()}
        real_read = lock.read_lock

        def read_then_swap():
            payload, reason, complete = real_read()
            self.write_lock(foreign)         # 模拟他人在判定窗口内完成接管
            return payload, reason, complete

        with mock.patch.object(lock, "read_lock", side_effect=read_then_swap):
            res = lock.acquire()
        self.assertEqual(res.exit_code, EXIT_COLLISION)
        self.assertEqual(res.reason, "collision")
        self.assertEqual(self.payload()["pid"], 777001)          # 他人锁未被删
        self.assertEqual([e for e in self.events() if e["type"] == EVENT_TAKEOVER], [])
        self.assertEqual(list(self.lock_path.parent.glob("guardian.lock.bak-*")), [])

    def test_takeover_yields_when_lock_disappears(self):
        """复核时锁文件已被删除/不可解析（他方正处接管窗口）→ 保守让位 exit 2。"""
        lock = self.make_lock()
        legacy = ({"pid": 999999, "start_time": "", "version": "", "host": ""},
                  "legacy", False)
        missing = (None, "no-lock-file", False)
        self.write_lock("999999")
        with mock.patch.object(lock, "read_lock", side_effect=[legacy, missing]):
            res = lock.acquire()
        self.assertEqual(res.exit_code, EXIT_LOCK_FAILURE)
        self.assertEqual(res.reason, "content-changed")

    def test_takeover_intent_stale_is_cleaned(self):
        """接管意图锁陈旧（>30s，持有者已崩溃）→ 清理后仍可完成接管。"""
        self.write_lock("999999")
        intent = self.lock_path.with_name(self.lock_path.name + ".takeover")
        intent.parent.mkdir(parents=True, exist_ok=True)
        intent.write_text("99999", encoding="utf-8")
        stale = time.time() - 3600
        os.utime(intent, (stale, stale))
        lock = self.make_lock()
        self.assertEqual(lock.acquire().exit_code, EXIT_OK)
        self.assertFalse(intent.exists())                        # 意图锁已释放
        lock.release()

    def test_claim_confirm_failure_yields(self):
        """获锁复核未通过（锁被并发接管者替换）→ exit 2，且不留 lock_acquired 痕迹。"""
        lock = self.make_lock()
        with mock.patch.object(lock, "_confirm_hold", return_value=False):
            res = lock.acquire()
        self.assertEqual(res.exit_code, EXIT_LOCK_FAILURE)
        self.assertEqual(res.reason, "evicted-on-claim")
        self.assertFalse(lock.held)
        self.assertEqual([e for e in self.events() if e["type"] == EVENT_LOCK_ACQUIRED], [])
        self.assertFalse(self.instance_path.exists())

    def test_takeover_backup_failure_exit2(self):
        """§6.9 备份失败 → 禁止直接覆盖旧文件，放弃接管 exit 2。"""
        from unittest import mock
        self.write_lock(foreign_payload(mono_ts=self.clock[0] - 5000))
        lock = self.make_lock()
        with mock.patch.object(lock, "_backup_lock", return_value=None):
            res = lock.acquire()
        self.assertEqual(res.exit_code, EXIT_LOCK_FAILURE)
        self.assertEqual(res.reason, "backup-failed")
        self.assertEqual(self.payload()["pid"], 424242)        # 旧锁原样保留

    def test_takeover_retry_failure_exit2(self):
        """§5 接管后原子创建仅一次重试，再败 exit 2。"""
        self.write_lock("999999")
        lock = self.make_lock()
        with mock.patch.object(lock, "_try_claim",
                               side_effect=[(False, "exists"), (False, "unusable")]):
            res = lock.acquire()
        self.assertEqual(res.exit_code, EXIT_LOCK_FAILURE)
        self.assertIn("retry-claim-failed", res.reason)

    def test_disabled_config_skips_lock(self):
        out = []
        lock = self.make_lock(enabled=False, out=out.append)
        res = lock.acquire()
        self.assertEqual(res.exit_code, EXIT_OK)
        self.assertEqual(res.reason, "disabled")
        self.assertFalse(self.lock_path.exists())
        self.assertEqual(self.events(), [])

    def test_acquire_twice_returns_cached_result(self):
        lock = self.make_lock()
        first = lock.acquire()
        self.assertEqual(first.exit_code, EXIT_OK)
        second = lock.acquire()
        self.assertEqual(second.exit_code, EXIT_OK)
        self.assertIs(second, first)              # 已持有 → 直接返回既有结果

    def test_config_summary_logs_actual_values(self):
        out = []
        lock = self.make_lock(ttl=17, heartbeat=3, out=out.append)
        line = lock.log_startup()
        self.assertIn("ttl=17s", line)
        self.assertIn("heartbeat=3s", line)
        self.assertIn("CONFIG", line)
        self.assertEqual(out[-1], line)


# ── §6.5 心跳 / §6.3 实例记录 / §6.4 事件流 ────────────────────────────

class TestHeartbeatAndRegistry(LockTestBase):

    def test_tick_renews_last_beat(self):
        lock = self.make_lock()
        lock.acquire()
        before = json.loads(self.instance_path.read_text(encoding="utf-8"))["last_beat_mono"]
        self.clock[0] += 60
        summary = lock.tick()
        self.assertTrue(summary["renewed"])
        self.assertEqual(summary["replayed"], 0)
        self.assertEqual(summary["outage_s"], 0.0)
        after = json.loads(self.instance_path.read_text(encoding="utf-8"))
        self.assertEqual(after["last_beat_mono"], self.clock[0])
        self.assertGreater(after["last_beat_mono"], before)
        self.assertEqual(after["status"], "active")
        self.assertEqual([e["type"] for e in self.events()], [EVENT_LOCK_ACQUIRED])
        lock.release()

    def test_tick_self_heals_deleted_instance_record(self):
        lock = self.make_lock()
        lock.acquire()
        self.instance_path.unlink()
        self.clock[0] += 5
        self.assertTrue(lock.tick()["renewed"])
        record = json.loads(self.instance_path.read_text(encoding="utf-8"))
        self.assertEqual(record["pid"], os.getpid())
        self.assertEqual(record["last_beat_mono"], self.clock[0])
        lock.release()

    def test_renew_false_without_hold(self):
        lock = self.make_lock()
        self.write_instance(self.fresh_record(424242, self.clock[0]))
        self.assertFalse(lock.renew())

    def test_renew_detects_eviction(self):
        """锁被他人接管 → 心跳判被驱逐：记 lock_evicted、让位、绝不删除他人锁。"""
        lock = self.make_lock(is_alive=lambda pid, start: True)
        lock.acquire()
        foreign = dict(self.payload())
        foreign["pid"] = 777001
        foreign["mono_ts"] = self.clock[0] + 1
        self.write_lock(foreign)
        self.assertFalse(lock.renew())
        self.assertTrue(lock.evicted)
        self.assertEqual([e["type"] for e in self.events()][-1], "lock_evicted")
        self.assertFalse(lock.renew())                      # 事件不重复登记
        self.assertEqual(len([e for e in self.events() if e["type"] == "lock_evicted"]), 1)
        lock.release()
        self.assertEqual(self.payload()["pid"], 777001)     # 他人锁原样保留

    def test_renew_detects_lock_file_removed(self):
        lock = self.make_lock()
        lock.acquire()
        self.lock_path.unlink()
        self.assertFalse(lock.renew())
        self.assertTrue(lock.evicted)

    def test_heartbeat_start_and_ensure_alive_restart(self):
        lock = self.make_lock(heartbeat=30)
        lock.acquire()
        thread = lock.start_heartbeat()
        self.assertIsNotNone(thread)
        self.assertTrue(thread.is_alive())
        self.assertIs(lock.start_heartbeat(), thread)      # 幂等：已在位不重启
        self.assertFalse(lock.ensure_heartbeat_alive())    # 在位 → 不重启
        lock.stop_heartbeat()
        self.assertTrue(lock.ensure_heartbeat_alive())     # 死亡 → 自重启 + 记事件（§8）
        self.assertIn("heartbeat_restart", [e["type"] for e in self.events()])
        lock.stop_heartbeat()
        lock.release()

    def test_heartbeat_loop_updates_beat_in_background(self):
        lock = self.make_lock(heartbeat=1, clock_mono=time.monotonic)
        lock.acquire()
        first = json.loads(self.instance_path.read_text(encoding="utf-8"))["last_beat_mono"]
        lock.start_heartbeat()
        deadline = time.time() + 5
        later = first
        while time.time() < deadline and later <= first:
            time.sleep(0.2)
            later = json.loads(self.instance_path.read_text(encoding="utf-8"))["last_beat_mono"]
        lock.stop_heartbeat()
        lock.release()
        self.assertGreater(later, first)

    def test_start_heartbeat_disabled_returns_none(self):
        lock = self.make_lock(enabled=False)
        self.assertIsNone(lock.start_heartbeat())
        self.assertFalse(lock.ensure_heartbeat_alive())

    def test_registry_store_owner_guards(self):
        store = RegistryStore(self.registry_dir, self.repo, host="H",
                              clock_mono=lambda: self.clock[0])
        record = store.instance_record(pid=111, version="1.0", start_time=now_iso(),
                                       lock_path=self.lock_path)
        self.assertTrue(store.write_instance(record))
        self.assertEqual(store.read_instance()["pid"], 111)
        self.assertFalse(store.set_status("stopping", 222))    # 非本进程 → 不改
        self.assertFalse(store.delete_instance(222))           # 非本进程 → 不删
        self.assertTrue(store.set_status("stopping", 111))
        self.assertEqual(store.read_instance()["status"], "stopping")
        self.assertTrue(store.delete_instance(111))
        self.assertTrue(store.delete_instance(111))            # 不存在 → 视为成功
        self.assertIsNone(store.read_instance())
        self.assertEqual(store.outage_seconds, 0.0)

    def test_registry_store_read_instance_invalid(self):
        store = RegistryStore(self.registry_dir, self.repo)
        self.assertIsNone(store.read_instance())               # 不存在
        self.instance_path.parent.mkdir(parents=True, exist_ok=True)
        self.instance_path.write_text("{bad", encoding="utf-8")
        self.assertIsNone(store.read_instance())


# ── §8 降级与 Fallback ────────────────────────────────────────────────

class TestFallback(LockTestBase):

    @property
    def fallback_path(self) -> Path:
        return self.repo / "output" / "state" / "guardian_lock.fallback.jsonl"

    def block_registry(self) -> None:
        """把 registry_dir 位置占成「文件」→ 目录创建/写入必失败（模拟 registry 不可写）。"""
        shutil.rmtree(self.registry_dir, ignore_errors=True)
        self.registry_dir.parent.mkdir(parents=True, exist_ok=True)
        self.registry_dir.write_text("blocked", encoding="utf-8")

    def unblock_registry(self) -> None:
        self.registry_dir.unlink()

    def test_registry_unwritable_keeps_lock_and_falls_back(self):
        self.block_registry()
        lock = self.make_lock()
        res = lock.acquire()
        self.assertEqual(res.exit_code, EXIT_OK)               # §8：锁已持有，不退出
        self.assertTrue(lock.held)
        self.assertFalse(self.events_path.exists())
        lines = read_jsonl(self.fallback_path)
        self.assertEqual([e["type"] for e in lines],
                         ["registry_fallback", EVENT_LOCK_ACQUIRED])
        self.clock[0] += 10
        self.assertGreater(lock.registry.outage_seconds, 0)
        lock.release()

    def test_fallback_replayed_after_recovery(self):
        self.block_registry()
        lock = self.make_lock()
        lock.acquire()
        self.unblock_registry()
        self.clock[0] += 60
        summary = lock.tick()
        self.assertEqual(summary["replayed"], 2)               # §8 恢复后补写 pending 行
        self.assertEqual([e["type"] for e in self.events()],
                         [EVENT_REGISTRY_FALLBACK, EVENT_LOCK_ACQUIRED,
                          EVENT_REGISTRY_RECOVERED])
        self.assertFalse(self.fallback_path.exists())
        self.assertEqual(lock.registry.outage_seconds, 0.0)
        lock.release()

    def test_escalation_after_24h_outage(self):
        self.block_registry()
        calls = []
        lock = self.make_lock(escalate=calls.append)
        lock.acquire()
        self.clock[0] += 86401                                  # 越过 24h
        lock.tick()
        self.assertEqual(len(calls), 1)
        self.assertGreaterEqual(calls[0]["outage_s"], 86400)
        outage = [e for e in read_jsonl(self.fallback_path)
                  if e["type"] == EVENT_REGISTRY_OUTAGE]
        self.assertEqual(len(outage), 1)
        lock.release()

    def test_escalation_callback_exception_is_swallowed(self):
        self.block_registry()

        def boom(_payload):
            raise RuntimeError("mail down")

        lock = self.make_lock(escalate=boom)
        lock.acquire()
        self.clock[0] += 86401
        lock.tick()                                             # 不得抛出
        lock.release()

    def test_retry_fallback_noop_when_healthy(self):
        lock = self.make_lock()
        lock.acquire()
        self.assertEqual(lock.registry.retry_fallback(), 0)
        lock.release()


# ── §6.7 --check-lock 只读诊断 / §6.10 退出保险 ────────────────────────

class TestStatusAndCleanup(LockTestBase):

    def test_status_free(self):
        state = self.make_lock().status()
        self.assertEqual(state["state"], "free")
        self.assertEqual(state["exit_code"], EXIT_OK)
        self.assertEqual(state["schema"], LOCK_SCHEMA)
        self.assertTrue(state["readonly"])

    def test_status_held_by_live_foreign(self):
        self.write_lock(foreign_payload(mono_ts=self.clock[0]))
        state = self.make_lock(is_alive=lambda pid, start: True).status()
        self.assertEqual(state["state"], "held")
        self.assertEqual(state["exit_code"], EXIT_COLLISION)
        self.assertTrue(state["holder"]["alive"])
        self.assertTrue(state["holder"]["within_ttl"])
        self.assertEqual(state["holder"]["pid"], 424242)

    def test_status_held_by_self(self):
        lock = self.make_lock(is_alive=lambda pid, start: True)
        lock.acquire()
        state = lock.status()
        self.assertEqual(state["state"], "held-by-self")
        self.assertEqual(state["exit_code"], EXIT_OK)
        lock.release()

    def test_status_stale_and_orphan(self):
        self.write_lock(foreign_payload(mono_ts=self.clock[0] - 5000))
        stale = self.make_lock().status()
        self.assertEqual(stale["state"], "stale")
        self.assertEqual(stale["exit_code"], EXIT_OK)
        self.assertFalse(stale["holder"]["within_ttl"])
        self.write_lock("999999")
        orphan = self.make_lock().status()
        self.assertEqual(orphan["state"], "orphan")
        self.assertEqual(orphan["exit_code"], EXIT_OK)

    def test_status_unreadable_is_conservative(self):
        from unittest import mock
        lock = self.make_lock()
        with mock.patch.object(lock, "read_lock_once",
                               return_value=(None, "unreadable", False)):
            state = lock.status()
        self.assertEqual(state["state"], "unreadable")
        self.assertEqual(state["exit_code"], EXIT_COLLISION)   # 宁可不让位

    def test_check_lock_function_and_json(self):
        cfg = self.make_lock().config
        out = []
        self.assertEqual(check_lock(self.lock_path, config=cfg, repo_dir=self.repo,
                                    out=out.append), EXIT_OK)
        self.assertTrue(any("state=free" in line for line in out), out)
        self.write_lock(foreign_payload(mono_ts=self.clock[0]))
        out2 = []
        code = check_lock(self.lock_path, config=cfg, repo_dir=self.repo,
                          is_alive=lambda pid, start: True, as_json=True, out=out2.append)
        self.assertEqual(code, EXIT_COLLISION)
        self.assertEqual(json.loads(out2[-1])["state"], "held")

    def test_install_exit_cleanup_signal_chain_and_double_clear(self):
        lock = self.make_lock()
        lock.acquire()
        chain_calls = []
        watched = [sig for sig in (signal.SIGTERM, signal.SIGINT,
                                   getattr(signal, "SIGBREAK", None)) if sig is not None]
        saved = {sig: signal.getsignal(sig) for sig in watched}
        signal.signal(signal.SIGINT, lambda signum, frame: chain_calls.append(signum))
        try:
            lock.install_exit_cleanup()
            handler = signal.getsignal(signal.SIGINT)
            lock.install_exit_cleanup()                        # 幂等
            with self.assertRaises(SystemExit) as ctx:
                handler(signal.SIGINT, None)
            self.assertEqual(ctx.exception.code, EXIT_OK)
        finally:
            for sig, previous in saved.items():
                signal.signal(sig, previous)
        self.assertEqual(chain_calls, [signal.SIGINT])         # 链式调用既有停机开关
        self.assertFalse(self.lock_path.exists())              # 双清
        self.assertFalse(self.instance_path.exists())
        self.assertEqual([e["type"] for e in self.events()][-1], EVENT_LOCK_RELEASED)
        self.assertEqual(self.events()[-1]["payload"]["reason"], f"signal:{signal.SIGINT}")

    def test_install_exit_cleanup_without_signals(self):
        lock = self.make_lock()
        lock.acquire()
        lock.install_exit_cleanup(handle_signals=False)
        lock._atexit_release()
        self.assertFalse(self.lock_path.exists())

    def test_atexit_cleanup_releases_with_reason(self):
        lock = self.make_lock()
        lock.acquire()
        lock.set_exit_reason("unit-test-atexit")
        lock._atexit_release()
        self.assertFalse(self.lock_path.exists())
        self.assertEqual(self.events()[-1]["payload"]["reason"], "unit-test-atexit")

    def test_atexit_cleanup_error_is_reported(self):
        from unittest import mock
        lock = self.make_lock()
        lock.acquire()
        err = []
        lock._err = err.append
        with mock.patch.object(lock, "release", side_effect=RuntimeError("boom")):
            lock._atexit_release()
        self.assertTrue(any("atexit 双清失败" in line for line in err), err)


if __name__ == "__main__":
    unittest.main()