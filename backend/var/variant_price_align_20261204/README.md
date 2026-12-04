# 多规格商品逐 SKU 规格价对齐清单（2026-12-04，只读 DRY_RUN）

## 0. 这是什么

用户 2026-12-04 实测产线：SPU `4cc62c2c-fc64-4168-aac2-e745fd0840df`（prod spu id 16150，零售价
1299）的 75 吋与 85 吋在 PDP 上都显示 1299。根因是 `Sku.variant_price` 没回填（全库仅 5 行），
按 `AGENTS.md`「定价铁律」报价价回退 `Spu.retail_price`；而自营报价又是旧补价留下的零售价。

本目录的 `build_plan.py` 只做一件事：**给每个 ACTIVE 多规格 SPU 的每个 ACTIVE SKU 算出一个
`target_price` 和对应动作，输出清单供用户核验**。脚本默认 DRY_RUN，只 SELECT；写库由
`apply_plan.py` 负责（默认 DRY_RUN，`--apply` 才写；用户 2026-12-04 已拍板并执行，见 §11）。

> **2026-12-04 修订（第二版）**：取价改为「**`PriceSnapshot` 最早快照优先**」。原规则取「非自营
> 最低现价」，会把 11-30 自营补价 / 12-01 `reprice_offers_per_spec` **拉平后的旧价**当真实价
> （实测 `00ed6884...` 零售 51.80：商家 75 的 Double/King 本是 67.80/79.80，被自营与 m1042 的
> 51.80 拉低）。产线只读实测：14,731 个在售多规格 SKU 中 13,444 个有快照；快照 == 非自营最低价
> 10,843 个（81%）、== 非自营最高价 391 个（被拉平那类）、两者都不是 7 个、只有自营报价 2,179 个。
> 旧产物保留为 `*_old.csv` / `*_old.json`。

## 1. 目标集合

- 商品：`Spu.status = ACTIVE` 且 ACTIVE SKU ≥ 2（多规格）；
- 规格：上述 SPU 下 `Sku.status = ACTIVE` 的全部 SKU（不区分该 SKU 有没有报价）；
- 市场：全库 Offer 都在 GB，快照口径不限市场（等价）。

## 2. `target_price` 优先级（严格按序，用户 2026-12-04 修订版）

| 序 | 来源 | 条件 |
| --- | --- | --- |
| 1 | **快照** | 该 SKU 任意 Offer 在 `PriceSnapshot` 中 `observed_at` 最早一条的 `current_price`（源站变体页真实价，**优先于一切商家/自营现价**） |
| 2 | **商家报价** | 无快照 → 该 SKU 非自营（`merchant_id != 1`）ACTIVE Offer：全部一致取该价；**存在多个不同价 → 待确认，本次不写**（不再自行取最低/最高） |
| 3 | **自营** | 无快照、无非自营报价 → 自营 ACTIVE Offer 的 `current_price` |
| 4 | **零售** | 以上都无 → `Spu.retail_price` |
| 5 | **无法定价** | 都没有 → 跳过，只统计 |

为什么快照优先：11-30 自营补价与 12-01 `reprice_offers_per_spec` 用 `Spu.retail_price` 当规格
基价，把真实变体价拉平成零售价；这些「现价」不可信，只有爬虫写入的 `PriceSnapshot` 保留原值。
产线 3,089 个 SKU 的快照价 ≠ 当前任何 ACTIVE 报价（即现价已被改写）。

## 3. 动作定义（本脚本只计算，不执行）

