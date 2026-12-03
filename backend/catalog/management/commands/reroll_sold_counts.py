"""C-17 数据治理：全平台「已售数量个位数」重跑（→ 100+ 起）。

口径（文档 07 §6.5.2 C-17）：

1. **处理** ``sale_amount`` 为空/无法解析、或解析后 < 10 的商品（≥10 的一律不动，
   避免二次污染）；``--skip-empty`` 可恢复旧行为（跳过空值）；
2. 按**类目热度分档**随机，取整到营销档位 100 / 200 / 500 / 1k / 2k / 5k / 12k，
   展示串沿用源站格式（``100+`` / ``1k+`` / ``12k+``）；
3. 评分同批重跑：评价数与销量档位匹配（不会出现「12K 销量、0 条评价」）；
4. **幂等 + 可回溯**：先把「原值 → 新值」导出 CSV 到 ``var/``，再写库；
   已处理过的（写入后必然 ≥ 100）在下次执行时天然跳过；
5. ``--seed`` 固定（DC-15 拍板）：同 seed 同结果，可按商品复现。

用法::

    # 只看影响面（不写库，导出 CSV）
    python manage.py reroll_sold_counts --dry-run

    # 确认后真正写库（先备份 CSV）
    python manage.py reroll_sold_counts --apply

    # 复现/换一组随机数
    python manage.py reroll_sold_counts --dry-run --seed 20261202
"""

import csv
import random
import re
from collections import Counter
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

# 营销档位（数值 → 展示串）；展示串与源站一致（小写 k）。
TIER_VALUES = (100, 200, 500, 1000, 2000, 5000, 12000)
TIER_LABELS = {
    100: "100+",
    200: "200+",
    500: "500+",
    1000: "1k+",
    2000: "2k+",
    5000: "5k+",
    12000: "12k+",
}
# 类目热度 → 可选档位（热类目给高档，冷类目给低档）。
HEAT_TIERS = (
    (0.80, (2000, 5000, 12000)),
    (0.60, (1000, 2000, 5000)),
    (0.40, (500, 1000, 2000)),
    (0.20, (200, 500, 1000)),
    (0.00, (100, 200, 500)),
)
DEFAULT_SEED = 20261202
THRESHOLD = 10

_SOLD_PATTERN = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([kKmM]?)\s*\+?\s*$")


def parse_sold_amount(raw) -> int | None:
    """把源站展示串解析成数字：``"7"``→7、``"1.4k+"``→1400、``""``→None。"""

    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    match = _SOLD_PATTERN.match(text)
    if not match:
        return None
    number = Decimal(match.group(1))
    suffix = match.group(2).lower()
    multiplier = {"": 1, "k": 1000, "m": 1_000_000}[suffix]
    return int(number * multiplier)


def sold_label(value: int) -> str:
    return TIER_LABELS.get(value, f"{value}+")


