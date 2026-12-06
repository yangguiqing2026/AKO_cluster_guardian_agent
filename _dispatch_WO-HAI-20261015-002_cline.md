# 派单：WO-HAI-20261015-002 guardian单实例锁（Cline 执行）

你是 Cline，本单执行人。工单卡全文见 `AKO_wo006_guardian_single_instance_lock_v1.md`（与本文件同目录）。以下为执行指令。

## 重要前置事实（必须先核对，不许跳过）

仓库内已存在上一轮单实例锁交付：
- 验收报告：`D:/AKO/AKO_guardian_instance_lock_acceptance_report_v1.0.0.md`（WO-HAI-20261005-006，2026-10-05）
- 已交付物：分支 `feat/guardian-instance-lock`（commit c975554 锁模块+8单测 / 88098c8 main.py 接线），文件为 `src/core/instance_lock.py`、`tests/test_instance_lock.py`、`main.py` 接线
- 已实测：让位退出 / 接管不双起 / 温重启锁交接三轮复现

因此本单第一步：**先用 git log / git branch / 读码确认上述交付物当前在哪个分支、是否已合入 master、内容与本单技术需求 1~6 的差距**。产出一份《差距清单》报给用户确认后，再决定是"补齐缺口"还是"全量重做"。禁止不看现状直接重写。

## 工单技术需求（本单最终须全部满足）

1. 启动时获取单实例锁（文件锁+pid锁），锁文件含 pid、时间戳、主机标识。
2. 已有锁时校验持有者进程活性；stale 锁（进程已死）自动清理并写审计事件；活锁则 ERROR+审计事件、非零退出。
3. 正常/异常退出均释放锁并写审计事件。
4. 看门狗兼容：看门狗拉起前检测活跃锁，有锁不得重复拉起。
5. 审计埋点四类事件（锁获取/释放/stale清理/抢锁失败），按 AKO_task_execution_gate_spec_v1.0.1 的 12 字段落 audit 底账：event_id, ts, wo_id=WO-HAI-20261015-002, actor, action, resource, environment, approver, cmd_digest, snapshot_id, result, hash, store_ref。先定位本仓 audit 写入函数位置再埋点。
6. 单测覆盖≥80%，必测四场景：并发双开仅一活 / stale锁清理 / 崩溃自动释放 / 看门狗不重复拉起。

## 铁律与禁止

- 快照率100%：改动前对 guardian 及看门狗配置打快照，snapshot_id 写入审计。
- 禁止直接改生产值守中的 guardian 进程，先灰度实例验证。
- 禁止在锁逻辑中吞异常静默续跑；抢锁不重试，失败即退（重试上限 0）。
- 禁止改动看门狗探活逻辑与巡检规则。
- 分支闸：在 `feature/WO-HAI-20261015-002-guardian-single-instance-lock` 分支上做，PR 合并，禁直推 master。

## 交付

1. 《差距清单》（现状 vs 本单需求，逐条对账）
2. 测试报告（含覆盖率≥80%证据）
3. 审计记录（四类锁事件 × 12字段样例）
4. 快照/回滚证据（snapshot_id）
5. 执行回执（改动文件清单 + 分支名 + commit 列表）

## 时限

90 分钟执行 + 回审。

## 工作目录

`D:/AKO/AKO_cluster_guardian_agent`（guardian 主进程入口 main.py、src/core/、tests/、config/ 均在此）。
