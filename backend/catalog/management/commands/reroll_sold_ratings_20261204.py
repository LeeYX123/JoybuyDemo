"""2026-12-04 优化批次 S5：已售 / 评分数量重生成（**只出 CSV 计划，默认不写库**）。

口径（``docs/26-2026-12-04-optimization-batch.md`` + 用户 2026-12-04 拍板）：

1. 只处理 **ACTIVE** SPU（``Spu.status == ACTIVE``）；
2. ``sale_amount`` 解析值 **< 500**（含空/无法解析）→ 目标 **500–10,000**，
   按类目热度分位给区间（冷类 500–1,500 / 中间 1,500–3,000 / 热类 3,000–10,000），
   区间内用 ``seed:spu_id`` 稳定派生（同 seed 同商品同结果）；
3. ``rating_count`` **< 100** → 目标 **100–1,000**，并强制
   ``≤ 目标已售 × 20%`` 且 ``≤ 目标已售``（冷类销量 500 时评分就是 100）；
4. **已 ≥ 500 的销量、已 ≥ 100 的评分数量一律不动**；
5. ``rating_average`` **保持现值不动**；为空时才给 3.9–4.9 的稳定值；
6. ``comment_count_display`` 与新的 ``rating_count`` 同步为 ``"<n>+"``；
7. 输出 ``plan.csv``（旧值/新值/动作/原因）+ ``stats.json``（受影响数、区间分布、
   违规数），默认 **DRY_RUN 不写库**；``--apply`` 已实现但**等用户抽查 CSV 后再执行**。

用法::

    cd backend
    python manage.py reroll_sold_ratings_20261204              # DRY_RUN → CSV/JSON
    python manage.py reroll_sold_ratings_20261204 --limit 50   # 先看 50 条
    # 用户抽查通过后才允许：
    python manage.py reroll_sold_ratings_20261204 --apply
"""

import csv
import json
import random
from collections import Counter
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from catalog.management.commands.reroll_sold_counts import parse_sold_amount

# --- 阈值（用户拍板，勿擅自调整） -------------------------------------------
SOLD_FLOOR = 500
SOLD_CEILING = 10_000
RATING_FLOOR = 100
RATING_CEILING = 1_000
#: 评分数量上限 = 已售 × 20%。
RATING_MAX_RATIO = Decimal("0.20")

#: 类目热度分位 → (销量下限, 销量上限, 档位名)。冷类 500–1,500、热类 3,000–10,000；
#: 中间档 1,500–3,000 补齐分位过渡，避免「冷直接跳热」。
HEAT_BANDS = (
    (0.75, (3_000, 10_000), "hot"),
    (0.40, (1_500, 3_000), "mid"),
    (0.00, (500, 1_500), "cold"),
)

DEFAULT_SEED = 20261204
DEFAULT_OUT_DIR = "var/sold_rating_reroll_20261204"

CSV_FIELDS = [
    "detail_id",
    "spu_id",
    "spu_public_id",
    "category",
    "heat_band",
    "old_sale_amount",
    "new_sale_amount",
    "old_sale_value",
    "new_sale_value",
    "old_rating_count",
    "new_rating_count",
    "old_rating_average",
    "new_rating_average",
    "old_comment_count_display",
    "new_comment_count_display",
    "action",
    "reason",
]


