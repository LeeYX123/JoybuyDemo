"""把商品池 SPU 映射到商家端 12 个固定品类（WP-42，文档 M03 §3）。

映射口径（2026-11-29 起唯一）：``local_category`` 的**根域**经
``catalog.models.LOCAL_PARENT_MERCHANT_CATEGORY`` 显式映射（单点定义见
``catalog.product_services.merchant_category_from_local``）；根域不在表内 = 未分类。
历史的关键词匹配会把 "tablets"（平板/药片）、"care" 等误判，已删除，不再作为
第二来源。

幂等：``--all`` 重算全部；默认只处理 ``merchant_category`` 为空的 SPU。
"""

import json

from django.core.management.base import BaseCommand

from catalog.models import LocalCategory, Spu
from catalog.product_services import merchant_category_from_local


class Command(BaseCommand):
    help = "按 local_category 根域的显式映射把 SPU 归到商家端 12 固定品类（幂等）"

    def add_arguments(self, parser):
        parser.add_argument("--all", action="store_true", help="重算全部 SPU（默认只补空的）")
        parser.add_argument("--dry-run", action="store_true", help="只统计不落库")

    def handle(self, *args, **options):
        recalc_all = options["all"]
        spus = Spu.objects.select_related("local_category", "local_category__parent")
        if not recalc_all:
            spus = spus.filter(merchant_category="")
        category_cache = {
            category.pk: merchant_category_from_local(category)
            for category in LocalCategory.objects.select_related("parent")
        }
        counts = {}
        unmatched = 0
        updated = 0
        for spu in spus:
            code = category_cache.get(spu.local_category_id, "") if spu.local_category_id else ""
            if not code:
                unmatched += 1
                counts["未分类"] = counts.get("未分类", 0) + 1
                # 根域没有映射（如 world-foods）时**不清空**人工/历史值：
                # 没有依据就别动，交给人工清单。
                continue
            counts[code] = counts.get(code, 0) + 1
            if spu.merchant_category != code:
                if not options["dry_run"]:
                    Spu.objects.filter(pk=spu.pk).update(merchant_category=code)
                updated += 1
        self.stdout.write(
            json.dumps(
                {
                    "scanned": sum(counts.values()),
                    "updated": updated,
                    "unmatched": unmatched,
                    "by_category": counts,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
