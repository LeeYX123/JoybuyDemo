"""逐 SKU 规格价对齐**执行脚本**（2026-12-04，默认 DRY_RUN）。

用户 2026-12-04 对「规格价对齐」逐条拍板（见
``docs/26-2026-12-04-optimization-batch.md`` 的「规格价对齐」段）：

1. 目标价 = 该 SKU 的 ``PriceSnapshot`` 最早快照（**快照优先**）→ 非自营报价（一致才用；
   无快照且多价不一致 → 待确认不写）→ 自营 → 零售；清单由 ``build_plan.py`` 产出，
   本脚本**只执行清单**，不重算目标价。
2. ``Sku.variant_price`` ← 目标价（覆盖为空 / 不同值）。
3. **自营 ACTIVE Offer**：``current_price`` ← 目标价；``list_price`` 原非空时同步目标价
   （原本为空不新造划线价）；``cost_price`` 保持/设为 **NULL**（成本铁律，平台成本不入系统）。
4. **非自营 ACTIVE Offer**：价格也统一到目标价（``current_price``，``list_price`` 非空时
   同步），成本 ``ceil(目标价 × (1 − 商家折扣))``（活动商品用活动折扣），复用
   ``merchant_ops.services.compute_listing_cost_for_base``。
5. SPU ``fad46a55-...``：``Spu.retail_price`` ← 该 SPU 所有 SKU 目标价的**最低值**
   （README §10.1：retail 44.16 是被拉平的结果）。
6. 4 个「快照比商家现价旧」的 SKU 照写（清单里已按快照）；59 个 >5 倍照写（清单 notes
   已标「倍率异常」）；``price_source`` 为「待确认」/无目标价的行**跳过**。
7. dev 与产线同规则同写；先 dev 全套跑通，再产线。

安全设计：

- 默认 **DRY_RUN**，只算计划、不写库；``--apply`` 才写。
- ``--apply`` 前把**所有将被修改的行**备份到 ``backup_before_<env>.json``
  （``Sku.variant_price`` 旧值 / 每条 Offer 的 current+list+cost 旧值 / 涉及 SPU 的
  ``retail_price`` 旧值 + SPU pk+public_id），``--rollback`` 按它还原。
- 每 **500 个 SKU 一个事务**；只更新值真正变化的行（幂等：第二轮 0 行）。
- 写库前打印 DB name/host/port 并**断言环境**（dev = 127.0.0.1:33060；
  prod = ``*ondigitalocean.com``），不匹配直接退出。
- 写完对 ``price_min/price_max`` 会变化的 SPU 调 ``refresh_spu_search_documents``
  （卡片价 = ACTIVE Offer 聚合）。
- ``--verify`` 复核：variant_price == 目标价、自营 cost 为 NULL、商家 cost == 公式、
  商家价 == 目标价、fad46a55 retail == 目标价最低值。

用法（backend/ 目录下）：

    ../.venv/Scripts/python.exe -I var/variant_price_align_20261204/apply_plan.py            # dev DRY_RUN
    ../.venv/Scripts/python.exe -I var/variant_price_align_20261204/apply_plan.py --apply
    ../.venv/Scripts/python.exe -I var/variant_price_align_20261204/apply_plan.py --verify
    ../.venv/Scripts/python.exe -I var/variant_price_align_20261204/apply_plan.py --rollback
    ../.venv/Scripts/python.exe -I var/variant_price_align_20261204/apply_plan.py --prod ...  # 产线同上

产物（本目录，按 env 区分）：

- ``backup_before_dev.json`` / ``backup_before_prod.json``   rollback 依据
- ``apply_summary_dev.json`` / ``apply_summary_prod.json``   每次运行的计划/写入计数
- ``verify_after_dev.json`` / ``verify_after_prod.json``     ``--verify`` 复核结果
"""

import argparse
import collections
import csv
import json
import os
import sys
from datetime import datetime
from decimal import Decimal

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.db import transaction  # noqa: E402
from django.db.models import Max, Min  # noqa: E402
from django.utils import timezone  # noqa: E402

from catalog.models import ProductSearchDocument, Sku, Spu  # noqa: E402
from catalog.search_services import refresh_spu_search_documents  # noqa: E402
from merchant_ops.services import compute_listing_cost_for_base, money  # noqa: E402
from merchants.services import SELF_OPERATED_MERCHANT_ID  # noqa: E402
from offers.models import Offer  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
DEV_CSV = os.path.join(HERE, "plan_sku_level.csv")
PROD_CSV = os.path.join(HERE, "prod_plan_sku_level.csv")

