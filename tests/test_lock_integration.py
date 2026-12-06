# ============================================
# Author: AKO_studio
# Agent: AKO_cluster_guardian_agent
# Tests for: 单实例锁集成场景（WO-006 白皮书 §10）
# 场景: ①并发双启动 ②kill -9 后拒接与过期接（含强接协议）③正常退出双清
#       全部以**真实子进程**跑；另含 main.py daemon 接线（获取/撞锁/优雅退出）验证。
# ============================================

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).parent.parent
sys.path.insert(0, str(REPO))

from src.core.instance_lock import (  # noqa: E402
    EVENT_LOCK_ACQUIRED, EVENT_LOCK_COLLISION, EVENT_LOCK_RELEASED, EVENT_TAKEOVER,
    EXIT_COLLISION, EXIT_OK, EXIT_REFUSED, INSTANCE_RECORD_BASENAME,
)

PROBE = Path(__file__).parent / "_lock_probe.py"
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


def read_jsonl(path: Path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def card_version():
    """从 AKO_agent_card.yaml 读版本号（去 v 前缀），避免与版本卡漂移。"""
    card = REPO / "AKO_agent_card.yaml"
    for line in card.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("version:"):
            return line.split(":", 1)[1].strip().strip('"').strip("'").lstrip("v")
    raise AssertionError("AKO_agent_card.yaml 缺 version 字段")


class TestLockIntegration(unittest.TestCase):
    """§10 三场景：真实子进程 + 隔离工作区（不动仓库 output、不动现网 registry）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ako_wo006_it_"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo = self.tmp / "repo"
        self.repo.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.repo / "output" / "state" / "guardian.lock"
        self.registry_dir = self.tmp / "registry_db"
        self.stop_file = self.tmp / "stop.signal"
        self.procs = []
        self.addCleanup(self.cleanup_procs)

    # ── 基础设施 ─────────────────────────────────────────────────

    def cleanup_procs(self):
        """进程树清理（Windows 下 python.exe 为 launcher，须连子进程一并回收）。"""
        for proc in self.procs:
            if proc.poll() is not None:
                continue
            if os.name == "nt":
                try:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                   capture_output=True, timeout=30)
                except (OSError, subprocess.SubprocessError):   # pragma: no cover
                    proc.kill()
            else:                                                # pragma: no cover - POSIX
                proc.kill()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:                    # pragma: no cover
                pass

    def env(self):
        return {**os.environ, "PYTHONIOENCODING": "utf-8",
                "AKO_GUARDIAN_LOCK_PATH": str(self.lock_path),
                "AKO_GUARDIAN_REGISTRY_DIR": str(self.registry_dir),
                # 本测试用真实仓库跑 daemon，禁用工单收件扫描，避免写生产 output
                "AKO_GUARDIAN_DISABLE_WO_INTAKE": "1"}

    def spawn_probe(self, *, ttl=900, hold=0.0, force=False, yes=False):
        cmd = [sys.executable, str(PROBE), "--lock", str(self.lock_path),
               "--registry", str(self.registry_dir), "--repo", str(self.repo),
               "--ttl", str(ttl), "--hold", str(hold), "--stop-file", str(self.stop_file)]
        if force:
            cmd.append("--force-takeover")
        if yes:
            cmd.append("--yes")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", env=self.env(),
                                creationflags=CREATE_NEW_PROCESS_GROUP)
        self.procs.append(proc)
        return proc

    def spawn_main_daemon(self, config_path: Path):
        """真实 main.py daemon 模式（沙箱内 AKO_hub 缺失 → 心跳客户端自动降级，不碰现网）。"""
        proc = subprocess.Popen(
            [sys.executable, str(REPO / "main.py"), "--mode", "daemon",
             "--patrol-interval-seconds", "0", "--active-duty-config", str(config_path)],
            cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=self.env(),
            creationflags=CREATE_NEW_PROCESS_GROUP)
        self.procs.append(proc)
        return proc

    @staticmethod
    def probe_result(proc, timeout=180):
        out, err = proc.communicate(timeout=timeout)
        lines = [line for line in out.splitlines() if line.startswith("{")]
        payload = json.loads(lines[-1]) if lines else {}
        return proc.returncode, payload, out, err

    def wait_for(self, predicate, timeout=60.0, note=""):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                value = predicate()
            except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
                value = None
            if value:
                return value
            time.sleep(0.05)
        self.fail(f"等待超时: {note or predicate}")

    def wait_ready(self):
        """等待一次获锁**完全落地**：锁文件为完整 JSON 且实例记录已就位（pid 一致）。

        注：锁文件在 §5 原子创建瞬间即可见，而实例记录是之后一步写的，
        故「就绪」须两者齐备，避免测试抢跑。
        """
        def ready():
            payload = json.loads(self.lock_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return None
            record = json.loads(self.instance_path.read_text(encoding="utf-8"))
            return payload if record.get("pid") == payload.get("pid") else None
        return self.wait_for(ready, note="锁 + 实例记录就位")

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

    def hard_kill(self, proc) -> None:
        """kill -9 等价：TerminateProcess / SIGKILL —— 不经任何清理，锁文件留作孤儿。

        注：Windows 上 python.exe 可能是 launcher（子进程为真实解释器），故按进程树强杀。
        """
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=30)
        else:                                            # pragma: no cover - POSIX
            proc.kill()
        proc.wait(timeout=30)
        proc.communicate()

    def graceful_stop(self, proc) -> bool:
        """优雅停机：POSIX 走 SIGTERM；Windows 无 POSIX SIGTERM 语义 → 投递 CTRL_BREAK
        （子进程以 CREATE_NEW_PROCESS_GROUP 启动，等价「收到停机信号」）。"""
        try:
            os.kill(proc.pid, signal.SIGTERM if os.name != "nt" else signal.CTRL_BREAK_EVENT)
            return True
        except (OSError, AttributeError, ValueError):        # pragma: no cover - 受限环境
            self.stop_file.write_text("stop", encoding="utf-8")
            return False

    def write_active_duty_config(self) -> Path:
        """daemon 用隔离配置：巡逻时间排到 30 分钟后（测试窗口内必不触发），演练模式。"""
        scheduled = (datetime.now() + timedelta(minutes=30)).strftime("%H:%M")
        netwatch = (self.tmp / "no_netwatch").as_posix()      # YAML 双引号内不得出现反斜杠
        path = self.tmp / "guardian_active_duty.yaml"
        path.write_text(
            "meta:\n  author: \"AKO_studio\"\n  version: \"1.0.0\"\n  date: \"2026-10-15\"\n"
            "patrol:\n  interval_hours: 24\n"
            f"  schedule_time: \"{scheduled}\"\n  dry_run: true\n"
            "notification:\n  recipient: \"\"\n"
            f"  netwatch_dir: \"{netwatch}\"\n"
            "audit:\n  dir: output/audit\n  state_dir: output/state\n"
            "  patrol_report_dir: output/patrol\n",
            encoding="utf-8")
        return path

    # ── 场景①：并发双启动 ───────────────────────────────────────

    def test_s1_concurrent_double_start(self):
        """两进程同刻启动 → 恰一 exit 0、另一 exit 3；JSONL 恰一条 lock_collision，
        payload 的 incumbent/challenger pid 指向正确。

        用长 hold + 停止文件收尾：胜者驻留直到败者判定完毕，避免启动抖动导致"错峰不撞"。
        """
        procs = [self.spawn_probe(hold=180.0) for _ in range(2)]
        held = self.wait_ready()                       # 胜者已在位（锁 + 实例记录齐备）
        self.wait_for(lambda: any(p.poll() is not None for p in procs),
                      timeout=120, note="败者让位退出")
        self.stop_file.write_text("stop", encoding="utf-8")    # 令胜者优雅退出
        results = [self.probe_result(p, timeout=120) for p in procs]
        codes = sorted(rc for rc, _p, _o, _e in results)
        self.assertEqual(codes, [EXIT_OK, EXIT_COLLISION], codes)

        winner = [p["pid"] for rc, p, _o, _e in results if rc == EXIT_OK][0]
        loser = [p["pid"] for rc, p, _o, _e in results if rc == EXIT_COLLISION][0]
        self.assertEqual(held["pid"], winner)

        collisions = self.events_of(EVENT_LOCK_COLLISION)
        self.assertEqual(len(collisions), 1)
        self.assertEqual(collisions[0]["payload"],
                         {"incumbent_pid": winner, "challenger_pid": loser})

        loser_out = [o for rc, _p, o, _e in results if rc == EXIT_COLLISION][0]
        self.assertRegex(loser_out,
                         r"\[guardian-lock\] COLLISION incumbent=\d+@\S+ challenger=\d+ ts=\S+ "
                         r"audit=registry_db/events/guardian_lock\.jsonl")
        self.assertEqual(len(self.events_of(EVENT_LOCK_ACQUIRED)), 1)
        self.assertEqual(self.events_of(EVENT_TAKEOVER), [])   # 正常撞锁，无接管

    # ── 场景②：kill -9 后拒接与过期接 ───────────────────────────

    def test_s2a_killed_incumbent_within_ttl_refused(self):
        """强杀 incumbent 后 TTL 内启动 challenger → exit 4，锁未被夺。"""
        holder = self.spawn_probe(hold=600.0)
        held = self.wait_ready()
        self.hard_kill(holder)                                # kill -9：无任何清理
        self.assertTrue(self.lock_path.exists())              # 孤儿锁残留

        rc, res, out, err = self.probe_result(self.spawn_probe())
        self.assertEqual(rc, EXIT_REFUSED, f"stdout={out!r} stderr={err!r}")
        self.assertEqual(res["reason"], "refused_within_ttl")
        self.assertIn("REFUSED", out)
        self.assertEqual(json.loads(self.lock_path.read_text(encoding="utf-8"))["pid"],
                         held["pid"])                         # 锁未被夺
        self.assertEqual(self.events_of(EVENT_TAKEOVER), [])
        self.assertEqual(list(self.lock_path.parent.glob("guardian.lock.bak-*")), [])
        self.assertTrue(self.instance_path.exists())          # 实例记录未被清（仍为孤儿）

    def test_s2b_expired_auto_takeover_real_clock(self):
        """越过 TTL 后启动 → 自动接管，事件 reason=ttl_expired。

        以 ttl=1s 的真实时间流逝等价 15min（避免测试等待 900s；判定逻辑与单位完全相同）。
        """
        holder = self.spawn_probe(ttl=1, hold=600.0)
        held = self.wait_ready()
        self.hard_kill(holder)
        time.sleep(1.6)                                       # 真实时钟越过 TTL
        rc, res, out, err = self.probe_result(self.spawn_probe(ttl=1))
        self.assertEqual(rc, EXIT_OK, f"stdout={out!r} stderr={err!r}")
        takeovers = self.events_of(EVENT_TAKEOVER)
        self.assertEqual(len(takeovers), 1)
        self.assertEqual(takeovers[0]["payload"]["reason"], "ttl_expired")
        self.assertEqual(takeovers[0]["payload"]["prev_pid"], held["pid"])
        self.assertTrue(list(self.lock_path.parent.glob("guardian.lock.bak-*")))
        acquired = self.events_of(EVENT_LOCK_ACQUIRED)[-1]     # 末条为接管者本人
        self.assertEqual(acquired["payload"]["migrated_from"], "ttl_expired")

    def test_s2b2_expired_auto_takeover_backdated_beat(self):
        """默认 15min TTL 路径：实例记录 last_beat_mono 前移至 TTL 之外（真实单调基准）→ 自动接管。"""
        holder = self.spawn_probe(hold=600.0)
        held = self.wait_ready()
        self.hard_kill(holder)
        record = json.loads(self.instance_path.read_text(encoding="utf-8"))
        record["last_beat_mono"] = time.monotonic() - 901     # 模拟 15min 无心跳
        self.instance_path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")

        rc, res, out, err = self.probe_result(self.spawn_probe())   # ttl=900（默认）
        self.assertEqual(rc, EXIT_OK, f"stdout={out!r} stderr={err!r}")
        takeovers = self.events_of(EVENT_TAKEOVER)
        self.assertEqual(takeovers[0]["payload"]["reason"], "ttl_expired")
        self.assertEqual(takeovers[0]["payload"]["prev_pid"], held["pid"])
        self.assertGreater(takeovers[0]["payload"]["dump"]["last_beat_age_s"], 900)

    def test_s2c_force_takeover_protocol(self):
        """--force-takeover 单用只打印 dump 并 exit 4（不接管）；--force-takeover --yes 强接成功且 dump 完整。"""
        holder = self.spawn_probe(hold=600.0)
        held = self.wait_ready()
        self.hard_kill(holder)

        rc1, res1, out1, err1 = self.probe_result(self.spawn_probe(force=True))
        self.assertEqual(rc1, EXIT_REFUSED, f"stdout={out1!r} stderr={err1!r}")
        self.assertIn("INCUMBENT-DUMP", out1)
        self.assertIn("prev_pid", out1)
        self.assertEqual(self.events_of(EVENT_TAKEOVER), [])          # 未接管
        self.assertEqual(json.loads(self.lock_path.read_text(encoding="utf-8"))["pid"],
                         held["pid"])

        rc2, res2, out2, err2 = self.probe_result(self.spawn_probe(force=True, yes=True))
        self.assertEqual(rc2, EXIT_OK, f"stdout={out2!r} stderr={err2!r}")
        takeovers = self.events_of(EVENT_TAKEOVER)
        self.assertEqual(len(takeovers), 1)
        self.assertEqual(takeovers[0]["payload"]["reason"], "force")
        self.assertEqual(takeovers[0]["payload"]["prev_pid"], held["pid"])
        dump = takeovers[0]["payload"]["dump"]
        for field in ("prev_pid", "host", "alive", "version", "start_time",
                      "last_beat_age_s", "lock_age_s"):
            self.assertIn(field, dump)
        self.assertEqual(dump["prev_pid"], held["pid"])
        self.assertFalse(dump["alive"])
        self.assertIsNotNone(dump["last_beat_age_s"])
        self.assertIsNotNone(dump["lock_age_s"])

    # ── 场景③：正常退出双清 ─────────────────────────────────────

    def test_s3_graceful_exit_double_clear(self):
        """收到停机信号 → exit 0；锁文件与实例记录均不存在；JSONL 有 lock_released。"""
        proc = self.spawn_probe(hold=600.0)
        held = self.wait_ready()
        signalled = self.graceful_stop(proc)                  # SIGTERM / CTRL_BREAK
        rc = proc.wait(timeout=60)
        out, err = proc.communicate()
        self.assertEqual(rc, EXIT_OK, f"stdout={out!r} stderr={err!r}")
        self.assertFalse(self.lock_path.exists())             # 双清 · 锁
        self.assertFalse(self.instance_path.exists())         # 双清 · 实例记录
        released = self.events_of(EVENT_LOCK_RELEASED)
        self.assertEqual(len(released), 1)
        reason = released[0]["payload"]["reason"]
        if signalled:
            self.assertTrue(reason.startswith("signal:"), reason)
        else:                                                 # pragma: no cover - 受限环境兜底
            self.assertEqual(reason, "normal")
        self.assertEqual([e["type"] for e in self.events()],
                         [EVENT_LOCK_ACQUIRED, EVENT_LOCK_RELEASED])
        self.assertIn("RELEASED", out)
        self.assertEqual(held["pid"], released[0]["payload"]["pid"])

    # ── main.py daemon 接线（§11）────────────────────────────────

    def test_main_daemon_acquire_collision_and_graceful_exit(self):
        """main.py daemon：获锁 → 撞锁 exit 3（标准文案）→ 优雅退出双清 exit 0。"""
        cfg_path = self.write_active_duty_config()
        first = self.spawn_main_daemon(cfg_path)
        held = self.wait_ready()
        self.assertIsInstance(held["pid"], int)                # daemon 自身持锁
        record = json.loads(self.instance_path.read_text(encoding="utf-8"))
        self.assertEqual(record["pid"], held["pid"])
        self.assertEqual(held["version"], card_version())       # 版本取自 AKO_agent_card.yaml

        second = self.spawn_main_daemon(cfg_path)
        rc, res, out, err = self.probe_result(second, timeout=120)
        self.assertEqual(rc, EXIT_COLLISION, f"stdout={out!r} stderr={err!r}")
        self.assertIn(f"[guardian-lock] COLLISION incumbent={held['pid']}@", out)
        self.assertTrue(self.lock_path.exists())               # incumbent 未受影响

        self.graceful_stop(first)
        self.assertEqual(first.wait(timeout=60), EXIT_OK)
        self.assertFalse(self.lock_path.exists())
        self.assertFalse(self.instance_path.exists())
        self.assertTrue(self.events_of(EVENT_LOCK_RELEASED)[-1]["payload"]["reason"]
                        .startswith("signal:"))

    def test_main_check_lock_exit_codes(self):
        """main.py --check-lock：空闲 → 0；被他人持有 → 3（看门狗闸门语义）。"""
        free = subprocess.run([sys.executable, str(REPO / "main.py"), "--check-lock", "--json"],
                              cwd=str(REPO), capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=self.env(), timeout=60)
        self.assertEqual(free.returncode, EXIT_OK)
        self.assertEqual(json.loads(free.stdout.strip().splitlines()[-1])["state"], "free")

        holder = self.spawn_probe(hold=600.0)
        self.wait_ready()
        busy = subprocess.run([sys.executable, str(REPO / "main.py"), "--check-lock"],
                              cwd=str(REPO), capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=self.env(), timeout=60)
        self.assertEqual(busy.returncode, EXIT_COLLISION)
        self.assertIn("CHECK state=held", busy.stdout)
        self.assertTrue(self.lock_path.exists())              # 只读：未创建/未修改
        self.hard_kill(holder)


if __name__ == "__main__":
    unittest.main()