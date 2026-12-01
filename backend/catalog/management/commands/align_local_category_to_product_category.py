"""把 ``Spu.local_category`` 对齐到源站商品类目（product_category）的映射。

2026-12-01（用户实测问题 3）：``/s?category=games-accessories`` 品类页混入
家居生活 / 计算机与配件 / 户外运动等其它一级品类的商品。

根因取证（manage.py shell，2026-12-01）：

* 搜索/品类接口（``catalog.search_services.search_documents``）本身按
  ``ProductSearchDocument.local_category`` + 子类目树过滤，查询逻辑没有问题；
* 但有大量 SPU 的 ``local_category``（来自爬虫任务所选**菜单节点**的
  CategoryMapping）与它的 ``product_category``（源站**商品后台类目**）落在
  不同的根域：仅游戏（games-accessories）子树下就有 380 个非 Gaming 商品类目
  的 SPU（家具 216、Computing 96、Electronics 55……）。真站菜单节点列表页
  常混入楼层/推荐位商品，任务节点口径在**建档时**就挂错了类目，而重导分支
  「已有类目不覆盖」让错误永久粘住——这就是「一直杜绝不了」的原因。

修法：以源站商品类目为权威口径（与 docs/05「商品类目以源站为准」一致，且
``ProductCategory.local_category`` 来自 2026-11-23 人工校准的映射计划），
把「根域不一致」的 SPU 的 ``local_category`` 重指到 ``product_category.local_category``：

* 只修**根域冲突**（local 与 product_category 映射的一级不同）：一级内二级
  的差异（可能是人工精修）一律不动；
* ``is_activity`` 商品、无 ``product_category`` / 映射未回填（34 条待确认
  清单里的行）的 SPU 跳过，写入 ``review_needed.csv``；
* ``--apply`` 前先导出备份 JSON（public_id / before / after），可按备份回滚；
* 写库后对受影响 SPU 的全部搜索文档执行 ``rebuild_search_document``，品类页
  立即生效（无需重建全量索引）；
* 幂等：重跑时已对齐的 SPU 计入 ``unchanged``。
"""

import csv
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from catalog.models import LocalCategory, ProductSearchDocument, Spu
from catalog.search_services import rebuild_search_document

DEFAULT_OUTPUT_DIR = "var/local_category_align_20261201"
BATCH_SIZE = 200


def _root(category: LocalCategory) -> LocalCategory:
    node = category
    seen = set()
    while node.parent_id is not None and node.pk not in seen:
        seen.add(node.pk)
        node = node.parent
    return node


