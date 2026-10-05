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

---

> 作者：AKO_studio
> 版本：v1.1.0
> 日期：2026-08-22