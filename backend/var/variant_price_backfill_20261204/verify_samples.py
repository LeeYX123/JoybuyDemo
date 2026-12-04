"""抽样人工核对（2026-12-04，**只读**）。

对 5 个目标 SPU 逐 SKU 打印三种价格及其数据库来源字段/原始值，并列出
``plan_sku_level.csv`` 中差额百分比最大的 5 条，供人工核对清单是否可信。

用法（backend/ 目录下）：
    ../.venv/Scripts/python.exe -I var/variant_price_backfill_20261204/verify_samples.py
"""

import csv
import io
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from catalog.models import Sku, SkuSourceIdentity, Spu  # noqa: E402
from crawler_control.models import StagingProduct  # noqa: E402
from offers.models import Offer, OfferSourceIdentity, PriceSnapshot  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(HERE, "plan_sku_level.csv")

SAMPLES = [
    ("88834190-5661-43b3-9f28-96060c16ef59", "电视：Sony BRAVIA 3（源站五档价）"),
    ("16e69945-f38f-44b5-a29e-e7153b7b10c3", "电视：TCL 75V6D（型号×尺寸）"),
    ("bfd125cc-0e67-4420-9ee3-def20f2ac6b3", "电视：Samsung QN80F Mini-LED"),
    ("27a02484-8175-4172-a1cf-5310f071b549", "音视频：BOSE QuietComfort"),
    ("25f2a8f0-f835-465a-8eae-bfd5d83b62dd", "时尚鞋靴：Winter House Slippers（73 规格）"),
]


def spec_text(spec):
    return "; ".join(f"{k}: {v}" for k, v in (spec or {}).items() if v not in (None, ""))


def main():
    for public_id, label in SAMPLES:
        spu = Spu.objects.filter(public_id=public_id).first()
        print("=" * 100)
        print(f"## {label}")
        if not spu:
            print("SPU 不存在")
            continue
        zh = spu.translations.filter(locale="zh-CN").values_list("title", flat=True).first()
        en = spu.translations.filter(locale="en-GB").values_list("title", flat=True).first()
        print(f"spu_public_id = {spu.public_id}")
        print(f"title_zh      = {zh or '(缺)'}")
        print(f"title_en      = {en or '(缺)'}")
        print(
            "SPU 字段      = retail_price={} / local_category={} / merchant_category={} / status={}".format(
                spu.retail_price,
                spu.local_category.display_name("zh") if spu.local_category else None,
                spu.merchant_category or "(空)",
                spu.status,
            )
        )
        for sku in spu.skus.filter(status="ACTIVE").order_by("id"):
            print("-" * 100)
            print(f"SKU {sku.public_id}  spec={spec_text(sku.specification)}")
            for offer in sku.offers.filter(status="ACTIVE", market__code="GB").select_related("merchant"):
                src = OfferSourceIdentity.objects.filter(
                    offer=offer, source_system="joybuy_uk"
                ).values_list("source_id", flat=True).first()
                snaps = list(
                    offer.price_snapshots.order_by("observed_at").values_list(
                        "current_price", "observed_at"
                    )[:3]
                )
                print(
                    f"   Offer merchant_id={offer.merchant_id} status={offer.status} "
                    f"current_price={offer.current_price} source_id={src}"
                )
                print(f"      PriceSnapshot(最早3条)={snaps}")
            sku_src = SkuSourceIdentity.objects.filter(
                sku=sku, source_system="joybuy_uk"
            ).values_list("source_id", flat=True).first()
            spu_src = (
                spu.source_identities.filter(source_system="joybuy_uk")
                .values_list("source_id", flat=True)
                .first()
            )
            staging = StagingProduct.objects.filter(source_id=spu_src).order_by("-id").first()
            if staging:
                for variant in (staging.payload or {}).get("variants") or []:
                    if str(variant.get("source_sku_id")) == str(sku_src):
                        print(
                            f"      StagingProduct.variants[{sku_src}].price={variant.get('price')} "
                            f"price_source={variant.get('price_source')}"
                        )
                        break

    print("=" * 100)
    print("## 差额百分比最大的 5 条（plan_sku_level.csv）")
    with io.open(CSV_PATH, encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))

    def abs_pct(row):
        try:
            return abs(float(row["差额百分比"]))
        except (TypeError, ValueError):
            return -1.0

    for row in sorted(rows, key=abs_pct, reverse=True)[:5]:
        print(
            f"{row['spu_public_id']} | {row['spu_title_en'][:55]} | {row['spec_values'][:45]} | "
            f"零售 {row['当前展示价']} | 规格报价 {row['当前规格报价']} | 快照 {row['快照变体价']} | "
            f"差额 {row['差额']} ({row['差额百分比']}%) | {row['建议动作']}"
        )
        print(f"    备注：{row['备注']}")


if __name__ == "__main__":
    main()
