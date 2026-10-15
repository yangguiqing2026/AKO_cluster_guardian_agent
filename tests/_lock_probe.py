"""单实例锁真实子进程探针（测试/灰度专用，非生产入口）。

用途：WO-006 白皮书 §10「三个集成场景」与 §5 并发/接管竞态用例的进程级执行体。
它走**与 main.py 同一套**锁内核（InstanceLock.acquire/release/install_exit_cleanup/
start_heartbeat），因此退出码、事件流、双清行为与生产一致。

用法示例:
    python tests/_lock_probe.py --lock <path> --registry <dir> [--ttl 900] [--hold 2]
                                [--force-takeover --yes] [--assume-dead] [--stop-file <path>]

输出: 末行固定为 JSON {"exit_code","reason","pid"}；进程退出码 = exit_code（§6.7 0/2/3/4）。
说明: Windows 无法向异进程投递 SIGTERM（无 POSIX 语义），故以 --stop-file 等价触发
      「收到停机信号 → 双清 → exit 0」路径；信号处理器本身由 install_exit_cleanup 注册
      （POSIX 上 SIGTERM/SIGINT 直接生效）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from src.core.instance_lock import (  # noqa: E402
    InstanceLock, LockConfig, process_alive)


def _emit(text: str) -> None:
    print(f"[probe] {text}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="WO-006 单实例锁子进程探针")
    parser.add_argument("--lock", required=True)
    parser.add_argument("--registry", required=True)
    parser.add_argument("--repo", default=str(REPO))
    parser.add_argument("--ttl", type=int, default=900)
    parser.add_argument("--heartbeat", type=int, default=60)
    parser.add_argument("--hold", type=float, default=0.0)
    parser.add_argument("--stop-file", default="")
    parser.add_argument("--force-takeover", action="store_true")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--assume-dead", action="store_true",
                        help="注入 is_alive 恒 False（模拟探活判死）")
    parser.add_argument("--version", default="9.9.9")
    args = parser.parse_args()

    cfg = LockConfig(lock_path=args.lock, registry_dir=args.registry, ttl_s=args.ttl,
                     heartbeat_interval_s=args.heartbeat, source="probe")
    is_alive = (lambda pid, start: False) if args.assume_dead else process_alive
    lock = InstanceLock(cfg, Path(args.repo), version=args.version, is_alive=is_alive)
    lock.log_startup()
    result = lock.acquire(force_takeover=args.force_takeover, yes=args.yes)
    print(json.dumps({"exit_code": result.exit_code, "reason": result.reason,
                      "pid": os.getpid()}, ensure_ascii=False), flush=True)
    if not result.ok:
        return result.exit_code

    lock.install_exit_cleanup()      # §6.10 信号 + atexit 双清
    lock.start_heartbeat()           # §6.5 心跳
    deadline = time.monotonic() + max(0.0, args.hold)
    while time.monotonic() < deadline:
        lock.ensure_heartbeat_alive()
        if args.stop_file and Path(args.stop_file).exists():
            _emit("stop-file detected → graceful shutdown")
            break
        time.sleep(0.1)
    lock.release(reason="normal")
    _emit(f"released lock_exists={Path(args.lock).exists()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
