"""自营报价补齐（2026-11-30，默认 DRY_RUN）。

口径（用户 2026-11-30 拍板）：全平台商品平台自营直售；每个在售 SPU 必须有
``merchant_id=1``（Joybuy自营）的 ACTIVE Offer。为 ``report_gap.py`` 盘出的
每个缺口 SKU 建一条自营 Offer：

- ``status=ACTIVE``、``listed_at=now``、``removed_by_platform=False``；
- ``current_price = list_price = sku.variant_price or spu.retail_price``
  （2026-12-04 规格价口径：该规格的源站变体价优先，为空才用后台零售价；
  不做成本/利润推算）；
- ``cost_price = spu.cost_price``（为空就留 NULL，不套公式）；
- ``local_inventory=999``、``source_availability=IN_STOCK``；
- market/currency 取该 SKU 现有 ACTIVE Offer 的目标组合（``report_gap.py``
  已按「市场默认币种优先」算好；通常就是 GB/GBP）。

幂等与安全：
- 同一 (merchant=1, sku, market, currency) 已有任何状态的 Offer → **不重复建**
  （新建会撞唯一约束 ``offer_merchant_sku_market_unique``），记 skipped；
- ``--apply`` 才写库；写前先落盘 ``backup_before.json``（缺口 SKU 上现有
  Offer 行快照：id/public_id/merchant/sku/price/status）；
- 分批 500 条/批，每批一个事务，批内复核「本批每个 SKU 都有 ACTIVE 自营
  Offer」；
- 全部完成后对受影响 SPU 调 ``refresh_spu_search_documents``，并对比刷新前后
  搜索文档的 ``min_price/max_price``（卡片展示价是否变化如实记录）。

产物（本目录）：
- ``backup_before.json``    apply 前快照（只读参考，回滚脚本不依赖它）
- ``created_offers.json``   本次新建的 Offer 明细（回滚脚本的唯一依据）
- ``apply_summary.json``    created/skipped/recheck/搜索文档价格变化

用法（在 backend/ 目录下）：
    ../.venv/Scripts/python.exe -I var/self_operated_backfill_20261130/backfill_self_offers.py
    ../.venv/Scripts/python.exe -I var/self_operated_backfill_20261130/backfill_self_offers.py --apply
    ../.venv/Scripts/python.exe -I var/self_operated_backfill_20261130/backfill_self_offers.py --apply --limit 600
"""

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent
BASE = OUT_DIR.parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.db import transaction  # noqa: E402
from django.utils import timezone  # noqa: E402

from catalog.models import ProductSearchDocument, Sku, Spu  # noqa: E402
from catalog.pricing import resolve_listing_price  # noqa: E402
from catalog.search_services import refresh_spu_search_documents  # noqa: E402
from merchants.services import SELF_OPERATED_MERCHANT_ID  # noqa: E402
from offers.models import Currency, Market, Offer  # noqa: E402

SNAPSHOT_PATH = OUT_DIR / "backup_before.json"
CREATED_PATH = OUT_DIR / "created_offers.json"
SUMMARY_PATH = OUT_DIR / "apply_summary.json"
BATCH_SIZE = 500
DEFAULT_INVENTORY = 999


