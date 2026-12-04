# 规格价回写清单（2026-12-04，只读产物）

> **本目录只出清单，不写库、不改代码。** 生成脚本只发 `SELECT`，
> 产物全部落在 `backend/var/` 下，不入库。

## 1. 这次要解决什么

2026-11-30「自营报价补齐」与 2026-12-01 `reprice_offers_per_spec` 都用
`Spu.retail_price` 当作规格级基价，把源站**本来有差价**的多规格商品拉平成了
「同 SPU 所有规格同价」。真实变体价并没有丢：它还在
`offers.PriceSnapshot`（该 Offer 的历史价快照，首条 = 导入时的变体页价）
以及 `StagingProduct.payload.variants[].price`（`price_source=variant_page`）里。

本清单把「可以直接按快照回写」的 SKU 逐条列出来，供人工核对后再决定是否执行
回写（回写动作本身不在本目录，需另起 DRY_RUN/apply 脚本）。

## 2. 文件

| 文件 | 内容 |
| --- | --- |
| `plan_sku_level.csv` | **主清单**，一行一个 ACTIVE SKU，共 5,485 行 |
| `plan_spu_summary.csv` | 一行一个 SPU，共 1,014 行 |
| `plan_stats.json` | 生成时的全部计数（README 数字来源，便于复核） |
| `build_plan.py` | 生成脚本（只读） |
| `verify_samples.py` | 抽样核对脚本（只读，打印字段级来源） |

两个 CSV 均为 `UTF-8 with BOM`（Excel 直接双击不乱码），换行 LF。

重新生成（在 `backend/` 下）：

```bash
../.venv/Scripts/python.exe -I var/variant_price_backfill_20261204/build_plan.py
../.venv/Scripts/python.exe -I var/variant_price_backfill_20261204/verify_samples.py
```

## 3. 字段含义（`plan_sku_level.csv`）

| 列 | 含义 / 来源字段 |
| --- | --- |
| `spu_public_id` | `catalog_spu.public_id` |
| `spu_title_zh` | `spu_translation[locale=zh-CN].title`（缺则回退 en-GB） |
| `spu_title_en` | `spu_translation[locale=en-GB].title` |
| `local_category` | `spu.local_category` 的中文名（`name_zh` → `name_en` → `name`）；空为「未分类」 |
| `merchant_category` | `spu.merchant_category` 的展示名（`Spu.merchant_category_label`） |
| `sku_public_id` | `catalog_sku.public_id` |
| `spec_values` | 该 SKU 的 `sku.specification` 逐项拼成 `轴名: 值; 轴名: 值`（按库里 dict 顺序，跳过空值） |
| `当前展示价` | `spu.retail_price`（购物端卡片/PDP 的 SPU 级价） |
| `当前规格报价` | 该 SKU 现 ACTIVE Offer 的 `offer.current_price`；**多商家时优先自营 `merchant_id=1`**，无自营取最低价并在备注注明 |
| `快照变体价` | 该 SKU 的变体页补抓 Offer 在 `price_snapshot` 里 `observed_at` **最早一条**的 `current_price` |
| `差额` | `快照变体价 - 当前规格报价`（正数=快照更贵，负数=快照更便宜） |
| `差额百分比` | `差额 / 当前规格报价 × 100`，保留 2 位；当前报价为 0 时留空 |
| `建议动作` | `回写` / `跳过` / `待确认`（规则见 §5） |
| `备注` | 快照时间（并注明「快照价非今日实时价」）、无自营报价、快照缺失及 StagingProduct 替代价、异常原因等 |

`plan_spu_summary.csv` 列：`spu_public_id, 标题, 规格数, 当前统一价(零售价),
快照最低价, 快照最高价, 是否全部规格都有快照, 建议动作, 差额最大百分比`
（`规格数` = 该 SPU 的 ACTIVE SKU 数；`差额最大百分比` = 该 SPU 各 SKU
`|差额百分比|` 的最大值）。

## 4. 1,014 是怎么筛出来的（与 probe 报告同口径）

复刻 `backend/var/variant_price_probe_20261204/scope_analysis.py`：

1. 总体：`Spu.status=ACTIVE` 且 ACTIVE SKU ≥ 2 的 SPU → **3,311** 个 SPU / 15,912 个 SKU；
2. 只看 `market=GB`、`Offer.status=ACTIVE` 的报价（本次实测 28,633 条全部是 GB）；
3. 每个 Offer 取 `PriceSnapshot` **最早一条**（无快照则退回当前价，这是 probe 的既定近似）；
4. 按 `(SPU, 商家)` 分组比较价格：
   - `orig_diff` = 快照价在该组内存在 ≥2 种取值；
   - `cur_diff` = 当前报价在该组内存在 ≥2 种取值；
5. **A 桶** = `orig_diff or cur_diff` → **1,403** 个 SPU（其中当前已体现差价 389 个）；
6. **目标集** = `orig_diff and not cur_diff` → **1,014** 个 SPU（= 被拉平但快照仍有真实变体价）。

