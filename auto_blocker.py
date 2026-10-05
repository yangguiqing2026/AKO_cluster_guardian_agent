#!/usr/bin/env python3
"""
cluster_guardian_agent/auto_blocker.py
AKO 集群守护自动阻断器

用法:
    python -m cluster_guardian_agent.auto_blocker  # 前台运行一次巡检
    python -m cluster_guardian_agent.auto_blocker --daemon  # 后台守护模式（每5分钟巡检）
    python -m cluster_guardian_agent.auto_blocker --unblock AKO_pack_agent --reason "已修复GUI残留"  # 人工解封

巡检项:
1. pipeline_state.json 是否存在且可解析
2. 是否有 Agent 卡在非终态超过 2 小时
3. 事件目录是否堆积超过 1000 个文件
4. 是否有 Agent 状态为 ERROR 或持续回滚
5. 磁盘空间是否低于 10%
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sys
import time
from pathlib import Path
from datetime import datetime
from typing import Optional, List, Dict

# ── 依赖注入：从 AKO_hub 加载事件 Schema 与事件总线 ────────────────
# AKO_hub 事件系统位于 <AKO_hub>/events/{schemas,bus}.py。其 events/__init__.py
# 内部引用了不存在的 `hub` 包（历史遗留损坏），因此这里按文件路径直接加载，
# 绕开损坏的包初始化逻辑。
_AGENT_DIR = Path(__file__).resolve().parent
AKO_ROOT = _AGENT_DIR.parent  # D:/AKO
AKO_HUB_DIR = AKO_ROOT / "AKO_hub"


def _load_event_module(name: str, relpath: str):
    """按绝对路径加载 AKO_hub 事件子模块。"""
    spec = importlib.util.spec_from_file_location(name, AKO_HUB_DIR / relpath)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 AKO_hub 事件模块: {AKO_HUB_DIR / relpath}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_event_schemas = _load_event_module("ako_hub_events_schemas", "events/schemas.py")
_event_bus = _load_event_module("ako_hub_events_bus", "events/bus.py")

BlockEvent = _event_schemas.BlockEvent
EventType = _event_schemas.EventType
BaseEvent = _event_schemas.BaseEvent
EventBus = _event_bus.EventBus

STATE_FILE = AKO_ROOT / "pipeline_state.json"
EVENT_DIR = AKO_ROOT / "events"
GUARDIAN_CONFIG = _AGENT_DIR / "config" / "AKO_cluster_guardian_agent_config.yaml"

# 告警阈值
STUCK_THRESHOLD_HOURS = 2
EVENT_BACKLOG_THRESHOLD = 1000
DISK_FREE_PERCENT = 10


class Guardian:
    def __init__(self):
        self.bus = EventBus()
        self.checks = [
            self._check_state_file,
            self._check_stuck_agents,
            self._check_event_backlog,
            self._check_disk_space,
            self._check_error_states,
        ]

    def run_check(self) -> List[Dict]:
        """执行全部巡检，返回问题列表"""
        issues = []
        for check in self.checks:
            result = check()
            if result:
                issues.extend(result if isinstance(result, list) else [result])
        return issues

    def _check_state_file(self) -> Optional[Dict]:
        """检查状态文件可访问性"""
        if not STATE_FILE.exists():
            return {
                "severity": "fatal",
                "message": "pipeline_state.json 不存在，系统可能已崩溃",
                "target": None,
                "suggestion": "立即检查 AKO_ROOT 路径配置",
            }
        try:
            json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            return {
                "severity": "critical",
                "message": f"pipeline_state.json 损坏: {e}",
                "target": None,
                "suggestion": "从备份恢复或重建 state 文件",
            }
        return None

    def _check_stuck_agents(self) -> List[Dict]:
        """检查是否有 Agent 卡死在非终态"""
        issues = []
        state = self._load_state()
        now = datetime.utcnow()

        for agent_id, info in state.get("agents", {}).items():
            agent_state = info.get("state", "S1_init")
            if agent_state in ("S5_released", "BLOCKED"):
                continue

            last_updated = info.get("last_updated")
            if not last_updated:
                continue

            try:
                last_dt = datetime.fromisoformat(last_updated.replace("Z", "+00:00"))
            except ValueError:
                continue

            elapsed = (now - last_dt).total_seconds() / 3600
            if elapsed > STUCK_THRESHOLD_HOURS:
                issues.append({
                    "severity": "critical",
                    "message": f"Agent '{agent_id}' 卡在 {agent_state} 超过 {STUCK_THRESHOLD_HOURS} 小时",
                    "target": agent_id,
                    "suggestion": "检查该 Agent 的进程是否存活，或手动触发回滚到 S1_init",
                })

        return issues

    def _check_event_backlog(self) -> Optional[Dict]:
        """检查事件目录是否堆积"""
        if not EVENT_DIR.exists():
            return None

        count = len(list(EVENT_DIR.glob("*.json")))
        if count > EVENT_BACKLOG_THRESHOLD:
            return {
                "severity": "warning",
                "message": f"事件目录堆积 {count} 个文件，超过阈值 {EVENT_BACKLOG_THRESHOLD}",
                "target": None,
                "suggestion": "检查事件消费者是否正常工作，或手动清理旧事件",
            }
        return None

    def _check_disk_space(self) -> Optional[Dict]:
        """检查磁盘空间"""
        try:
            usage = shutil.disk_usage(str(AKO_ROOT))
        except OSError:
            return None
        free_percent = usage.free / usage.total * 100
        if free_percent < DISK_FREE_PERCENT:
            return {
                "severity": "critical",
                "message": f"磁盘空间不足: 仅剩 {free_percent:.1f}%",
                "target": None,
                "suggestion": "清理旧版本产物或扩容磁盘",
            }
        return None

    def _check_error_states(self) -> List[Dict]:
        """检查 ERROR 状态或持续回滚"""
        issues = []
        state = self._load_state()

        for agent_id, info in state.get("agents", {}).items():
            if info.get("state", "").startswith("ERROR"):
                issues.append({
                    "severity": "critical",
                    "message": f"Agent '{agent_id}' 处于错误状态: {info['state']}",
                    "target": agent_id,
                    "suggestion": "查看该 Agent 日志并修复错误",
                })

            history = info.get("history", [])
            recent_rollback = sum(
                1 for h in history[-20:]
                if h.get("reason", "").startswith("ROLLBACK")
            )
            if recent_rollback > 5:
                issues.append({
                    "severity": "warning",
                    "message": f"Agent '{agent_id}' 近期回滚 {recent_rollback} 次",
                    "target": agent_id,
                    "suggestion": "检查该 Agent 的根本问题，可能需要人工介入",
                })

        return issues

    def block(self, issue: Dict):
        """触发阻断：更新 state + 发送事件 + 通知"""
        target = issue.get("target")
        severity = issue.get("severity", "warning")
        message = issue.get("message")
        suggestion = issue.get("suggestion", "")

        # 更新 state
        state = self._load_state()
        if target:
            agent = state.setdefault("agents", {}).setdefault(target, {})
            agent["pre_block_state"] = agent.get("state", "S1_init")
            agent["state"] = "BLOCKED"
            agent["block_reason"] = message
            agent["block_severity"] = severity
            agent["block_suggestion"] = suggestion
            agent["blocked_at"] = datetime.utcnow().isoformat()
        else:
            state["global_block"] = {
                "reason": message,
                "severity": severity,
                "suggestion": suggestion,
                "blocked_at": datetime.utcnow().isoformat(),
            }

        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_FILE)

        # 发送事件（AKO_hub EventBus 实际对外接口为 publish）
        self.bus.publish(
            source_agent="AKO_cluster_guardian_agent",
            event_type="blocker_added",
            payload={
                "target_agent": target,
                "severity": severity,
                "message": message,
                "suggestion": suggestion,
            },
            target_agent=target or "*",
        )

        # 发送通知
        self._send_notification(issue)

        print(f"[Guardian] BLOCKED: {message}")

    def unblock(self, target: Optional[str] = None, reason: str = ""):
        """人工解封"""
        state = self._load_state()

        if target:
            agent = state.get("agents", {}).get(target)
            if not agent or agent.get("state") != "BLOCKED":
                print(f"[Guardian] Agent '{target}' is not blocked")
                return

            prev = agent.get("pre_block_state", "S1_init")
            agent["state"] = prev
            agent["unblock_reason"] = reason
            agent["unblocked_at"] = datetime.utcnow().isoformat()
            agent.pop("block_reason", None)
            agent.pop("block_severity", None)
        else:
            if "global_block" in state:
                del state["global_block"]

        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_FILE)

        # 发送解封事件
        self.bus.publish(
            source_agent="AKO_cluster_guardian_agent",
            event_type="blocker_removed",
            payload={"agent_id": target, "reason": reason},
            target_agent=target or "*",
        )

        print(f"[Guardian] UNBLOCKED: {target or 'global'} — {reason}")

    def _send_notification(self, issue: Dict):
        """发送飞书/邮件通知（通过 webhook 配置）"""
        if GUARDIAN_CONFIG.exists():
            try:
                import yaml
                config = yaml.safe_load(GUARDIAN_CONFIG.read_text(encoding="utf-8"))
                webhook = config.get("notification", {}).get("feishu_webhook")
                if webhook:
                    import urllib.request
                    payload = json.dumps({
                        "msg_type": "text",
                        "content": {
                            "text": f"🚨 AKO Guardian 告警\n\n{issue['message']}\n\n建议: {issue.get('suggestion', 'N/A')}"
                        }
                    }).encode("utf-8")
                    req = urllib.request.Request(webhook, data=payload, headers={"Content-Type": "application/json"})
                    urllib.request.urlopen(req, timeout=10)
            except Exception as e:
                print(f"[Guardian] Notification failed: {e}")

    def _load_state(self) -> dict:
        if STATE_FILE.exists():
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {}

    def daemon(self, interval: int = 300):
        """守护模式：每 interval 秒巡检一次"""
        print(f"[Guardian] Daemon started. Checking every {interval}s...")
        while True:
            issues = self.run_check()
            for issue in issues:
                if issue["severity"] in ("critical", "fatal"):
                    self.block(issue)
            time.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description="AKO Cluster Guardian")
    parser.add_argument("--daemon", action="store_true", help="Run in daemon mode")
    parser.add_argument("--interval", type=int, default=300, help="Daemon check interval (seconds)")
    parser.add_argument("--unblock", help="Unblock a specific agent")
    parser.add_argument("--reason", default="", help="Unblock reason")

    args = parser.parse_args()

    guardian = Guardian()

    if args.unblock:
        guardian.unblock(args.unblock, args.reason)
    elif args.daemon:
        guardian.daemon(args.interval)
    else:
        issues = guardian.run_check()
        if issues:
            print(f"[Guardian] Found {len(issues)} issue(s):")
            for issue in issues:
                print(f"  [{issue['severity'].upper()}] {issue['message']}")
                if issue["severity"] in ("critical", "fatal"):
                    guardian.block(issue)
        else:
            print("[Guardian] All checks passed.")


if __name__ == "__main__":
    main()
