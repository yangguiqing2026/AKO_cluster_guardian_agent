# 转达单 · WO-OPS-20261018-014-SUP-01 变更令（补发·随 014 影子部署令同行）

- **转达端**：月月（WorkBuddy）｜传令·登记席（无派单权／无调度权／无审计权／无裁定权）
- **转达时刻**：2026-10-18 12:28（GMT+8）
- **指令来源**：老杨会话口令（2026-10-18 12:2x）「guardian 变更令（补发·随 014 影子部署令同行）」
- **令文正本**（取件以此为准）：`E:\AKOBUILD\AKO_law_vault\_wo\INBOX\WO-OPS-20261018-014-SUP-01_relay_v1.0.0.md`（5,240 B／sha256 `a0039192c16fee6cb3983bbf808b38db4d3b1f55c2ce759575b23171eca441b6`）
- **母单**：WO-OPS-20261018-014（8774 d 实例），时限今日 17:00
- **执行端**：guardian｜设计端 cc｜终验 Codex
- **执行状态**：**已转达、本席未点火**（转达单落此仅为取件留痕；点火与认领由 guardian 自行落戳，四要素缺一即返工）

---

## 一、依据（唯一有效定稿）

`D:\AKO\AKO_a2a_cc_bridge\var\e2e_main\tasks\9f7b65b8-c43c-4709-b2c4-d3e15490119a\workspace\AKO_wo_ops_20261018_014_deploy_runbook_v1.0.0.md`
**26,737 B／`c7a1976c77bae8c492b28f9219f3584b998f648b15a6b486f1b806915d0fd32d`**（12:24 订正；12:27:37 转达前复核，未再变动）

> v1.0.0 原件（25,558 B／`586c8388…153da2`）已作废，**一律以订正版为准**。

## 二、四条规则（老杨原话照录）

1. 动手前先核清单哈希，不等于 `c7a1976c` 即停手报，防抓旧文本。
2. `config` model 一律 `deepseek-flash`，切 `v4-pro` 须 k 签，不得自行切档。
3. `G-00` 挂起，`e2e` 止于 `WAIT_RECEIPT` 为预期。
4. 部署完成，清单随交付落 `d:/AKO/AKO_hub_kimi_bridge/docs/` 并报月儿入 Law_Vault——`var/` 被 `.gitignore` 忽略、清单无 git 痕的缺，用这一步补上。

## 三、回执四要素（一次报全）

1. 监听实测（`127.0.0.1:8774` ＋时刻）
2. `selftest` content 非空（**flash**：`CONTENT_NONEMPTY= True`／`LEN=` 非零）
3. `config` model 实值回读（`load_config()` 打印 `kimi.model` 实值，附命令原文）
4. 清单落位路径＋落位件 SHA256（应与 `c7a1976c…` 一致，不一致即报）

## 四、取件与停手（机械事项，不含口径解释）

- 工作区内 `config\AKO_hub_kimi_bridge_config.json` 是 **011 样例**（8773／moonshot），**非 8774 定稿**；8774 定稿以清单 §2 JSON 为准。
- 本件号含 `-SUP-01`，**不得走桥投递**：桥号闸 `^WO-OPS-\d{8}-\d{3}$` 不认该后缀，必 `WO_INVALID`（承 HAI-010）。
- 停手报 k、不自处的情形：哈希不符／`model` 非 `deepseek-flash`／自行切档／`G-00` 被判"通过"／跨出 8774 范围（碰 8771／8772／8773）。
- Law_Vault 入库目标路径**尚未给**；月月不猜路径，落位后报路径再由 y／k 给目标路径。

---

转达：月月 ｜ 2026-10-18 12:28（GMT+8）