| 动作 | 规则 |
| --- | --- |
| `写variant_price` | `Sku.variant_price` 为空，或与 target 不同 → 记为写入 target |
| `自营改价×N` | 每个自营 ACTIVE Offer：`current_price != target`，或 `list_price` 原非空且 `!= target` → 改价（成本仍保持 NULL，自营成本铁律） |
| `商家成本重算×N` | 每个非自营 ACTIVE Offer：清单里只算成本 `ceil(target × (1 − 商家折扣率))`（`compute_listing_cost_for_base`，`is_activity` 取 SPU 标记；未设折扣 = 成本等于价），与现值不同才记。**执行脚本**（`apply_plan.py`，2026-12-04 拍板第 4 条）会同时把商家 `current_price` 统一到 target、`list_price` 原非空时同步（清单列不含这项单价，执行数见 §11） |
| `待确认` | 无快照且非自营多价不一致 → **整条不写**（不写 variant_price、不改自营、不重算成本） |
| 搜索文档 | `ProductSearchDocument.min_price/max_price` = 该 SPU 全部 ACTIVE Offer 的 min/max（`catalog/search_services.py::rebuild_search_document`）；自营改价会改变聚合价时，`plan_spu_summary.csv` 的 `search_price_change` 非空，应用时需刷新该 SPU 搜索文档 |

一个 SKU 可同时命中多个动作，`action` 用 `+` 连接（如 `写variant_price+自营改价×1`）。
target 与零售价 >5 倍的 SKU **不跳过**，`notes` 标 `倍率异常：…（不跳过，供勾选）` 并单独计数。

## 4. 产物

| 文件 | 内容 |
| --- | --- |
| `plan_sku_level.csv` | 一行一个 SKU（UTF-8 BOM，Excel 直接打开）；字段见下 |
| `plan_spu_summary.csv` | 一行一个 SPU：规格数、target 区间、各类动作计数、待确认数、搜索价变化、最大倍差 |
| `plan_stats.json` | 全部统计（本 README 数字来源） |
| `samples.md` | 20 条中英对照抽样：用户实测那单 → 快照≠现价 → 待确认（含 10 倍价差单）→ 倍率异常 → 自营改价 → 成本重算 → 只写 variant_price → 无法定价 → 兜底 |
| `*_old.csv` / `*_old.json` / `samples_old.md` | 修订前的旧规则产物（对比用，勿覆盖） |
| `build_plan.py` | 本脚本 |

`plan_sku_level.csv` 字段：

`spu_public_id, spu_title, retail_price, sku_public_id, spec_values, variant_price_before,
target_price, price_source, self_price_before_after, non_self_price, cost_before_after, action, notes`

- `price_source`：快照 / 商家报价 / 待确认 / 自营 / 零售 / 无法定价；
- `self_price_before_after`：自营 ACTIVE Offer 的 `current_price` 现值；有改价时 `旧→新`，多条时 `[N条]` 前缀；
- `non_self_price`：非自营 ACTIVE Offer 价格（1 条直接显示，多条显示 `最低~最高（N条）`）；
- `cost_before_after`：`m<merchant_id>:旧成本→新成本`，多条用 `；` 连接；`NULL` 表示成本为空；
- `notes`：来源（快照含观测时间与时区）、快照≠现价对照、`倍率异常`、待确认原因（多价区间与倍数）、
  无报价、variant_price 被覆盖等。

## 5. 取数与性能

全部批量 `values()` / `values_list()`，无 N+1；单次运行 dev 约 **3 秒**（15,912 SKU）：

1. 多规格 ACTIVE SPU 的 ACTIVE SKU（1 条）；
2. 这些 SKU 的全部 Offer（1 条，~5.7 万行）；
3. 这些 Offer 的全部 PriceSnapshot 按 `observed_at, pk` 排序，逐 SKU 取首条（1 条，~3.9 万行）；
4. 涉及商家的 `discount_rate/activity_discount_rate`（1 条）；标题 `SpuTranslation` zh-CN/en-GB（1 条）。

成本计算直接复用 `merchant_ops.services.compute_listing_cost_for_base`（与定价管线同一函数）。

## 6. 已知局限 / 需要用户拍板的口径选择

1. **快照优先会覆盖更新的商家现价**：产线 398 个 SKU 目标价因改用快照而变化（394 升 / 4 降）。
   快照是 11-16~11-26 的源站价，若商家之后主动调价，会被本次清单忽略（4 个降价案例见第 10 节）。
   要「今天的价」只能等源站风控解除后重抓。