def _load_report_module():
    if "_self_operated_gap_report" in sys.modules:
        return sys.modules["_self_operated_gap_report"]
    spec = importlib.util.spec_from_file_location(
        "_self_operated_gap_report", OUT_DIR / "report_gap.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["_self_operated_gap_report"] = module
    spec.loader.exec_module(module)
    return module


def _chunks(items: list, size: int):
    for index in range(0, len(items), size):
        yield items[index : index + size]


def build_snapshot(rows: list[dict]) -> dict:
    """apply 前的只读快照：缺口 SKU 上现有全部 Offer 行。"""

    sku_ids = sorted({row["sku_id"] for row in rows})
    offers = (
        Offer.objects.filter(sku_id__in=sku_ids)
        .values(
            "pk",
            "public_id",
            "merchant_id",
            "sku_id",
            "market__code",
            "currency__code",
            "current_price",
            "list_price",
            "cost_price",
            "status",
            "local_inventory",
            "source_availability",
            "listed_at",
            "removed_by_platform",
        )
        .order_by("sku_id", "pk")
    )
    entries = []
    for offer in offers:
        entries.append(
            {
                "offer_id": offer["pk"],
                "offer_public_id": str(offer["public_id"]),
                "merchant_id": offer["merchant_id"],
                "sku_id": offer["sku_id"],
                "market": offer["market__code"],
                "currency": offer["currency__code"],
                "current_price": str(offer["current_price"]),
                "list_price": None if offer["list_price"] is None else str(offer["list_price"]),
                "cost_price": None if offer["cost_price"] is None else str(offer["cost_price"]),
                "status": offer["status"],
                "local_inventory": offer["local_inventory"],
                "source_availability": offer["source_availability"],
                "listed_at": offer["listed_at"].isoformat() if offer["listed_at"] else None,
                "removed_by_platform": offer["removed_by_platform"],
            }
        )
    return {
        "generated_at": timezone.now().isoformat(),
        "self_operated_merchant_id": SELF_OPERATED_MERCHANT_ID,
        "sku_count": len(sku_ids),
        "offer_count": len(entries),
        "offers": entries,
    }


def _existing_self_offers(sku_ids, market_currency: dict) -> dict:
    """(sku_id, market, currency) → 已有自营 Offer（任意状态）。"""

    markets = {value[0] for value in market_currency.values()}
    currencies = {value[1] for value in market_currency.values()}
    rows = (
        Offer.objects.filter(
            merchant_id=SELF_OPERATED_MERCHANT_ID,
            sku_id__in=sku_ids,
            market__code__in=markets,
            currency__code__in=currencies,
        )
        .select_for_update()
        .values("sku_id", "market__code", "currency__code", "status", "pk")
    )
    return {
        (row["sku_id"], row["market__code"], row["currency__code"]): row for row in rows
    }


def apply_rows(
    rows: list[dict],
    *,
    batch_size: int = BATCH_SIZE,
    on_batch=None,
    activate_existing: bool = False,
) -> tuple[list, list, list]:
    """分批建自营 Offer。返回 ``(created, skipped, recheck_failed)``。

    ``on_batch(created, skipped, recheck_failed)`` 每批结束回调一次（用来落盘
    ``created_offers.json``，进程中断也能按已建行精确回滚）。

    ``activate_existing=True`` 时，对「已有自营 Offer 但非 ACTIVE」的 SKU 不新建
    行（唯一约束不允许），而是把既有行按零售价重新上架，并把原状态写进
    ``prestate`` 供回滚还原。默认 False（保守：不碰既有行）。
    """

    created: list = []
    skipped: list = []
    recheck_failed: list = []
    market_cache: dict[str, Market] = {}
    currency_cache: dict[str, Currency] = {}

    for chunk_index, chunk in enumerate(_chunks(rows, batch_size), start=1):
        market_currency = {
            row["sku_id"]: (row["market_code"], row["currency_code"]) for row in chunk
        }
        with transaction.atomic():
            for code in {value[0] for value in market_currency.values()}:
                market_cache.setdefault(code, Market.objects.get(code=code))
            for code in {value[1] for value in market_currency.values()}:
                currency_cache.setdefault(code, Currency.objects.get(code=code))
            existing = _existing_self_offers(
                [row["sku_id"] for row in chunk], market_currency
            )
            skus = {
                sku.pk: sku
                for sku in Sku.objects.filter(pk__in=[row["sku_id"] for row in chunk]).select_related(
                    "spu"
                )
            }
            for row in chunk:
                key = (row["sku_id"], row["market_code"], row["currency_code"])
                sku = skus.get(row["sku_id"])
                if sku is None or sku.status != Sku.Status.ACTIVE:
                    skipped.append(
                        {
                            "sku_id": row["sku_id"],
                            "sku_public_id": row["sku_public_id"],
                            "spu_public_id": row["spu_public_id"],
                            "reason": "SKU_NOT_ACTIVE",
                        }
                    )
                    continue
                spu = sku.spu
                # AGENTS.md 定价铁律（2026-12-04）：报价价一律走公共函数。
                price = resolve_listing_price(sku, spu=spu)
                if price is None:
                    skipped.append(
                        {
                            "sku_id": row["sku_id"],
                            "sku_public_id": row["sku_public_id"],
                            "spu_public_id": row["spu_public_id"],
                            "reason": "NO_RETAIL_PRICE",
                        }
                    )
                    continue
                found = existing.get(key)
                if found is not None:
                    if found["status"] != Offer.Status.ACTIVE and activate_existing:
                        existing_offer = Offer.objects.select_for_update().get(pk=found["pk"])
                        prestate = {
                            "status": existing_offer.status,
                            "removed_at": (
                                existing_offer.removed_at.isoformat()
                                if existing_offer.removed_at
                                else None
                            ),
                            "removed_by_platform": existing_offer.removed_by_platform,
                            "listed_at": (
                                existing_offer.listed_at.isoformat()
                                if existing_offer.listed_at
                                else None
                            ),
                            "current_price": str(existing_offer.current_price),
                            "list_price": (
                                None
                                if existing_offer.list_price is None
                                else str(existing_offer.list_price)
                            ),
                            "cost_price": (
                                None
                                if existing_offer.cost_price is None
                                else str(existing_offer.cost_price)
                            ),
                        }
                        existing_offer.status = Offer.Status.ACTIVE
                        existing_offer.removed_at = None
                        existing_offer.removed_by_platform = False
                        existing_offer.listed_at = timezone.now()
                        existing_offer.current_price = price
                        existing_offer.list_price = price
                        existing_offer.cost_price = None  # 2026-12-04 成本铁律：自营成本不入系统
                        existing_offer.save(
                            update_fields=[
                                "status",
                                "removed_at",
                                "removed_by_platform",
                                "listed_at",
                                "current_price",
                                "list_price",
                                "cost_price",
                                "updated_at",
                            ]
                        )
                        created.append(
                            {
                                "offer_id": existing_offer.pk,
                                "offer_public_id": str(existing_offer.public_id),
                                "merchant_id": existing_offer.merchant_id,
                                "spu_id": spu.pk,
                                "spu_public_id": str(spu.public_id),
                                "sku_id": sku.pk,
                                "sku_public_id": str(sku.public_id),
                                "market": row["market_code"],
                                "currency": row["currency_code"],
                                "current_price": str(existing_offer.current_price),
                                "list_price": str(existing_offer.list_price),
                                "cost_price": (
                                    None
                                    if existing_offer.cost_price is None
                                    else str(existing_offer.cost_price)
                                ),
                                "action": "REVIVED",
                                "prestate": prestate,
                            }
                        )
                        continue
                    # 既有自营 Offer（含 INACTIVE/DRAFT）：默认不重复建、不复活。
                    skipped.append(
                        {
                            "sku_id": row["sku_id"],
                            "sku_public_id": row["sku_public_id"],
                            "spu_public_id": row["spu_public_id"],
                            "reason": f"EXISTING_SELF_OPERATED_{found['status']}",
                            "existing_offer_id": found["pk"],
                        }
                    )
                    continue
                offer = Offer.objects.create(
                    merchant_id=SELF_OPERATED_MERCHANT_ID,
                    sku=sku,
                    market=market_cache[row["market_code"]],
                    currency=currency_cache[row["currency_code"]],
                    current_price=price,
                    list_price=price,
                    cost_price=None,  # 2026-12-04 成本铁律：自营成本不入系统
                    local_inventory=DEFAULT_INVENTORY,
                    source_availability=Offer.SourceAvailability.IN_STOCK,
                    status=Offer.Status.ACTIVE,
                    listed_at=timezone.now(),
                    removed_by_platform=False,
                )
                created.append(
                    {
                        "offer_id": offer.pk,
                        "offer_public_id": str(offer.public_id),
                        "merchant_id": offer.merchant_id,
                        "spu_id": spu.pk,
                        "spu_public_id": str(spu.public_id),
                        "sku_id": sku.pk,
                        "sku_public_id": str(sku.public_id),
                        "market": row["market_code"],
                        "currency": row["currency_code"],
                        "current_price": str(offer.current_price),
                        "list_price": str(offer.list_price),
                        "cost_price": None if offer.cost_price is None else str(offer.cost_price),
                    }
                )

        # 批内复核：本批每个 SKU 都要有 ACTIVE 自营 Offer（刚建的在事务里已可见）。
        covered = set(
            Offer.objects.filter(
                merchant_id=SELF_OPERATED_MERCHANT_ID,
                sku_id__in=[row["sku_id"] for row in chunk],
                status=Offer.Status.ACTIVE,
            ).values_list("sku_id", flat=True)
        )
        missing = [row for row in chunk if row["sku_id"] not in covered]
        for row in missing:
            recheck_failed.append(
                {
                    "sku_id": row["sku_id"],
                    "sku_public_id": row["sku_public_id"],
                    "spu_public_id": row["spu_public_id"],
                    "reason": "NO_ACTIVE_SELF_OPERATED_OFFER",
                }
            )
        print(
            f"[batch {chunk_index}] rows={len(chunk)} created_total={len(created)} "
            f"skipped_total={len(skipped)} recheck_missing={len(missing)}"
        )
        if on_batch is not None:
            on_batch(created, skipped, recheck_failed)
    return created, skipped, recheck_failed


def _search_doc_prices(spu_ids) -> dict:
    return {
        (row["spu_id"], row["market_id"]): (row["min_price"], row["max_price"])
        for row in ProductSearchDocument.objects.filter(spu_id__in=spu_ids).values(
            "spu_id", "market_id", "min_price", "max_price"
        )
    }


def refresh_search_documents(created: list, *, batch_size: int = BATCH_SIZE) -> dict:
    """刷新受影响 SPU 的搜索文档，并对比刷新前后的 min/max price。"""

    spu_ids = sorted({row["spu_id"] for row in created})
    before = _search_doc_prices(spu_ids)
    refreshed = 0
    deleted = 0
    for chunk in _chunks(spu_ids, batch_size):
        for spu in Spu.objects.filter(pk__in=chunk):
            deleted += refresh_spu_search_documents(spu)
            refreshed += 1
    after = _search_doc_prices(spu_ids)

    changed = []
    for key in sorted(set(before) | set(after)):
        old = before.get(key)
        new = after.get(key)
        if old == new:
            continue
        changed.append(
            {
                "spu_id": key[0],
                "market_id": key[1],
                "min_price_before": str(old[0]) if old and old[0] is not None else None,
                "max_price_before": str(old[1]) if old and old[1] is not None else None,
                "min_price_after": str(new[0]) if new and new[0] is not None else None,
                "max_price_after": str(new[1]) if new and new[1] is not None else None,
            }
        )
    return {
        "spus_refreshed": refreshed,
        "documents_deleted": deleted,
        "price_changed_documents": len(changed),
        "price_unchanged_documents": len(set(before) | set(after)) - len(changed),
        "price_changed_samples": changed[:50],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="真正写库（默认 DRY_RUN）")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 个缺口 SKU")
    parser.add_argument(
        "--skip-search-refresh",
        action="store_true",
        help="apply 后不刷新搜索文档（仅排障用；正常不要加）",
    )
    parser.add_argument(
        "--activate-existing-nonactive",
        action="store_true",
        help=(
            "对已有自营 Offer 但非 ACTIVE 的 SKU，把既有行按零售价重新上架"
            "（不新建重复行；原状态写入 created_offers.json 的 prestate，可回滚）。"
        ),
    )
    args = parser.parse_args()

    report = _load_report_module()
    collection = report.collect_gap()
    rows = collection["rows"]
    if args.limit:
        rows = rows[: args.limit]

    creatable = [row for row in rows if row["retail_price"] is not None]
    no_retail = [row for row in rows if row["retail_price"] is None]
    summary = {
        "mode": "APPLY" if args.apply else "DRY_RUN",
        "gap_spu_total": collection["summary"]["gap_spu_total"],
        "gap_sku_total": collection["summary"]["gap_sku_total"],
        "rows_in_scope": len(rows),
        "will_create": len(creatable),
        "missing_retail_price": len(no_retail),
        "sku_with_existing_self_offer": collection["summary"][
            "gap_sku_with_existing_self_offer"
        ],
        "by_market_currency": collection["summary"]["gap_sku_by_market_currency"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not args.apply:
        print("\nDRY_RUN：未写库。")
        return

    # apply 前快照（只读参考；回滚脚本只认 created_offers.json）。
    # 已存在旧快照时先改名归档，绝不覆盖上一次 apply 前的现场。
    snapshot = build_snapshot(rows)
    if SNAPSHOT_PATH.exists():
        archived = SNAPSHOT_PATH.with_name(
            f"backup_before.{timezone.now().strftime('%Y%m%dT%H%M%S')}.previous.json"
        )
        SNAPSHOT_PATH.replace(archived)
        print(f"旧快照已归档：{archived}")
    SNAPSHOT_PATH.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"快照：{SNAPSHOT_PATH}（{snapshot['offer_count']} 条既有 Offer 行）")

    # 中断重入：上一次 apply 已建的 Offer 也要留在回滚清单里。
    previous_created = []
    if CREATED_PATH.exists():
        try:
            previous_created = json.loads(CREATED_PATH.read_text(encoding="utf-8")).get(
                "created", []
            )
        except (ValueError, OSError):
            previous_created = []
    if previous_created:
        print(f"已存在 created_offers.json：继承 {len(previous_created)} 条历史新建记录")

    def persist(created_rows, _skipped, _recheck) -> None:
        CREATED_PATH.write_text(
            json.dumps(
                {
                    "generated_at": timezone.now().isoformat(),
                    "self_operated_merchant_id": SELF_OPERATED_MERCHANT_ID,
                    "created": previous_created + created_rows,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    created, skipped, recheck_failed = apply_rows(
        creatable,
        on_batch=persist,
        activate_existing=args.activate_existing_nonactive,
    )
    persist(created, skipped, recheck_failed)
    all_created = previous_created + created

    search_changes = {}
    if not args.skip_search_refresh and all_created:
        print("刷新受影响 SPU 的搜索文档…")
        search_changes = refresh_search_documents(all_created)

    result = {
        "generated_at": timezone.now().isoformat(),
        "scope_rows": len(rows),
        "offers_created": len(created),
        "offers_created_total_in_file": len(all_created),
        "skipped": skipped,
        "recheck_failed": recheck_failed,
        "search_documents": search_changes,
    }
    SUMMARY_PATH.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "offers_created": len(created),
                "offers_created_total_in_file": len(all_created),
                "skipped": len(skipped),
                "recheck_failed": len(recheck_failed),
                "search_documents": {
                    key: value
                    for key, value in search_changes.items()
                    if key != "price_changed_samples"
                },
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    print(f"\n产物：{CREATED_PATH}\n      {SUMMARY_PATH}")
    print("下一步：复核（report_gap.py 应显示 gap_spu_total=0）；需回滚：rollback_self_offers.py --apply")


if __name__ == "__main__":
    main()
