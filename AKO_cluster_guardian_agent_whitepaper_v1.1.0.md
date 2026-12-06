# AKO_cluster_guardian_agent 架构白皮书

**Agent 集群外部巡检与行政监督：纪委**

---

| 项目 | 内容 |
|------|------|
| **作者** | AKO_studio |
| **版本** | v1.1 |
| **日期** | 2026-07-25 |
| **状态** | 修订待实施 |

---

## 一、定位与边界

AKO_cluster_guardian_agent 是 AKO Agent 集群的**纪委**。站在 Clinic 外面做外部监督，专查"谁该体检了"和"Clinic 有没有罢工"。

| 能做 | 不能做 |
|------|--------|
| 查 Registry 心跳、诊断日期、状态时长 | 读取代码做静态分析 |
| 数 Clinic 队列文件数 | 调用 LLM 分析逻辑 |
| 比对诊断书文件名和元数据（挂牌抽查） | 读取诊断书内容（DS-*.json 内部） |
| 向 Clinic 发 REQ 预约单 | 自己生成诊断书 |
| 向管理员发 ALERT 告警 | 自己判断 Agent 有没有病 |

**Guardian 是挂号处 + 纪委，不是医生。**

---

## 二、核心职责（纯行政，零技术）

### 2.1 四大巡检项

| 巡检项 | 动作 | 输出 |
|--------|------|------|
| **体检周期巡检** | 扫描 Registry，发现超期未体检 Agent → 向 Clinic 发 REQ | `REQ-*.json` |
| **Clinic 队列巡检** | 发现诊断书积压 → 告警"Clinic 可能卡死" | `ALERT-*.json` |
| **阻断/隔离超期巡检** | 发现 blocked/quarantine 超期 → 升级告警 | `ALERT-*.json` |
| **诊断书挂牌抽查** | 随机抽查 DS 文件名和元数据 → 违规告警"病理科异常" | `ALERT-*.json` |

### 2.2 新增低频保护巡检

| 巡检项 | 动作 | 输出 |
|--------|------|------|
| **待命 Agent 激活到期检查** | `expected_activation` 已过期且无更新 → 推你确认 | `ALERT-*.json` |
| **Git 修复分支残留检查** | 读取 AKO_hub 缓存，fix 分支残留超 7 天 → 告警 | `ALERT-*.json` |

---

## 三、巡检规则（guardian_inspection_rules.yaml）

```yaml
meta:
  author: "AKO_studio"
  version: "1.1"
  date: "2026-07-25"

rate_limit:
  max_req_per_minute: 6
  burst_allowance: 2
  note: "防止凌晨2:00风暴，令牌桶节流"

inspection_rules:
  - name: "体检周期检查"
    id: "INS-001"
    target: "AKO_registry_agent/registry_db/agents/"
    condition: "active_agent.last_diagnosis_date > 7 days ago"
    action: "submit_scan_request"
    output_format: "REQ-*.json"
    severity: "warning"
    note: "向Clinic发体检预约单，不直接诊断"

  - name: "Clinic队列积压检查"
    id: "INS-002"
    target: "AKO_clinic_agent/interface/diagnosis_queue/"
    condition: "pending_count > 5"
    action: "alert_admin"
    severity: "critical"
    message: "Clinic诊断队列积压{N}份，可能卡死，请人工检查"

  - name: "阻断超期检查"
    id: "INS-003"
    target: "AKO_registry_agent/registry_db/agents/"
    condition: "health_status == blocked AND duration > 24 hours"
    action: "escalate_alert"
    severity: "critical"
    message: "Agent {name} 被阻断超24小时，请人工裁决"

  - name: "隔离超期检查"
    id: "INS-004"
    target: "AKO_registry_agent/registry_db/agents/"
    condition: "health_status == quarantine AND duration > 72 hours"
    action: "escalate_alert"
    severity: "warning"
    message: "Agent {name} 被隔离超72小时，请人工裁决"

  - name: "诊断书挂牌抽查"
    id: "INS-005"
    target: "AKO_clinic_agent/interface/diagnosis_queue/"
    condition: "random_sample(5%)"
    action: "validate_naming_and_metadata"
    on_violation: "alert_admin"
    severity: "warning"
    message: "Clinic病理科输出命名或元数据违规，请检查"
    note: "v1.1修正：只查文件名和元数据（大小、修改时间），不读内容"

  - name: "Git修复分支残留检查"
    id: "INS-006"
    target: "AKO_hub/git_metadata_cache.json"
    condition: "fix branch exists AND merged == false AND age > 7 days AND cleanup_status != branch_deleted"
    action: "alert_admin"
    severity: "warning"
    message: "修复分支 {branch_name} 残留超7天未合并，请清理"
    note: "v1.1修正：读取AKO_hub缓存，不直接感知Git CLI"

  - name: "待命Agent激活到期检查"
    id: "INS-007"
    target: "AKO_registry_agent/registry_db/agents/"
    condition: "status == standby AND business_cycle.expected_activation < today"
    action: "alert_admin"
    severity: "info"
    message: "Agent {name} 预计激活时间已到期，请确认延期或激活"
```

---

## 四、输出格式锁（guardian_output_schema.json）

Guardian 只能输出两种文件，此 Schema 锁死权限：

