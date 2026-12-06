---
title: WO-HAI-20261015-003 guardian 分支推送人工核验单
description: guardian 单实例锁已完工分支的推送前人工核验与凭据窗口执行；只推已验收提交，不改正文与测试。
author: AKO_studio
date: 2026-10-15
version: v1.0.0
status: 待派发 / 等凭据窗口
tags: [governance, workflow, deploy, monitor, test]
---

# WO-HAI-20261015-003 guardian 分支推送人工核验单

【工单】WO-HAI-20261015-003（建议号，待正式发号）  
【模块】AKO_cluster_guardian / 分支推送 / 交付最后一公里  
【动作】推送前核验 / 凭据窗口执行 / 回执留痕  
【范围】只处理 WO-HAI-20261015-002 已验收完工分支的远端推送：核验分支、提交、测试、远端状态，执行 push 或记录凭据阻断；不改代码，不改测试，不扩大灰度范围，不处理凭据本体。

【前置状态】  
002 已完工：41 例全过、覆盖率双口径 ≥80%、灰度 C1–C5 全 PASS、沙箱零改动；剩余阻塞为分支推送需人工，凭据阻断。

【铁律】  
1. 完工状态以 002 验收为准；本单不重新裁决功能正确性。  
2. push 前必须完成 fetch / status / ahead-behind / 测试或验收引用复核。  
3. 凭据只走受控注入，不入仓库、不入脚本、不入提交信息、不入日志。  
4. push 失败且属凭据阻断，立即停止并记录阻断，不绕凭证、不降级保护。

【禁止】  
1. 禁止 force push，禁止推保护分支，禁止夹带未验收 commit。  
2. 禁止把授权码、token、邮箱授权串写入任何文件或环境留痕。  
3. 禁止以“测试过了”替代远端回执；无 push 回执不得报已交付。  
4. 禁止合并/删除分支，除非另有工单。

【执行步骤】  
```bash
git fetch origin
git status
git branch --show-current
git log --oneline origin/<target>..HEAD
# 复核 002 验收：41 例、覆盖率、C1-C5
git push origin <branch>
```
记录：remote、branch、HEAD sha、push 前后 ref、结果。

【交付】  
1. 推送前核验表：remote/branch/sha/ahead/behind/测试引用。  
2. push 回执或阻断记录：凭据阻断须写清阻断点、时间、下一步。  
3. 若成功：远端链接或 ref 更新记录；若失败：保留现场，不硬重试超过 1 次。

【时限】30 分钟凭据窗口；窗口外只登记等待，不反复试探。

【受理签署】  
执行人：__________  
凭据窗口：__________  
结果：__________
