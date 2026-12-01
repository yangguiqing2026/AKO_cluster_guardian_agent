"""
AKO_cluster_guardian_agent — 告警派发（主动值守 v1.0.0）

依据: WO-HAI-20261005-001 v1.0.2 P0-3 / P1-2c
  - 发件模块唯一来源: 复用 AKO_netwatch_agent 的 notifier.py（importlib 绝对路径载入，只读不改）
  - 禁止第二套 SMTP 配置；SMTP_PASS 走环境变量（与 netwatch 同源）；禁止硬编码凭据
  - 收件人 yangguiqing1970@qq.com 走配置可覆盖
  - 告警邮件含: 时间 / Agent名 / 异常类型 / guardian 处置动作

Author: AKO_studio
"""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from .health_probe import AgentHealth, now_beijing
from .restart_policy import (ACTION_ALERT_ONLY, ACTION_DEGRADE_NOTICE, ACTION_RESTART,
                             ACTION_RESTART_BLOCKED)

_ACTION_TEXT = {
    ACTION_RESTART: "自动重启（受 P0-5 熔断约束）",
    ACTION_RESTART_BLOCKED: "熔断命中：停止自动重启，转纯告警+记录",
    ACTION_DEGRADE_NOTICE: "降级挂起：记录+告警，不触碰进程（人工兜底）",
    ACTION_ALERT_ONLY: "仅告警（未启用自动处置）",
}


class NetwatchMailBridge:
    """netwatch 发件模块加载桥（只读复用，不改动 netwatch 任何文件）。

    netwatch 的 notifier.py 顶部 `from logger import get_logger` 依赖同目录模块，
    加载时临时将其目录注入 sys.path，加载完即移除。
    """

    def __init__(self, netwatch_dir: Path) -> None:
        self.netwatch_dir = Path(netwatch_dir)
        self._notifier_cls: Optional[type] = None

    def load(self) -> type:
        if self._notifier_cls is not None:
            return self._notifier_cls
        module_path = self.netwatch_dir / "notifier.py"
        if not module_path.exists():
            raise FileNotFoundError(f"netwatch 发件模块不存在: {module_path}")
        inserted_path = False
        if str(self.netwatch_dir) not in sys.path:
            sys.path.insert(0, str(self.netwatch_dir))
            inserted_path = True
        # netwatch notifier.py 顶部 `from logger import get_logger`：注入无文件句柄的桩，
        # 避免复用行为向 netwatch/logs 写入（P0-1 范围隔离），同时捕获其日志输出。
        inserted_logger = False
        if "logger" not in sys.modules:
            stub = types.ModuleType("logger")

            def _stub_get_logger(name: str = "netwatch", *_a: Any, **_k: Any) -> Any:
                import logging
                return logging.getLogger(f"ako_guardian.netwatch_bridge.{name}")

            stub.get_logger = _stub_get_logger  # type: ignore[attr-defined]
            stub.setup_logger = _stub_get_logger  # type: ignore[attr-defined]
            sys.modules["logger"] = stub
            inserted_logger = True
        prev_dont_write = sys.dont_write_bytecode
        sys.dont_write_bytecode = True  # 不向 netwatch 目录写 __pycache__（P0-1 只读复用）
        try:
            spec = importlib.util.spec_from_file_location("ako_netwatch_notifier", module_path)
            if spec is None or spec.loader is None:
                raise ImportError(f"无法加载 netwatch 发件模块: {module_path}")
            module = importlib.util.module_from_spec(spec)
            sys.modules["ako_netwatch_notifier"] = module
            spec.loader.exec_module(module)
            self._notifier_cls = module.Notifier
        finally:
            sys.dont_write_bytecode = prev_dont_write
            if inserted_logger:
                sys.modules.pop("logger", None)
            if inserted_path:
                try:
                    sys.path.remove(str(self.netwatch_dir))
                except ValueError:
                    pass
        return self._notifier_cls