2. **待确认本次为 0**：产线有 520 个 SKU 非自营多价不一致，但**全部都有快照**，按规则 1 已取快照；
   真正「无快照 + 多价不一致」的 SKU 为 0。规则保留，后续新数据一旦出现就会落进「待确认」。
3. **`variant_price` 已有值且与 target 不同会覆盖**：统计在 `variant_price_overwrite_existing`
   并在 `notes` 标注旧值（当前 dev/prod 均为 0，因为该列近乎全空）。若希望「已有值不动」需明确。
4. **`list_price` 原本为空不新建**：自营改价只在 `current_price != target` 或 `list_price` 原非空且
   不同时触发；只改 `current_price` 时 `list_price` 原为空则保持为空（不新造划线价）。
5. **非自营 ACTIVE Offer 价格统一（2026-12-04 已拍板，见 §11）**：执行脚本把商家
   `current_price` 也统一到 target（`list_price` 原非空时同步），成本同时按
   `ceil(target × (1 − 折扣率))` 重算。同 SKU 多商家全部对齐到同一 target（含 `fad46a55`
   那类 10 倍价差：低报价商家被抬到快照价）。
6. **>5 倍不跳过**：`ratio_over5_skus` 单独计数、`notes` 标 `倍率异常`，用户已拍板照写（59 个）。
7. **搜索聚合价只统计 ACTIVE Offer**（与 `rebuild_search_document` 一致），`variant_price` 写入本身
   不改变搜索文档；自营/商家改价都可能改变 min/max，执行脚本按「改前/改后聚合价对比」挑出需要
   刷新的 SPU（不是只按自营改价）。
8. **不处理上下架/可见性**：只对 ACTIVE SKU 出价；INACTIVE 规格（如平台下架）不在目标集合。
9. **执行脚本**：`apply_plan.py`（DRY_RUN 默认 / `--apply` / `--verify` / `--rollback` /
   `--prod`），规则与实测数字见 §11；`action=待确认`/无 target 的行整行跳过。
10. **dev 与 prod 差异**：dev 已被上一批 `variant_price_backfill_20261204` 回写 3,401 行，且 dev 的
    非自营现价已被回写对齐快照，所以 dev 的**目标价与旧规则完全一致**（15,912 个全 same）；
    产线未回写，差异集中在 `source_distribution` 与自营/成本动作。**以 prod 的 `plan_stats.json` 为准**。

## 7. 运行方式

```bash
# dev（backend/ 目录下，Python 用仓库根 .venv）
../.venv/Scripts/python.exe -I var/variant_price_align_20261204/build_plan.py

# 产线（只读 DRY_RUN；不得加 --apply）
cd /srv/joybuy/backend
set -a; . /srv/joybuy/.env; set +a
../venv/bin/python -I var/variant_price_align_20261204/build_plan.py
```

脚本启动第一行会打印 `DB engine=... name=... host=... port=... SELECT DATABASE()=...`，用于确认
连的是哪套库。

## 8. dev 数字（新规则，2026-12-04 17:49，`name=joybuy host=127.0.0.1 port=33060`）

| 项 | 值 |
| --- | --- |
| 多规格 ACTIVE SPU / SKU | 3,311 / 15,912 |
| `variant_price` 将写入 | 12,511（其中已有值被覆盖 0） |
| 自营改价 Offer | 5（涉及 5 个 SKU） |
| 商家成本变化 | 0 |
| 待确认 SKU / SPU | 0 / 0（多价不一致 SKU 0 个） |
| 无法定价 | 0 |
| 目标价与零售价 >5 倍 | 60（不跳过，标 `倍率异常`） |
| 0 价 / 负数 | 0 |
| 同 SKU 多商家价差 >5 倍 | 0（多商家 SKU 共 22） |
| 来源分布 | **快照 14,625** / 商家报价 973 / 自营 314 / 零售 0 |
| 受影响 SPU / 搜索聚合价变化 SPU | 3,308 / 3 |

