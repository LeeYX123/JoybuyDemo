"""多规格一致化 · 补齐「同一商家同一 SPU 只有部分规格在售」（默认 DRY_RUN）。

口径（docs/22 R6 / Q13=A / Q19）：
- 只补**商家侧 Offer**：缺失规格 create，已 ACTIVE 的**不动**（不覆盖成交价/自定义价）；
- 价格与商家端上架一致：``Offer.current_price = spu.retail_price``、
  ``cost_price = compute_listing_cost(merchant, spu)``；
- 平台已下架的规格跳过（商家/脚本都不能复活）；
- 历史「商家自行下架」的 Offer 复用原行复活（唯一约束不允许再建一条），
  复活前状态进快照，可被 ``rollback_align.py`` 精确还原；
- **严禁**调用 ``_activate_offers_on_publish``：那会用零售价覆盖已有成交价。

执行纪律：先 DRY_RUN（``report_partial.py``）→ 本脚本 ``--apply`` 前自动写
``backup_before.json`` 快照 → 每对 (merchant, spu) 一个事务 → 批内复核
「在售数 == 可售 SKU 数」→ ``verify_after.py`` 复核 → 需要时
``rollback_align.py --apply`` 按快照回滚。

用法（在 backend/ 目录下）：
    ../.venv/Scripts/python.exe -I var/multi_sku_align_20261129/align_partial.py            # DRY_RUN
    ../.venv/Scripts/python.exe -I var/multi_sku_align_20261129/align_partial.py --apply
    ../.venv/Scripts/python.exe -I var/multi_sku_align_20261129/align_partial.py --apply --limit 20
"""

import argparse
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

from catalog.models import Sku  # noqa: E402
from merchant_ops.services import compute_listing_cost  # noqa: E402
from offers.models import Market, Offer  # noqa: E402

DEFAULT_MARKET_CODE = "GB"
SNAPSHOT_PATH = OUT_DIR / "backup_before.json"
CREATED_PATH = OUT_DIR / "created_offers.json"
SUMMARY_PATH = OUT_DIR / "apply_summary.json"


def _default_market() -> Market:
    market = (
        Market.objects.select_related("default_currency")
        .filter(code=DEFAULT_MARKET_CODE, is_active=True)
        .first()
    )
    if market is None:
        raise SystemExit("默认市场 GB 未配置，无法补齐。")
    return market


def _offer_prestate(offer: Offer) -> dict:
    return {
        "offer_id": offer.pk,
        "offer_public_id": str(offer.public_id),
        "status": offer.status,
        "removed_at": offer.removed_at.isoformat() if offer.removed_at else None,
        "removed_by_platform": offer.removed_by_platform,
        "current_price": str(offer.current_price),
        "list_price": None if offer.list_price is None else str(offer.list_price),
        "cost_price": None if offer.cost_price is None else str(offer.cost_price),
        "listed_at": offer.listed_at.isoformat() if offer.listed_at else None,
    }


def plan_snapshot(pairs, *, market: Market) -> dict:
    """apply 前的只读快照：记录每个缺失规格是「新建」还是「复活旧行」。

    在执行任何写操作**之前**生成并落盘，回滚脚本据此把数据恢复到 apply 前。
    """

    entries = []
    for merchant, spu, listable_ids, listed_ids, blocked_ids in pairs:
        missing = [sku_id for sku_id in listable_ids if sku_id not in set(listed_ids)]
        if not missing:
            continue
        public = {
            sku.pk: str(sku.public_id)
            for sku in Sku.objects.filter(pk__in=missing).only("id", "public_id")
        }
        for sku_id in missing:
            existing = (
                Offer.objects.filter(
                    merchant=merchant,
                    sku_id=sku_id,
                    market=market,
                    currency=market.default_currency,
                )
                .order_by("pk")
                .first()
            )
            entries.append(
                {
                    "merchant_id": merchant.pk,
                    "merchant_public_id": str(merchant.public_id),
                    "spu_id": spu.pk,
                    "spu_public_id": str(spu.public_id),
                    "sku_id": sku_id,
                    "sku_public_id": public.get(sku_id, ""),
                    "action": "REVIVE" if existing is not None else "CREATE",
                    "prestate": _offer_prestate(existing) if existing is not None else None,
                }
            )
    return {
        "generated_at": timezone.now().isoformat(),
        "pairs": len(pairs),
        "entries": entries,
    }


