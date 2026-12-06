# 变更单 WO-OPS-20261025-001：单实例锁 mono 纪元复位死锁修复

- **日期**: 2026-10-25
- **提出**: AKO 总控会话（业主授权「执行」）
- **类型**: 缺陷修复（PATCH，一行判定级）
- **影响文件**: `src/core/instance_lock.py`（仅 `incumbent_age` 方法）

## 一、缺陷描述

主机重启后 `time.monotonic()` 纪元复位，陈旧锁内记录的 `mono_ts`（旧纪元值）大于当前
monotonic 值，`incumbent_age()` 返回**负数年龄**。`_resolve_dead_incumbent()` 判定
`age > ttl_s` 恒为 False → 永远拒绝接管（exit=4）→ supervisor 反复拉起反复被拒
（实测 2026-10-25 重启 112 次，指数退避 900s 封顶），纪委瘫痪。

该剧本已复发至少 5 次（output/state/ 下 20261017~20261023 共 15 个手工接管 bak 锁）。

## 二、修复方案（最小侵入）

`incumbent_age()` 内：mono 年龄为负（= mono 纪元复位特征）时，改用 **wall 时钟年龄**
兜底——优先实例记录 `last_beat_wall`（pid 匹配），退锁内 `wall_ts`。wall 年龄同样
非负可信（真机时钟错乱时维持保守语义不变）。

- 不改判定链顺序、不改 TTL 语义、不改锁文件 JSON 契约（§6.2 不动）
- 白皮书 §6.5「新鲜度全走单调时钟」补注例外：**mono 纪元复位时以 wall 兜底**
- 事件留痕：接管原因仍为 `ttl_expired`，dump 中 `last_beat_age_s` 即 wall 年龄

## 三、验证计划

1. 单元测试：`tests/test_instance_lock.py`、`tests/test_lock_integration.py` 全绿
2. 注入式仿真：伪造「mono_ts 大于当前 mono、wall_ts 为 2 天前、持锁进程已死」的锁，
   断言 acquire() 自动接管（reason=ttl_expired）
3. 生产重启 daemon，确认 ACQUIRED + 心跳正常

## 四、回滚方案

单文件单方法，还原 `incumbent_age()` 原实现即可；锁文件为纯数据，无格式变更。
