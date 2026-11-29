"""S12 类目巡检：找出「未分类」商品与可疑错配，纳入日常巡检。

规则（文档 04 · S12 第 5 条）：商品归属唯一来源是 ``Spu.merchant_category``
（平台类目树根节点）。本命令只读，报告三类问题：

1. **未分类**：``merchant_category`` 为空的在售 SPU（上架中心不可见，管理端可见）；
2. **疑似错配**：``merchant_category`` 与「本地类目根域」不一致的 SPU（抽样列出）；
3. **规模**：在售 SPU 总数 / 未分类数 / 错配数，方便看趋势。

用法：
    python manage.py shop_category_audit            # 汇总 + 前 20 条样例
    python manage.py shop_category_audit --limit 200 --csv var/audit.csv
"""

from __future__ import annotations

import csv
from pathlib import Path

from django.core.management.base import BaseCommand
from django.db.models import Q

from catalog.models import Spu
from catalog.product_services import merchant_category_from_local


class Command(BaseCommand):
    help = "类目巡检：未分类商品数 + 与本地类目不一致的抽样（只读）。"

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=20, help="每类最多列出多少条")
        parser.add_argument("--csv", default="", help="把明细写到 CSV")

    def handle(self, *args, **options):
        limit = max(1, options["limit"])
        active = Spu.objects.filter(status=Spu.Status.ACTIVE)
        total = active.count()
        uncategorized = active.filter(
            Q(merchant_category__isnull=True) | Q(merchant_category="")
        ).only("public_id", "merchant_category", "local_category_id")
        uncategorized_count = uncategorized.count()
        self.stdout.write(f"在售 SPU：{total}　未分类：{uncategorized_count}")

        mismatched = []
        for spu in (
            active.exclude(merchant_category__isnull=True)
            .exclude(merchant_category="")
            .select_related("local_category")
            .only("public_id", "merchant_category", "local_category__path", "local_category__name")
        ):
            expected = merchant_category_from_local(spu.local_category)
            if expected and expected != spu.merchant_category:
                mismatched.append((spu, expected))
                if len(mismatched) >= limit:
                    break
        self.stdout.write(f"疑似错配（前 {limit} 条为上限）：{len(mismatched)}")

        rows = []
        for spu in uncategorized[:limit]:
            rows.append(["未分类", str(spu.public_id), spu.merchant_category or "", ""])
        for spu, expected in mismatched:
            rows.append(
                [
                    "错配",
                    str(spu.public_id),
                    f"{spu.merchant_category} → {expected}",
                    getattr(spu.local_category, "path", "") or "",
                ]
            )
        for kind, public_id, detail, path in rows:
            self.stdout.write(f"  [{kind}] {public_id} {detail} {path}")

        if options["csv"] and rows:
            path = Path(options["csv"])
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["问题", "商品ID", "类目", "本地类目路径"])
                writer.writerows(rows)
            self.stdout.write(self.style.SUCCESS(f"明细已写入 {path}"))