```json
{
  "$schema": "AKO_guardian_output_v1.1",
  "meta": {
    "author": "AKO_studio",
    "version": "1.1",
    "date": "2026-07-25"
  },
  "allowed_output_types": ["scan_request", "alert"],
  "forbidden_content_patterns": [
    "发现.*bug",
    "发现.*漏洞",
    "发现.*错误",
    "建议.*修改.*代码",
    "建议.*修复.*第.*行",
    "诊断.*结果",
    "三LLM.*一致",
    "confidence.*0\.",
    "函数.*应该.*拆分",
    "存在.*安全隐患"
  ],
  "scan_request_schema": {
    "filename_pattern": "REQ-YYYYMMDD-NNN.json",
    "required_fields": [
      "request_id",
      "request_type",
      "trigger_source",
      "trigger_reason",
      "target",
      "requested_at"
    ],
    "forbidden_fields": [
      "findings",
      "severity",
      "diagnosis",
      "suggested_fix",
      "confidence"
    ],
    "trigger_reason_max_length": 100,
    "template": "Agent {name} 超过{N}天未诊断，请安排体检"
  },
  "alert_schema": {
    "filename_pattern": "ALERT-YYYYMMDD-NNN.json",
    "required_fields": [
      "alert_id",
      "alert_type",
      "severity",
      "message",
      "action_required"
    ],
    "max_length": 200,
    "severity_enum": ["critical", "warning", "info"],
    "obsidian_tasks_format": true
  }
}
```

---

## 五、输出示例

### 5.1 体检预约单（REQ-*.json）

```json
{
  "request_id": "REQ-20260725-001",
  "request_type": "scheduled_scan",
  "trigger_source": "AKO_cluster_guardian_agent",
  "trigger_reason": "AKO_quote_agent超过7天未进Clinic体检",
  "target": {
    "agent_name": "AKO_quote_agent",
    "scan_scope": "full",
    "priority": "normal"
  },
  "requested_at": "2026-07-25T02:00:00+08:00"
}
```

### 5.2 状态告警（ALERT-*.json）

```json
{
  "alert_id": "ALERT-20260725-001",
  "alert_type": "clinic_backlog",
  "severity": "critical",
  "message": "Clinic诊断队列积压8份，可能卡死",
  "action_required": "人工检查Clinic运行状态"
}
```

### 5.3 Obsidian Tasks 格式（v1.1 新增）

Guardian 的 ALERT 输出兼容 Obsidian Tasks 插件：

```markdown
- [ ] Agent AKO_quote_agent 被阻断超24小时 #task
  due:: 2026-07-26
  priority:: high
  source:: AKO_cluster_guardian_agent
  alert_id:: ALERT-20260725-001
```

---

## 六、目录结构

```
AKO_cluster_guardian_agent/
├── config/
│   ├── guardian_inspection_rules.yaml
│   └── guardian_output_schema.json
├── inspector/
│   └── .gitkeep
├── output/
│   ├── request_queue/
│   │   └── .gitkeep
│   └── alert_queue/
│       └── .gitkeep
└── whitelist/
    └── agent_exceptions.json
```

---

## 七、与现有体系集成

| 组件 | 集成方式 |
|------|----------|
| **AKO_hub** | Guardian 的 ALERT 通过 AKO_hub 路由到桌面弹窗 + 邮件 + review_queue；REQ 通过 AKO_hub 转发到 Clinic inbox |
| **AKO_registry_agent** | Guardian 只读 `registry_db/agents/` 目录，不写 |
| **AKO_clinic_agent** | Guardian 只写 `interface/inbox/REQ-*.json`，不读诊断书；挂牌抽查只查文件名和元数据 |
| **AKO_netwatch_agent** | 复用其邮件告警通道和日志格式，不重复造轮子 |
| **Obsidian** | ALERT 挂载为 Tasks 插件待办，支持截止日期和优先级管理 |

---

## 八、权限矩阵（硬约束）

| Guardian 能读 | Guardian 不能读 |
|---------------|----------------|
| `registry_db/agents/` 文件列表和 JSON 内容 | 代码文件（.py） |
| `diagnosis_queue/` 文件名和元数据（大小、修改时间） | 诊断书内容（DS-*.json 内部） |
| `treatment_log/` 文件列表 | 治疗日志内容 |
| `AKO_hub/git_metadata_cache.json` | Git 仓库直接访问 |

| Guardian 能写 | Guardian 不能写 |
|---------------|----------------|
| `output/request_queue/REQ-*.json` | `diagnosis_queue/DS-*.json` |
| `output/alert_queue/ALERT-*.json` | 任何代码/配置文件 |
| `whitelist/agent_exceptions.json` | 任何处方执行脚本 |

---

## 九、执行清单

- [ ] 创建 `AKO_cluster_guardian_agent/` 完整目录结构
- [ ] 写入 `guardian_inspection_rules.yaml`（v1.1，增加 rate_limit 和挂牌抽查）到 `config/`
- [ ] 写入 `guardian_output_schema.json`（v1.1，增加 Obsidian Tasks 格式）到 `config/`
- [ ] 创建 `inspector/.gitkeep`
- [ ] 创建 `output/request_queue/.gitkeep` 和 `output/alert_queue/.gitkeep`
- [ ] 创建 `whitelist/agent_exceptions.json`（初始为 `[]`）

---

## 十、v1.1 变更摘要

| 变更项 | 说明 |
|--------|------|
| **令牌桶节流** | 增加 rate_limit: 6req/min，防止凌晨 2:00 风暴 |
| **挂牌抽查** | INS-005 改为只查文件名和元数据，不读 DS 内容，修复语义越权 |
| **读 hub 缓存** | INS-006 改为读取 `AKO_hub/git_metadata_cache.json`，不感知 Git CLI |
| **Obsidian Tasks 集成** | ALERT 输出兼容 Tasks 插件，支持截止日期和优先级 |
| **反馈闭环** | ALERT 附带 `/registry update` 指令，处理后自动更新 Registry，避免循环空转 |

---

## 十一、结语

**Guardian 要，但不能进 Clinic。** v1.1 解决了越权、风暴、循环空转和职责模糊，从"杂役"升级为"纪委"。Guardian 的笔被格式锁住了，它想越界也写不出来。
