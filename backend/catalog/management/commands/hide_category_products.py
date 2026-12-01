"""下架指定（隐藏）本地类目子树下的全部在售商品（2026-12-01 品类治理）。

口径（沿用商品池「平台下架」，不另造状态）：

- Offer：``status`` ACTIVE → ``INACTIVE``，``removed_by_platform=True``、
  ``removed_at=now``（与 ``AdminProductPoolActionsView`` unpublish 级联一致）；
- Spu：``status`` ACTIVE → ``INACTIVE``（与商品池「上架/下架」同字段）；
- ``Sku.status`` 不动：恒为 ACTIVE、不表达下架（见 views_catalog 注释）；
- ``ProductSearchDocument``：删除（与 ``refresh_spu_search_documents`` 的
  「无 ACTIVE Offer」分支同效果，批量一次删完）；
- ``LocalCategory.status`` → ``HIDDEN``：购物端类目树 / ``/s?category=<slug>``
  / 推荐位都按 ``status=ACTIVE`` 过滤，管理端接口不过滤（便于将来恢复）。

幂等：重复执行时上述各集合都为空，统计归零、不写任何行。

用法：

- 预演（默认）：``python manage.py hide_category_products``
- 写库：``python manage.py hide_category_products --apply``
- 恢复预演：``python manage.py hide_category_products --restore``
- 恢复写库：``python manage.py hide_category_products --restore --apply``

恢复口径与商品池「恢复」一致：只复活 ``removed_by_platform=True`` 且商家
接单中的 Offer（价格快照原样保留，缺失才用零售价回填，见
``merchant_ops.views_catalog._restored_offer_values``），把有复活报价的
Spu 置回 ACTIVE，并按 ``refresh_spu_search_documents`` 重建搜索文档。
商家自己下架（``removed_by_platform=False``）的报价不复活。
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from catalog.models import LocalCategory, ProductSearchDocument, Sku, Spu
from catalog.services import local_category_descendants

# 2026-12-01 品类治理目标（dev 库核实过的准确 slug）：
# 健康保健(health-wellness) → 护理辅具与日常辅助；
# 户外运动(outdoor-sports) → 摩托骑行装备。
DEFAULT_TARGET_SLUGS = ("mobility-daily-living-aids", "motorcycle-riding-gear")

AUDIT_ACTION_HIDE = "CATEGORY_PRODUCTS_HIDDEN"
AUDIT_ACTION_RESTORE = "CATEGORY_PRODUCTS_RESTORED"
SAMPLE_LIMIT = 10


class Command(BaseCommand):
    help = "把目标类目（含子孙类目）标记隐藏并按「平台下架」口径下架全部在售商品。"

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="真正写库；缺省只做 dry-run 预演。",
        )
        parser.add_argument(
            "--restore",
            action="store_true",
            help="恢复模式：类目标记回可见 + 恢复平台下架的报价/商品（写库同样需要 --apply）。",
        )
        parser.add_argument(
            "--slug",
            action="append",
            default=None,
            metavar="SLUG",
            help="覆盖目标类目 slug（可多次传）；缺省用内置两个目标。",
        )

    # ----------------------------------------------------------------- utils

    def _target_categories(self, slugs: list[str]) -> tuple[list[LocalCategory], list[LocalCategory]]:
        """返回 (直接目标, 子树全部类目)。slug 不存在直接报错。"""
        found = list(
            LocalCategory.objects.filter(slug__in=slugs).order_by("path", "sort_order", "pk")
        )
        missing = sorted(set(slugs) - {item.slug for item in found})
        if missing:
            raise CommandError(f"未找到目标类目 slug: {', '.join(missing)}")
        subtree: dict[int, LocalCategory] = {}
        for category in found:
            for node in local_category_descendants(category, include_self=True):
                subtree[node.pk] = node
        ordered = sorted(subtree.values(), key=lambda item: (item.path, item.pk))
        return found, ordered

    def _subtree_spus(self, categories: list[LocalCategory]):
        return Spu.objects.filter(local_category_id__in=[item.pk for item in categories])

    def _report(self, title: str, stats: dict, dry_run: bool) -> None:
        mode = "DRY RUN（未写库；写库请加 --apply）" if dry_run else "APPLIED"
        self.stdout.write(self.style.MIGRATE_HEADING(f"{title} [{mode}]"))
        for key, value in stats.items():
            self.stdout.write(f"  {key}: {value}")

    def _audit(self, action: str, category: LocalCategory, stats: dict) -> None:
        from audit.services import record_audit_entry

        record_audit_entry(
            actor=None,
            action=action,
            target_type="local_category",
            target_id=str(category.public_id),
            reason="hide_category_products management command",
            before_state={},
            after_state=stats,
        )

    # ------------------------------------------------------------------ hide

    def _hide(self, targets: list[LocalCategory], slugs: list[str], *, apply: bool) -> dict:
        from offers.models import Offer

        categories = self._target_categories(slugs)[1]
        spus = self._subtree_spus(categories)
        category_ids = [item.pk for item in categories]
        to_hide = LocalCategory.objects.filter(pk__in=category_ids).exclude(
            status=LocalCategory.Status.HIDDEN
        )
        active_offers = Offer.objects.filter(sku__spu__in=spus, status=Offer.Status.ACTIVE)
        # 统计先行：写库后再 count 就变化了。
        offer_count = active_offers.count()
        sku_count = Sku.objects.filter(offers__in=active_offers).distinct().count()
        active_spu_ids = list(
            spus.filter(status=Spu.Status.ACTIVE).values_list("pk", flat=True)
        )
        doc_count = ProductSearchDocument.objects.filter(spu_id__in=active_spu_ids).count()
        stats = {
            "categories_hidden": to_hide.count(),
            "spus_deactivated": len(active_spu_ids),
            "skus_affected": sku_count,
            "offers_platform_removed": offer_count,
            "search_documents_removed": doc_count,
        }
        if not apply:
            sample = list(
                spus.filter(status=Spu.Status.ACTIVE)
                .order_by("pk")
                .values_list("pk", flat=True)[:SAMPLE_LIMIT]
            )
            if sample:
                self.stdout.write(
                    f"  抽样 SPU pk（将置 INACTIVE，共 {len(active_spu_ids)} 个）: "
                    + ", ".join(map(str, sample))
                )
            return stats
        now = timezone.now()
        with transaction.atomic():
            stats["offers_platform_removed"] = active_offers.update(
                status=Offer.Status.INACTIVE,
                removed_by_platform=True,
                removed_at=now,
                updated_at=now,
            )
            stats["spus_deactivated"] = Spu.objects.filter(pk__in=active_spu_ids).update(
                status=Spu.Status.INACTIVE, updated_at=now
            )
            deleted, _ = ProductSearchDocument.objects.filter(spu_id__in=active_spu_ids).delete()
            stats["search_documents_removed"] = deleted
            stats["categories_hidden"] = to_hide.update(
                status=LocalCategory.Status.HIDDEN, updated_at=now
            )
        # 直接目标类目各记一条审计（恢复时可按 target_id 定位）。
        for category in targets:
            self._audit(AUDIT_ACTION_HIDE, category, dict(stats))
        return stats

    # --------------------------------------------------------------- restore

    def _restore(self, targets: list[LocalCategory], slugs: list[str], *, apply: bool) -> dict:
        from merchant_ops.views_catalog import StaffApiError, _restored_offer_values
        from merchants.models import Merchant
        from offers.models import Offer

        categories = self._target_categories(slugs)[1]
        spus = self._subtree_spus(categories)
        category_ids = [item.pk for item in categories]
        to_show = LocalCategory.objects.filter(pk__in=category_ids).exclude(
            status=LocalCategory.Status.ACTIVE
        )
        # 与商品池「恢复」同口径：只复活平台下架（removed_by_platform=True）、
        # 且商家仍在接单中（onboarding_status=ACTIVE）的 INACTIVE Offer。
        candidates = list(
            Offer.objects.filter(
                sku__spu__in=spus,
                status=Offer.Status.INACTIVE,
                removed_by_platform=True,
            ).select_related("sku__spu", "merchant")
        )
        eligible = [
            offer
            for offer in candidates
            if offer.merchant.onboarding_status == Merchant.OnboardingStatus.ACTIVE
        ]
        spu_ids = {offer.sku.spu_id for offer in eligible}
        stats = {
            "categories_shown": to_show.count(),
            "offers_restored": len(eligible),
            "offers_skipped_price_missing": 0,
            "spus_reactivated": len(spu_ids),
            "offers_skipped_inactive_merchant": len(candidates) - len(eligible),
        }
        if not apply:
            return stats
        now = timezone.now()
        reactivated_spu_ids: set[int] = set()
        with transaction.atomic():
            restored = 0
            for offer in eligible:
                try:
                    values = _restored_offer_values(offer, offer.sku.spu, now=now)
                except StaffApiError:
                    # 价格快照缺失且 SPU 无零售价：跳过该 Offer，不中断整批。
                    stats["offers_skipped_price_missing"] += 1
                    continue
                Offer.objects.filter(pk=offer.pk).update(**values)
                restored += 1
                reactivated_spu_ids.add(offer.sku.spu_id)
            stats["offers_restored"] = restored
            stats["spus_reactivated"] = len(reactivated_spu_ids)
            if reactivated_spu_ids:
                Spu.objects.filter(pk__in=reactivated_spu_ids).update(
                    status=Spu.Status.ACTIVE, updated_at=now
                )
            stats["categories_shown"] = to_show.update(
                status=LocalCategory.Status.ACTIVE, updated_at=now
            )
            for category in targets:
                self._audit(AUDIT_ACTION_RESTORE, category, dict(stats))
        # 恢复后重建搜索文档（有 ACTIVE Offer 的 SPU 重建文档，无的清掉残留）。
        from catalog.search_services import refresh_spu_search_documents

        for spu in Spu.objects.filter(pk__in=reactivated_spu_ids):
            refresh_spu_search_documents(spu)
        return stats

    # ----------------------------------------------------------------- entry

    def handle(self, *args, **options):
        apply = bool(options["apply"])
        restore = bool(options["restore"])
        slugs = list(options["slug"] or DEFAULT_TARGET_SLUGS)
        targets, subtree = self._target_categories(slugs)
        if restore:
            stats = self._restore(targets, slugs, apply=apply)
            title = "RESTORE 类目可见 + 商品恢复"
        else:
            stats = self._hide(targets, slugs, apply=apply)
            title = "HIDE 类目隐藏 + 商品平台下架"
        self._report(
            f"{title} slug={','.join(slugs)} 子树类目数={len(subtree)}", stats, not apply
        )
