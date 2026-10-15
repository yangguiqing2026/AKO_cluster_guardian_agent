# AKO_cluster_guardian_agent

> **Agent ID**: AKO_cluster_guardian_agent
> **名称**: AKO Cluster Guardian Agent（集群纪委）
> **版本**: v1.1.0
> **作者**: AKO_studio
> **状态**: production

## 简介

AKO Agent 集群的**纪委**。站在 Clinic 外面做外部监督，纯行政零技术：不读代码、不诊断、不产出修复建议，只输出两类文件——体检预约单（REQ-*.json）和告警（ALERT-*.json）。

## 核心职责（7 条巡检规则）

| 规则 | 巡检项 | 输出 |
|------|--------|------|
| INS-001 | 体检周期检查（active 且 >7 天未诊断 → 发预约单） | REQ-*.json |
| INS-002 | Clinic 队列积压检查（pending > 5 → 告警） | ALERT-*.json |
| INS-003 | 阻断超期检查（blocked > 24h → 升级告警） | ALERT-*.json |
| INS-004 | 隔离超期检查（quarantine > 72h → 升级告警） | ALERT-*.json |
| INS-005 | 诊断书挂牌抽查（随机 5%，仅查文件名/元数据） | ALERT-*.json |
| INS-006 | Git 修复分支残留检查（fix 分支 >7 天未合并） | ALERT-*.json |
| INS-007 | 待命 Agent 激活到期检查 | ALERT-*.json |

## 快速开始

```bash
# 安装依赖
pip install -r requirements.txt

# 单次巡检（前台执行一次 7 条规则，输出 JSON 摘要）
python main.py --mode=once

# 守护模式（由 ako_hub 通过 subprocess 拉起，日间仅发送 IPC 心跳）
python main.py --mode=daemon --parent=ako_hub

# 自动阻断器（可选，读取 pipeline_state.json 并阻断异常 Agent）
python auto_blocker.py
python auto_blocker.py --daemon
python auto_blocker.py --unblock AKO_pack_agent --reason "已修复GUI残留"
```

## 配置说明

| 文件 | 用途 |
|------|------|
| `config/guardian_inspection_rules.yaml` | 7 条巡检规则定义（含令牌桶节流 rate_limit） |
| `config/guardian_output_schema.json` | 输出格式锁（REQ/ALERT 字段与禁用内容约束） |
| `config/AKO_cluster_guardian_agent_config.yaml` | Agent 基础配置（agent_id、日志级别） |

## 目录结构

```
config/                        # 配置文件
docs/                          # 文档
output/                        # 运行时输出（request_queue/、alert_queue/）
inspector/                     # 巡检器（预留）
src/core/                      # 业务逻辑（核心入口为根目录 main.py）
tests/                         # 单元测试
whitelist/agent_exceptions.json # 白名单豁免
```

## 依赖

- python>=3.9
- pyyaml>=6.0

## 单实例锁（WO-006）

> 依据: `AKO_guardian_single_instance_lock_whitepaper_v1.0.0`（vault/inbox）
> 一句话：同一主机同时只允许一个 guardian 在岗；崩溃可安全接管，正常退出现场干净。

**仲裁手段**：原子排他创建（`O_CREAT|O_EXCL`），不引入 flock/msvcrt 第二套文件锁（白皮书 §5）。

| 项 | 值 / 位置 |
|---|---|
| 锁文件 | Windows `<repo>\output\state\guardian.lock`；POSIX `/run/ako/guardian.lock`（无写权限自动降级 `~/.ako/guardian.lock`，启动日志注明） |
| 锁内容 | JSON：`pid / start_time / version / host / mono_ts / wall_ts`（先写 `<lock>.tmp.<pid>` 再原子重命名，防读到半截 JSON） |
| 实例记录 | `AKO_registry_agent/registry_db/instances/AKO_cluster_guardian.json`（`status: active｜stopping`，看门狗**只读**引用 `last_beat_wall`） |
| 事件流 | `AKO_registry_agent/registry_db/events/guardian_lock.jsonl`（`lock_acquired` / `lock_collision` / `takeover` / `lock_released`，append-only） |
| 心跳 | 60s renew（实例记录 `last_beat_wall` + `last_beat_mono`）；主进程每秒探活心跳线程，死亡即自重启并记事件 |
| TTL 判定 | `now_mono - last_beat_mono > 900` → 过期（全走单调时钟，wall 仅展示；时钟回拨无影响） |
| 降级回写 | registry 不可写时事件改落 `output/state/guardian_lock.fallback.jsonl`，每 60s 重试回写；恢复后补写并记 `registry_recovered`；连续 24h 未恢复走既有告警通道（netwatch） |

**退出码**（白皮书 §6.7）

| 码 | 语义 |
|---|---|
| 0 | 正常退出（双清完成：删锁 + 删实例记录 + 记 `lock_released`） |
| 2 | 锁获取失败且非撞锁（目录不可写 / 接管重试仍冲突 / 备份失败） |
| 3 | 撞锁：incumbent 存活，challenger 让位 |
| 4 | 拒接管：incumbent 已死但 TTL 内，未显式强接 |

**运维命令**

```powershell
# 只读预检（看门狗拉起前闸门；不创建不修改）：空闲/本进程持有 → 0，被他人持有 → 3
python main.py --check-lock            # 人类可读
python main.py --check-lock --json     # 结构化

# 撞锁/接管排查
Get-Content ..\AKO_registry_agent\registry_db\events\guardian_lock.jsonl -Tail 20

# TTL 内显式强接（必须双参；单用只打印 incumbent dump 并 exit 4）
python main.py --force-takeover            # 只打印 dump（不接管，exit 4）
python main.py --force-takeover --yes      # 真强接：备份旧锁 → 记 takeover(force) → 接管

# 一键启动（含 -CheckLock 预检）
powershell -File .\start_guardian.ps1
powershell -File .\start_guardian.ps1 -CheckLock
```

**已知限制（残余风险，须人工知晓）**

1. **PID 复用**：pid 探活以外的第二道防线是进程创建时间比对（Windows `GetProcessTimes` / POSIX `/proc/<pid>/stat`，容差 5s）。取不到创建时间时（如无权限）只能以 **TTL 15min** 为最终兜底——极端情况下"死亡进程 pid 恰被新进程复用"最坏在 TTL 窗口内被误判为在岗，表现为 challenger 让位（exit 3/4），不会造成双持有。
2. **主机重启后 mono 纪元复位**：单调时钟随重启归零，旧实例记录的 `last_beat_mono` 会大于当前值（age < 0），此时按"未过期"保守处理 → **拒接管 exit 4**，需人工确认后执行 `--force-takeover --yes`（日志会提示"疑似主机重启/时钟纪元复位"）。
3. **强杀窗口**：`kill -9` 后锁文件与实例记录残留，由 TTL 兜住自动接管；崩溃窗口（双清第 2、3 步之间被杀）同样由 TTL 兜住，不构成永久残留。

---

> 作者：AKO_studio
> 版本：v1.1.0
> 日期：2026-08-22