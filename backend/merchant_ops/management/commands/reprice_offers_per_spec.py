"""存量 ACTIVE 商家 Offer 的规格级重定价（2026-12-01「多规格同价」修复）。

背景：商家上架管线在 2026-12-01 之前把每个规格都定价成 ``spu.retail_price``，
成本也按 SPU 整体基数折算 → 商家上架的多规格商品**所有规格同价**（例：iPad
自营 11 个 SKU 报价 1499/1699/1899/…，商家上架后每规格都是 1499）。上架管线
已改为逐 SKU 取 ``spec_base_price``，本命令把存量 ACTIVE 的商家 Offer 一次性
重算到同口径：

- ``current_price`` = ``list_price`` = 该 SKU 当前规格级基价（2026-12-04 起按
  AGENTS.md「定价铁律」：``sku.variant_price`` 源站规格价 → 自营 ACTIVE 价 →
  该 SKU 全部 ACTIVE 价最低 → ``catalog.pricing.resolve_listing_price`` 兜底
  （=SPU 零售价）；**有变体价时绝不改回 retail_price**，**不打折扣**，与
  「上架快照：成交价=划线价=基价」一致）；
- ``cost_price`` = 基价 × (1 − 商家折扣%)（活动商品用活动折扣），即
  ``compute_listing_cost_for_base``；
- 基价算不出来（该规格无报价且 SPU 无零售价）的 Offer 跳过并计数；
- **自营商家（``SELF_OPERATED_MERCHANT_ID``）的报价不参与**：自营价本身是
  基价来源，重算等于原值，改它只会扰动自营成本快照；
- 幂等：价格都没变的 Offer 不更新，重复执行第二轮 0 行。

用法::

    python manage.py reprice_offers_per_spec                  # dry-run（默认）
    python manage.py reprice_offers_per_spec --spu <public_id>  # 只跑一个 SPU
    python manage.py reprice_offers_per_spec --apply          # 写库（先自动备份）

``--apply`` 写库前把受影响行的旧值导出 JSON 到
``backend/var/reprice_per_spec_20261201/``（offer public_id + 三个价格字段 +
时间戳），按 ``offer_public_id`` 可手工回滚。
"""

import json
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from merchant_ops.services import (
    compute_listing_cost_for_base,
    money,
    spec_base_prices,
)
from merchants.services import SELF_OPERATED_MERCHANT_ID
from offers.models import Offer

# 备份目录（相对 backend/）：报告与回滚都指向这里。
BACKUP_DIRNAME = "reprice_per_spec_20261201"


class Command(BaseCommand):
    help = "把存量 ACTIVE 商家 Offer 重算为规格级价格（基价不打折，成本=基价×(1−折扣)）"

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="真正写库；缺省只打印 will-change 明细（dry-run）",
        )
        parser.add_argument(
            "--spu",
            default="",
            help="只处理该 SPU（public_id），便于单商品验证",
        )

    # ------------------------------------------------------------------
    def _plan(self, offers) -> list[dict]:
        """算每个 Offer 的目标价：返回 will-change 明细（不含未变化的行）。"""

        skus = {offer.sku for offer in offers}
        bases = spec_base_prices(skus)
        changes: list[dict] = []
        for offer in offers:
            base = bases.get(offer.sku_id)
            if base is None:
                self.stdout.write(
                    self.style.WARNING(
                        f"SKIP {offer.public_id} sku={offer.sku.public_id} "
                        "规格级基价缺失（无报价且 SPU 无零售价），保留原值"
                    )
                )
                continue
            cost = compute_listing_cost_for_base(
                offer.merchant, base, is_activity=offer.sku.spu.is_activity
            )
            if cost is None:
                self.stdout.write(
                    self.style.WARNING(f"SKIP {offer.public_id} 成本价算不出，保留原值")
                )
                continue
            new_current = money(base)
            new_list = money(base)
            new_cost = money(cost)
            if (
                money(offer.current_price) == new_current
                and money(offer.list_price) == new_list
                and money(offer.cost_price) == new_cost
            ):
                continue  # 幂等：已在新口径上，不动
            changes.append(
                {
                    "offer_id": str(offer.public_id),
                    "merchant_id": str(offer.merchant.public_id),
                    "sku_id": str(offer.sku.public_id),
                    "spu_id": str(offer.sku.spu.public_id),
                    "spec_label": " · ".join(
                        f"{k}: {v}"
                        for k, v in (offer.sku.specification or {}).items()
                        if v is not None
                    ),
                    "old_current_price": str(money(offer.current_price)),
                    "old_list_price": str(money(offer.list_price)),
                    "old_cost_price": str(money(offer.cost_price)),
                    "new_current_price": str(new_current),
                    "new_list_price": str(new_list),
                    "new_cost_price": str(new_cost),
                }
            )
        return changes

    # ------------------------------------------------------------------
    def _backup(self, changes) -> Path:
        """把受影响行的旧值导出 JSON（回滚依据），返回备份文件路径。"""

        backup_dir = Path(settings.BASE_DIR) / "var" / BACKUP_DIRNAME
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = timezone.now().strftime("%Y%m%d_%H%M%S")
        path = backup_dir / f"offers_backup_{stamp}.json"
        payload = {
            "generated_at": timezone.now().isoformat(),
            "command": "reprice_offers_per_spec",
            "affected_count": len(changes),
            "rows": changes,
        }
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return path

    # ------------------------------------------------------------------
    def handle(self, *args, **options):
        apply_changes = bool(options["apply"])
        spu_id = str(options["spu"] or "").strip()

        queryset = (
            Offer.objects.filter(status=Offer.Status.ACTIVE)
            .exclude(merchant_id=SELF_OPERATED_MERCHANT_ID)
            .select_related("merchant", "sku", "sku__spu", "currency")
            .order_by("sku__spu_id", "sku_id", "pk")
        )
        if spu_id:
            queryset = queryset.filter(sku__spu__public_id=spu_id)

        offers = list(queryset)
        if not offers:
            self.stdout.write("没有命中的 ACTIVE 商家 Offer，无事可做。")
            return

        changes = self._plan(offers)
        if not changes:
            self.stdout.write(
                f"扫描 {len(offers)} 条 ACTIVE 商家 Offer，全部已是规格级口径，0 行需要更新。"
            )
            return

        for change in changes:
            self.stdout.write(
                "WILL-CHANGE offer={offer_id} [{spec_label}] merchant={merchant_id}\n"
                "    current_price {old_current_price} -> {new_current_price}\n"
                "    list_price    {old_list_price} -> {new_list_price}\n"
                "    cost_price    {old_cost_price} -> {new_cost_price}".format(**change)
            )
        self.stdout.write(
            self.style.SUCCESS(
                f"共 {len(changes)}/{len(offers)} 条 Offer 将更新"
                + ("（dry-run，未写库）" if not apply_changes else "")
            )
        )

        if not apply_changes:
            return

        backup_path = self._backup(changes)
        self.stdout.write(f"已备份受影响行旧值 -> {backup_path}")

        from django.db import transaction

        with transaction.atomic():
            for change in changes:
                Offer.objects.filter(public_id=change["offer_id"]).update(
                    current_price=Decimal(change["new_current_price"]),
                    list_price=Decimal(change["new_list_price"]),
                    cost_price=Decimal(change["new_cost_price"]),
                    updated_at=timezone.now(),
                )
        self.stdout.write(
            self.style.SUCCESS(
                f"已更新 {len(changes)} 条 Offer 的 current_price / list_price / cost_price。"
                f"备份（可回滚）：{backup_path}"
            )
        )