BATCH_SIZE = 500

#: 无目标价 / 用户拍板「本次不写」的来源标签（清单里出现即整行跳过）。
SKIP_SOURCES = {"待确认", "无法定价"}

#: 用户拍板第 5 条：这些 SPU 同步修 ``Spu.retail_price`` = 全部 SKU 目标价最低值。
RETAIL_FIX_SPUS = {"fad46a55-f1aa-4c27-8d96-ff9b227359f3"}

#: 复核抽样（用户点名实测的两个 SPU）。
SAMPLE_SPUS = [
    "4cc62c2c-fc64-4168-aac2-e745fd0840df",  # 75/85 吋，应 1299 / 1699
    "00ed6884-f805-45c6-82b6-84e120bb53a1",  # Double 67.80 / King 79.80
    "fad46a55-f1aa-4c27-8d96-ff9b227359f3",  # 10 倍价差 + retail 修正
]


# ---------------------------------------------------------------------------
# 基础设施
# ---------------------------------------------------------------------------
def env_label(prod: bool) -> str:
    return "prod" if prod else "dev"


def paths_for(prod: bool) -> dict:
    env = env_label(prod)
    return {
        "csv": PROD_CSV if prod else DEV_CSV,
        "backup": os.path.join(HERE, f"backup_before_{env}.json"),
        "summary": os.path.join(HERE, f"apply_summary_{env}.json"),
        "verify": os.path.join(HERE, f"verify_after_{env}.json"),
    }


def db_banner() -> str:
    from django.db import connection

    conf = settings.DATABASES["default"]
    with connection.cursor() as cur:
        cur.execute("SELECT DATABASE()")
        current = (cur.fetchone() or [None])[0]
    return (
        f"DB engine={conf['ENGINE']} name={conf['NAME']} host={conf.get('HOST') or '-'} "
        f"port={conf.get('PORT') or '-'} SELECT DATABASE()={current}"
    )


def assert_env(prod: bool) -> None:
    """断言连的是预期库：dev = 本机 33060；prod = DigitalOcean 托管库。"""

    conf = settings.DATABASES["default"]
    host = str(conf.get("HOST") or "")
    port = str(conf.get("PORT") or "")
    name = str(conf.get("NAME") or "")
    banner = db_banner()
    print(banner)
    if prod:
        if "ondigitalocean.com" not in host or name != "joybuy":
            raise SystemExit(f"环境断言失败：--prod 要求 host=*ondigitalocean.com name=joybuy，实际 {banner}")
    else:
        if host not in ("127.0.0.1", "localhost") or port != "33060" or name != "joybuy":
            raise SystemExit(
                f"环境断言失败：dev 要求 host=127.0.0.1 port=33060 name=joybuy，实际 {banner}"
            )


