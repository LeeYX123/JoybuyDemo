"""sync_spu_status_from_dev_20261202 命令的单测（合成数据，不依赖真实 dev 导出件）。

覆盖关键转移：
* ACTIVE→INACTIVE：平台下架链路（Offer 级联 removed_by_platform + 文档删除 +
  商家自下架 Offer 不动）；
* INACTIVE→ACTIVE / DRAFT→ACTIVE：平台上架链路（removed_by_platform Offer
  复活 + 文档重建；封店商家 Offer 不复活；无 Offer 置 status 并记录）；
* DRAFT→INACTIVE：纯 status 更新，DRAFT Offer 不动；
* dev 缺席 / 已一致：跳过；
* 幂等复跑 0 变更；
* 回滚 SQL：SPU 旧 status + Offer 旧 removed_by_platform/status/removed_at。
"""

import json
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import mkdtemp
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from catalog.models import ProductSearchDocument, Sku, Spu
from merchants.models import Merchant
from offers.models import Currency, Market, Offer

HEX = "0123456789abcdef"


def hex_pid(spu) -> str:
    return spu.public_id.hex


class SyncSpuStatusTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tmpdir = Path(mkdtemp(prefix="status_sync_test_"))
        cls.currency = Currency.objects.create(code="TST", name="Test", symbol="T")
        cls.market = Market.objects.create(
            code="TST",
            name="Test Market",
            default_locale="zh-CN",
            time_zone="UTC",
            default_currency=cls.currency,
        )
        cls.merchant_ok = Merchant.objects.create(
            slug="merchant-ok",
            display_name="OK Merchant",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            discount_rate=Decimal("10.00"),
            activity_discount_rate=Decimal("5.00"),
        )
        cls.merchant_suspended = Merchant.objects.create(
            slug="merchant-suspended",
            display_name="Suspended Merchant",
            onboarding_status=Merchant.OnboardingStatus.SUSPENDED,
            discount_rate=Decimal("10.00"),
            activity_discount_rate=Decimal("5.00"),
        )
        # 唯一约束 (merchant, sku, market, currency)：商家自下架 Offer 需要另一家商家。
        cls.merchant_ok2 = Merchant.objects.create(
            slug="merchant-ok2",
            display_name="OK Merchant 2",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            discount_rate=Decimal("10.00"),
            activity_discount_rate=Decimal("5.00"),
        )

    # ------------------------------------------------------------- fixtures

    def _mk_spu(self, status: str) -> Spu:
        return Spu.objects.create(status=status)

    def _mk_sku(self, spu) -> Sku:
        return Sku.objects.create(spu=spu, specification={}, specification_signature="sig")

    def _mk_offer(self, sku, merchant, *, status: str, removed_by_platform: bool = False) -> Offer:
        return Offer.objects.create(
            merchant=merchant,
            sku=sku,
            market=self.market,
            currency=self.currency,
            current_price=Decimal("10.00"),
            list_price=Decimal("10.00"),
            cost_price=Decimal("8.00"),
            status=status,
            removed_by_platform=removed_by_platform,
        )

    def _mk_doc(self, spu) -> ProductSearchDocument:
        return ProductSearchDocument.objects.create(
            spu=spu, market=self.market, title="sample product"
        )

    def _dev_file(self, mapping: dict[str, str]) -> Path:
        path = self.tmpdir / f"dev_{len(mapping)}.jsonl"
        path.write_text(
            "\n".join(
                json.dumps({"public_id": pid, "status": status})
                for pid, status in mapping.items()
            ),
            encoding="utf-8",
        )
        return path

    def _run(self, dev_path: Path, *, apply: bool, rollback: str = "", report: str = "") -> str:
        out = StringIO()
        args = ["sync_spu_status_from_dev_20261202", "--dev-file", str(dev_path)]
        if apply:
            args.append("--apply")
        if rollback:
            args += ["--rollback-file", rollback]
        if report:
            args += ["--report", report]
        call_command(*args, stdout=out)
        return out.getvalue()

    @staticmethod
    def _fake_rebuild(spu, *, market, locale_code=None):
        ProductSearchDocument.objects.update_or_create(
            spu=spu,
            market=market,
            defaults={"title": "rebuilt"},
        )

    # ---------------------------------------------------------------- tests

    def test_unlist_cascade_and_merchant_self_deactivate_untouched(self):
        """ACTIVE→INACTIVE：Offer 级联 removed_by_platform，商家自下架不动，文档删除。"""

        spu = self._mk_spu(Spu.Status.ACTIVE)
        sku = self._mk_sku(spu)
        platform_offer = self._mk_offer(sku, self.merchant_ok, status=Offer.Status.ACTIVE)
        self_offer = self._mk_offer(
            sku, self.merchant_ok2, status=Offer.Status.INACTIVE, removed_by_platform=False
        )
        doc = self._mk_doc(spu)
        other = self._mk_spu(Spu.Status.ACTIVE)  # dev 缺席，不碰
        dev = self._dev_file({hex_pid(spu): "INACTIVE"})

        with patch(
            "catalog.search_services.rebuild_search_document", side_effect=self._fake_rebuild
        ):
            out = self._run(dev, apply=True)

        self.assertIn("dev_absent_skipped: 1", out)
        spu.refresh_from_db()
        platform_offer.refresh_from_db()
        self_offer.refresh_from_db()
        self.assertEqual(spu.status, Spu.Status.INACTIVE)
        self.assertEqual(platform_offer.status, Offer.Status.INACTIVE)
        self.assertTrue(platform_offer.removed_by_platform)
        self.assertIsNotNone(platform_offer.removed_at)
        # 商家自己下架的 Offer 尊重商家意愿，不动。
        self.assertEqual(self_offer.status, Offer.Status.INACTIVE)
        self.assertFalse(self_offer.removed_by_platform)
        # dev 缺席的 SPU 不动。
        other.refresh_from_db()
        self.assertEqual(other.status, Spu.Status.ACTIVE)
        # 文档已删（PDP 之外搜索立刻不可见）。
        self.assertFalse(ProductSearchDocument.objects.filter(pk=doc.pk).exists())

    def test_publish_restores_platform_removed_offer_and_rebuilds_doc(self):
        """INACTIVE→ACTIVE：removed_by_platform Offer 复活 + 文档重建。"""

        spu = self._mk_spu(Spu.Status.INACTIVE)
        sku = self._mk_sku(spu)
        removed_offer = self._mk_offer(
            sku, self.merchant_ok, status=Offer.Status.INACTIVE, removed_by_platform=True
        )
        self_offer = self._mk_offer(
            sku, self.merchant_ok2, status=Offer.Status.INACTIVE, removed_by_platform=False
        )
        dev = self._dev_file({hex_pid(spu): "ACTIVE"})

        with patch(
            "catalog.search_services.rebuild_search_document", side_effect=self._fake_rebuild
        ):
            self._run(dev, apply=True)

        spu.refresh_from_db()
        removed_offer.refresh_from_db()
        self_offer.refresh_from_db()
        self.assertEqual(spu.status, Spu.Status.ACTIVE)
        self.assertEqual(removed_offer.status, Offer.Status.ACTIVE)
        self.assertFalse(removed_offer.removed_by_platform)
        self.assertIsNone(removed_offer.removed_at)
        # 商家自下架不复活。
        self.assertEqual(self_offer.status, Offer.Status.INACTIVE)
        # 文档按市场重建。
        self.assertTrue(ProductSearchDocument.objects.filter(spu=spu, market=self.market).exists())

    def test_publish_skips_suspended_merchant_and_price_missing_still_sets_status(self):
        """封店商家报价不复活；无可激活报价时仍置 status 并记录。"""

        spu_suspended = self._mk_spu(Spu.Status.INACTIVE)
        sku_s = self._mk_sku(spu_suspended)
        suspended_offer = self._mk_offer(
            sku_s, self.merchant_suspended, status=Offer.Status.INACTIVE, removed_by_platform=True
        )
        spu_no_offer = self._mk_spu(Spu.Status.DRAFT)  # 无任何 SKU/Offer
        dev = self._dev_file({hex_pid(spu_suspended): "ACTIVE", hex_pid(spu_no_offer): "ACTIVE"})

        with patch(
            "catalog.search_services.rebuild_search_document", side_effect=self._fake_rebuild
        ):
            out = self._run(dev, apply=True)

        spu_suspended.refresh_from_db()
        suspended_offer.refresh_from_db()
        self.assertEqual(spu_suspended.status, Spu.Status.ACTIVE)
        # 封店商家 Offer 不复活。
        self.assertEqual(suspended_offer.status, Offer.Status.INACTIVE)
        self.assertTrue(suspended_offer.removed_by_platform)
        # 无 Offer 商品按任务口径置 status 并如实记录（无可激活报价计数 2：
        # 无 Offer 商品 + 仅剩封店商家报价的商品）。
        spu_no_offer.refresh_from_db()
        self.assertEqual(spu_no_offer.status, Spu.Status.ACTIVE)
        self.assertIn("publish_without_activatable_offers: 2", out)
        self.assertIn("offer_activation_skipped: 1", out)

    def test_draft_to_inactive_keeps_draft_offers(self):
        """DRAFT→INACTIVE：纯 status 更新，DRAFT Offer 不动。"""

        spu = self._mk_spu(Spu.Status.DRAFT)
        sku = self._mk_sku(spu)
        draft_offer = self._mk_offer(sku, self.merchant_ok, status=Offer.Status.DRAFT)
        dev = self._dev_file({hex_pid(spu): "INACTIVE"})

        with patch(
            "catalog.search_services.rebuild_search_document", side_effect=self._fake_rebuild
        ):
            self._run(dev, apply=True)

        spu.refresh_from_db()
        draft_offer.refresh_from_db()
        self.assertEqual(spu.status, Spu.Status.INACTIVE)
        self.assertEqual(draft_offer.status, Offer.Status.DRAFT)
        self.assertFalse(draft_offer.removed_by_platform)

    def test_dry_run_writes_nothing_and_idempotent_rerun_is_zero(self):
        """dry-run 0 写库；apply 后幂等复跑 applied 全 0。"""

        spu = self._mk_spu(Spu.Status.ACTIVE)
        sku = self._mk_sku(spu)
        offer = self._mk_offer(sku, self.merchant_ok, status=Offer.Status.ACTIVE)
        doc = self._mk_doc(spu)
        dev = self._dev_file({hex_pid(spu): "INACTIVE"})

        with patch(
            "catalog.search_services.rebuild_search_document", side_effect=self._fake_rebuild
        ):
            out_dry = self._run(dev, apply=False)
        self.assertIn("planned_total: 1", out_dry)
        self.assertIn("'ACTIVE->INACTIVE': 1", out_dry)
        spu.refresh_from_db()
        self.assertEqual(spu.status, Spu.Status.ACTIVE)  # dry-run 不写库
        self.assertEqual(offer.status, Offer.Status.ACTIVE)
        self.assertTrue(ProductSearchDocument.objects.filter(pk=doc.pk).exists())

        with patch(
            "catalog.search_services.rebuild_search_document", side_effect=self._fake_rebuild
        ):
            self._run(dev, apply=True)
        spu.refresh_from_db()
        self.assertEqual(spu.status, Spu.Status.INACTIVE)

        # 幂等复跑：全部已一致，0 变更。
        with patch(
            "catalog.search_services.rebuild_search_document", side_effect=self._fake_rebuild
        ):
            out_again = self._run(dev, apply=True)
        self.assertIn("planned_total: 0", out_again)
        self.assertIn("applied: {}", out_again)
        self.assertIn("already_consistent: 1", out_again)

    def test_rollback_sql_records_old_values(self):
        """回滚 SQL：SPU 旧 status + Offer 旧 status/removed_by_platform/removed_at。"""

        spu = self._mk_spu(Spu.Status.ACTIVE)
        sku = self._mk_sku(spu)
        offer = self._mk_offer(sku, self.merchant_ok, status=Offer.Status.ACTIVE)
        spu_re = self._mk_spu(Spu.Status.INACTIVE)
        sku_re = self._mk_sku(spu_re)
        removed_offer = self._mk_offer(
            sku_re, self.merchant_ok, status=Offer.Status.INACTIVE, removed_by_platform=True
        )
        dev = self._dev_file({hex_pid(spu): "INACTIVE", hex_pid(spu_re): "ACTIVE"})
        rollback_path = self.tmpdir / "rollback.sql"

        with patch(
            "catalog.search_services.rebuild_search_document", side_effect=self._fake_rebuild
        ):
            self._run(dev, apply=True, rollback=str(rollback_path))

        sql = rollback_path.read_text(encoding="utf-8")
        # SPU 旧 status。
        self.assertIn(
            f"UPDATE `spu` SET `status`='ACTIVE' WHERE `public_id`='{hex_pid(spu)}'", sql
        )
        self.assertIn(
            f"UPDATE `spu` SET `status`='INACTIVE' WHERE `public_id`='{hex_pid(spu_re)}'", sql
        )
        # 下架级联 Offer 旧值（ACTIVE / removed_by_platform=0 / removed_at=NULL）。
        self.assertIn(
            f"UPDATE `offer` SET `status`='ACTIVE', `removed_by_platform`=0, "
            f"`removed_at`=NULL WHERE `id`={offer.pk}",
            sql,
        )
        # 上架复活 Offer 旧值（INACTIVE / removed_by_platform=1）。
        self.assertIn(
            f"UPDATE `offer` SET `status`='INACTIVE', `removed_by_platform`=1, "
            f"`removed_at`=NULL WHERE `id`={removed_offer.pk}",
            sql,
        )