def build_notifier_config(config: Dict[str, Any], netwatch_config_path: Path) -> Dict[str, Any]:
    """构造 netwatch Notifier 所需配置。

    优先读取 netwatch 自身配置 JSON 的 notification 段（同源），
    缺失时回退 guardian 配置 notification 段的收件人 + netwatch 模块默认 SMTP 常量。
    """
    notif_cfg = config.get("notification", {}) or {}
    netwatch_raw: Dict[str, Any] = {}
    if Path(netwatch_config_path).exists():
        try:
            netwatch_raw = json.loads(Path(netwatch_config_path).read_text(encoding="utf-8"))
        except (json.JSONDecodeError, IOError):
            netwatch_raw = {}
    notification = dict(netwatch_raw.get("notification", {}) or {})
    notification.setdefault("smtp_host", "smtp.qq.com")
    notification.setdefault("smtp_port", 465)
    notification.setdefault("smtp_password_env", "SMTP_PASS")
    # 收件人: 邮箱口径统一（2026-12-01）为 yang@akoagent.cn，走 guardian 配置覆盖；
    # 写入 recipient（收件）而非 email（SMTP 登录账号），登录账号保持与
    # netwatch 同源，避免 smtp.qq.com 对企业邮箱认证失败。
    if notif_cfg.get("recipient"):
        notification["recipient"] = str(notif_cfg["recipient"])
    # netwatch 配置缺失时的兜底登录账号（与 secrets.env SMTP_PASS 同源；
    # 不得用 recipient 作登录账号——收件口径已切企业邮箱）
    notification.setdefault("email", "yangguiqing1970@qq.com")
    silence = int((config.get("patrol", {}) or {}).get("alert_silence_minutes", 180))
    return {"notification": notification, "monitor": {"alert_silence_minutes": silence}}