def _dec(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except Exception:  # noqa: BLE001 - CSV 脏值当空
        return None
    return parsed if parsed.is_finite() else None


def _same(left, right) -> bool:
    """两个价格（字符串/Decimal/None）是否等值（4 位小数口径）。"""

    if left is None or right is None:
        return left is None and right is None
    return money(left) == money(right)


def _json_price(value):
    if value is None:
        return None
    return str(value)


# ---------------------------------------------------------------------------
# 读清单
# ---------------------------------------------------------------------------
def load_plan(prod: bool) -> tuple[list[dict], dict]:
    """读 ``*_plan_sku_level.csv``，返回 (可执行行, 跳过统计)。"""

    path = paths_for(prod)["csv"]
    with open(path, encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    usable: list[dict] = []
    skipped = collections.Counter()
    skipped_examples: list[dict] = []
    for row in rows:
        source = (row.get("price_source") or "").strip()
        target = _dec(row.get("target_price"))
        if source in SKIP_SOURCES or target is None:
            skipped[source or "无目标价"] += 1
            if len(skipped_examples) < 10:
                skipped_examples.append(
                    {
                        "spu_public_id": row.get("spu_public_id"),
                        "sku_public_id": row.get("sku_public_id"),
                        "spec_values": row.get("spec_values"),
                        "price_source": source,
                        "target_price": row.get("target_price"),
                        "notes": (row.get("notes") or "")[:200],
                    }
                )
            continue
        usable.append(
            {
                "spu_public_id": row["spu_public_id"],
                "sku_public_id": row["sku_public_id"],
                "spec_values": row.get("spec_values") or "",
                "retail_price": _dec(row.get("retail_price")),
                "target_price": target,
                "price_source": source,
                "action": row.get("action") or "",
                "notes": row.get("notes") or "",
            }
        )
    meta = {
        "csv": path,
        "csv_rows": len(rows),
        "usable_rows": len(usable),
        "skipped_rows": sum(skipped.values()),
        "skipped_by_source": dict(skipped),
        "skipped_examples": skipped_examples,
        "over5_rows": sum(1 for row in usable if "倍率异常" in row["notes"]),
        "snapshot_older_than_merchant_rows": sum(
            1
            for row in usable
            if "快照≠现价" in row["notes"] and row["price_source"] == "快照"
        ),
    }
    return usable, meta


# ---------------------------------------------------------------------------
# 算计划（不写库）
# ---------------------------------------------------------------------------
def build_change_plan(rows: list[dict]) -> dict:
    """把清单行 + 库内现值合成为「旧值 → 新值」计划。"""

    wanted_skus = [row["sku_public_id"] for row in rows]
    skus = {
        str(sku.public_id): sku
        for sku in Sku.objects.filter(public_id__in=wanted_skus).select_related("spu")
    }
    missing = [public_id for public_id in wanted_skus if public_id not in skus]
    spu_pks = {sku.spu_id for sku in skus.values()}

    # 这些 SPU 的**全部** ACTIVE Offer（含清单外 SKU，用于算搜索文档聚合价）
    offers_by_sku: dict[int, list[Offer]] = collections.defaultdict(list)
    for offer in (
        Offer.objects.filter(sku__spu_id__in=spu_pks, status=Offer.Status.ACTIVE)
        .select_related("merchant", "sku", "sku__spu")
        .order_by("sku_id", "pk")
    ):
        offers_by_sku[offer.sku_id].append(offer)

    sku_entries: list[dict] = []
    offer_entries: list[dict] = []
    target_by_sku: dict[str, Decimal] = {}
    skus_without_active_offer: list[str] = []
    for row in rows:
        sku = skus.get(row["sku_public_id"])
        if sku is None:
            continue
        target = row["target_price"]
        target_by_sku[row["sku_public_id"]] = target
        spu = sku.spu
        entry = {
            "sku_pk": sku.pk,
            "sku_public_id": str(sku.public_id),
            "spu_pk": spu.pk,
            "spu_public_id": str(spu.public_id),
            "spec_values": row["spec_values"],
            "price_source": row["price_source"],
            "variant_price_before": _json_price(sku.variant_price),
            "variant_price_after": str(target),
            "offers": [],
        }
        offers = offers_by_sku.get(sku.pk) or []
        if not offers:
            skus_without_active_offer.append(str(sku.public_id))
        for offer in offers:
            is_self = offer.merchant_id == SELF_OPERATED_MERCHANT_ID
            if is_self:
                # 成本铁律：自营 cost 必须 NULL（保持 / 设为 None）。
                after_cost = None
                cost_source = "SELF_NULL"
            else:
                after_cost = compute_listing_cost_for_base(
                    offer.merchant, target, is_activity=bool(spu.is_activity)
                )
                if after_cost is None:
                    after_cost = offer.cost_price
                cost_source = "FORMULA"
            offer_entry = {
                "offer_pk": offer.pk,
                "offer_public_id": str(offer.public_id),
                "sku_public_id": str(sku.public_id),
                "spu_pk": spu.pk,
                "spu_public_id": str(spu.public_id),
                "market_id": offer.market_id,
                "merchant_id": offer.merchant_id,
                "is_self": is_self,
                "cost_source": cost_source,
                "before": {
                    "current_price": str(offer.current_price),
                    "list_price": _json_price(offer.list_price),
                    "cost_price": _json_price(offer.cost_price),
                },
                "after": {
                    "current_price": str(target),
                    # 原为空保持为空（不新造划线价）
                    "list_price": str(target) if offer.list_price is not None else None,
                    "cost_price": _json_price(after_cost),
                },
            }
            entry["offers"].append(offer_entry)
            offer_entries.append(offer_entry)
        sku_entries.append(entry)

    # ---- 搜索文档聚合价（min/max over ACTIVE Offer，按 market 分组；与
    # catalog/search_services.rebuild_search_document 同口径）----
    after_price_by_offer = {
        entry["offer_pk"]: Decimal(entry["after"]["current_price"]) for entry in offer_entries
    }
    prices_before = collections.defaultdict(list)
    prices_after = collections.defaultdict(list)
    for offer in Offer.objects.filter(sku__spu_id__in=spu_pks, status=Offer.Status.ACTIVE).values(
        "pk", "sku__spu_id", "market_id", "current_price"
    ):
        key = (offer["sku__spu_id"], offer["market_id"])
        prices_before[key].append(offer["current_price"])
        prices_after[key].append(after_price_by_offer.get(offer["pk"], offer["current_price"]))
    doc_change_keys = []
    for key, before in prices_before.items():
        after = prices_after[key]
        if not _same(min(before), min(after)) or not _same(max(before), max(after)):
            doc_change_keys.append((key[0], key[1], min(before), min(after), max(before), max(after)))
    doc_change_spu_pks = {key[0] for key in doc_change_keys}

    # ---- retail 修正（fad46a55 等）----
    retail_fixes: list[dict] = []
    by_spu_public: dict[str, list[Decimal]] = collections.defaultdict(list)
    for row in rows:
        if row["spu_public_id"] in RETAIL_FIX_SPUS:
            by_spu_public[row["spu_public_id"]].append(row["target_price"])
    for public_id, targets in by_spu_public.items():
        spu = Spu.objects.filter(public_id=public_id).first()
        if spu is None:
            continue
        new_retail = min(targets)
        retail_fixes.append(
            {
                "spu_pk": spu.pk,
                "spu_public_id": str(spu.public_id),
                "retail_price_before": _json_price(spu.retail_price),
                "retail_price_after": str(new_retail),
                "sku_target_min": str(new_retail),
                "sku_target_max": str(max(targets)),
                "changed": not _same(spu.retail_price, new_retail),
            }
        )

    return {
        "skus": sku_entries,
        "offers": offer_entries,
        "missing_skus": missing,
        "skus_without_active_offer": skus_without_active_offer,
        "spu_pks": sorted(spu_pks),
        "doc_change_keys": doc_change_keys,
        "doc_change_spu_pks": sorted(doc_change_spu_pks),
        "retail_fixes": retail_fixes,
        "target_by_sku": target_by_sku,
    }


def changed_sku_entries(plan) -> list[dict]:
    return [
        entry
        for entry in plan["skus"]
        if not _same(entry["variant_price_before"], entry["variant_price_after"])
    ]


def changed_offer_entries(plan) -> list[dict]:
    changed = []
    for entry in plan["offers"]:
        before, after = entry["before"], entry["after"]
        if any(
            not _same(before[key], after[key])
            for key in ("current_price", "list_price", "cost_price")
        ):
            changed.append(entry)
    return changed


def offer_stats(plan) -> dict:
    stats = collections.Counter()
    for entry in plan["offers"]:
        key = "self" if entry["is_self"] else "merchant"
        stats[f"{key}_offers"] += 1
        before, after = entry["before"], entry["after"]
        if not _same(before["current_price"], after["current_price"]):
            stats[f"{key}_price_changes"] += 1
        if not _same(before["list_price"], after["list_price"]):
            stats[f"{key}_list_changes"] += 1
        if not _same(before["cost_price"], after["cost_price"]):
            stats[f"{key}_cost_changes"] += 1
        if entry["is_self"] and after["cost_price"] is not None:
            stats["self_cost_not_null"] += 1
        if entry["is_self"] and before["cost_price"] is not None:
            stats["self_cost_was_not_null"] += 1
    return dict(stats)


# ---------------------------------------------------------------------------
# 写库 / 回滚
# ---------------------------------------------------------------------------
def write_backup(plan, prod: bool) -> str:
    path = paths_for(prod)["backup"]
    payload = {
        "generated_at": timezone.now().isoformat(),
        "command": "variant_price_align_20261204/apply_plan.py",
        "env": env_label(prod),
        "db": db_banner(),
        "csv": paths_for(prod)["csv"],
        "sku_count": len(changed_sku_entries(plan)),
        "offer_count": len(changed_offer_entries(plan)),
        "retail_fix_count": len([fix for fix in plan["retail_fixes"] if fix["changed"]]),
        "skus": [
            {
                "sku_pk": entry["sku_pk"],
                "sku_public_id": entry["sku_public_id"],
                "variant_price": entry["variant_price_before"],
            }
            for entry in changed_sku_entries(plan)
        ],
        "offers": [
            {
                "offer_pk": entry["offer_pk"],
                "offer_public_id": entry["offer_public_id"],
                "sku_public_id": entry["sku_public_id"],
                "merchant_id": entry["merchant_id"],
                **entry["before"],
            }
            for entry in changed_offer_entries(plan)
        ],
        "spus": [
            {
                "spu_pk": fix["spu_pk"],
                "spu_public_id": fix["spu_public_id"],
                "retail_price": fix["retail_price_before"],
            }
            for fix in plan["retail_fixes"]
        ],
        "refresh_spu_public_ids": [
            str(public_id)
            for public_id in Spu.objects.filter(pk__in=plan["doc_change_spu_pks"]).values_list(
                "public_id", flat=True
            )
        ],
    }
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    return path


def apply_plan(plan, *, batch_size: int = BATCH_SIZE) -> dict:
    """分批写库：每批 500 个 SKU（连同其 Offer）一个事务。"""

    counts = collections.Counter()
    now = timezone.now()
    entries = plan["skus"]
    for start in range(0, len(entries), batch_size):
        batch = entries[start : start + batch_size]
        with transaction.atomic():
            for entry in batch:
                if _same(entry["variant_price_before"], entry["variant_price_after"]):
                    continue
                Sku.objects.filter(pk=entry["sku_pk"]).update(
                    variant_price=Decimal(entry["variant_price_after"]),
                    updated_at=now,
                )
                counts["sku_variant_updates"] += 1
            for entry in batch:
                for offer in entry["offers"]:
                    before, after = offer["before"], offer["after"]
                    if all(
                        _same(before[key], after[key])
                        for key in ("current_price", "list_price", "cost_price")
                    ):
                        continue
                    Offer.objects.filter(pk=offer["offer_pk"]).update(
                        current_price=Decimal(after["current_price"]),
                        list_price=(
                            Decimal(after["list_price"])
                            if after["list_price"] is not None
                            else None
                        ),
                        cost_price=(
                            Decimal(after["cost_price"])
                            if after["cost_price"] is not None
                            else None
                        ),
                        updated_at=now,
                    )
                    counts["offer_updates"] += 1
                    if not _same(before["current_price"], after["current_price"]):
                        counts["offer_price_updates"] += 1
                    if not _same(before["list_price"], after["list_price"]):
                        counts["offer_list_updates"] += 1
                    if not _same(before["cost_price"], after["cost_price"]):
                        counts["offer_cost_updates"] += 1

    # retail 修正单独一个事务（条数极少）
    with transaction.atomic():
        for fix in plan["retail_fixes"]:
            if not fix["changed"]:
                continue
            Spu.objects.filter(pk=fix["spu_pk"]).update(
                retail_price=Decimal(fix["retail_price_after"]), updated_at=now
            )
            counts["spu_retail_updates"] += 1

    # 搜索文档：只刷 price_min/price_max 真会变的 SPU
    refreshed = 0
    deleted_docs = 0
    for spu in Spu.objects.filter(pk__in=plan["doc_change_spu_pks"]).order_by("pk"):
        deleted_docs += refresh_spu_search_documents(spu)
        refreshed += 1
    counts["search_documents_spus_refreshed"] = refreshed
    counts["search_documents_deleted"] = deleted_docs
    return dict(counts)


def rollback(backup_path: str) -> dict:
    payload = json.load(open(backup_path, encoding="utf-8"))
    now = timezone.now()
    counts = collections.Counter()
    with transaction.atomic():
        for entry in payload.get("skus") or []:
            Sku.objects.filter(pk=entry["sku_pk"]).update(
                variant_price=(
                    Decimal(entry["variant_price"])
                    if entry.get("variant_price") is not None
                    else None
                ),
                updated_at=now,
            )
            counts["skus_restored"] += 1
        for entry in payload.get("offers") or []:
            Offer.objects.filter(pk=entry["offer_pk"]).update(
                current_price=Decimal(entry["current_price"]),
                list_price=(
                    Decimal(entry["list_price"]) if entry.get("list_price") is not None else None
                ),
                cost_price=(
                    Decimal(entry["cost_price"]) if entry.get("cost_price") is not None else None
                ),
                updated_at=now,
            )
            counts["offers_restored"] += 1
        for entry in payload.get("spus") or []:
            if entry.get("retail_price") is None:
                continue
            Spu.objects.filter(pk=entry["spu_pk"]).update(
                retail_price=Decimal(entry["retail_price"]), updated_at=now
            )
            counts["spus_restored"] += 1

    public_ids = payload.get("refresh_spu_public_ids") or []
    refreshed = 0
    for spu in Spu.objects.filter(public_id__in=public_ids).order_by("pk"):
        refresh_spu_search_documents(spu)
        refreshed += 1
    return {"backup": backup_path, **dict(counts), "search_documents_spus_refreshed": refreshed}


# ---------------------------------------------------------------------------
# 复核
# ---------------------------------------------------------------------------
def verify(rows: list[dict], prod: bool) -> dict:
    """复核落库结果（只读）。"""

    sku_public_ids = [row["sku_public_id"] for row in rows]
    skus = {
        str(sku.public_id): sku
        for sku in Sku.objects.filter(public_id__in=sku_public_ids).select_related("spu")
    }
    expected = {row["sku_public_id"]: row["target_price"] for row in rows}

    variant_ok = 0
    variant_mismatch: list[dict] = []
    for public_id, price in expected.items():
        sku = skus.get(public_id)
        if (
            sku is not None
            and sku.variant_price is not None
            and _same(sku.variant_price, price)
        ):
            variant_ok += 1
        else:
            variant_mismatch.append(
                {
                    "sku_public_id": public_id,
                    "expected": str(price),
                    "actual": _json_price(sku.variant_price) if sku else "MISSING",
                }
            )

    checks = collections.Counter()
    offer_problems: list[dict] = []
    for offer in (
        Offer.objects.filter(sku_id__in=[sku.pk for sku in skus.values()], status=Offer.Status.ACTIVE)
        .select_related("merchant", "sku", "sku__spu")
        .order_by("sku_id", "pk")
    ):
        price = expected.get(str(offer.sku.public_id))
        if price is None:
            continue
        checks["offers_checked"] += 1
        problems = []
        if not _same(offer.current_price, price):
            problems.append("price")
        if offer.list_price is not None and not _same(offer.list_price, price):
            problems.append("list")
        if offer.merchant_id == SELF_OPERATED_MERCHANT_ID:
            checks["self_offers_checked"] += 1
            if offer.cost_price is not None:
                problems.append("self_cost_not_null")
            else:
                checks["self_cost_null_ok"] += 1
        else:
            checks["merchant_offers_checked"] += 1
            expected_cost = compute_listing_cost_for_base(
                offer.merchant, price, is_activity=bool(offer.sku.spu.is_activity)
            )
            if expected_cost is not None and _same(offer.cost_price, expected_cost):
                checks["merchant_cost_ok"] += 1
            elif expected_cost is not None:
                problems.append("merchant_cost")
        if not problems:
            checks["offers_ok"] += 1
        elif len(offer_problems) < 50:
            offer_problems.append(
                {
                    "offer_public_id": str(offer.public_id),
                    "sku_public_id": str(offer.sku.public_id),
                    "merchant_id": offer.merchant_id,
                    "expected_price": str(price),
                    "current_price": str(offer.current_price),
                    "list_price": _json_price(offer.list_price),
                    "cost_price": _json_price(offer.cost_price),
                    "problems": problems,
                }
            )

    # retail 修正
    retail_checks = []
    for public_id in sorted(RETAIL_FIX_SPUS):
        spu = Spu.objects.filter(public_id=public_id).first()
        targets = [
            row["target_price"] for row in rows if row["spu_public_id"] == public_id
        ]
        if spu is None or not targets:
            retail_checks.append({"spu_public_id": public_id, "status": "MISSING"})
            continue
        expected_retail = min(targets)
        retail_checks.append(
            {
                "spu_public_id": public_id,
                "retail_price": _json_price(spu.retail_price),
                "expected_retail_price": str(expected_retail),
                "sku_target_min": str(expected_retail),
                "sku_target_max": str(max(targets)),
                "ok": _same(spu.retail_price, expected_retail),
            }
        )

    # 搜索文档 min/max == ACTIVE Offer 聚合（受影响 SPU 全查）
    spu_pks = {sku.spu_id for sku in skus.values()}
    doc_mismatch: list[dict] = []
    doc_missing: list[str] = []
    aggregated = {
        (row["sku__spu_id"], row["market_id"]): (row["lo"], row["hi"])
        for row in Offer.objects.filter(
            sku__spu_id__in=spu_pks, status=Offer.Status.ACTIVE
        )
        .values("sku__spu_id", "market_id")
        .annotate(lo=Min("current_price"), hi=Max("current_price"))
    }
    docs = {
        (doc.spu_id, doc.market_id): doc
        for doc in ProductSearchDocument.objects.filter(spu_id__in=spu_pks)
    }
    # 本次 apply 实际动过的 SPU（以备份为准）：只有这些 SPU 的文档失配是本脚本的责任；
    # 其余 SPU 的失配是历史漂移（本次未改它们的价），单列信息项、不计失败。
    touched_spu_public_ids: set[str] = set()
    backup_path = paths_for(prod)["backup"]
    if os.path.exists(backup_path):
        backup = json.load(open(backup_path, encoding="utf-8"))
        for entry in backup.get("offers") or []:
            if entry.get("spu_public_id"):
                touched_spu_public_ids.add(entry["spu_public_id"])
        for entry in backup.get("spus") or []:
            if entry.get("spu_public_id"):
                touched_spu_public_ids.add(entry["spu_public_id"])
        touched_spu_public_ids.update(backup.get("refresh_spu_public_ids") or [])
    touched_spu_pks = set(
        Spu.objects.filter(public_id__in=touched_spu_public_ids).values_list("pk", flat=True)
    )
    drift_spus: list[dict] = []
    for (spu_pk, market_id), (lo, hi) in aggregated.items():
        doc = docs.get((spu_pk, market_id))
        if doc is None:
            if spu_pk not in touched_spu_pks:
                if len(drift_spus) < 50:
                    drift_spus.append({"spu_pk": spu_pk, "market_id": market_id, "issue": "missing"})
                continue
            if len(doc_missing) < 50:
                doc_missing.append(f"{spu_pk}:{market_id}")
            continue
        if _same(doc.min_price, lo) and _same(doc.max_price, hi):
            continue
        item = {
            "spu_pk": spu_pk,
            "market_id": market_id,
            "doc_min": _json_price(doc.min_price),
            "doc_max": _json_price(doc.max_price),
            "offer_min": str(lo),
            "offer_max": str(hi),
        }
        if spu_pk in touched_spu_pks:
            if len(doc_mismatch) < 50:
                doc_mismatch.append(item)
        elif len(drift_spus) < 50:
            drift_spus.append({**item, "issue": "min/max drift"})

    # 抽样：两个用户点名的 SPU + retail 修正 SPU
    samples = []
    for public_id in SAMPLE_SPUS:
        spu = Spu.objects.filter(public_id=public_id).first()
        if spu is None:
            continue
        doc = ProductSearchDocument.objects.filter(spu=spu, market__code="GB").first()
        sku_entries = []
        for sku in spu.skus.filter(status=Sku.Status.ACTIVE).order_by("pk"):
            sku_entries.append(
                {
                    "sku_public_id": str(sku.public_id),
                    "specification": sku.specification,
                    "variant_price": _json_price(sku.variant_price),
                    "target_price": (
                        str(expected[str(sku.public_id)])
                        if str(sku.public_id) in expected
                        else None
                    ),
                    "active_offers": [
                        {
                            "merchant_id": offer.merchant_id,
                            "current_price": str(offer.current_price),
                            "list_price": _json_price(offer.list_price),
                            "cost_price": _json_price(offer.cost_price),
                        }
                        for offer in Offer.objects.filter(
                            sku=sku, status=Offer.Status.ACTIVE
                        ).order_by("pk")
                    ],
                }
            )
        samples.append(
            {
                "spu_public_id": public_id,
                "retail_price": _json_price(spu.retail_price),
                "card_price_min": _json_price(doc.min_price) if doc else None,
                "card_price_max": _json_price(doc.max_price) if doc else None,
                "skus": sku_entries,
            }
        )

    return {
        "generated_at": datetime.now().astimezone().isoformat(),
        "db": db_banner(),
        "env": env_label(prod),
        "target_skus": len(expected),
        "variant_price_ok": variant_ok,
        "variant_price_mismatch": variant_mismatch,
        "offers_checked": checks["offers_checked"],
        "offers_ok": checks["offers_ok"],
        "self_offers_checked": checks["self_offers_checked"],
        "self_cost_null_ok": checks["self_cost_null_ok"],
        "merchant_offers_checked": checks["merchant_offers_checked"],
        "merchant_cost_ok": checks["merchant_cost_ok"],
        "offer_problems": offer_problems,
        "retail_checks": retail_checks,
        "search_document_mismatch": doc_mismatch,
        "search_document_missing": doc_missing,
        "search_document_drift_other_spus": drift_spus,
        "samples": samples,
    }


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="逐 SKU 规格价对齐（默认 DRY_RUN）")
    parser.add_argument("--prod", action="store_true", help="产线：读 prod_plan_sku_level.csv")
    parser.add_argument("--apply", action="store_true", help="写库（先自动备份）")
    parser.add_argument("--verify", action="store_true", help="只复核，不写库")
    parser.add_argument("--rollback", action="store_true", help="按 backup_before_<env>.json 还原")
    parser.add_argument("--backup", default=None, help="rollback 用的备份文件（默认按 env）")
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    paths = paths_for(args.prod)
    assert_env(args.prod)

    if args.rollback:
        result = rollback(args.backup or paths["backup"])
        print(json.dumps({"mode": "ROLLBACK", "env": env_label(args.prod), **result},
                         ensure_ascii=False, indent=2))
        return 0

    rows, meta = load_plan(args.prod)
    print(
        f"清单 {meta['csv']}：{meta['csv_rows']} 行 → 可执行 {meta['usable_rows']} 行、"
        f"跳过 {meta['skipped_rows']} 行 {meta['skipped_by_source'] or ''}"
    )

    if args.verify:
        result = verify(rows, args.prod)
        with open(paths["verify"], "w", encoding="utf-8", newline="\n") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=2)
        print(
            json.dumps(
                {
                    "mode": "VERIFY",
                    "env": env_label(args.prod),
                    "verify_file": paths["verify"],
                    "target_skus": result["target_skus"],
                    "variant_price_ok": result["variant_price_ok"],
                    "variant_price_mismatch": len(result["variant_price_mismatch"]),
                    "offers_checked": result["offers_checked"],
                    "offers_ok": result["offers_ok"],
                    "offer_problems": len(result["offer_problems"]),
                    "self_offers_checked": result["self_offers_checked"],
                    "self_cost_null_ok": result["self_cost_null_ok"],
                    "merchant_offers_checked": result["merchant_offers_checked"],
                    "merchant_cost_ok": result["merchant_cost_ok"],
                    "retail_checks": result["retail_checks"],
                    "search_document_mismatch": len(result["search_document_mismatch"]),
                    "search_document_missing": len(result["search_document_missing"]),
                    "search_document_drift_other_spus": len(
                        result["search_document_drift_other_spus"]
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        ok = (
            not result["variant_price_mismatch"]
            and not result["offer_problems"]
            and not result["search_document_mismatch"]
            and all(check.get("ok") for check in result["retail_checks"])
        )
        return 0 if ok else 1

    plan = build_change_plan(rows)
    changed_skus = changed_sku_entries(plan)
    changed_offers = changed_offer_entries(plan)
    stats = offer_stats(plan)
    summary = {
        "mode": "APPLY" if args.apply else "DRY_RUN",
        "env": env_label(args.prod),
        "generated_at": datetime.now().astimezone().isoformat(),
        "db": db_banner(),
        "csv": meta["csv"],
        "csv_rows": meta["csv_rows"],
        "usable_rows": meta["usable_rows"],
        "skipped_rows": meta["skipped_rows"],
        "skipped_by_source": meta["skipped_by_source"],
        "over5_rows_written": meta["over5_rows"],
        "snapshot_older_than_merchant_rows": meta["snapshot_older_than_merchant_rows"],
        "missing_skus": plan["missing_skus"],
        "skus_without_active_offer": len(plan["skus_without_active_offer"]),
        "skus_to_write_variant_price": len(changed_skus),
        "offers_to_update": len(changed_offers),
        "offers_total_active": len(plan["offers"]),
        **stats,
        "retail_fixes": plan["retail_fixes"],
        "search_price_change_spus": len(plan["doc_change_spu_pks"]),
        "search_price_change_details": [
            {
                "spu_pk": key[0],
                "market_id": key[1],
                "min": f"{key[2]} -> {key[3]}",
                "max": f"{key[4]} -> {key[5]}",
            }
            for key in plan["doc_change_keys"][:20]
        ],
    }

    if not args.apply:
        summary["sample_changes"] = [
            {
                "spu_public_id": entry["spu_public_id"],
                "sku_public_id": entry["sku_public_id"],
                "spec_values": entry["spec_values"],
                "variant_price": f"{entry['variant_price_before']} -> {entry['variant_price_after']}",
                "offers": [
                    {
                        "merchant_id": offer["merchant_id"],
                        "current_price": (
                            f"{offer['before']['current_price']} -> {offer['after']['current_price']}"
                        ),
                        "cost_price": (
                            f"{offer['before']['cost_price']} -> {offer['after']['cost_price']}"
                        ),
                    }
                    for offer in entry["offers"]
                ],
            }
            for entry in changed_skus[:10]
        ]
        with open(paths["summary"], "w", encoding="utf-8", newline="\n") as handle:
            json.dump(summary, handle, ensure_ascii=False, indent=2)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if not changed_skus and not changed_offers and not any(
        fix["changed"] for fix in plan["retail_fixes"]
    ):
        # 幂等第二轮：不覆盖已有备份（否则 rollback 依据会被清空）。
        summary["backup"] = "SKIPPED（无变更，保留已有备份）"
        with open(paths["summary"], "w", encoding="utf-8", newline="\n") as handle:
            json.dump(summary, handle, ensure_ascii=False, indent=2)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    backup_path = write_backup(plan, args.prod)
    summary["backup"] = backup_path
    summary.update(apply_plan(plan, batch_size=args.batch_size))
    with open(paths["summary"], "w", encoding="utf-8", newline="\n") as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