class Command(BaseCommand):
    help = "S5：已售 <500 / 评分数量 <100 重生成（默认 DRY_RUN 只出 CSV 计划，--apply 才写库）"

    def add_arguments(self, parser):
        parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="稳定派生种子（默认固定）")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="只导出 CSV + 统计，不写库（默认行为，显式写出便于脚本阅读）",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="真正写库（务必先让用户抽查 plan.csv；写库前会导出 backup_before.json）",
        )
        parser.add_argument("--limit", type=int, default=0, help="最多处理多少条（0 = 不限，抽查用）")
        parser.add_argument(
            "--out-dir",
            default=DEFAULT_OUT_DIR,
            help=f"输出目录（相对 backend/；默认 {DEFAULT_OUT_DIR}）",
        )

    # ------------------------------------------------------------------
    def handle(self, *args, **options):
        from catalog.models import Spu, SpuDetail

        seed = int(options["seed"])
        apply_changes = bool(options["apply"]) and not bool(options["dry_run"])
        limit = int(options["limit"] or 0)

        rows = list(
            SpuDetail.objects.filter(spu__status=Spu.Status.ACTIVE)
            .values(
                "id",
                "spu_id",
                "sale_amount",
                "rating_average",
                "rating_count",
                "comment_count_display",
                "spu__public_id",
                "spu__merchant_category",
            )
            .order_by("spu_id")
        )

        heat = self._category_heat(rows)
        plans = [self._plan_row(row, heat, seed) for row in rows]
        if limit:
            plans = plans[:limit]

        changes = [plan for plan in plans if plan["action"]]
        stats = self._stats(plans, changes, seed=seed, applied=apply_changes)
        stats["active_spus"] = Spu.objects.filter(status=Spu.Status.ACTIVE).count()
        stats["active_without_detail"] = max(0, stats["active_spus"] - len(rows))

        out_dir = self._out_dir(options["out_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        csv_path = out_dir / ("apply.csv" if apply_changes else "plan.csv")
        stats_path = out_dir / ("stats_apply.json" if apply_changes else "stats.json")
        self._write_csv(changes, csv_path)
        self._write_json(stats, stats_path)

        if apply_changes and changes:
            backup_path = out_dir / "backup_before.json"
            self._write_json(
                [
                    {
                        "detail_id": change["detail_id"],
                        "spu_id": change["spu_id"],
                        "old_sale_amount": change["old_sale_amount"],
                        "old_rating_count": change["old_rating_count"],
                        "old_rating_average": change["old_rating_average"],
                        "old_comment_count_display": change["old_comment_count_display"],
                    }
                    for change in changes
                ],
                backup_path,
            )
            self._apply(changes)
            stats["backup"] = str(backup_path)

        payload = {
            "mode": "APPLY" if apply_changes else "DRY_RUN",
            "csv": str(csv_path),
            "stats": str(stats_path),
            **{key: stats[key] for key in ("affected", "violations", "band_distribution")},
        }
        self.stdout.write(json.dumps(payload, ensure_ascii=False, default=str))

    # ------------------------------------------------------------------
    @staticmethod
    def _category_heat(rows) -> dict[str, float]:
        """类目热度（0–1）：该类目 ACTIVE 商品**已有**销量总和在全站类目里的分位。"""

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
    def _band_for(score: float):
        return next(
            (low, high, name)
            for floor, (low, high), name in HEAT_BANDS
            if score >= floor
        )

    def _plan_row(self, row, heat: dict[str, float], seed: int) -> dict:
        """单行计划：只改 <500 的销量 / <100 的评分数量；其余字段保持原值。"""

        category = (row["spu__merchant_category"] or "").strip()
        spu_id = row["spu_id"]
        old_sale_value = parse_sold_amount(row["sale_amount"])
        old_sold = old_sale_value or 0
        old_rating_count = int(row["rating_count"] or 0)

        action = []
        reason = []
        new_sale_value = None
        new_sale_amount = row["sale_amount"] or ""
        heat_band = ""

        if old_sale_value is None or old_sale_value < SOLD_FLOOR:
            low, high, heat_band = self._band_for(heat.get(category, 0.0))
            # 同 seed + 同 spu 稳定派生（与行顺序、limit 无关）。
            rng = random.Random(f"{seed}:sold:{spu_id}")
            new_sale_value = rng.randint(low, high)
            # 验收硬口径「评分数量 > 已售 = 0」：老评分 ≥100 按规则不动，那就把
            # 新销量抬到不低于老评分（CSV reason 会标 sold_bumped_for_rating）。
            if old_rating_count > new_sale_value:
                new_sale_value = min(SOLD_CEILING, old_rating_count)
                reason.append("sold_bumped_for_rating")
            new_sale_amount = f"{new_sale_value}+"
            action.append("sold")
            reason.append("sale_amount_unparsed" if old_sale_value is None else "sold_lt_500")

        final_sold = new_sale_value if new_sale_value is not None else old_sold

        new_rating_count = None
        new_comment_count_display = row["comment_count_display"] or ""
        if old_rating_count < RATING_FLOOR:
            cap = min(RATING_CEILING, int(Decimal(final_sold) * RATING_MAX_RATIO), final_sold)
            low = min(RATING_FLOOR, cap)
            rng = random.Random(f"{seed}:rating:{spu_id}")
            new_rating_count = rng.randint(low, cap)
            new_comment_count_display = f"{new_rating_count}+"
            action.append("rating")
            reason.append("rating_lt_100")
            if cap < RATING_FLOOR:
                reason.append("rating_capped_by_sold")

        old_rating_average = row["rating_average"]
        new_rating_average = old_rating_average
        if old_rating_average is None:
            # 用户口径：评分均值保持现值不动；只有空值才补一个稳定值 3.9–4.9。
            rng = random.Random(f"{seed}:average:{spu_id}")
            new_rating_average = Decimal(str(round(3.9 + rng.random(), 2)))
            action.append("average")
            reason.append("rating_average_filled")

        if not action:
            return {
                "detail_id": row["id"],
                "spu_id": spu_id,
                "spu_public_id": str(row["spu__public_id"] or ""),
                "category": category,
                "heat_band": heat_band,
                "old_sale_amount": row["sale_amount"] or "",
                "new_sale_amount": row["sale_amount"] or "",
                "old_sale_value": old_sale_value if old_sale_value is not None else "",
                "new_sale_value": old_sale_value if old_sale_value is not None else "",
                "old_rating_count": old_rating_count,
                "new_rating_count": old_rating_count,
                "old_rating_average": self._decimal_text(old_rating_average),
                "new_rating_average": self._decimal_text(new_rating_average),
                "old_comment_count_display": row["comment_count_display"] or "",
                "new_comment_count_display": new_comment_count_display,
                "action": "",
                "reason": "",
            }

        return {
            "detail_id": row["id"],
            "spu_id": spu_id,
            "spu_public_id": str(row["spu__public_id"] or ""),
            "category": category,
            "heat_band": heat_band,
            "old_sale_amount": row["sale_amount"] or "",
            "new_sale_amount": new_sale_amount,
            # 解析不出来的旧值留空（CSV 里一眼能看出是空/脏数据）。
            "old_sale_value": old_sale_value if old_sale_value is not None else "",
            "new_sale_value": final_sold,
            "old_rating_count": old_rating_count,
            "new_rating_count": new_rating_count if new_rating_count is not None else old_rating_count,
            "old_rating_average": self._decimal_text(old_rating_average),
            "new_rating_average": self._decimal_text(new_rating_average),
            "old_comment_count_display": row["comment_count_display"] or "",
            "new_comment_count_display": new_comment_count_display,
            "action": "+".join(action),
            "reason": ";".join(reason),
        }

    @staticmethod
    def _decimal_text(value):
        return "" if value is None else str(value)

    # ------------------------------------------------------------------
    def _stats(self, plans, changes, *, seed: int, applied: bool) -> dict:
        sold_changed = [c for c in changes if "sold" in c["action"]]
        rating_changed = [c for c in changes if "rating" in c["action"]]
        average_changed = [c for c in changes if "average" in c["action"]]

        band_distribution = Counter(c["heat_band"] for c in sold_changed)
        sold_distribution = Counter()
        for change in sold_changed:
            value = change["new_sale_value"]
            if value < 1_500:
                sold_distribution["500-1499"] += 1
            elif value < 3_000:
                sold_distribution["1500-2999"] += 1
            else:
                sold_distribution["3000-10000"] += 1
        rating_distribution = Counter()
        for change in rating_changed:
            value = change["new_rating_count"]
            if value < 300:
                rating_distribution["100-299"] += 1
            elif value < 600:
                rating_distribution["300-599"] += 1
            else:
                rating_distribution["600-1000"] += 1

        # 违规只看**本次规则约束的字段**：
        #   - 所有受影响行：评分数量 ≤ 新已售（用户验收硬口径，必须 0）；
        #   - 重跑过已售的行：500–10,000 区间内；
        #   - 重跑过评分数量的行：100–1,000、≤ 已售 × 20%。
        # 老评分 ≥100（按规则不动）可能天然超过已售的 20%，不算本批违规，另行统计。
        violations = {
            "rating_gt_sold": 0,
            "rating_gt_20pct_sold": 0,
            "sold_out_of_range": 0,
            "rating_below_floor": 0,
            "rating_above_ceiling": 0,
        }
        for change in changes:
            sold = change["new_sale_value"]
            rating = change["new_rating_count"]
            if rating > sold:
                violations["rating_gt_sold"] += 1
            if "sold" in change["action"] and not (SOLD_FLOOR <= sold <= SOLD_CEILING):
                violations["sold_out_of_range"] += 1
            if "rating" in change["action"]:
                if Decimal(rating) > Decimal(sold) * RATING_MAX_RATIO:
                    violations["rating_gt_20pct_sold"] += 1
                if rating < RATING_FLOOR:
                    violations["rating_below_floor"] += 1
                if rating > RATING_CEILING:
                    violations["rating_above_ceiling"] += 1

        # 存量数据里「评分数量 > 已售」的行（评分 ≥100 按规则**不动**，只做信息展示，
        # 不计入本次计划的 violations）。同理统计「> 已售 × 20%」的存量行。
        pre_existing = 0
        pre_existing_over_ratio = 0
        for plan in plans:
            if "rating" in plan["action"] or plan["new_sale_value"] == "":
                continue
            sold = int(plan["new_sale_value"])
            rating = plan["old_rating_count"]
            if rating > sold:
                pre_existing += 1
            if Decimal(rating) > Decimal(sold) * RATING_MAX_RATIO:
                pre_existing_over_ratio += 1
        untouched_sold = sum(
            1
            for plan in plans
            if plan["old_sale_value"] not in ("", None) and plan["old_sale_value"] >= SOLD_FLOOR
        )
        untouched_rating = sum(1 for plan in plans if plan["old_rating_count"] >= RATING_FLOOR)

        return {
            "generated_at": timezone.now().isoformat(),
            "mode": "APPLY" if applied else "DRY_RUN",
            "seed": seed,
            "thresholds": {
                "sold_floor": SOLD_FLOOR,
                "sold_ceiling": SOLD_CEILING,
                "rating_floor": RATING_FLOOR,
                "rating_ceiling": RATING_CEILING,
                "rating_max_ratio": str(RATING_MAX_RATIO),
            },
            "rows_scanned": len(plans),
            "affected": {
                "sold": len(sold_changed),
                "rating": len(rating_changed),
                "rating_average": len(average_changed),
                "any": len(changes),
            },
            "untouched": {
                "sold_ge_500": untouched_sold,
                "rating_ge_100": untouched_rating,
            },
            "band_distribution": dict(band_distribution),
            "new_sold_distribution": dict(sold_distribution),
            "new_rating_distribution": dict(rating_distribution),
            "violations": violations,
            "pre_existing_untouched": {
                "rating_gt_sold": pre_existing,
                "rating_gt_20pct_sold": pre_existing_over_ratio,
            },
        }

    # ------------------------------------------------------------------
    def _out_dir(self, value: str) -> Path:
        path = Path(value)
        if not path.is_absolute():
            path = Path(settings.BASE_DIR) / path
        return path

    @staticmethod
    def _write_csv(changes, path: Path) -> None:
        # utf-8-sig：Excel 直接双击打开中文不乱码（与旧命令一致）。
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
            writer.writeheader()
            writer.writerows(changes)

    @staticmethod
    def _write_json(payload, path: Path) -> None:
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )

    # ------------------------------------------------------------------
    @staticmethod
    def _apply(changes) -> None:
        """写库：SpuDetail（展示源）+ ProductSearchDocument（列表卡片评分快照）。

        **本次任务不执行**（等用户抽查 plan.csv）；逻辑与旧命令
        ``reroll_sold_counts._apply`` 一致。
        """

        from catalog.models import ProductSearchDocument, SpuDetail

        now = timezone.now()
        details = list(SpuDetail.objects.filter(id__in=[c["detail_id"] for c in changes]))
        by_id = {detail.id: detail for detail in details}
        for change in changes:
            detail = by_id.get(change["detail_id"])
            if detail is None:  # pragma: no cover - 并发删除
                continue
            detail.sale_amount = change["new_sale_amount"]
            detail.rating_count = change["new_rating_count"]
            detail.comment_count_display = change["new_comment_count_display"]
            if change["new_rating_average"] != "":
                detail.rating_average = Decimal(change["new_rating_average"])
            detail.source_observed_at = now
        with transaction.atomic():
            SpuDetail.objects.bulk_update(
                details,
                [
                    "sale_amount",
                    "rating_count",
                    "comment_count_display",
                    "rating_average",
                    "source_observed_at",
                ],
                batch_size=200,
            )
            spu_to_change = {c["spu_id"]: c for c in changes}
            documents = ProductSearchDocument.objects.filter(spu_id__in=list(spu_to_change))
            for document in documents:
                change = spu_to_change[document.spu_id]
                if change["new_rating_count"] != change["old_rating_count"]:
                    document.rating_count = change["new_rating_count"]
                if change["new_rating_average"] != "":
                    document.rating_average = Decimal(change["new_rating_average"])
                document.save(update_fields=["rating_average", "rating_count", "updated_at"])
