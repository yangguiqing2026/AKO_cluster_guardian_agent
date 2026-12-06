# 派发单：WO-HAI-20261015-003 guardian 分支推送人工核验

执行体：Cline（AKO 运维/施工线）　工作目录：`D:/AKO/AKO_cluster_guardian_agent`
工单卡（逐字）：同目录 `_wo003_guardian_push_window_card_v1.0.0.md`　总规划师：老杨

## 一、任务定性
WO-HAI-20261015-002（guardian 单实例锁）已验收完工，本单只做**交付最后一公里**——把已验收完工分支的 ref 推到远端；**不改代码、不改测试、不扩大灰度、不处理凭据本体**。完工状态以 002 验收为准，本单不重新裁决功能正确性。

## 二、前置事实（已由派发方只读核实，供你省去重复侦查）
- 002 已完工分支：`feature/WO-HAI-20261015-002-guardian-single-instance-lock`，HEAD `dbe2983`（短号），完整链：`c975554 → 88098c8 → dd30f2f → 945357a → dbe2983`
- 该分支 **ref 已在生产仓** `D:/AKO/AKO_cluster_guardian_agent`（Phase D"分支 ref 取回本仓、不 checkout 生产工作区"），生产工作区仍停在 `feat/guardian-instance-lock`（**不要切分支**）
- 远端配置：
  - `origin` = `git@gitee.com:yangguiqing1970/ako_cluster_guardian_agent.git`
  - `github` = `git@github.com:yangguiqing2026/AKO_cluster_guardian_agent.git`
- 工单卡执行步骤指定 `git push origin <branch>` → 目标远端为 **origin（gitee）**；是否同时推 github 由你按卡判断，不确定则只推 origin 并在回执里注明
- 生产仓工作区存在既有未提交改动（`config/guardian_active_duty.yaml` 等）与若干未跟踪文件，**一律不动**

## 三、执行要求
1. 严格按工单卡【执行步骤】：`git fetch origin` → `git status` → `git branch --show-current` → `git log --oneline origin/<target>..HEAD` → 复核 002 验收（41 例、覆盖率双口径、C1–C5）→ `git push origin <branch>`
2. 记录：remote、branch、HEAD sha、push 前后 ref、结果
3. 交付：①推送前核验表（remote/branch/sha/ahead/behind/测试引用）；②push 回执**或**凭据阻断记录（阻断点、时间、下一步）；③成功给远端链接/ref 更新记录，失败保留现场、**硬重试不超过 1 次**
4. 非 TTY 环境注意：`cline` 命令须加 `< /dev/null`；`-P deepseek`

## 四、铁律与禁止（以工单卡为准，此处提示红线）
- 禁 force push、禁推保护分支（`master`）、禁夹带未验收 commit
- 禁把授权码/token/邮箱授权串写入任何文件、脚本、提交信息或日志；凭据只走受控注入
- 无 push 回执**不得**报"已交付"；push 失败若属凭据阻断，**立即停止并记录阻断，不绕凭证、不降级保护**
- 禁合并/删除分支（除非另有工单）

## 五、时限
30 分钟凭据窗口；窗口外只登记等待，不反复试探。

## 六、输出
完成或阻断后，输出一段文本回执：核验表 + 结果/阻断 + 下一步，供派发方只读验收。
