# WO-HAI-20261015-002 锁定版执行计划（总规划师已批准，照此施工）

本文件是上一轮 plan 会话的批准结论 + 差距分析存档。执行人（Cline）无需重新征求批准，直接按本计划施工。

## 一、差距清单（现状 vs 工单需求，已核实）

既有交付：分支 `feat/guardian-instance-lock`（c975554 锁模块+8单测 / 88098c8 main.py 接线 / dd30f2f TOCTOU闭合），**未合入 master**；生产 guardian 正从本工作区加载该分支码。`config/guardian_active_duty.yaml` 有未提交改动（原样保留，不纳入本单）。

| 工单需求 | 现状 | 结论 |
|---|---|---|
| 1. 锁文件含 pid/时间戳/主机标识 | 仅纯文本 pid | ❌ 需结构化 |
| 2. stale 清理+审计；活锁 ERROR+审计+非零退出 | stale 清理无审计；活锁 print+exit 2 无 ERROR/审计 | ❌ 需补 |
| 3. 正常/异常退出均释放+审计 | 仅正常路径释放，无审计，无 try/finally/atexit | ❌ 需补 |
| 4. 看门狗拉起前检测活跃锁 | agent_supervisor.py 无锁感知 | ❌ 需补 |
| 5. 四类事件×12字段审计 | 既有 audit 仅 5 字段 | ❌ 需 record_gate 超集 |
| 6. 覆盖率≥80% + 四必测场景 | 8 例单测无覆盖率证据；看门狗/崩溃场景缺 | ❌ 需补 |

## 二、默认裁定（Q2–Q10，已批准）

- **Q2 12字段取值**：`actor="AKO_studio"`；`approver=""`（留空待签，不臆造）；`environment∈{prod,gray,test}`；`resource`=锁文件绝对路径；`cmd_digest`=sha256(argv+cwd)；`event_id=EVT-<YYYYMMDDHHMMSS>-<uuid6>`；`hash`=事件载荷 canonical JSON sha256；`store_ref`=`output/audit/guardian_audit_YYYYMM.jsonl#<行号>`；`wo_id="WO-HAI-20261015-002"`；`snapshot_id` 来自快照清单。
- **Q3 快照**：`D:\AKO\AKO_cluster_guardian_agent\output\snapshots\SNAP-WO-HAI-20261015-002-20261015-01\`（guardian 代码+config+hub agent_supervisor.py/启动脚本副本+MANIFEST.sha256），snapshot_id 写入四类锁审计。
- **Q4 兼容**：新代码必须兼容读取旧纯文本 pid 锁（生产现网锁文件 `22556`），旧格式按 v0 解析正常判活；本轮不重启生产、不切工作区分支。
- **Q5 不重试**：活锁零重试；仅 stale 复核清理后允许 1 次重建；创建尝试上限 5→2，码内注明铁律依据。
- **Q7 分支**：沙箱内自 dd30f2f 新建 `feature/WO-HAI-20261015-002-guardian-single-instance-lock`，完成后 ref 取回本仓（只建 ref，不 checkout 生产工作区），尝试 push。
- **Q8 脏文件**：config 未提交改动原样保留；提交一律显式路径 `git add`。
- **Q9 文档**：`D:\AKO\AKO_guardian_instance_lock_{gap_list|test_report|audit_evidence|snapshot_evidence|execution_receipt}_v1.0.0.md`，AKO frontmatter（author=AKO_studio，tags∈白名单 governance/agent/test/audit/security）。
- **Q10 缺失输入**：工单卡与 gate spec 以派单 6 条+铁律为准。

## 三、执行阶段

**Phase A**：A1 快照（见 Q3）；A2 沙箱克隆 `git clone D:\AKO\AKO_cluster_guardian_agent D:\_wo002_dev\AKO_cluster_guardian_agent`，克隆内新建工作分支。（克隆放 D:\ 根而非 D:\AKO 下，避免看板目录计数污染与生产心跳污染。）

**Phase B（沙箱内）**：
1. `src/core/instance_lock.py`：结构化 JSON 锁（pid/acquired_at/host/host_id/cwd/wo_id/cmd_digest/schema）+ OS 文件锁（msvcrt.LK_NBLCK/fcntl.flock，进程存活期持有，崩溃 OS 自动释放）+ 旧格式兼容 + 零活锁重试 + `on_event` 回调（不静默）+ 只读预检 `check_active_lock()`。
2. `src/core/audit_log.py`：`record_gate()` 12 字段（与既有 5 字段兼容超集）+ `LOCK_ACTIONS` 四类事件。
3. `main.py`：try/finally + atexit + 信号三重释放；活锁 ERROR+审计+非零退出（保持 exit 2）；`--check-lock`（0=可拉起/3=有活跃锁，只读）；`AKO_GUARDIAN_LOCK_PATH`、`AKO_SNAPSHOT_ID` 环境注入。
4. `tests/test_instance_lock.py`（保 9 例 + 增：崩溃自动释放/看门狗不重复拉起/不重试/结构化字段/OS锁语义/旧格式兼容）；新增 `tests/test_lock_audit.py`（四类事件×12字段）。

**Phase C**：全量测试 100% 过 → stdlib `trace` 覆盖率（锁模块+审计≥80%，--missing 行级标注）→ 沙箱灰度（双开让位 exit 2 / SIGTERM 释放+审计 / 强杀→stale自愈+审计 / --check-lock 退出码 / 看门狗预检模拟），全程 --dry-run。

**Phase D**：分支 ref fetch 回本仓（不 checkout）+ 尝试 push/PR；写 Q9 五份文档；复核生产工作区零改动（git status 干净如初）；出执行回执。

## 四、铁律（重申）

快照率100% / 禁改生产值守进程先灰度 / 禁吞异常静默续跑 / 抢锁不重试失败即退 / 禁改看门狗探活逻辑与巡检规则 / PR 合并禁直推。