def apply_plan(pairs, *, market: Market, snapshot: dict) -> tuple[list, list, dict]:
    """执行补齐。返回 ``(created, revived, summary)``。

    每对 (merchant, spu) 一个事务；写前用 ``select_for_update`` 复核，避免与
    并发上架重复建行。批内复核「在售数 == 可售 SKU 数」，不一致记入
    ``summary["recheck_failed"]``（不静默）。
    """

    created: list = []
    revived: list = []
    skipped: list = []
    recheck_failed: list = []
    planned = {
        (entry["merchant_id"], entry["spu_id"], entry["sku_id"]): entry
        for entry in snapshot.get("entries", [])
        if entry["action"] == "REVIVE" and entry.get("prestate")
    }
    pairs_done = 0
    for merchant, spu, listable_ids, listed_ids, _blocked_ids in pairs:
        listing_cost = compute_listing_cost(merchant, spu)
        if listing_cost is None:
            skipped.append(
                {
                    "merchant_id": merchant.pk,
                    "spu_public_id": str(spu.public_id),
                    "reason": "NO_RETAIL_PRICE",
                }
            )
            continue
        missing = [sku_id for sku_id in listable_ids if sku_id not in set(listed_ids)]
        if not missing:
            continue
        with transaction.atomic():
            for sku in (
                Sku.objects.filter(pk__in=missing, status=Sku.Status.ACTIVE)
                .select_related("spu")
                .order_by("pk")
            ):
                existing = (
                    Offer.objects.select_for_update()
                    .filter(
                        merchant=merchant,
                        sku=sku,
                        market=market,
                        currency=market.default_currency,
                    )
                    .first()
                )
                if existing is not None and existing.removed_by_platform:
                    skipped.append(
                        {
                            "merchant_id": merchant.pk,
                            "spu_public_id": str(spu.public_id),
                            "sku_id": str(sku.public_id),
                            "reason": "REMOVED_BY_PLATFORM",
                        }
                    )
                    continue
                if existing is not None and existing.status == Offer.Status.ACTIVE:
                    # 并发上架已补上：需求未命中，保持原价不动。
                    skipped.append(
                        {
                            "merchant_id": merchant.pk,
                            "spu_public_id": str(spu.public_id),
                            "sku_id": str(sku.public_id),
                            "reason": "ALREADY_LISTED",
                        }
                    )
                    continue
                if existing is not None:
                    prestate = planned.get((merchant.pk, spu.pk, sku.pk), {}).get("prestate")
                    if prestate is None:
                        prestate = _offer_prestate(existing)
                    existing.status = Offer.Status.ACTIVE
                    existing.removed_at = None
                    existing.removed_by_platform = False
                    existing.listed_at = timezone.now()
                    existing.cost_price = listing_cost
                    existing.current_price = spu.retail_price
                    existing.list_price = spu.retail_price
                    existing.save(
                        update_fields=[
                            "status",
                            "removed_at",
                            "removed_by_platform",
                            "listed_at",
                            "cost_price",
                            "current_price",
                            "list_price",
                            "updated_at",
                        ]
                    )
                    offer = existing
                    revived.append(
                        {
                            "offer_id": offer.pk,
                            "offer_public_id": str(offer.public_id),
                            "merchant_id": merchant.pk,
                            "spu_public_id": str(spu.public_id),
                            "sku_public_id": str(sku.public_id),
                            "prestate": prestate,
                        }
                    )
                else:
                    offer = Offer.objects.create(
                        merchant=merchant,
                        sku=sku,
                        market=market,
                        currency=market.default_currency,
                        current_price=spu.retail_price,
                        list_price=spu.retail_price,
                        cost_price=listing_cost,
                        local_inventory=999,
                        source_availability=Offer.SourceAvailability.IN_STOCK,
                        status=Offer.Status.ACTIVE,
                        listed_at=timezone.now(),
                    )
                    created.append(
                        {
                            "offer_id": offer.pk,
                            "offer_public_id": str(offer.public_id),
                            "merchant_id": merchant.pk,
                            "spu_public_id": str(spu.public_id),
                            "sku_public_id": str(sku.public_id),
                        }
                    )
        # 批内复核：该对当前的 ACTIVE 规格数必须等于可售规格数。
        listed_now = (
            Offer.objects.filter(
                merchant=merchant,
                sku__spu=spu,
                sku__status=Sku.Status.ACTIVE,
                status=Offer.Status.ACTIVE,
            )
            .values("sku_id")
            .distinct()
            .count()
        )
        if listed_now != len(listable_ids):
            recheck_failed.append(
                {
                    "merchant_id": merchant.pk,
                    "spu_public_id": str(spu.public_id),
                    "listed": listed_now,
                    "listable": len(listable_ids),
                }
            )
        pairs_done += 1
    summary = {
        "generated_at": timezone.now().isoformat(),
        "pairs_processed": pairs_done,
        "offers_created": len(created),
        "offers_revived": len(revived),
        "skipped": skipped,
        "recheck_failed": recheck_failed,
    }
    return created, revived, summary