数量自证（`plan_stats.json`）：
`population_active_multi_sku_spus=3311`、`bucket_a_spus=1403`、
`bucket_a_already_ok=389`、`bucket_a_need_restore=1014`、`target_spus=1014`、
`target_skus=5485` —— 与 probe 报告 **完全一致，无差异**。

> 与任务描述里「同一 SPU 内快照价并非全相同」的写法对齐：`orig_diff` 是
> 「按商家分组后组内快照价不全相同」。这是 probe 的原口径，**不能改写成
> 跨商家混算**——同一 SKU 在本次目标集里只会有 1 家商家的快照（实测
> 5,250 个有快照的 SKU 全部只有 1 家），两种写法在本数据集上等价，但只有
> 按商家算才能把 1,014 对上。

## 5. 建议动作规则与计数

**SKU 级（依次判定，命中即停）**

| 顺序 | 条件 | 动作 |
| --- | --- | --- |
| 1 | 该 SKU 无 ACTIVE 报价 | 待确认 |
| 2 | 该 SKU 无 `PriceSnapshot` | 待确认（备注附 StagingProduct 变体价，若有） |
| 3 | 快照价 = 0 | 待确认（疑似抓取异常） |
| 4 | 快照价与 `spu.retail_price` 相差 > 5 倍 | 待确认（多件装/高容量/配件等，需人工判断） |
| 5 | 快照价 = 当前规格报价 | 跳过 |
| 6 | 快照价 = `spu.retail_price` | 跳过（本来就同价，回写无变化） |
| 7 | 其余 | 回写 |

**计数（本次实测）**

| 动作 | SPU 数 | SKU 数 |
| --- | --- | --- |
| 回写 | 1,010 | 3,371 |
| 跳过 | 0 | 1,849 |
| 待确认 | 4 | 265 |
| 合计 | 1,014 | 5,485 |

- **SPU 级动作口径**：只要有 ≥1 个 SKU 是「回写」就记「回写」；否则有「待确认」
  记「待确认」；全「跳过」记「跳过」。因此「回写」SPU 里仍可能夹着少量
  「待确认」规格（49 个 SPU 含至少一个待确认规格，其中 45 个同时有可回写规格），
  **逐条核对以 `plan_sku_level.csv` 为准**。
- 「跳过」SPU = 0 是定义使然：目标集每个 SPU 都有 ≥2 种快照价，必然至少有一个
  SKU 与零售价不同。
- 265 个「待确认」SKU = 235 个无快照（分布在 38 个 SPU，其中 221 个的
  StagingProduct 变体本来就是空价，只有 4 个能从 StagingProduct 补到价）
  + 30 个快照价与零售价相差 >5 倍（13 个 SPU）。
- 「待确认」里最典型的是多件装：如打印纸 `300 Reams`（5,999.92 vs 零售 97.00）、
  床品 `Pack of 10`（519.96 vs 44.16）。这些很可能是**真实的多件装价**，回写本身
  不算错，但单价口径要人工确认，所以不自动给「回写」。

## 6. 快照价可信度（三项交叉证据）

1. **来源干净**：5,250 个有快照的目标 SKU，其首条快照所在的 Offer
   `OfferSourceIdentity.source_id` **全部**是 `{主商品id}#{变体sku id}` 形式
   （如 `10396605#10397360`），即 100% 来自变体页补抓 Offer，不是主商品页价。
2. **与抓取落库原始 payload 一致**：`StagingProduct.payload.variants[].price`
   与首条快照逐 SKU 比对，4,683 条可比对、其中 **17 条差异 ≥1%**
   （多为 later 重抓导致的正常变价），其余完全一致。
3. **时间范围**：目标 SKU 的快照时间实测 **2026-11-05 ~ 2026-11-26**
   （其中 4,829/5,250 落在 11-16~11-26），所以每条备注都写了
   「快照价非今日实时价」。快照价是**历史抓取价**，回写等于「恢复到导入时的源站价」，
   不等于「今天的源站价」。

## 7. 两条后续路径的成本对比（引用 probe 报告）

| 路径 | 覆盖 | 请求量 | 预计耗时 | 风险 |
| --- | --- | --- | --- | --- |
| **A. 读快照回写**（本清单） | 1,014 个 SPU / 3,371 个 SKU（回写档） | **0 个源站请求**（纯读库） | 脚本级，分钟级 | 价格是 11-05~11-26 的历史价；不含 C 桶 |
| **B. 全量重抓** | 3,311 个多规格 SPU | ≈10,656 个请求（3,311 详情页 + 7,345 变体页，变体按 5/SPU 上限） | ≈**14.8h**（按 5s/请求） | 源站风控目前仍拦 `/dp`（302→403/验证码），实际还要叠加换节点与重试 |
| B′. 只补从未抓过的 C 桶 | 297 个 SPU | 297 详情页 + 460 变体页 = 757 | ≈**1.05h** | 只能判定 C 桶是否有差价，**修不了**本清单的 1,014 |