class Command(BaseCommand):
    help = "C-17：把已售个位数（<10）的商品重跑成 100+ 量级（默认只演练，--apply 才写库）"

    def add_arguments(self, parser):
        parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="随机种子（默认固定）")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="只导出 CSV + 统计，不写库（默认行为，显式写出便于脚本阅读）",
        )
        parser.add_argument("--apply", action="store_true", help="真正写库（写库前必定先导出 CSV）")
        parser.add_argument("--limit", type=int, default=0, help="最多处理多少条（0 = 不限）")
        parser.add_argument(
            "--skip-empty",
            action="store_true",
            help="跳过 sale_amount 为空/无法解析的商品（默认会把它们也补上，2026-12-03 用户口径）",
        )
        parser.add_argument(
            "--csv", default="", help="CSV 输出路径（默认 var/c17_sold_reroll_*.csv）"
        )

    # ------------------------------------------------------------------
    def handle(self, *args, **options):
        from catalog.models import ProductSearchDocument, SpuDetail

        seed = int(options["seed"])
        apply_changes = bool(options["apply"]) and not bool(options["dry_run"])
        limit = int(options["limit"] or 0)

        rows = list(
            SpuDetail.objects.values(
                "id",
                "spu_id",
                "sale_amount",
                "rating_average",
                "rating_count",
                "comment_count_display",
                "spu__public_id",
                "spu__merchant_category",
            ).order_by("spu_id")
        )

        heat = self._category_heat(rows)
        candidates = []
        already_ok = 0
        empty = 0
        skip_empty = bool(options.get("skip_empty"))
        for row in rows:
            parsed = parse_sold_amount(row["sale_amount"])
            if parsed is None:
                # 2026-12-03（用户口径）：销量为空的商品也要补销量（原来直接跳过，
                # 于是前端只能靠 public_id 哈希编一个 10k~30k 的假数）。
                empty += 1
                if skip_empty:
                    continue
                candidates.append(row)
                continue
            if parsed >= THRESHOLD:
                already_ok += 1
                continue
            candidates.append(row)
        if limit:
            candidates = candidates[:limit]

        changes = [self._plan_change(row, heat, seed) for row in candidates]

        csv_path = self._write_csv(changes, seed, options["csv"] or "")
        stats = self._stats(changes, total=len(rows), already_ok=already_ok, empty=empty)

        if apply_changes and changes:
            self._apply(changes, SpuDetail=SpuDetail, ProductSearchDocument=ProductSearchDocument)

        payload = {
            "seed": seed,
            "applied": apply_changes,
            "csv": str(csv_path),
            **stats,
            "tier_distribution": dict(stats["tier_distribution"]),
        }
        import json

        self.stdout.write(json.dumps(payload, ensure_ascii=False, default=str))

    # ------------------------------------------------------------------
    @staticmethod
    def _category_heat(rows) -> dict[str, float]:
        """类目热度（0–1）：该类目**已有**销量总和在全站类目里的分位。"""

        totals: dict[str, int] = {}
        for row in rows:
            parsed = parse_sold_amount(row["sale_amount"])
            if parsed is None:
                continue
            key = (row["spu__merchant_category"] or "").strip()
            totals[key] = totals.get(key, 0) + parsed
        if not totals:
            return {}
        ordered = sorted(totals.items(), key=lambda item: (item[1], item[0]))
        count = len(ordered)
        return {
            key: (index / (count - 1) if count > 1 else 1.0)
            for index, (key, _value) in enumerate(ordered)
        }

    @staticmethod
    def _plan_change(row, heat: dict[str, float], seed: int) -> dict:
        """单个商品的新值：**按商品 id 派生 rng** ⇒ 同 seed 同商品同结果（与顺序无关）。"""

        category = (row["spu__merchant_category"] or "").strip()
        score = heat.get(category, 0.0)
        pool = next(tiers for floor, tiers in HEAT_TIERS if score >= floor)
        rng = random.Random(f"{seed}:{row['spu_id']}")
        tier = rng.choice(pool)
        # 评价数：与销量档位成比例（2%–10%），至少 5 条，避免「12K 销量 0 评价」。
        review_ratio = 0.02 + rng.random() * 0.08
        rating_count = max(5, int(tier * review_ratio))
        rating_average = Decimal(str(round(3.9 + rng.random() * 1.0, 2)))
        return {
            "detail_id": row["id"],
            "spu_id": row["spu_id"],
            "spu_public_id": str(row["spu__public_id"] or ""),
            "category": category,
            "old_sale_amount": row["sale_amount"] or "",
            "new_sale_amount": sold_label(tier),
            "tier": tier,
            "old_rating_average": str(row["rating_average"]) if row["rating_average"] else "",
            "new_rating_average": str(rating_average),
            "old_rating_count": int(row["rating_count"] or 0),
            "new_rating_count": rating_count,
            "old_comment_count_display": row["comment_count_display"] or "",
            "new_comment_count_display": f"{rating_count}+",
        }

    def _write_csv(self, changes, seed: int, explicit_path: str) -> Path:
        if explicit_path:
            path = Path(explicit_path)
            if not path.is_absolute():
                path = Path(settings.REPOSITORY_ROOT) / path
        else:
            stamp = timezone.localtime().strftime("%Y%m%d-%H%M%S")
            path = (
                Path(settings.REPOSITORY_ROOT) / "var" / f"c17_sold_reroll_seed{seed}_{stamp}.csv"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        fieldnames = [
            "detail_id",
            "spu_id",
            "spu_public_id",
            "category",
            "old_sale_amount",
            "new_sale_amount",
            "tier",
            "old_rating_average",
            "new_rating_average",
            "old_rating_count",
            "new_rating_count",
            "old_comment_count_display",
            "new_comment_count_display",
        ]
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(changes)
        return path

    @staticmethod
    def _stats(changes, *, total: int, already_ok: int, empty: int) -> dict:
        distribution = Counter(change["new_sale_amount"] for change in changes)
        return {
            "total_detail_rows": total,
            "affected": len(changes),
            "already_ge_10": already_ok,
            "non_numeric_or_empty": empty,
            "tier_distribution": distribution,
        }

    @staticmethod
    def _apply(changes, *, SpuDetail, ProductSearchDocument) -> None:
        """写库：SpuDetail（展示源）+ ProductSearchDocument（列表卡片快照）。"""

        from django.utils import timezone as tz

        now = tz.now()
        details = list(SpuDetail.objects.filter(id__in=[c["detail_id"] for c in changes]))
        by_id = {detail.id: detail for detail in details}
        for change in changes:
            detail = by_id.get(change["detail_id"])
            if detail is None:  # pragma: no cover - 并发删除
                continue
            detail.sale_amount = change["new_sale_amount"]
            detail.rating_average = Decimal(change["new_rating_average"])
            detail.rating_count = change["new_rating_count"]
            detail.comment_count_display = change["new_comment_count_display"]
            detail.source_observed_at = now
        with transaction.atomic():
            SpuDetail.objects.bulk_update(
                details,
                [
                    "sale_amount",
                    "rating_average",
                    "rating_count",
                    "comment_count_display",
                    "source_observed_at",
                ],
                batch_size=200,
            )
            # 列表/搜索卡片的评分读 ProductSearchDocument；同步刷新避免卡片与 PDP 打架。
            spu_to_change = {c["spu_id"]: c for c in changes}
            for document in ProductSearchDocument.objects.filter(
                spu_id__in=list(spu_to_change)
            ).select_related("spu"):
                change = spu_to_change[document.spu_id]
                document.rating_average = Decimal(change["new_rating_average"])
                document.rating_count = change["new_rating_count"]
                document.save(update_fields=["rating_average", "rating_count", "updated_at"])