def write_snapshot(snapshot: dict) -> Path:
    text = json.dumps(snapshot, ensure_ascii=False, indent=2)
    tmp = SNAPSHOT_PATH.with_suffix(".json.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, SNAPSHOT_PATH)
    return SNAPSHOT_PATH


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="真正写库（默认 DRY_RUN）")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 对（分批执行用）")
    parser.add_argument(
        "--include-import-fallback",
        action="store_true",
        help="连 IMPORT_FALLBACK（自营兜底账号）一起补齐（默认排除）",
    )
    args = parser.parse_args()

    report = _load_report_module()
    collection = report.collect_partial_pairs(include_import_fallback=args.include_import_fallback)
    pairs = collection["pairs"]
    if args.limit:
        pairs = pairs[: args.limit]
    market = _default_market()
    snapshot = plan_snapshot(pairs, market=market)
    creates = sum(1 for entry in snapshot["entries"] if entry["action"] == "CREATE")
    revives = sum(1 for entry in snapshot["entries"] if entry["action"] == "REVIVE")
    print(
        json.dumps(
            {
                "mode": "APPLY" if args.apply else "DRY_RUN",
                "pairs": len(pairs),
                "missing_offers": len(snapshot["entries"]),
                "will_create": creates,
                "will_revive": revives,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if not args.apply:
        print("\nDRY_RUN：未写库。")
        return

    write_snapshot(snapshot)
    created, revived, summary = apply_plan(pairs, market=market, snapshot=snapshot)
    CREATED_PATH.write_text(
        json.dumps({"created": created, "revived": revived}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    SUMMARY_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\n快照：{SNAPSHOT_PATH}\n产物：{CREATED_PATH} / {SUMMARY_PATH}")
    print("下一步：verify_after.py 复核；如需回滚：rollback_align.py --apply")


# 允许 align_partial.py 作为脚本独立跑时复用 report_partial 的采集口径。
def _load_report_module():
    import importlib.util

    if "_multi_sku_report" in sys.modules:
        return sys.modules["_multi_sku_report"]
    path = OUT_DIR / "report_partial.py"
    spec = importlib.util.spec_from_file_location("_multi_sku_report", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_multi_sku_report"] = module
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    main()
