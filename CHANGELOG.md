# Changelog

所有版本变更记录基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/) 规范。

## [Unreleased] - 2026-12-06

### Fixed
- **启动窗口 SIGTERM 留孤儿锁**：`_daemon_run` 把信号处理与 `install_exit_cleanup()`
  前置到获锁后、任何慢初始化之前。此前进程在获锁→注册 handler 之间收到 SIGTERM/
  SIGINT 会按默认处置立即终止，锁与实例记录来不及双清，留下孤儿锁（集成测试按
  「锁就绪」即刻投递信号会命中）。新增对 SIGBREAK 与受限环境（非主线程）的兜底。
- **事件流多进程并发丢行**（lock_collision 3→2 flaky）：`RegistryStore._append_line`
  改用旁车锁文件 + `O_CREAT|O_EXCL` 自旋（与 §5 单实例锁仲裁同一手段，不引入第二套
  锁机制），写前排他、写后释放，带 5s 超时 / 30s stale 强拆。Windows 上多进程并发
  append 同一 jsonl 曾偶发丢行：stdout 打了 3 条 COLLISION、事件文件只落 2 条。
  该测试 20/20 连跑全过，全量 248 passed（此前 3 次里 1 挂）。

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