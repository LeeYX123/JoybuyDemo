"""Unit tests for export_products_for_sync_20261202 & sync_products_from_dev_20261202."""

import json
import tempfile
import uuid
from decimal import Decimal
from io import StringIO
from pathlib import Path

from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from catalog.management.commands.export_products_for_sync_20261202 import export_spu_records
from catalog.management.commands.sync_products_from_dev_20261202 import run_product_sync
from catalog.models import (
    LocalCategory,
    ProductCategory,
    ProductSearchDocument,
    Sku,
    SkuSourceIdentity,
    SourceCatalog,
    SourceCategory,
    Spu,
    SpuDetail,
    SpuSourceIdentity,
    SpuTranslation,
    SpuVideo,
)
from media.models import MediaAsset, MediaUsage, MediaVariant
from merchants.models import Merchant
from offers.models import (
    Currency,
    InventoryLedger,
    Locale,
    Market,
    Offer,
    OfferSourceIdentity,
    PriceSnapshot,
)


class SyncProductsFromDevTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.currency, _ = Currency.objects.get_or_create(
            code="GBP",
            defaults={"name": "British Pound", "symbol": "£", "exponent": 2},
        )
        self.locale_en, _ = Locale.objects.get_or_create(
            code="en-GB",
            defaults={
                "language_code": "en",
                "region_code": "GB",
                "name": "English (UK)",
                "native_name": "English (UK)",
            },
        )
        self.market_gb, _ = Market.objects.get_or_create(
            code="GB",
            defaults={
                "name": "United Kingdom",
                "default_locale": "en-GB",
                "time_zone": "Europe/London",
                "default_currency": self.currency,
                "display_currency_symbol": "£",
            },
        )
        self.catalog, _ = SourceCatalog.objects.get_or_create(
            source_system="joybuy_uk",
            defaults={"display_name": "Joybuy UK"},
        )
        self.src_cat = SourceCategory.objects.create(
            catalog=self.catalog,
            source_id="l2:2693",
            first_seen_at=self.now,
            last_seen_at=self.now,
        )
        self.root_cat = LocalCategory.objects.create(
            name="Electronics",
            slug="electronics",
            depth=0,
            path="/electronics/",
        )
        self.tv_cat = LocalCategory.objects.create(
            parent=self.root_cat,
            name="TVs",
            slug="tvs",
            depth=1,
            path="/electronics/tvs/",
        )
        self.pc_parent = ProductCategory.objects.create(
            catalog=self.catalog,
            source_id="1481",
            name="Pet",
            depth=0,
            path="/1481/",
        )
        self.merchant_self, _ = Merchant.objects.get_or_create(
            slug="joybuy-self-operated-import",
            defaults={
                "display_name": "Joybuy自营",
                "merchant_type": Merchant.Type.IMPORT_FALLBACK,
                "onboarding_status": Merchant.OnboardingStatus.ACTIVE,
                "is_system": True,
            },
        )
        self.merchant_third = Merchant.objects.create(
            slug="source-aaaa11112222333344445555",
            display_name="ThirdSeller",
            merchant_type=Merchant.Type.SOURCE_VIRTUAL,
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            is_system=True,
        )

    def _build_sample_record(
        self,
        *,
        spu_pub: str | None = None,
        sku_pub: str | None = None,
        offer_pub: str | None = None,
        spu_source_id: str = "spu-src-1",
        sku_source_id: str = "sku-src-1",
        offer_source_id: str = "offer-src-1",
        local_category_slug: str | None = "tvs",
        merchant_public_id: str | None = None,
        merchant_slug: str = "joybuy-self-operated-import",
        spu_status: str = "ACTIVE",
        offer_status: str = "ACTIVE",
        source_cat_id: str = "l2:2693",
        with_video: bool = True,
    ) -> dict:
        spu_pub = spu_pub or uuid.uuid4().hex
        sku_pub = sku_pub or uuid.uuid4().hex
        offer_pub = offer_pub or uuid.uuid4().hex
        img_sha = uuid.uuid4().hex + uuid.uuid4().hex
        vid_sha = uuid.uuid4().hex + uuid.uuid4().hex
        poster_sha = uuid.uuid4().hex + uuid.uuid4().hex
        media_assets = [
            {
                "public_id": uuid.uuid4().hex,
                "sha256": img_sha,
                "kind": "PRODUCT",
                "relative_path": f"originals/products/{img_sha[:2]}/{img_sha}.jpg",
                "mime_type": "image/jpeg",
                "extension": "jpg",
                "byte_size": 12345,
                "width": 800,
                "height": 800,
                "duration_ms": None,
                "source_url": "https://example.com/img.jpg",
                "first_seen_at": self.now.isoformat(),
                "last_seen_at": self.now.isoformat(),
                "download_status": "DOWNLOADED",
                "process_status": "PROCESSED",
                "error_message": "",
                "variants": [
                    {
                        "preset": "card",
                        "format": "WEBP",
                        "width": 400,
                        "relative_path": f"derived/products/{img_sha[:2]}/{img_sha}_card.webp",
                        "byte_size": 4567,
                        "status": "READY",
                        "error_message": "",
                    }
                ],
            }
        ]
        spu_videos = []
        if with_video:
            media_assets.extend(
                [
                    {
                        "public_id": uuid.uuid4().hex,
                        "sha256": vid_sha,
                        "kind": "VIDEO",
                        "relative_path": f"originals/videos/{vid_sha[:2]}/{vid_sha}.mp4",
                        "mime_type": "video/mp4",
                        "extension": "mp4",
                        "byte_size": 99999,
                        "width": 1280,
                        "height": 720,
                        "duration_ms": 15000,
                        "source_url": "https://example.com/vid.mp4",
                        "first_seen_at": self.now.isoformat(),
                        "last_seen_at": self.now.isoformat(),
                        "download_status": "DOWNLOADED",
                        "process_status": "SKIPPED",
                        "error_message": "",
                        "variants": [],
                    },
                    {
                        "public_id": uuid.uuid4().hex,
                        "sha256": poster_sha,
                        "kind": "PRODUCT",
                        "relative_path": f"originals/products/{poster_sha[:2]}/{poster_sha}.jpg",
                        "mime_type": "image/jpeg",
                        "extension": "jpg",
                        "byte_size": 8888,
                        "width": 640,
                        "height": 360,
                        "duration_ms": None,
                        "source_url": "https://example.com/poster.jpg",
                        "first_seen_at": self.now.isoformat(),
                        "last_seen_at": self.now.isoformat(),
                        "download_status": "DOWNLOADED",
                        "process_status": "PROCESSED",
                        "error_message": "",
                        "variants": [],
                    },
                ]
            )
            spu_videos.append(
                {
                    "video_sha256": vid_sha,
                    "poster_sha256": poster_sha,
                    "duration_ms": 15000,
                    "source_video_id": "v1",
                    "source_url": "https://example.com/vid.mp4",
                    "sort_order": 0,
                }
            )

        return {
            "spu": {
                "public_id": spu_pub,
                "brand": {
                    "name": "TCL",
                    "normalized_name": "tcl",
                    "slug": "tcl",
                    "website_url": "",
                    "status": "ACTIVE",
                },
                "local_category_slug": local_category_slug,
                "product_category": {
                    "source_system": "joybuy_uk",
                    "source_id": "11593",
                    "name": "Fish & Aquatic Pets",
                    "depth": 1,
                    "path": "/1481/11593/",
                    "parent": {
                        "source_system": "joybuy_uk",
                        "source_id": "1481",
                        "name": "Pet",
                        "depth": 0,
                        "path": "/1481/",
                    },
                },
                "model_number": "55V6C",
                "gtin": "",
                "status": spu_status,
                "cost_price": "200.0000",
                "retail_price": "399.9900",
                "is_activity": False,
                "merchant_category": "ELECTRONICS",
                "description": "",
                "image_urls": [],
                "specs": [],
            },
            "spu_translation_en_gb": {
                "locale": "en-GB",
                "title": "TCL 55V6C 55-inch 4K TV",
                "subtitle": "",
                "description": "",
            },
            "spu_source_identities": [
                {
                    "source_system": "joybuy_uk",
                    "source_id": spu_source_id,
                    "source_url": "https://www.joybuy.co.uk/dp/1",
                    "source_category": {
                        "source_system": "joybuy_uk",
                        "source_id": source_cat_id,
                    },
                    "first_seen_at": self.now.isoformat(),
                    "last_seen_at": self.now.isoformat(),
                }
            ],
            "spu_media_usages": [
                {"asset_sha256": img_sha, "role": "gallery", "sort_order": 0}
            ],
            "skus": [
                {
                    "public_id": sku_pub,
                    "specification": {"Size": "55 inch"},
                    "specification_signature": "sig-55-inch",
                    "gtin": "",
                    "merchant_sku": "",
                    "weight_grams": None,
                    "length_mm": None,
                    "width_mm": None,
                    "height_mm": None,
                    "status": "ACTIVE",
                    "specification_merge_managed": False,
                    "source_identities": [
                        {
                            "source_system": "joybuy_uk",
                            "source_id": sku_source_id,
                            "source_url": "https://www.joybuy.co.uk/dp/1",
                            "first_seen_at": self.now.isoformat(),
                            "last_seen_at": self.now.isoformat(),
                        }
                    ],
                    "media_usages": [
                        {"asset_sha256": img_sha, "role": "variant", "sort_order": 0}
                    ],
                    "offers": [
                        {
                            "public_id": offer_pub,
                            "merchant_public_id": merchant_public_id
                            or self.merchant_self.public_id,
                            "merchant_slug": merchant_slug,
                            "merchant_display_name": "Joybuy自营",
                            "market_code": "GB",
                            "currency_code": "GBP",
                            "current_price": "399.9900",
                            "list_price": "449.9900",
                            "promotion_label": "",
                            "local_inventory": 9999,
                            "source_availability": "IN_STOCK",
                            "cost_price": "200.0000",
                            "listed_at": self.now.isoformat(),
                            "removed_at": None,
                            "removed_by_platform": False,
                            "suspected_stale_since": None,
                            "stale_confirmations": 0,
                            "status": offer_status,
                            "source_identities": [
                                {
                                    "source_system": "joybuy_uk",
                                    "source_id": offer_source_id,
                                    "source_url": "https://www.joybuy.co.uk/dp/1",
                                    "first_seen_at": self.now.isoformat(),
                                    "last_seen_at": self.now.isoformat(),
                                }
                            ],
                            "price_snapshots": [
                                {
                                    "currency_code": "GBP",
                                    "current_price": "399.9900",
                                    "list_price": "449.9900",
                                    "promotion_label": "",
                                    "observed_at": self.now.isoformat(),
                                    "source_url": "https://www.joybuy.co.uk/dp/1",
                                }
                            ],
                            "inventory_ledgers": [
                                {
                                    "quantity_delta": 9999,
                                    "balance_after": 9999,
                                    "reason": "INITIAL_IMPORT",
                                    "idempotency_key": f"offer-initial:{offer_pub}",
                                    "reference_type": "offer",
                                    "reference_id": offer_pub,
                                    "note": "",
                                }
                            ],
                        }
                    ],
                }
            ],
            "spu_detail": {
                "content_sections": [{"title": "Overview", "text": "Great TV", "images": []}],
                "content_source": "crawler",
                "specification_tables": [
                    {"title": "Specs", "columns": ["Attr", "Val"], "rows": [{"name": "Size", "value": "55"}]}
                ],
                "specifications": [{"group": "Specs", "name": "Size", "value": "55"}],
                "spec_options": [],
                "ai_summary": "Sharp 4K display.",
                "ai_summary_title": "Summary",
                "ai_summary_tags": ["4K"],
                "rating_average": "4.80",
                "rating_count": 25,
                "rating_distribution": {"5": 20, "4": 5},
                "sale_amount": "100+",
                "comment_count_display": "25+",
                "source_observed_at": self.now.isoformat(),
            },
            "spu_videos": spu_videos,
            "media_assets": media_assets,
        }

    def test_dry_run_then_apply_and_idempotent_rerun(self):
        rec = self._build_sample_record()
        spu_pub = rec["spu"]["public_id"]

        # 1. Dry-run writes nothing
        dry = run_product_sync([rec], apply=False)
        self.assertEqual(dry["mode"], "DRY_RUN")
        self.assertEqual(dry["counts"]["spu_created"], 1)
        self.assertEqual(dry["counts"]["sku_created"], 1)
        self.assertEqual(dry["counts"]["offer_created"], 1)
        self.assertEqual(dry["counts"]["spu_detail_created"], 1)
        self.assertEqual(dry["counts"]["spu_video_created"], 1)
        self.assertEqual(dry["counts"]["spu_translation_en_gb_created"], 1)
        self.assertEqual(dry["counts"]["search_doc_spus_rebuilt"], 1)
        self.assertEqual(Spu.objects.count(), 0)

        # 2. Apply creates all entities with exact public_ids and bound identities
        applied = run_product_sync([rec], apply=True)
        self.assertEqual(applied["mode"], "APPLY")
        self.assertEqual(applied["counts"]["spu_created"], 1)
        self.assertEqual(Spu.objects.count(), 1)

        spu = Spu.objects.get(public_id=uuid.UUID(spu_pub))
        self.assertEqual(spu.status, Spu.Status.ACTIVE)
        self.assertEqual(spu.local_category_id, self.tv_cat.pk)
        self.assertEqual(spu.merchant_category, "ELECTRONICS")
        self.assertEqual(spu.brand.name, "TCL")
        self.assertEqual(spu.product_category.source_id, "11593")
        self.assertEqual(spu.product_category.parent_id, self.pc_parent.pk)

        # Source identities bound
        spu_si = SpuSourceIdentity.objects.get(source_system="joybuy_uk", source_id="spu-src-1")
        self.assertEqual(spu_si.spu_id, spu.pk)
        self.assertEqual(spu_si.source_category_id, self.src_cat.pk)

        sku = Sku.objects.get(public_id=uuid.UUID(rec["skus"][0]["public_id"]))
        self.assertEqual(sku.spu_id, spu.pk)
        sku_si = SkuSourceIdentity.objects.get(source_system="joybuy_uk", source_id="sku-src-1")
        self.assertEqual(sku_si.sku_id, sku.pk)

        offer = Offer.objects.get(public_id=uuid.UUID(rec["skus"][0]["offers"][0]["public_id"]))
        self.assertEqual(offer.sku_id, sku.pk)
        self.assertEqual(offer.merchant_id, self.merchant_self.pk)
        self.assertEqual(offer.current_price, Decimal("399.9900"))
        offer_si = OfferSourceIdentity.objects.get(
            source_system="joybuy_uk", source_id="offer-src-1"
        )
        self.assertEqual(offer_si.offer_id, offer.pk)
        self.assertEqual(PriceSnapshot.objects.filter(offer=offer).count(), 1)
        self.assertEqual(InventoryLedger.objects.filter(offer=offer).count(), 1)

        # Translation: only en-GB
        translations = list(SpuTranslation.objects.filter(spu=spu).values_list("locale", "title"))
        self.assertEqual(translations, [("en-GB", "TCL 55V6C 55-inch 4K TV")])

        # Detail, Video, Media
        self.assertEqual(SpuDetail.objects.filter(spu=spu).count(), 1)
        self.assertEqual(SpuVideo.objects.filter(spu=spu).count(), 1)
        spu_ct = ContentType.objects.get_for_model(Spu)
        sku_ct = ContentType.objects.get_for_model(Sku)
        self.assertEqual(MediaUsage.objects.filter(content_type=spu_ct, object_id=spu.pk).count(), 1)
        self.assertEqual(MediaUsage.objects.filter(content_type=sku_ct, object_id=sku.pk).count(), 1)
        self.assertEqual(MediaAsset.objects.count(), 3)
        self.assertEqual(MediaVariant.objects.count(), 1)

        # Search document created and searchable
        doc = ProductSearchDocument.objects.get(spu=spu, market=self.market_gb, locale_code="en-GB")
        self.assertTrue(doc.is_searchable)
        self.assertEqual(doc.title, "TCL 55V6C 55-inch 4K TV")
        self.assertEqual(doc.local_category_id, self.tv_cat.pk)

        # 3. Re-run is completely idempotent and never touches existing SPU
        spu.status = Spu.Status.INACTIVE
        spu.save(update_fields=["status"])
        rerun = run_product_sync([rec], apply=True)
        self.assertEqual(rerun["counts"].get("spu_created", 0), 0)
        self.assertEqual(rerun["counts"].get("spu_skipped_already_exists"), 1)
        spu.refresh_from_db()
        self.assertEqual(spu.status, Spu.Status.INACTIVE)

    def test_skips_missing_category_missing_merchant_and_identity_conflict(self):
        # 1. Missing local_category slug -> entire SPU skipped
        rec_bad_cat = self._build_sample_record(
            local_category_slug="non-existent-slug",
            spu_source_id="spu-bad-cat",
            sku_source_id="sku-bad-cat",
            offer_source_id="offer-bad-cat",
        )
        # 2. Missing merchant (neither public_id nor slug exists) -> SPU/SKU created, offer skipped, no merchant created
        rec_bad_merchant = self._build_sample_record(
            spu_source_id="spu-bad-m",
            sku_source_id="sku-bad-m",
            offer_source_id="offer-bad-m",
            merchant_public_id="JYMNOTEXIST99",
            merchant_slug="source-does-not-exist",
            with_video=False,
        )
        # 3. Cross-env merchant matched by slug when public_id differs
        rec_slug_merchant = self._build_sample_record(
            spu_source_id="spu-slug-m",
            sku_source_id="sku-slug-m",
            offer_source_id="offer-slug-m",
            merchant_public_id="JYMDIFFERENT1",
            merchant_slug=self.merchant_third.slug,
            with_video=False,
        )
        # 4. Existing SPU holding source_id "spu-conflict" -> incoming SPU skipped without altering existing
        existing_spu = Spu.objects.create(status=Spu.Status.DRAFT, local_category=self.root_cat)
        SpuSourceIdentity.objects.create(
            spu=existing_spu,
            source_system="joybuy_uk",
            source_id="spu-conflict",
            first_seen_at=self.now,
            last_seen_at=self.now,
        )
        rec_conflict = self._build_sample_record(
            spu_source_id="spu-conflict",
            sku_source_id="sku-conflict",
            offer_source_id="offer-conflict",
            with_video=False,
        )

        merchant_count_before = Merchant.objects.count()
        report = run_product_sync(
            [rec_bad_cat, rec_bad_merchant, rec_slug_merchant, rec_conflict],
            apply=True,
        )
        self.assertEqual(Merchant.objects.count(), merchant_count_before)
        self.assertEqual(report["counts"]["spu_created"], 2)
        self.assertEqual(report["counts"]["spu_skipped_missing_local_category"], 1)
        self.assertEqual(report["counts"]["spu_skipped_source_identity_conflict"], 1)
        self.assertEqual(report["counts"]["offer_created"], 1)
        self.assertEqual(report["counts"]["offer_skipped_missing_merchant"], 1)
        self.assertEqual(report["merchant_match_mode"]["slug"], 1)
        # Existing conflicting SPU untouched
        existing_spu.refresh_from_db()
        self.assertEqual(existing_spu.status, Spu.Status.DRAFT)
        self.assertEqual(existing_spu.local_category_id, self.root_cat.pk)

    def test_export_excludes_non_en_gb_translations_and_cli_roundtrip(self):
        # Create one SPU with en-GB + zh-CN + ja-JP translations
        rec = self._build_sample_record(with_video=False)
        run_product_sync([rec], apply=True)
        spu = Spu.objects.get(public_id=uuid.UUID(rec["spu"]["public_id"]))
        SpuTranslation.objects.create(spu=spu, locale="zh-CN", title="中文标题")
        SpuTranslation.objects.create(spu=spu, locale="ja-JP", title="日本語タイトル")

        exported, counts = export_spu_records([rec["spu"]["public_id"]])
        self.assertEqual(len(exported), 1)
        self.assertEqual(counts["spu_translation_en_gb"], 1)
        self.assertEqual(exported[0]["spu_translation_en_gb"]["locale"], "en-GB")
        self.assertNotIn("中文标题", json.dumps(exported[0], ensure_ascii=False))
        self.assertNotIn("日本語タイトル", json.dumps(exported[0], ensure_ascii=False))

        # Test management command CLI with JSONL file (idempotent dry-run -> 0 created)
        with tempfile.TemporaryDirectory() as tmp:
            jsonl_path = Path(tmp) / "export.jsonl"
            report_path = Path(tmp) / "report.json"
            jsonl_path.write_text(
                json.dumps(exported[0], ensure_ascii=False) + "\n", encoding="utf-8"
            )
            out = StringIO()
            call_command(
                "sync_products_from_dev_20261202",
                map_file=str(jsonl_path),
                report=str(report_path),
                stdout=out,
            )
            rep = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(rep["mode"], "DRY_RUN")
            self.assertEqual(rep["counts"].get("spu_skipped_already_exists"), 1)
            self.assertEqual(rep["counts"].get("spu_created", 0), 0)