> dev 的 0 成本变化与仅 5 条自营改价，都是因为上一批回写已把 3,401 个 SKU 的 `variant_price` 与报价
> 对齐；且 dev 的非自营现价已按快照回写，所以 **15,912 个 SKU 的目标价与旧规则逐条相同**（来源标签
> 大量从「商家报价」变为「快照」，值不变）。

## 9. 产线数字（新规则，2026-12-04 17:50 UTC+8，只读 DRY_RUN，`
name=joybuy host=dbaas-db-...ondigitalocean.com port=25060`）

| 项 | 旧规则 | **新规则** |
| --- | --- | --- |
| 多规格 ACTIVE SPU / SKU | 2,829 / 14,731 | 2,829 / 14,731 |
| `variant_price` 将写入 | 14,726（覆盖 0） | 14,726（覆盖 0；5 个已是目标价 → 无动作） |
| 自营改价 Offer（SKU） | 2,694（2,694） | **3,089（3,089）**：升 1,967 / 降 1,122 |
| 商家成本变化（SKU） | 2,919（2,773） | **3,766（3,155）** |
| 来源分布 | 商家 12,228 / 快照 2,203 / 自营 300 | **快照 13,444** / 商家 987 / 自营 300 / 零售 0 |
| 待确认 | —（无此分类） | **0**（非自营多价不一致 520 个，但都有快照） |
| 快照价 ≠ 当前任何 ACTIVE 报价 | — | 3,089 个 SKU（现价被改写） |
| 目标价 vs 零售价 >5 倍 | 51 | **59**（不跳过，`notes=倍率异常`） |
| 目标价 vs 零售价 | 高 1,952 / 低 1,424 / 同 11,355 | **高 2,345 / 低 1,426 / 同 10,960** |
| 搜索聚合价变化 SPU | 2 | **4** |
| 0 价 / 负数 / 无法定价 | 0 / 0 / 0 | 0 / 0 / 0 |
| 受影响 SPU | 2,829 | 2,829 |

**新旧规则目标价逐 SKU 对比**：14,731 个里 **398 个变化（394 升 / 4 降）**，全部是
「商家报价 → 快照」；其余 14,333 个值不变（其中 10,843 个原本取到的商家最低价恰好等于快照，
2,203 个原本就取快照）。也就是说第二版规则只纠正了那批**被拉平 / 现价被改写**的 SKU。

产线文件另存为 `prod_plan_stats.json` / `prod_samples.md` / `prod_plan_sku_level.csv` /
`prod_plan_spu_summary.csv`（从服务器拉回，便于本地核对）；旧规则同名文件加 `_old` 后缀保留。

## 10. 产线数据异常（只读清单里已标注，应用前需用户确认）

1. **同 SKU 两个商家价差 10 倍（已定性：快照站在高价一侧）**：SPU
   `fad46a55-f1aa-4c27-8d96-ff9b227359f3`（床品 Pack of 10）同一规格 44.16 vs 443.96/519.96。
   `PriceSnapshot`（2026-11-26 03:37 +0000）该规格为 **443.96 / 519.96**，与高价商家一致；
   且 44.16 比同 SPU 的「Pack of 2」还便宜（91.76~123.96），显然不合理。新规则取快照
   **443.96 / 519.96**，`notes` 标「倍率异常 10.05 / 11.77 倍」——该 SPU 的 `retail_price=44.16`
   本身也是错的（被拉平的结果），应用前需用户确认是否连带修 `retail_price`。
2. **快照价与零售价 >5 倍 59 个 SKU**：多为「小规格/试用装」快照价远低于零售价（如 CAILAB 耗材
   18.99 → 3.59、PETG 18.99 → 3.59、PLA 2.99 → 23.90），快照是历史价；已不跳过、仅在 `notes`
   标注，供用户勾选排除。
3. **24 个 ACTIVE SKU 没有 ACTIVE Offer**（下架/草稿），target 来自快照，本次只写
   `variant_price`，不动报价。
4. **4 个 SKU 新目标价比旧规则低**（快照 < 商家现价，即商家后来涨价但快照更旧）：
   `5d044c57` 23.99→20.99、`f7038bff` 14.99→14.24 / 17.99→17.09 / 11.99→11.39。这 4 个是
   「快照优先」的代价，用户如要「今天商家价」可单独把这 4 条改为取现价。
5. **未发现 0 价 / 负数 / 多币种问题**：全库 Offer 均在 GB/GBP；没有 SKU 既无报价又无快照（无法定价 0）。

## 11. 执行（`apply_plan.py`，2026-12-04，dev + 产线均已写完）

用户 2026-12-04 逐条拍板后由 `apply_plan.py` 执行；口径见
`docs/26-2026-12-04-optimization-batch.md`「规格价对齐」段：

1. 目标价 = 清单（快照优先，不重算）；2. `Sku.variant_price` ← 目标价；
3. 自营 ACTIVE Offer：`current_price` ← 目标价、`list_price` 原非空时同步、`cost_price = NULL`；
4. 非自营 ACTIVE Offer：`current_price` ← 目标价（`list_price` 原非空时同步），
   `cost_price = ceil(目标价 × (1 − 折扣))`（`compute_listing_cost_for_base`，活动用活动折扣）；
5. `fad46a55-…`：`Spu.retail_price` ← 该 SPU 全部 SKU 目标价最低值；
6. 4 个「快照比商家现价旧」的 SKU 照写；59 个 >5 倍照写；`待确认`/无目标价行跳过（本次 0 行）；
7. dev 与产线同规则。

安全：默认 DRY_RUN；`--apply` 前把**所有将被修改的行**写进 `backup_before_<env>.json`；
500 个 SKU/事务；只更新真正变化的行（幂等）；写库前打印并断言 DB
（dev=`127.0.0.1:33060`，prod=`*ondigitalocean.com`）；结束对 min/max 会变的 SPU 调
`refresh_spu_search_documents`。

```bash
# dev
../.venv/Scripts/python.exe -I var/variant_price_align_20261204/apply_plan.py            # DRY_RUN
../.venv/Scripts/python.exe -I var/variant_price_align_20261204/apply_plan.py --apply
../.venv/Scripts/python.exe -I var/variant_price_align_20261204/apply_plan.py --verify   # exit 0
../.venv/Scripts/python.exe -I var/variant_price_align_20261204/apply_plan.py --rollback