结论：本清单的 1,014 个 SPU 用路径 A 即可复原，不需要重抓；只有 C 桶 297 个
（以及 235 个「无快照」SKU）需要等风控解除后重抓。重抓拿到的是「今天的价」，
与快照价可能不同，届时以重抓结果为准。

## 8. 抽样核对（5 个 SPU，逐字段来源见 `verify_samples.py` 输出）

| SPU | 类型 | 当前展示价 | 各规格当前报价 | 各规格快照变体价 | 结论 |
| --- | --- | --- | --- | --- | --- |
| `88834190-…` Sony BRAVIA 3（5 规格） | 电视 | 999.00 | 全部 999.00 | 43"=649 / 50"=799 / 55"=999 / 65"=1199 / 75"=1499 | 五档差价为真，4 回写 + 1 跳过 |
| `16e69945-…` TCL 75V6D（7 规格） | 电视 | 649.00 | 全部 649.00 | 199.01 / 259 / 279 / 379 / 499 / 499 / 649 | 6 回写 + 1 跳过 |
| `bfd125cc-…` Samsung QN80F（3 规格） | 电视 | 1,099.00 | 全部 1,099.00 | 55"=849 / 65"=1099 / 75"=1599 | 2 回写 + 1 跳过 |
| `27a02484-…` BOSE QuietComfort（4 规格） | 音视频 | 179.95 | 全部 179.95 | 耳塞=179.95 / 三色头戴=229.95 | 3 回写 + 1 跳过 |
| `25f2a8f0-…` 格子家居拖鞋（73 规格） | 时尚鞋靴 | 67.92 | 全部 67.92 | 47.56 / 50.96 / 54.36 / 60.76 / 67.92 … | 尺码差价真实，逐 SKU 回写 |

三种价格的原始值（示例，Sony 43"）：

- `SPU.retail_price = 999.0000`
- `Offer(merchant=429).current_price = 999.0000`（`source_id=10396605#10397360`）
- `PriceSnapshot(最早, 2026-11-20T17:53:41Z).current_price = 649.0000`
- `StagingProduct.variants[10397360].price = "649.00"`, `price_source="variant_page"`

四种来源完全对齐，可确认 649 是导入时的真实变体价。

## 9. 已知限制 / 注意

1. **回写目标口径**：清单给的是「Source 侧真价」。真要落库还须决定
   `Offer.current_price / list_price / cost_price` 三者的关系（成本是否按
   基价×折扣重算），以及是否同时刷新搜索文档的 `min_price/max_price`。
   本目录**不做**这些。
2. **无自营报价的 SKU 为 0**：目标集 5,485 个 SKU 全部有 `merchant_id=1` 的
   ACTIVE Offer，且其价 = `retail_price`，所以「当前规格报价」列在本次
   100% 等于「当前展示价」。
3. **>5 倍不是坏数据**：多件装（Pack of 10、300 Reams）、高容量档（1TB 拉高
   retail）、SPU 里挂配件（3D 打印机喷头 3.90 vs 零售 499）都会触发，
   所以只标「待确认」。
4. **快照价是历史价**：11-05~11-26 之间的抓取结果，不是今日实时价；若源站
   期间调过价，回写会把价格改回当时的价。
5. **C 桶 297 个 SPU 不在本清单**：它们从未抓过变体页，快照与当前价都同价，
   无法判断源站是否有差价，只能重抓（≈1h）。

## 10. 回写执行结果（2026-12-04，用户拍板「三项全同意」后）

脚本：`apply_backfill.py`（默认 DRY_RUN；`--apply` 先写 `backup_before.json`；`--rollback`；`--verify`）。

| 阶段 | 结果 |
| --- | --- |
| DRY_RUN | 目标 3,401 SKU（3,371 回写 + 30 个 >5 倍）、6,802 条 ACTIVE Offer、1,014 个 SPU；待重抓 235 |
| APPLY | `sku_updated=3401`、`offer_updated=6802`、刷新搜索文档 1,014 个 SPU（0 删除） |
| 二次 APPLY（幂等） | `skus_to_update=0` / `offers_to_update=0`；不覆盖已有备份 |
| VERIFY | `variant_price_ok=3401/3401`、`active_offers_ok=6802/6802`、`pending_skus_touched=0`、`price_min_mismatch=0` |

- 价格：`Sku.variant_price = 快照变体价`；该 SKU 全部 ACTIVE Offer `current_price=list_price=快照变体价`。
- 成本价：商家 Offer = `ceil(新价×(1−折扣%))`；自营 Offer = `spu.cost_price`（有值时，115 条），
  `spu.cost_price` 为空时沿用同一折扣公式（3,286 条，避免清空成本快照 / 订单利润按 0 成本计算）。
  回写后 `price_below_cost=11`（SPU 真实成本高于新售价，属真实亏损）。
- 未动：`Spu.retail_price`（0 处）、235 个无快照 SKU（详见 `pending_recrawl.csv`）。
- 证据：`apply_summary_apply_run.json`、`verify_after.json`、`backup_before.json`（回滚依据，未入库）。
