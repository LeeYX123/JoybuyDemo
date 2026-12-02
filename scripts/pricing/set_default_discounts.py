"""给"未设折扣"的存量商家统一补默认折扣，并重算已上架商品成本价（2026-12-02 拍板）。

决策来源（文档07 DC-13 / DC-16，2026-12-02）
    - DC-16：零售价口径**保持现状**（= 抓取的 crossOffPrice 划线价），不改价格数据。
    - DC-13（改版）：无折扣商家统一设默认值 **普通折扣 20% / 活动折扣 30%**，
      之后成本价 = 零售价 ×(1−折扣%)，活动商品优先用活动折扣。
    - 因此本脚本做两件事：①补折扣 ②调用 reprice_listed_offers() 刷新已上架 Offer 的成本快照。

产线口径（2026-12-02 用户拍板）：只补 **created_at >= 2026-11-26** 的新商家，
更早的存量商家多为历史导入/无上架商品，不批量改其成本口径。用 ``--since 2026-11-26``。

口径与安全
    - 只处理 `discount_rate IS NULL OR <= 0` 的商家；`activity_discount_rate` 同理，逐字段判定。
    - 幂等：已 >0 的字段不动，重复执行不产生二次变更。
    - 先备份：`var/pricing_20261202/discounts_backup.csv`（原值全量留档，可回滚）。
    - 默认 dry-run，必须显式 `--apply` 才写库。

用法
    cd backend && ../.venv/Scripts/python.exe ../scripts/pricing/set_default_discounts.py            # 预演
    cd backend && ../.venv/Scripts/python.exe ../scripts/pricing/set_default_discounts.py --apply    # 执行
    cd backend && ../.venv/Scripts/python.exe ../scripts/pricing/set_default_discounts.py --apply --no-reprice
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.utils import timezone  # noqa: E402

from merchants.models import Merchant  # noqa: E402

DEFAULT_DISCOUNT = Decimal("20.00")
DEFAULT_ACTIVITY_DISCOUNT = Decimal("30.00")
OUT_DIR = ROOT / "var" / "pricing_20261202"


def needs(value) -> bool:
    """该折扣字段是否需要补默认值（NULL 或 ≤0）。"""
    return value is None or Decimal(str(value)) <= 0


def dump_backup(rows: list[Merchant]) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / "discounts_backup.csv"
    with io.open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["id", "public_id", "display_name", "discount_rate", "activity_discount_rate"])
        for m in rows:
            writer.writerow([m.id, m.public_id, m.display_name, m.discount_rate, m.activity_discount_rate])
    return path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只预演）")
    ap.add_argument(
        "--only-with-active-offers",
        action="store_true",
        help="只处理有在架(ACTIVE)商品的商家（产线 2026-12-02：补 769 家有在架商品的存量商家）",
    )
    ap.add_argument(
        "--since",
        default="",
        help="只处理 created_at >= 该日期（YYYY-MM-DD，含当天）。产线 2026-12-02 拍板：只补 2026-11-26 起的新商家",
    )
    ap.add_argument("--no-reprice", action="store_true", help="跳过已上架商品成本价重算")
    args = ap.parse_args()

    scope = Merchant.objects.all()
    if args.only_with_active_offers:
        scope = scope.filter(offers__status="ACTIVE").distinct()
        print("过滤条件            : 仅有在架 ACTIVE 商品的商家")
    if args.since:
        scope = scope.filter(created_at__gte=args.since)
        print(f"过滤条件            : created_at >= {args.since}")

    total = scope.count()
    plain_missing = [m for m in scope if needs(m.discount_rate)]
    act_missing = [m for m in scope if needs(m.activity_discount_rate)]
    # 需要写库的：任一字段缺失
    targets = {m.pk: m for m in plain_missing}
    for m in act_missing:
        targets.setdefault(m.pk, m)
    rows = list(targets.values())

    print(f"商家总数            : {total}")
    print(f"普通折扣缺失(NULL/≤0): {len(plain_missing)}")
    print(f"活动折扣缺失(NULL/≤0): {len(act_missing)}")
    print(f"需补默认值的商家     : {len(rows)}")
    print(f"默认值              : 普通 {DEFAULT_DISCOUNT}% / 活动 {DEFAULT_ACTIVITY_DISCOUNT}%")
    for m in rows[:8]:
        print(f"  - {m.public_id} {str(m.display_name)[:18]:20s} 普通={m.discount_rate} 活动={m.activity_discount_rate}")

    if not rows:
        print("无需要处理的商家，退出。")
        return

    backup = dump_backup(rows)
    print(f"备份已写入           : {backup}")

    if not args.apply:
        print("\n[预演] 未写库。确认后加 --apply 执行。")
        return

    now = timezone.now()
    plain_ids = [m.pk for m in rows if needs(m.discount_rate)]
    act_ids = [m.pk for m in rows if needs(m.activity_discount_rate)]
    if plain_ids:
        Merchant.objects.filter(pk__in=plain_ids).update(
            discount_rate=DEFAULT_DISCOUNT, updated_at=now
        )
    if act_ids:
        Merchant.objects.filter(pk__in=act_ids).update(
            activity_discount_rate=DEFAULT_ACTIVITY_DISCOUNT, updated_at=now
        )
    print(f"已更新：普通折扣 {len(plain_ids)} 家，活动折扣 {len(act_ids)} 家")

    if args.no_reprice:
        print("已跳过成本价重算（--no-reprice）。注意：已上架商品的成本快照仍是旧值！")
        return

    from merchant_ops.services import reprice_listed_offers

    # 只重算本次补齐的商家，避免全量重算把别人的成本快照也改写一遍。
    changed = 0
    for merchant in rows:
        changed += reprice_listed_offers(merchant=merchant)
    print(f"成本价重算：{len(rows)} 家商家，共更新 {changed} 条 ACTIVE Offer 成本快照")


if __name__ == "__main__":
    main()
