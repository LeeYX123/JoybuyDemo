"""规格价回写执行脚本（2026-12-04，默认 DRY_RUN，用户拍板后写库）。

用户 2026-12-04 拍板（三项全部同意）：

1. 按 ``PriceSnapshot`` 回写 **3,371 个 SKU**（``建议动作=回写``）；
2. **一并回写 30 个「快照价与零售价相差 >5 倍」的 SKU**（多件装/高容量按真实价）；
3. 235 个「无快照」SKU **一律不动**，只出 ``pending_recrawl.csv`` 等重抓。

每个目标 SKU 做三件事：

* ``Sku.variant_price = 快照变体价``（源站规格价；以后定价管线取
  ``sku.variant_price or spu.retail_price``）；
* 该 SKU 的**全部 ACTIVE Offer** ``current_price = list_price = 快照变体价``；
* ``cost_price`` 按 2026-12-04 拍板口径重算：
  - 商家 Offer（``merchant_id != 1``）→ ``compute_listing_cost_for_base``
    （``ceil(price × (1 − 折扣%))``，活动商品用活动折扣）；
  - **自营 Offer（``merchant_id == 1``）** → ``spu.cost_price`` 有值时写它
    （平台维护的真实成本优先）；SPU 未维护成本（NULL，实测 948/1,010 个目标
    SPU）**不把成本清空**，而是沿用同一折扣公式（与库内 6,742 条报价
    ``cost_price == ceil(price×(1−rate))`` 的 100% 不变量保持一致，也避免
    ``orders`` 下单时 ``cost_price or 0`` 让利润被算成全额）。

安全设计：

- 默认 DRY_RUN，只打印/落盘计划，不写库；``--apply`` 才写。
- ``--apply`` 前把**所有将被修改的行**快照到 ``backup_before.json``
  （Sku.variant_price 旧值 + Offer 的三个价格字段旧值），``--rollback`` 可还原。
- 每 500 个 SKU 一个事务；只更新值真正变化的行（幂等，重复执行第二轮 0 行）。
- 全部写完对受影响 SPU 调 ``refresh_spu_search_documents``（卡片价
  ``min_price/max_price`` 来自 ACTIVE Offer 聚合，必须刷新才生效）。
- 任何写库动作都打印连接的数据库（name/host/port），**只用于 dev**。

用法（在 backend/ 目录下）：

    ../.venv/Scripts/python.exe -I var/variant_price_backfill_20261204/apply_backfill.py
    ../.venv/Scripts/python.exe -I var/variant_price_backfill_20261204/apply_backfill.py --apply
    ../.venv/Scripts/python.exe -I var/variant_price_backfill_20261204/apply_backfill.py --verify
    ../.venv/Scripts/python.exe -I var/variant_price_backfill_20261204/apply_backfill.py --rollback

产物（本目录）：

- ``pending_recrawl.csv``  235 个无快照 SKU（待源站风控解除后重抓）
- ``backup_before.json``   apply 前的受影响行快照（rollback 依据）
- ``apply_summary.json``   每次运行的计划/写入计数
- ``verify_after.json``    ``--verify`` 的复核结果
"""

import argparse
import collections
import csv
import json
import os
import sys
from decimal import Decimal

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.db import transaction  # noqa: E402
from django.utils import timezone  # noqa: E402

from catalog.models import Sku, Spu  # noqa: E402
from catalog.search_services import refresh_spu_search_documents  # noqa: E402
from merchant_ops.services import (  # noqa: E402
    compute_listing_cost_for_base,
    money,
)
from merchants.services import SELF_OPERATED_MERCHANT_ID  # noqa: E402
from offers.models import Offer  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
SKU_CSV = os.path.join(HERE, "plan_sku_level.csv")
PENDING_CSV = os.path.join(HERE, "pending_recrawl.csv")
BACKUP_JSON = os.path.join(HERE, "backup_before.json")
SUMMARY_JSON = os.path.join(HERE, "apply_summary.json")
VERIFY_JSON = os.path.join(HERE, "verify_after.json")

RATIO_LIMIT = Decimal("5")
BATCH_SIZE = 500