# 产线
cd /srv/joybuy/backend && set -a; . /srv/joybuy/.env; set +a
../venv/bin/python -I var/variant_price_align_20261204/build_plan.py                     # 先重出清单（数据会漂移）
../venv/bin/python -I var/variant_price_align_20261204/apply_plan.py --prod              # DRY_RUN
../venv/bin/python -I var/variant_price_align_20261204/apply_plan.py --prod --apply
../venv/bin/python -I var/variant_price_align_20261204/apply_plan.py --prod --verify     # exit 0
../venv/bin/python -I var/variant_price_align_20261204/apply_plan.py --prod --rollback
```

### 11.1 dev 实测（`host=127.0.0.1 port=33060`，清单 15,912 SKU / 3,311 SPU）

| 项 | 实际 |
| --- | --- |
| `Sku.variant_price` 写入 | **12,511**（其余 3,401 已是目标价） |
| 自营 Offer 更新 | **7 条**（`current_price` 5 / `list_price` 1 / `cost_price` → NULL 2；全部 15,908 条自营 ACTIVE Offer 复核 cost 为 NULL） |
| 商家 Offer 更新 | **0 条**（dev 上一批 `variant_price_backfill` 已把商家价对齐快照，价格与成本均已等于目标口径） |
| `Spu.retail_price` 修正 | `fad46a55` 目标价最低值 = **44.16 = 现值**（该 SPU 有 2 个 SKU 快照/商家价就是 44.16），故零售价不变 |
| 搜索文档刷新 | **3** 个 SPU（min/max 真变化） |
| 跳过 | 0（无「待确认」/「无法定价」）；2 个 SKU 无 ACTIVE Offer，只写 variant_price |
| 幂等 | 第二轮 DRY_RUN：`skus_to_write_variant_price 0 / offers_to_update 0 / search_price_change_spus 0` |

`--verify`（exit 0）：`variant_price_ok 15,912 / mismatch 0`、ACTIVE Offer `28,661/28,661`、
自营 cost NULL `15,908/15,908`、商家 cost==公式 `12,753/12,753`、`fad46a55` retail ok、
搜索文档失配 0（另有 10 条**历史漂移**，属本次未改价的 SPU，单列 `search_document_drift_other_spus`）。
dev 接口实测：`4cc62c2c` 75 吋 **1299** / 85 吋 **1699**；`00ed6884` Double **67.80** / King **79.80**。

### 11.2 产线实测（`host=dbaas-db-4211065-...ondigitalocean.com port=25060`）

写库前先重跑 `build_plan.py`（12-04 12:15 UTC）：**14,727 SKU / 2,828 SPU**（上次 14,731/2,829，
爬虫持续入库导致漂移），跳过 0、>5 倍 59、快照≠现价 3,087、无 ACTIVE Offer 24。

| 项 | 实际 |
| --- | --- |
| `Sku.variant_price` 写入 | **14,722** |
| Offer 更新 | **6,889 条**：`current_price` 3,743 / `list_price` 3,732 / `cost_price` 3,802 |
| 其中自营 | `current_price` 3,087、`list_price` 3,083；`cost_price` 全部已是 NULL（0 条改动） |
| 其中商家 | `current_price` **656**、`list_price` 649、`cost_price` **3,802**（含「价格未变但成本变」的 3,146 条） |
| `Spu.retail_price` 修正 | `fad46a55` 最低目标价 **44.16 = 现值**，不写（同上：该 SPU 有两个 SKU 就是 44.16） |
| 搜索文档刷新 | **6** 个 SPU |
| 备份 | `/srv/joybuy/backend/var/variant_price_align_20261204/backup_before_prod.json` |

`--verify`（exit 0）：`variant_price_ok 14,727 / mismatch 0`、ACTIVE Offer `28,654/28,654`、
自营 cost NULL `14,695/14,695`、商家 cost==公式 `13,959/13,959`、`fad46a55` retail ok、
搜索文档失配 0（另有 2 条历史漂移）。

产线接口实测（只读）：`GET /api/v1/products/4cc62c2c-…` → 75 吋 **1299**（list 1299）/ 85 吋
**1699**（list 1699，Samsung 商家与自营同价）；`00ed6884-…` → Single **51.80** / Double **67.80** /
King **79.80**（4 条报价全部同价）；搜索卡片 `price_min/max`：`4cc62c2c` **1299/1699**、
`00ed6884` **51.80/79.80**；`fad46a55` PDP 10 件装 **443.96 / 519.96**、2 件装 **91.76**、
Single Grey **44.16**（retail 仍 44.16，与最低在售价一致）。

### 11.3 回滚

```bash
# dev
../.venv/Scripts/python.exe -I var/variant_price_align_20261204/apply_plan.py --rollback
# 产线
cd /srv/joybuy/backend && set -a; . /srv/joybuy/.env; set +a
../venv/bin/python -I var/variant_price_align_20261204/apply_plan.py --prod --rollback
```
回滚按 `backup_before_<env>.json` 还原 `Sku.variant_price` / Offer 三价 / `Spu.retail_price`，
并重刷当初刷新过的搜索文档。备份与 CSV 按 `.gitignore` 不入库（脚本与 README 入库）。
