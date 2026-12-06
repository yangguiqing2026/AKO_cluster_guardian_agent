# Changelog

所有版本变更记录基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/) 规范。

## [v1.1.1] - 2026-10-25

### Fixed
- **单实例锁 mono 纪元复位死锁**（WO-OPS-20261025-001）：主机重启后 monotonic 时钟
  复位，陈旧锁年龄为负 → 永久拒接管（exit=4），supervisor 重启 112 次瘫痪。
  `incumbent_age()` 现于 mono 年龄为负时改用 wall 时钟年龄兜底（实例记录
  last_beat_wall 优先，退锁内 wall_ts）；无 wall 数据维持保守拒接管。
  新增 3 条测试覆盖：陈旧 wall 自动接管 / 新鲜 wall 正常拒接管 / 无 wall 保守拒接管。

## [v1.1.0] - 2026-07-25

### Added
- 7 条巡检规则（INS-001 ~ INS-007）
- 令牌桶节流（rate_limit: 6req/min）
- 诊断书挂牌抽查（INS-005，仅查文件名与元数据）
- Git 修复分支残留检查（INS-006，读取 hub 缓存）
- 待命 Agent 激活到期检查（INS-007）
- Obsidian Tasks 格式告警输出
- 守护进程主循环（IPC 心跳 + 定时钩子调度）

### Fixed
- 字段名修正：`last_diagnosis_date` → `health.last_diagnosis`
- 字段名修正：`health_status` → `health.status`
- 时区统一为北京时间（UTC+8），避免 UTC 误报
- Registry 扁平化 JSON 结构加载与 UTF-8 BOM 兼容
- `auto_blocker.py` 事件总线依赖注入（对接 AKO_hub EventBus）

## [0.1.0] - 2026-07-30

### Added
- 项目初始化
- Agent Card 创建
- 标准目录结构建立

---

> 作者：AKO_studio
> 日期：2026-08-22