#: 复核抽样（README §8 的 5 个 SPU：Sony BRAVIA 3 / TCL 75V6D / Samsung QN80F /
#: BOSE QuietComfort / 格子家居拖鞋）。
SAMPLE_SPUS = [
    "88834190-5661-43b3-9f28-96060c16ef59",  # Sony BRAVIA 3（5 规格）
    "16e69945-f38f-44b5-a29e-e7153b7b10c3",  # TCL 75V6D（7 规格）
    "bfd125cc-0e67-4420-9ee3-def20f2ac6b3",  # Samsung QN80F（3 规格）
    "27a02484-8175-4172-a1cf-5310f071b549",  # BOSE QuietComfort（4 规格）
    "25f2a8f0-f835-465a-8eae-bfd5d83b62dd",  # 格子家居拖鞋（73 规格）
]


# ---------------------------------------------------------------------------
# 计划
# ---------------------------------------------------------------------------
def _dec(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except Exception:  # noqa: BLE001 - CSV 脏值直接跳过
        return None
    return parsed if parsed.is_finite() else None


def _ratio_over_limit(retail, snapshot) -> Decimal | None:
    """快照价与零售价的倍数（两者都 >0；返回 max/min）。"""

    if retail is None or snapshot is None or retail <= 0 or snapshot <= 0:
        return None
    return max(retail, snapshot) / min(retail, snapshot)


def load_plan_rows() -> list[dict]:
    with open(SKU_CSV, encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def select_targets(rows) -> tuple[list[dict], list[dict], list[dict]]:
    """按拍板规则分成 (回写目标, 30 个 >5 倍, 无快照待重抓)。

    * ``建议动作=回写`` → 目标；
    * ``建议动作=待确认`` 且 快照/零售价相差 > 5 倍 → 目标（用户拍板一并回写）；
    * 无快照（快照变体价为空）→ 待重抓清单，**不动**；
    * 其余（跳过 / 待确认里其它原因）→ 不动。
    """

    targets: list[dict] = []
    over5: list[dict] = []
    pending: list[dict] = []
    seen_spu: collections.Counter = collections.Counter()
    for row in rows:
        action = (row.get("建议动作") or "").strip()
        snapshot = _dec(row.get("快照变体价"))
        retail = _dec(row.get("当前展示价"))
        if snapshot is None:
            pending.append(row)
            continue
        ratio = _ratio_over_limit(retail, snapshot)
        is_over5 = ratio is not None and ratio > RATIO_LIMIT
        if action == "回写":
            targets.append(row)
        elif action == "待确认" and is_over5:
            targets.append(row)
            over5.append(row)
        if action == "回写":
            seen_spu[row["spu_public_id"]] += 1
    return targets, over5, pending


def _db_banner() -> str:
    conf = settings.DATABASES["default"]
    return (
        f"DB engine={conf['ENGINE']} name={conf['NAME']} "
        f"host={conf.get('HOST') or '-'} port={conf.get('PORT') or '-'}"
    )


def build_change_plan(targets: list[dict]) -> dict:
    """算出每个目标 SKU/Offer 的「旧值 → 新值」，不写库。"""

    sku_public_ids = [row["sku_public_id"] for row in targets]
    skus = {
        str(sku.public_id): sku
        for sku in Sku.objects.filter(public_id__in=sku_public_ids).select_related("spu")
    }
    missing = [public_id for public_id in sku_public_ids if public_id not in skus]
    offers_by_sku: dict[int, list[Offer]] = collections.defaultdict(list)
    for offer in (
        Offer.objects.filter(
            sku_id__in=[sku.pk for sku in skus.values()], status=Offer.Status.ACTIVE
        )
        .select_related("merchant", "sku", "sku__spu")
        .order_by("sku_id", "pk")
    ):
        offers_by_sku[offer.sku_id].append(offer)

    sku_changes: list[dict] = []
    offer_changes: list[dict] = []
    no_active_offer: list[str] = []
    for row in targets:
        sku = skus.get(row["sku_public_id"])
        if sku is None:
            continue
        target_price = _dec(row["快照变体价"])
        spu = sku.spu
        entry = {
            "sku_pk": sku.pk,
            "sku_public_id": str(sku.public_id),
            "spu_pk": spu.pk,
            "spu_public_id": str(spu.public_id),
            "spu_title_zh": row.get("spu_title_zh") or "",
            "spec_values": row.get("spec_values") or "",
            "retail_price": str(spu.retail_price) if spu.retail_price is not None else None,
            "snapshot_price": str(target_price),
            "variant_price_before": (
                str(sku.variant_price) if sku.variant_price is not None else None
            ),
            "offers": [],
        }
        offers = offers_by_sku.get(sku.pk) or []
        if not offers:
            no_active_offer.append(str(sku.public_id))
        for offer in offers:
            if offer.merchant_id == SELF_OPERATED_MERCHANT_ID and spu.cost_price is not None:
                # 自营：平台维护的真实成本优先（2026-12-04 拍板口径）。
                new_cost = spu.cost_price
                cost_source = "SPU"
            else:
                # 商家 Offer 与「自营但 SPU 未维护成本」都按折扣公式基于新价重算，
                # 保持 cost = ceil(price × (1 − rate)) 不变量（不清空、不留在旧价）。
                new_cost = compute_listing_cost_for_base(
                    offer.merchant, target_price, is_activity=spu.is_activity
                )
                if new_cost is None:
                    new_cost = offer.cost_price
                cost_source = "FORMULA"
            offer_entry = {
                "offer_pk": offer.pk,
                "offer_public_id": str(offer.public_id),
                "sku_public_id": str(sku.public_id),
                "merchant_id": offer.merchant_id,
                "before": {
                    "current_price": str(offer.current_price),
                    "list_price": (
                        str(offer.list_price) if offer.list_price is not None else None
                    ),
                    "cost_price": str(offer.cost_price) if offer.cost_price is not None else None,
                },
                "after": {
                    "current_price": str(target_price),
                    "list_price": str(target_price),
                    "cost_price": str(new_cost) if new_cost is not None else None,
                },
                "cost_source": cost_source,
            }
            entry["offers"].append(offer_entry)
            offer_changes.append(offer_entry)
        sku_changes.append(entry)

    return {
        "skus": sku_changes,
        "offers": offer_changes,
        "missing_skus": missing,
        "skus_without_active_offer": no_active_offer,
        "spu_pks": sorted({entry["spu_pk"] for entry in sku_changes}),
    }


def _same_price(left, right) -> bool:
    """两个价格字符串/None 是否等值（按 4 位小数比较，避免 "649.00"/"649.0000"）。"""

    if left is None or right is None:
        return left is None and right is None
    return money(left) == money(right)


def _changed_skus(plan) -> list[dict]:
    return [
        entry
        for entry in plan["skus"]
        if not _same_price(entry["variant_price_before"], entry["snapshot_price"])
    ]


def _changed_offers(plan) -> list[dict]:
    changed = []
    for entry in plan["offers"]:
        before, after = entry["before"], entry["after"]
        if any(
            not _same_price(before[key], after[key])
            for key in ("current_price", "list_price", "cost_price")
        ):
            changed.append(entry)
    return changed


# ---------------------------------------------------------------------------
# 写库 / 回滚
# ---------------------------------------------------------------------------
def write_backup(plan) -> str:
    payload = {
        "generated_at": timezone.now().isoformat(),
        "command": "variant_price_backfill_20261204/apply_backfill.py",
        "db": _db_banner(),
        "sku_count": len(_changed_skus(plan)),
        "offer_count": len(_changed_offers(plan)),
        "skus": [
            {
                "sku_pk": entry["sku_pk"],
                "sku_public_id": entry["sku_public_id"],
                "variant_price": entry["variant_price_before"],
            }
            for entry in _changed_skus(plan)
        ],
        "offers": [
            {
                "offer_pk": entry["offer_pk"],
                "offer_public_id": entry["offer_public_id"],
                "sku_public_id": entry["sku_public_id"],
                "merchant_id": entry["merchant_id"],
                **entry["before"],
            }
            for entry in _changed_offers(plan)
        ],
        "spu_public_ids": [entry["spu_public_id"] for entry in plan["skus"]],
    }
    with open(BACKUP_JSON, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    return BACKUP_JSON


def apply_plan(plan, *, batch_size: int = BATCH_SIZE) -> dict:
    """分批写库：每批 500 个 SKU 一个事务。返回写入计数。"""

    sku_updates = 0
    offer_updates = 0
    sku_entries = plan["skus"]
    now = timezone.now()
    for start in range(0, len(sku_entries), batch_size):
        batch = sku_entries[start : start + batch_size]
        with transaction.atomic():
            for entry in batch:
                if _same_price(entry["variant_price_before"], entry["snapshot_price"]):
                    continue
                Sku.objects.filter(pk=entry["sku_pk"]).update(
                    variant_price=Decimal(entry["snapshot_price"]),
                    updated_at=now,
                )
                sku_updates += 1
            for entry in batch:
                for offer in entry["offers"]:
                    before, after = offer["before"], offer["after"]
                    if all(
                        _same_price(before[key], after[key])
                        for key in ("current_price", "list_price", "cost_price")
                    ):
                        continue
                    Offer.objects.filter(pk=offer["offer_pk"]).update(
                        current_price=Decimal(after["current_price"]),
                        list_price=Decimal(after["list_price"]),
                        cost_price=(
                            Decimal(after["cost_price"])
                            if after["cost_price"] is not None
                            else None
                        ),
                        updated_at=now,
                    )
                    offer_updates += 1
    return {"sku_updated": sku_updates, "offer_updated": offer_updates}


def refresh_documents(spu_pks) -> dict:
    """刷新受影响 SPU 的搜索文档（卡片 min_price/max_price 来自 ACTIVE Offer）。"""

    refreshed = 0
    deleted = 0
    for spu in Spu.objects.filter(pk__in=list(spu_pks)).order_by("pk"):
        deleted += refresh_spu_search_documents(spu)
        refreshed += 1
    return {"spus_refreshed": refreshed, "documents_deleted": deleted}


def rollback(path: str) -> dict:
    payload = json.load(open(path, encoding="utf-8"))
    now = timezone.now()
    sku_restored = 0
    offer_restored = 0
    for entry in payload.get("skus") or []:
        Sku.objects.filter(pk=entry["sku_pk"]).update(
            variant_price=(
                Decimal(entry["variant_price"])
                if entry.get("variant_price") is not None
                else None
            ),
            updated_at=now,
        )
        sku_restored += 1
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
        offer_restored += 1
    spu_public_ids = payload.get("spu_public_ids") or []
    refresh = refresh_documents(
        Spu.objects.filter(public_id__in=spu_public_ids).values_list("pk", flat=True)
    )
    return {
        "backup": path,
        "skus_restored": sku_restored,
        "offers_restored": offer_restored,
        **refresh,
    }


# ---------------------------------------------------------------------------
# 复核
# ---------------------------------------------------------------------------
def verify_after(targets: list[dict], pending_rows: list[dict]) -> dict:
    """复核：目标 SKU 的 variant_price / Offer 价、无快照 SKU 未被动、卡片价。"""

    sku_public_ids = [row["sku_public_id"] for row in targets]
    skus = {
        str(sku.public_id): sku
        for sku in Sku.objects.filter(public_id__in=sku_public_ids).select_related("spu")
    }
    expected = {row["sku_public_id"]: _dec(row["快照变体价"]) for row in targets}
    variant_ok = 0
    variant_mismatch: list[dict] = []
    for public_id, price in expected.items():
        sku = skus.get(public_id)
        if sku is not None and sku.variant_price is not None and money(sku.variant_price) == money(price):
            variant_ok += 1
        else:
            variant_mismatch.append(
                {
                    "sku_public_id": public_id,
                    "expected": str(price),
                    "actual": str(sku.variant_price) if sku is not None else "MISSING",
                }
            )

    offer_ok = 0
    offer_mismatch: list[dict] = []
    for offer in (
        Offer.objects.filter(
            sku_id__in=[sku.pk for sku in skus.values()], status=Offer.Status.ACTIVE
        )
        .select_related("sku")
        .order_by("sku_id", "pk")
    ):
        price = expected.get(str(offer.sku.public_id))
        if (
            price is not None
            and money(offer.current_price) == money(price)
            and (offer.list_price is None or money(offer.list_price) == money(price))
        ):
            offer_ok += 1
        else:
            offer_mismatch.append(
                {
                    "offer_public_id": str(offer.public_id),
                    "sku_public_id": str(offer.sku.public_id),
                    "expected": str(price),
                    "current_price": str(offer.current_price),
                    "list_price": str(offer.list_price) if offer.list_price else None,
                }
            )

    # 无快照 SKU：必须没有被写 variant_price、Offer 价也不能被本脚本动过。
    pending_ids = [row["sku_public_id"] for row in pending_rows]
    pending_touched = list(
        Sku.objects.filter(public_id__in=pending_ids, variant_price__isnull=False).values_list(
            "public_id", flat=True
        )
    )

    # 卡片价：受影响 SPU 的搜索文档 min_price 应等于其 ACTIVE Offer 最低价。
    from catalog.models import ProductSearchDocument

    spu_pks = [sku.spu_id for sku in skus.values()]
    price_min_mismatch: list[dict] = []
    for spu in Spu.objects.filter(pk__in=set(spu_pks)).order_by("pk"):
        offers = list(
            Offer.objects.filter(sku__spu=spu, status=Offer.Status.ACTIVE).values_list(
                "current_price", flat=True
            )
        )
        if not offers:
            continue
        offer_min = min(offers)
        for doc in ProductSearchDocument.objects.filter(spu=spu, market__code="GB"):
            if doc.min_price is None or money(doc.min_price) != money(offer_min):
                price_min_mismatch.append(
                    {
                        "spu_public_id": str(spu.public_id),
                        "document_min_price": str(doc.min_price),
                        "offer_min_price": str(offer_min),
                    }
                )

    samples = []
    for public_id in SAMPLE_SPUS:
        spu = Spu.objects.filter(public_id=public_id).first()
        if spu is None:
            continue
        doc = ProductSearchDocument.objects.filter(spu=spu, market__code="GB").first()
        sku_entries = []
        for sku in spu.skus.filter(status=Sku.Status.ACTIVE).order_by("pk"):
            active = list(
                Offer.objects.filter(sku=sku, status=Offer.Status.ACTIVE)
                .select_related("merchant")
                .order_by("pk")
            )
            sku_entries.append(
                {
                    "sku_public_id": str(sku.public_id),
                    "specification": sku.specification,
                    "variant_price": (
                        str(sku.variant_price) if sku.variant_price is not None else None
                    ),
                    "active_offers": [
                        {"merchant_id": offer.merchant_id, "price": str(offer.current_price)}
                        for offer in active
                    ],
                }
            )
        samples.append(
            {
                "spu_public_id": public_id,
                "retail_price": str(spu.retail_price) if spu.retail_price is not None else None,
                "card_price_min": str(doc.min_price) if doc and doc.min_price else None,
                "card_price_max": str(doc.max_price) if doc and doc.max_price else None,
                "skus": sku_entries,
            }
        )

    return {
        "generated_at": timezone.now().isoformat(),
        "db": _db_banner(),
        "target_skus": len(expected),
        "variant_price_ok": variant_ok,
        "variant_price_mismatch": variant_mismatch,
        "active_offers_checked": offer_ok + len(offer_mismatch),
        "active_offers_ok": offer_ok,
        "active_offer_mismatch": offer_mismatch,
        "pending_skus": len(pending_ids),
        "pending_skus_touched": [str(pk) for pk in pending_touched],
        "price_min_mismatch": price_min_mismatch,
        "samples": samples,
    }


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def _write_pending(rows) -> None:
    fields = [
        "spu_public_id",
        "spu_title_zh",
        "sku_public_id",
        "spec_values",
        "当前展示价",
        "备注",
    ]
    with open(PENDING_CSV, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in fields})


def _print_summary(summary: dict) -> None:
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="规格价回写（默认 DRY_RUN）")
    parser.add_argument("--apply", action="store_true", help="真正写库（先自动备份）")
    parser.add_argument("--rollback", action="store_true", help="按 backup_before.json 还原")
    parser.add_argument("--verify", action="store_true", help="只复核，不写库")
    parser.add_argument("--backup", default=BACKUP_JSON, help="rollback 用的备份文件")
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    args = parser.parse_args(argv)

    if args.rollback:
        result = rollback(args.backup)
        _print_summary({"mode": "ROLLBACK", **result})
        return 0

    rows = load_plan_rows()
    targets, over5, pending = select_targets(rows)
    _write_pending(pending)
    print(_db_banner())
    print(
        f"计划：CSV {len(rows)} 行 → 回写目标 {len(targets)} 个 SKU"
        f"（其中 >5 倍 {len(over5)} 个）、待重抓 {len(pending)} 个、"
        f"其余不处理 {len(rows) - len(targets) - len(pending)} 个"
    )

    if args.verify:
        result = verify_after(targets, pending)
        with open(VERIFY_JSON, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=2)
        _print_summary(
            {
                "mode": "VERIFY",
                "verify_after": VERIFY_JSON,
                "target_skus": result["target_skus"],
                "variant_price_ok": result["variant_price_ok"],
                "variant_price_mismatch": len(result["variant_price_mismatch"]),
                "active_offers_ok": result["active_offers_ok"],
                "active_offer_mismatch": len(result["active_offer_mismatch"]),
                "pending_skus": result["pending_skus"],
                "pending_skus_touched": len(result["pending_skus_touched"]),
                "price_min_mismatch": len(result["price_min_mismatch"]),
            }
        )
        return 0

    plan = build_change_plan(targets)
    changed_skus = _changed_skus(plan)
    changed_offers = _changed_offers(plan)
    summary = {
        "mode": "APPLY" if args.apply else "DRY_RUN",
        "generated_at": timezone.now().isoformat(),
        "db": _db_banner(),
        "plan_rows": len(rows),
        "targets": len(targets),
        "targets_over5": len(over5),
        "pending_recrawl": len(pending),
        "missing_skus": plan["missing_skus"],
        "skus_without_active_offer": plan["skus_without_active_offer"],
        "skus_to_update": len(changed_skus),
        "offers_to_update": len(changed_offers),
        "affected_spus": len(plan["spu_pks"]),
        "self_operated_offers": sum(
            1 for entry in plan["offers"] if entry["merchant_id"] == SELF_OPERATED_MERCHANT_ID
        ),
        "merchant_offers": sum(
            1 for entry in plan["offers"] if entry["merchant_id"] != SELF_OPERATED_MERCHANT_ID
        ),
        # 口径观察：自营 Offer 用 spu.cost_price / 折扣公式的条数；回写后
        # 「售价 < 成本」的条数（期望 0，出现即说明成本口径需要复核）。
        "self_operated_cost_from_spu": sum(
            1
            for entry in plan["offers"]
            if entry["merchant_id"] == SELF_OPERATED_MERCHANT_ID
            and entry["cost_source"] == "SPU"
        ),
        "price_below_cost": sum(
            1
            for entry in plan["offers"]
            if entry["after"]["cost_price"] is not None
            and Decimal(entry["after"]["current_price"]) < Decimal(entry["after"]["cost_price"])
        ),
    }

    if not args.apply:
        sample = [
            {
                "spu_public_id": entry["spu_public_id"],
                "sku_public_id": entry["sku_public_id"],
                "spec_values": entry["spec_values"],
                "variant_price": f"{entry['variant_price_before']} -> {entry['snapshot_price']}",
                "offers": [
                    {
                        "merchant_id": offer["merchant_id"],
                        "current_price": (
                            f"{offer['before']['current_price']} -> "
                            f"{offer['after']['current_price']}"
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
        summary["sample_changes"] = sample
        with open(SUMMARY_JSON, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(summary, handle, ensure_ascii=False, indent=2)
        _print_summary(summary)
        return 0

    if not changed_skus and not changed_offers:
        # 幂等第二轮：不覆盖已有 backup_before.json（否则 rollback 依据会被清空）。
        summary["backup"] = "SKIPPED（无变更，保留已有 backup_before.json）"
        with open(SUMMARY_JSON, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(summary, handle, ensure_ascii=False, indent=2)
        _print_summary(summary)
        return 0

    backup_path = write_backup(plan)
    summary["backup"] = backup_path
    result = apply_plan(plan, batch_size=args.batch_size)
    summary.update(result)
    summary["search_documents"] = refresh_documents(plan["spu_pks"])
    with open(SUMMARY_JSON, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2)
    _print_summary(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