class AlertDispatcher:
    """告警构造与派发（静默窗口复用 netwatch AlertState）。"""

    def __init__(self, config: Dict[str, Any], netwatch_dir: Optional[Path] = None,
                 clock: Callable[[], Any] = now_beijing) -> None:
        notif_cfg = config.get("notification", {}) or {}
        base_dir = Path(netwatch_dir) if netwatch_dir else Path(str(notif_cfg.get("netwatch_dir", "")))
        self.subject_prefix = str(notif_cfg.get("subject_prefix", "AKO-Guardian 值守告警"))
        self._clock = clock
        self.bridge = NetwatchMailBridge(base_dir)
        self.notifier = None
        self.load_error = ""
        try:
            notifier_cls = self.bridge.load()
            netwatch_config_path = base_dir / str(notif_cfg.get("netwatch_config_json", "AKO_netwatch_agent_config.json"))
            self.notifier = notifier_cls(build_notifier_config(config, netwatch_config_path))
        except Exception as e:  # 通道不可用时降级为"仅留痕"，不阻断巡检
            self.load_error = f"{type(e).__name__}: {e}"

    # ── 构造 ─────────────────────────────────────────────

    def build_alert(self, health: AgentHealth, decision: Dict[str, Any],
                    patrol_id: str) -> Tuple[str, str, str]:
        """返回 (event_key, subject, body)。"""
        action = str(decision.get("action", ACTION_ALERT_ONLY))
        failed = "；".join(f"{c.check_type}:{c.detail}" for c in health.failed_checks()) or "—"
        action_text = _ACTION_TEXT.get(action, action)
        reason = str(decision.get("reason", ""))
        if reason:
            action_text = f"{action_text}（{reason}）"
        event_key = f"guardian:{health.agent_id}:{health.verdict}"
        subject = f"{self.subject_prefix} - {health.agent_id} {health.verdict}"
        body = (
            f"【AKO-Guardian 主动值守告警】\n"
            f"时间: {self._clock().strftime('%Y-%m-%d %H:%M:%S')} (UTC+8)\n"
            f"Agent: {health.agent_id}"
            f"（registry={health.registry_status or '未知'} / 等级={health.quality_tier or '未定'}）\n"
            f"异常类型: {health.verdict} — {failed}\n"
            f"guardian处置动作: {action_text}\n"
            f"巡查批次: {patrol_id}\n"
            f"\n—— 本邮件由 AKO_cluster_guardian_agent 值守巡检自动发出（复用 netwatch 发件通道）"
        )
        return event_key, subject, body

    # ── 派发 ─────────────────────────────────────────────

    def dispatch(self, health: AgentHealth, decision: Dict[str, Any], patrol_id: str,
                 dry_run: bool = False) -> Dict[str, Any]:
        """派发单条告警。返回 {sent, mode, error, subject}。"""
        event_key, subject, body = self.build_alert(health, decision, patrol_id)
        out: Dict[str, Any] = {"agent_id": health.agent_id, "verdict": health.verdict,
                               "action": decision.get("action"), "event_key": event_key,
                               "subject": subject, "sent": False, "mode": "", "error": ""}
        return self._dispatch_message(event_key, subject, body, out, dry_run=dry_run)

    def dispatch_digest(self, items: List[Tuple[AgentHealth, Dict[str, Any]]],
                        patrol_id: str, dry_run: bool = False) -> List[Dict[str, Any]]:
        """按巡检批次合并为单封汇总邮件后一次投递（WO-OPS-20261018-016）。

        背景：2026-10-18 05:30 巡检连续投递 22 封告警，QQ SMTP 在批量投递中途
        断连（SMTPServerDisconnected），后半批告警投递失败。逐条静默判定与逐条
        结果留痕保持不变，仅把"逐条发信"合并为"每批一封"，避免触发发件端限流。
        """
        outs: List[Dict[str, Any]] = []
        eligible: List[Dict[str, Any]] = []
        bodies: List[str] = []
        for health, decision in items:
            event_key, subject, body = self.build_alert(health, decision, patrol_id)
            out: Dict[str, Any] = {"agent_id": health.agent_id, "verdict": health.verdict,
                                   "action": decision.get("action"), "event_key": event_key,
                                   "subject": subject, "sent": False, "mode": "", "error": ""}
            outs.append(out)
            if self._prepare_message(event_key, out, dry_run=dry_run):
                eligible.append(out)
                bodies.append(body)
        if not eligible:
            return outs
        digest_subject = f"{self.subject_prefix} - 值守巡检汇总（{len(eligible)} 条）"
        digest_body = (
            f"【AKO-Guardian 值守巡检汇总】\n"
            f"时间: {self._clock().strftime('%Y-%m-%d %H:%M:%S')} (UTC+8)\n"
            f"批次: {patrol_id}\n"
            f"本批告警: {len(eligible)} 条（逐条明细见下）\n\n"
            + "\n\n" + ("=" * 60) + "\n\n" + "\n\n".join(bodies)
        )
        ok = bool(self.notifier.send_email(digest_subject, digest_body))
        for out in eligible:
            out["mode"] = "live"
            out["sent"] = ok
            if not ok:
                out["error"] = "send_email 返回失败（详见 netwatch notifier 日志；本批合并投递）"
        return outs

    def dispatch_weekly_summary(self, items: List[Tuple[AgentHealth, Dict[str, Any]]],
                                patrol_id: str, summary_counts: Dict[str, int],
                                dry_run: bool = False) -> Dict[str, Any]:
        """每周巡检周报：**无论有无告警**固定一封汇总邮件（2026-10-20 起）。

        背景：2026-10-19 全舰 22 条 DOWN/DEGRADED 告警按批合并后，用户仍要求把
        例行巡检收敛为"每周一 09:00 一封"。周报绕过逐条静默窗口（它本身就是
        静默机制的替代），正文包含全舰计数与全部异常明细。
        """
        details = [self.build_alert(h, d, patrol_id)[2] for h, d in items]
        now = self._clock()
        counts_text = " / ".join(f"{k}={v}" for k, v in sorted(summary_counts.items())) or "—"
        subject = f"{self.subject_prefix} - 每周值守巡检周报 - {now.strftime('%Y-%m-%d')}"
        body = (
            f"【AKO-Guardian 每周值守巡检周报】\n"
            f"时间: {now.strftime('%Y-%m-%d %H:%M:%S')} (UTC+8)\n"
            f"批次: {patrol_id}\n"
            f"全舰计数: {counts_text}\n"
            f"异常告警: {len(details)} 条\n\n"
            + ("\n\n" + ("=" * 60) + "\n\n" + "\n\n".join(details) if details
               else "本周期无异常告警。\n")
            + "\n\n—— 本邮件由 AKO_cluster_guardian_agent 每周值守巡检自动发出"
              "（复用 netwatch 发件通道）"
        )
        out: Dict[str, Any] = {"agent_id": "fleet", "verdict": "WEEKLY_REPORT",
                               "action": "weekly_report", "event_key": "guardian:weekly_report",
                               "subject": subject, "sent": False, "mode": "", "error": ""}
        if self.notifier is None:
            out["mode"] = "channel_unavailable"
            out["error"] = self.load_error or "netwatch 通道不可用"
            return out
        if dry_run:
            out["mode"] = "dry_run"
            out["error"] = "演练模式：未实发"
            return out
        ok = bool(self.notifier.send_email(subject, body))
        out["mode"] = "live"
        out["sent"] = ok
        if not ok:
            out["error"] = "send_email 返回失败（详见 netwatch notifier 日志；周报投递）"
        return out

    def dispatch_quota(self, agent_id: str, level: str, message: str, patrol_id: str,
                       dry_run: bool = False) -> Dict[str, Any]:
        """派发 INS-008 日志配额告警（warn/critical），复用同一 netwatch 通道与静默窗口。"""
        level = str(level).lower()
        event_key = f"guardian:log_quota:{agent_id}:{level}"
        kind = "超限" if level == "critical" else "预警"
        subject = f"{self.subject_prefix} - {agent_id} 日志配额{kind}"
        action_text = ("已将该 Agent 日志级别强制置 ERROR（覆盖态）"
                       if level == "critical" else "仅告警，不降级")
        body = (
            f"【AKO-Guardian 日志配额告警】\n"
            f"时间: {self._clock().strftime('%Y-%m-%d %H:%M:%S')} (UTC+8)\n"
            f"Agent: {agent_id}\n"
            f"异常类型: {message}\n"
            f"guardian处置动作: {action_text}\n"
            f"巡查批次: {patrol_id or '—'}\n"
            f"\n—— 本邮件由 AKO_cluster_guardian_agent 日志配额探针（INS-008）自动发出"
        )
        out: Dict[str, Any] = {"agent_id": agent_id, "level": level,
                               "event_key": event_key, "subject": subject,
                               "sent": False, "mode": "", "error": ""}
        return self._dispatch_message(event_key, subject, body, out, dry_run=dry_run)

    def dispatch_board_leak(self, leak: Dict[str, Any], patrol_id: str,
                            dry_run: bool = False) -> Dict[str, Any]:
        """派发 INS-013 看板漏登告警（WO-LEG-20261019-001-S1 T3）。

        复用同一 netwatch 通道与静默窗口；每类/每标识一个 event_key，
        避免同一漏登项在静默窗口内重复轰炸。
        """
        kind = str(leak.get("kind", "message"))
        ident = str(leak.get("id", ""))
        event_key = f"guardian:board_leak:{kind}:{ident}"
        kind_text = "消息漏登" if kind == "message" else "活动漏登"
        subject = f"{self.subject_prefix} - 看板{kind_text} - {ident}"
        body = (
            f"【AKO-Guardian 看板漏登告警】\n"
            f"时间: {self._clock().strftime('%Y-%m-%d %H:%M:%S')} (UTC+8)\n"
            f"类型: {kind_text}\n"
            f"标识: {ident}\n"
            f"文件/活动源: {leak.get('file', '')}\n"
            f"已超阈值: {leak.get('age_minutes', '?')} 分钟"
            f"（阈值 {leak.get('threshold_minutes', '?')} 分钟）\n"
            f"判定: {leak.get('detail', '')}\n"
            f"guardian处置动作: 仅告警（登记挂账，不代登板、不判死）\n"
            f"巡查批次: {patrol_id or '—'}\n"
            f"\n—— 本邮件由 AKO_cluster_guardian_agent 看板漏登巡检（INS-013）自动发出"
        )
        out: Dict[str, Any] = {"kind": kind, "id": ident,
                               "event_key": event_key, "subject": subject,
                               "sent": False, "mode": "", "error": ""}
        return self._dispatch_message(event_key, subject, body, out, dry_run=dry_run)

    def dispatch_watcher_probe(self, evaluation: Dict[str, Any], *,
                               dry_run: bool = False) -> Dict[str, Any]:
        """派发 WO-Watcher 心跳失效告警（WO-OPS-20261019-024）。

        复用同一 netwatch 通道与静默窗口；告警在拉起动作之前发出，
        正文明确后续动作受人工确认文件约束。
        """
        event_key = "guardian:watcher_heartbeat:stale"
        subject = f"{self.subject_prefix} - WO-Watcher 心跳失效"
        pulls = evaluation.get("pulls_last_24h", 0)
        cap = evaluation.get("max_pulls_per_24h", 3)
        body = (
            f"【AKO-Guardian WO-Watcher 心跳告警】\n"
            f"时间: {self._clock().strftime('%Y-%m-%d %H:%M:%S')} (UTC+8)\n"
            f"对象: WO-Watcher（AKO-YueyueServer-WO-Watcher）\n"
            f"心跳判定: {evaluation.get('verdict', '')}\n"
            f"异常类型: {evaluation.get('detail', '')}\n"
            f"心跳文件: {evaluation.get('heartbeat_file', '')}\n"
            f"最后心跳: {evaluation.get('last_heartbeat', '') or '—'}\n"
            f"24h 内已拉起: {pulls} 次（上限 {cap} 次）\n"
            "guardian处置动作: 先发本告警；检查人工确认文件存在且含当日日期后，"
            "才执行任务拉起；同一失效周期最多拉起一次\n"
            "\n—— 本邮件由 AKO_cluster_guardian_agent WO-Watcher 外挂心跳探针自动发出"
            "（复用 netwatch 发件通道）"
        )
        out: Dict[str, Any] = {"agent_id": "AKO_wo_watcher",
                               "verdict": evaluation.get("verdict", ""),
                               "event_key": event_key, "subject": subject,
                               "sent": False, "mode": "", "error": ""}
        return self._dispatch_message(event_key, subject, body, out, dry_run=dry_run)

    def _prepare_message(self, event_key: str, out: Dict[str, Any],
                         dry_run: bool = False) -> bool:
        """发送前判定链：通道 → 静默窗口 → 演练 → 配置预检；返回是否可实发。"""
        if self.notifier is None:
            out["mode"] = "channel_unavailable"
            out["error"] = self.load_error or "netwatch 通道不可用"
            return False
        silence = int((self.notifier.config.get("monitor", {}) or {}).get("alert_silence_minutes", 180))
        if not self.notifier.alert_state.should_send(event_key, silence):
            out["mode"] = "suppressed"
            out["error"] = f"静默窗口内（{silence} 分钟）"
            return False
        if dry_run:
            out["mode"] = "dry_run"
            out["error"] = "演练模式：未实发"
            return False
        # 事前检查，给出精确失败原因（netwatch send_email 失败时信息有限）
        if not getattr(self.notifier, "email", ""):
            out["mode"] = "live"
            out["error"] = "收件人邮箱未配置（notification.email）"
            return False
        if not getattr(self.notifier, "smtp_password", ""):
            out["mode"] = "live"
            out["error"] = "SMTP_PASS 未设置（环境变量缺失，与 netwatch 同源）"
            return False
        return True

    def _dispatch_message(self, event_key: str, subject: str, body: str,
                          out: Dict[str, Any], dry_run: bool = False) -> Dict[str, Any]:
        """公共发送链：通道可用性 → 静默窗口 → 演练 → 配置预检 → 实发。"""
        if not self._prepare_message(event_key, out, dry_run=dry_run):
            return out
        ok = bool(self.notifier.send_email(subject, body))
        out["mode"] = "live"
        out["sent"] = ok
        if not ok:
            out["error"] = "send_email 返回失败（详见 netwatch notifier 日志）"
        return out
