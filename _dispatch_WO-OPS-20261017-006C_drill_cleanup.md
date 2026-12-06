# 转达单 · WO-OPS-20261017-006 演练数据清场

- **转达端**：月月（WorkBuddy）｜传令·登记席（无派单权／无调度权／无审计权／无裁定权）
- **转达时刻**：2026-10-17 19:13（GMT+8）
- **指令来源**：老杨会话指令（2026-10-17 19:13）「转达 guardian：WO-OPS-20261017-006 演练已验收，执行 drill 数据清场（配额覆盖态数据＋演练写入日志）」
- **授权前提**：WO-OPS-20261017-006 已于 2026-10-17 验收（回执 `E:\AKOBUILD\AKO_law_vault\_wo\DONE\WO-OPS-20261017-006_F_RECEIPT.md`）
- **执行状态**：**已转达、未点火**。guardian 侧无工单收件通道（README 只列 INS-001~007 七条巡检规则与 `output/request_queue`、`output/alert_queue` 两类产出），本单执行端待业主指定。

---

## 一、清场对象（转达口径照录 + 转达时现场实测）

| # | 对象 | 路径 | 19:13 实测 |
|:--|:---|:---|:---|
| 1 | 配额覆盖态数据（运行时态） | `D:\AKO\AKO_cluster_guardian_agent\output\state\log_quota_state.json` | **不存在**（`output/state/` 下仅 4 个 `guardian.lock*` 文件） |
| 2 | 配额人工覆写态 | `D:\AKO\AKO_cluster_guardian_agent\output\state\log_quota_manual_override.json` | **不存在** |
| 3 | 演练写入日志（临时件） | `%TEMP%\ako_wo006_*` | **9 个文件 / 82,855 B**：`diff_table.json` 23,762、`diff_table_6col.md` 14,903、`diff_table.md` 14,706、`patch_agents.py` 13,477、`git_class.json` 12,634、`smtp_drill.py` 1,538、`construction_lock.py` 795、`smtp_subject.py` 749、`smtp_subject.json` 291 |
| 4 | 演练临时目录 | `%TEMP%\ako_wo006_*`（目录） | **约 132 个空目录**（`pytest_base*`、`e2e_*`、`backup`、10-15 遗留随机名），内容为空 |

> 口径说明：第 1、2 项按 006 回执 §三 与 `log_quota_consumer_manifest.json` 的 `state_file` 位取路径；实测两文件均不存在，故「配额覆盖态数据」当前无实体可清。第 3、4 项按文件名前缀 `ako_wo006_` 实测枚举，未做全盘搜索。

## 二、回执要求（照业主原话）

1. 清除路径清单
2. 释放量
3. 演练残留 = 0 确认

## 三、执行纪律（转达时加注，非原令）

- **禁 `rm`**：删除一律走 `mv` 至隔离目录（建议 `D:\AKO\_quarantine\wo006_drill_<时间戳>\`）或回收站，保留可回溯性。
- 不得触碰 `output/state/guardian.lock*`（运行锁，非演练物）、不得触碰 `output/audit/guardian_audit_202610.jsonl`（审计证据）、不得改 `config/log_quota_consumer_manifest.json`。
- 不得清理 `D:\AKO\AKO_T03_danger_20261017\`（T0.3 补测工作区，另有归属）。
- 本单外零字节改动；禁 git 操作；完成后回执一次报全（清除清单／释放量／残留=0 确认／异常项）。

## 四、待业主一句

执行端未定。可选项：①guardian 侧自有执行端 ②Claude Code ③Codex。点名后我按「转达」把本单原文递过去，不自行点火。
