"""D9 实测：新上架路径的成本口径（2026-12-04，一次性，dev）。

同一件测试商品分别由

- **自营**（``SELF_OPERATED_MERCHANT_ID``）上架 → 生成的 Offer ``cost_price IS NULL``；
- **非自营商家**（默认 1065，折扣 30%）上架 → ``cost_price = ceil(价 × (1 − 30%))``

都走真实服务层 ``merchant_ops.listing_services.list_spu_for_merchant``（商家端/管理端
上架共用同一实现）。跑完即删测试商品与报价，并还原自营商家的临时接单状态。

用法（backend/ 目录下）::

    ../.venv/Scripts/python.exe -I var/self_cost_null_20261204/verify_new_listing.py
"""

import json
import os
import sys
from decimal import ROUND_CEILING, Decimal

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.db import transaction  # noqa: E402
from django.utils import timezone  # noqa: E402

from catalog.models import Sku, Spu, SpuTranslation  # noqa: E402
from merchant_ops.listing_services import list_spu_for_merchant  # noqa: E402
from merchants.models import Merchant  # noqa: E402
from merchants.services import SELF_OPERATED_MERCHANT_ID  # noqa: E402
from offers.models import Offer  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
TITLE = "验收-新上架成本口径-20261204"
PRICE = Decimal("99.99")
OTHER_MERCHANT_PK = 1065


def main() -> int:
    self_op = Merchant.objects.get(pk=SELF_OPERATED_MERCHANT_ID)
    other = Merchant.objects.get(pk=OTHER_MERCHANT_PK)
    snapshot = {
        "self_onboarding": self_op.onboarding_status,
        "self_admission": self_op.admission_approved,
    }
    other_rate = Decimal(str(other.discount_rate))
    expected_other = (PRICE * (Decimal("1") - other_rate / Decimal("100"))).quantize(
        Decimal("0.01"), rounding=ROUND_CEILING
    )

    result = {
        "price": str(PRICE),
        "self_operated_merchant_id": SELF_OPERATED_MERCHANT_ID,
        "other_merchant": {"pk": other.pk, "public_id": str(other.public_id), "rate": str(other_rate)},
        "expected_other_cost": str(expected_other),
    }

    try:
        with transaction.atomic():
            spu = Spu.objects.create(
                status=Spu.Status.ACTIVE,
                retail_price=PRICE,
                is_activity=False,
                merchant_category=Spu.MerchantCategory.HOME,
                description="[验收] 新上架成本口径，用完即删。",
                image_urls=[],
                specs=[],
            )
            SpuTranslation.objects.create(spu=spu, locale="zh-CN", title=TITLE, description="")
            sku = Sku.objects.create(
                spu=spu,
                specification={"规格": "验收"},
                specification_signature="acceptance-new-listing-20261204",
                variant_price=PRICE,
                status=Sku.Status.ACTIVE,
            )
            # 自营商家当前是封店态（dev 历史数据），仅为本次实测临时放开。
            Merchant.objects.filter(pk=self_op.pk).update(
                onboarding_status=Merchant.OnboardingStatus.ACTIVE, admission_approved=True
            )

            self_listed, self_skipped = list_spu_for_merchant(
                Merchant.objects.get(pk=self_op.pk), spu
            )
            other_listed, other_skipped = list_spu_for_merchant(other, spu)

            self_offer = Offer.objects.get(merchant_id=self_op.pk, sku=sku)
            other_offer = Offer.objects.get(merchant_id=other.pk, sku=sku)
            result["self_listed"] = len(self_listed)
            result["self_skipped"] = self_skipped
            result["other_listed"] = len(other_listed)
            result["other_skipped"] = other_skipped
            result["self_offer"] = {
                "price": str(self_offer.current_price),
                "cost_price": None if self_offer.cost_price is None else str(self_offer.cost_price),
            }
            result["other_offer"] = {
                "price": str(other_offer.current_price),
                "cost_price": None if other_offer.cost_price is None else str(other_offer.cost_price),
            }
            result["pass_self_cost_null"] = self_offer.cost_price is None
            result["pass_other_cost_formula"] = other_offer.cost_price == expected_other
            result["pass_price_iron_rule"] = (
                self_offer.current_price == PRICE and other_offer.current_price == PRICE
            )
            result["ok"] = (
                result["pass_self_cost_null"]
                and result["pass_other_cost_formula"]
                and result["pass_price_iron_rule"]
            )
            raise _RollbackTest()  # 无论结果如何，测试数据一律回滚
    except _RollbackTest:
        pass
    finally:
        Merchant.objects.filter(pk=self_op.pk).update(
            onboarding_status=snapshot["self_onboarding"],
            admission_approved=snapshot["self_admission"],
        )

    leftover = Spu.objects.filter(translations__title=TITLE).count()
    result["leftover_test_spu"] = leftover
    result["restored_self_merchant"] = {
        "onboarding_status": Merchant.objects.get(pk=self_op.pk).onboarding_status,
        "admission_approved": Merchant.objects.get(pk=self_op.pk).admission_approved,
    }
    with open(os.path.join(HERE, "verify_new_listing.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2, default=str)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    print(f"generated_at={timezone.now().isoformat()}")
    return 0 if result["ok"] and leftover == 0 else 1


class _RollbackTest(Exception):
    """内部哨兵：用事务回滚保证测试数据不落库。"""


if __name__ == "__main__":
    raise SystemExit(main())