class Command(BaseCommand):
    help = (
        "Re-point Spu.local_category at product_category.local_category when the "
        "two disagree on the root category (DRY RUN by default, --apply to write)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="写库并重建受影响 SPU 的搜索文档（缺省 DRY RUN：只打印计划）。",
        )
        parser.add_argument(
            "--output-dir",
            default=DEFAULT_OUTPUT_DIR,
            help=f"备份/清单输出目录（相对仓库根，默认 {DEFAULT_OUTPUT_DIR}）。",
        )

    def handle(self, *args, **options):
        apply = options["apply"]
        output_dir = Path(options["output_dir"])
        if not output_dir.is_absolute():
            output_dir = Path(settings.REPOSITORY_ROOT) / output_dir

        spus = (
            Spu.objects.filter(
                is_activity=False,
                local_category__isnull=False,
                product_category__local_category__isnull=False,
            )
            .exclude(local_category=F("product_category__local_category"))
            .select_related("local_category__parent", "product_category__local_category__parent")
        )

        to_align = []
        unchanged = 0
        for spu in spus:
            current = spu.local_category
            target = spu.product_category.local_category
            if _root(current).pk == _root(target).pk:
                # 同一根域的二级差异（人工精修/映射粒度）不动。
                unchanged += 1
                continue
            to_align.append((spu, current, target))

        backup = [
            {
                "spu_public_id": str(spu.public_id),
                "spu_id": spu.pk,
                "local_category_before": current.slug,
                "local_category_after": target.slug,
            }
            for spu, current, target in to_align
        ]

        # 映射未回填/无商品类目的 SPU：出待人工确认清单（不写库）。
        review = Spu.objects.filter(
            is_activity=False,
            local_category__isnull=False,
            product_category__isnull=False,
            product_category__local_category__isnull=True,
        )
        review_count = review.count()

        self.stdout.write(
            f"scanned={len(to_align) + unchanged + review_count} "
            f"to_align={len(to_align)} same_root={unchanged} review_unmapped={review_count}"
        )
        from collections import Counter

        before_roots = Counter(
            _root(current).slug for _spu, current, _target in to_align
        )
        for slug, count in before_roots.most_common(10):
            self.stdout.write(f"  before-root {slug}: {count}")
        for spu, current, target in to_align[:10]:
            self.stdout.write(f"  {spu.public_id} {current.slug} -> {target.slug}")
        if len(to_align) > 10:
            self.stdout.write(f"  ... 其余 {len(to_align) - 10} 条省略")

        output_dir.mkdir(parents=True, exist_ok=True)
        self._write_review_csv(output_dir / "review_needed.csv")

        if not apply:
            self.stdout.write(
                self.style.WARNING(
                    f"DRY RUN：未写库。将重指 {len(to_align)} 个 SPU 的 local_category；"
                    "写入请加 --apply（会先导出备份 JSON）。"
                )
            )
            return

        backup_path = output_dir / "backup_local_category.json"
        backup_path.write_text(
            json.dumps(
                {
                    "created_at": timezone.now().isoformat(),
                    "rows": backup,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        self.stdout.write(f"backup_local_category.json: {len(backup)} 行 -> {backup_path}")

        aligned_ids = []
        now = timezone.now()
        with transaction.atomic():
            for spu, _current, target in to_align:
                spu.local_category = target
                spu.updated_at = now
            Spu.objects.bulk_update(
                [spu for spu, _current, _target in to_align],
                ["local_category", "updated_at"],
                batch_size=BATCH_SIZE,
            )
            aligned_ids = [spu.pk for spu, _current, _target in to_align]

        # 重建受影响 SPU 的搜索文档：文档快照的 local_category 必须同步，
        # 否则品类页（search_documents 按文档过滤）继续显示旧类目。
        # 只重建已存在文档的 (spu, market) 组合——没有文档的市场（无 ACTIVE
        # offer）不会因本次重指产生文档。
        docs = list(
            ProductSearchDocument.objects.filter(spu_id__in=aligned_ids).select_related(
                "market", "spu"
            )
        )
        spus_by_id = {spu.pk: spu for spu in Spu.objects.filter(pk__in=aligned_ids)}
        for doc in docs:
            rebuild_search_document(spus_by_id[doc.spu_id], market=doc.market)
        self.stdout.write(f"search documents rebuilt: {len(docs)}")
        self.stdout.write(
            self.style.SUCCESS(f"aligned={len(to_align)} unchanged(same_root)={unchanged}")
        )

    def _write_review_csv(self, path: Path):
        """映射未回填的 SPU 清单（源站类目链 + 当前 local slug），便于人工补映射。"""

        from catalog.models import ProductCategory

        rows = (
            Spu.objects.filter(
                is_activity=False,
                local_category__isnull=False,
                product_category__local_category__isnull=True,
            )
            .select_related("local_category", "product_category__parent")
            .order_by("pk")
        )
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                ["spu_public_id", "product_category_path", "current_local_slug"]
            )
            for spu in rows:
                chain = []
                node = spu.product_category
                while node is not None:
                    chain.append(node.name)
                    node = node.parent
                writer.writerow(
                    [str(spu.public_id), " > ".join(reversed(chain)), spu.local_category.slug]
                )
        self.stdout.write(f"review_needed.csv: {rows.count()} 行 -> {path}")
