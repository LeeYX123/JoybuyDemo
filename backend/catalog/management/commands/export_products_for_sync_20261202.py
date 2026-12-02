"""Export dev-only SPUs and related master data to JSONL for cross-env sync (2026-12-02).

Reads a gap file (``gap.json`` with ``dev_only_spu_public_ids``) or a plain
public_id list, and writes one self-contained JSON object per SPU line:

- SPU full fields (preserving ``public_id``, ``status``, ``local_category`` slug,
  ``merchant_category``, ``product_category`` source_id path, ``brand``, etc.);
- ONLY ``en-GB`` ``SpuTranslation`` (source title/subtitle/description; NO
  zh/ja/ko/de/fr/nl translations);
- ``SpuSourceIdentity`` (``source_category`` keyed by ``(source_system, source_id)``);
- ``Sku`` + ``SkuSourceIdentity`` + SKU ``MediaUsage``;
- ``Offer`` (merchant keyed by ``public_id`` + ``slug``) + ``OfferSourceIdentity``
  + ``PriceSnapshot`` + ``InventoryLedger``;
- ``SpuDetail`` (``content_sections`` / ``specification_tables`` verbatim);
- ``SpuVideo``;
- Referenced ``MediaAsset`` + ``MediaVariant`` + SPU ``MediaUsage``.

Usage::

    python manage.py export_products_for_sync_20261202 \
        --gap-file var/product_sync_20261202/gap.json \
        --out var/product_sync_20261202/dev_only_products.jsonl
"""

import json
import re
from decimal import Decimal
from pathlib import Path

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError

from catalog.models import (
    Sku,
    SkuSourceIdentity,
    Spu,
    SpuDetail,
    SpuSourceIdentity,
    SpuTranslation,
    SpuVideo,
)
from media.models import MediaAsset, MediaUsage, MediaVariant
from offers.models import InventoryLedger, Offer, OfferSourceIdentity, PriceSnapshot

ALLOWED_SOURCE_LOCALE = "en-GB"
_MEDIA_URL_RE = re.compile(r"/media/([^\s\"'\\]+)")


def _norm_uuid(value) -> str:
    return str(value).replace("-", "").lower()


def _dec_str(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def _dt_str(value) -> str | None:
    return value.isoformat() if value is not None else None


def _serialize_asset(asset: MediaAsset, variants: list[MediaVariant]) -> dict:
    return {
        "public_id": _norm_uuid(asset.public_id),
        "sha256": asset.sha256,
        "kind": asset.kind,
        "relative_path": asset.relative_path,
        "mime_type": asset.mime_type,
        "extension": asset.extension,
        "byte_size": asset.byte_size,
        "width": asset.width,
        "height": asset.height,
        "duration_ms": asset.duration_ms,
        "source_url": asset.source_url,
        "first_seen_at": _dt_str(asset.first_seen_at),
        "last_seen_at": _dt_str(asset.last_seen_at),
        "download_status": asset.download_status,
        "process_status": asset.process_status,
        "error_message": asset.error_message,
        "variants": [
            {
                "preset": v.preset,
                "format": v.format,
                "width": v.width,
                "relative_path": v.relative_path,
                "byte_size": v.byte_size,
                "status": v.status,
                "error_message": v.error_message,
            }
            for v in variants
        ],
    }


def _extract_detail_media_relpaths(detail: SpuDetail | None) -> set[str]:
    if detail is None:
        return set()
    blob = json.dumps(detail.content_sections, ensure_ascii=False) + " " + json.dumps(
        detail.spec_options, ensure_ascii=False
    )
    return set(_MEDIA_URL_RE.findall(blob))


def export_spu_records(public_ids: list[str]) -> tuple[list[dict], dict]:
    """Build self-contained export dicts for the requested SPU public_ids."""

    normalized_requested = [_norm_uuid(p) for p in public_ids]
    requested_set = set(normalized_requested)

    spus = list(
        Spu.objects.filter(public_id__in=normalized_requested)
        .select_related(
            "brand",
            "local_category",
            "product_category__catalog",
            "product_category__parent__catalog",
        )
        .order_by("pk")
    )
    spu_by_pub = {_norm_uuid(s.public_id): s for s in spus}
    ordered_spus = [spu_by_pub[p] for p in normalized_requested if p in spu_by_pub]
    missing_requested = sorted(requested_set - set(spu_by_pub.keys()))
    spu_pks = [s.pk for s in ordered_spus]

    # Preload related objects in bulk to keep export fast.
    en_trans_by_spu: dict[int, SpuTranslation] = {
        t.spu_id: t
        for t in SpuTranslation.objects.filter(
            spu_id__in=spu_pks, locale=ALLOWED_SOURCE_LOCALE
        )
    }

    spu_ids_by_spu: dict[int, list[SpuSourceIdentity]] = {}
    for si in SpuSourceIdentity.objects.filter(spu_id__in=spu_pks).select_related(
        "source_category__catalog"
    ).order_by("pk"):
        spu_ids_by_spu.setdefault(si.spu_id, []).append(si)

    skus = list(Sku.objects.filter(spu_id__in=spu_pks).order_by("pk"))
    sku_pks = [k.pk for k in skus]
    skus_by_spu: dict[int, list[Sku]] = {}
    for k in skus:
        skus_by_spu.setdefault(k.spu_id, []).append(k)

    sku_ids_by_sku: dict[int, list[SkuSourceIdentity]] = {}
    for si in SkuSourceIdentity.objects.filter(sku_id__in=sku_pks).order_by("pk"):
        sku_ids_by_sku.setdefault(si.sku_id, []).append(si)

    offers = list(
        Offer.objects.filter(sku_id__in=sku_pks)
        .select_related("merchant", "market", "currency")
        .order_by("pk")
    )
    offer_pks = [o.pk for o in offers]
    offers_by_sku: dict[int, list[Offer]] = {}
    for o in offers:
        offers_by_sku.setdefault(o.sku_id, []).append(o)

    offer_ids_by_offer: dict[int, list[OfferSourceIdentity]] = {}
    for oi in OfferSourceIdentity.objects.filter(offer_id__in=offer_pks).order_by("pk"):
        offer_ids_by_offer.setdefault(oi.offer_id, []).append(oi)

    snapshots_by_offer: dict[int, list[PriceSnapshot]] = {}
    for ps in PriceSnapshot.objects.filter(offer_id__in=offer_pks).select_related("currency").order_by("pk"):
        snapshots_by_offer.setdefault(ps.offer_id, []).append(ps)

    ledgers_by_offer: dict[int, list[InventoryLedger]] = {}
    for il in InventoryLedger.objects.filter(offer_id__in=offer_pks).order_by("pk"):
        ledgers_by_offer.setdefault(il.offer_id, []).append(il)

    details_by_spu: dict[int, SpuDetail] = {
        d.spu_id: d for d in SpuDetail.objects.filter(spu_id__in=spu_pks)
    }

    videos_by_spu: dict[int, list[SpuVideo]] = {}
    for v in SpuVideo.objects.filter(spu_id__in=spu_pks).select_related("video", "poster").order_by(
        "sort_order", "pk"
    ):
        videos_by_spu.setdefault(v.spu_id, []).append(v)

    spu_ct = ContentType.objects.get_for_model(Spu)
    sku_ct = ContentType.objects.get_for_model(Sku)

    spu_usages_by_spu: dict[int, list[MediaUsage]] = {}
    for u in MediaUsage.objects.filter(content_type=spu_ct, object_id__in=spu_pks).select_related(
        "asset"
    ).order_by("sort_order", "pk"):
        spu_usages_by_spu.setdefault(u.object_id, []).append(u)

    sku_usages_by_sku: dict[int, list[MediaUsage]] = {}
    for u in MediaUsage.objects.filter(content_type=sku_ct, object_id__in=sku_pks).select_related(
        "asset"
    ).order_by("sort_order", "pk"):
        sku_usages_by_sku.setdefault(u.object_id, []).append(u)

    # Collect all referenced media assets (usages + videos + detail /media/ URLs).
    all_asset_pks: set[int] = set()
    for usages in spu_usages_by_spu.values():
        all_asset_pks.update(u.asset_id for u in usages)
    for usages in sku_usages_by_sku.values():
        all_asset_pks.update(u.asset_id for u in usages)
    for vids in videos_by_spu.values():
        for v in vids:
            all_asset_pks.add(v.video_id)
            if v.poster_id:
                all_asset_pks.add(v.poster_id)

    detail_relpaths_by_spu: dict[int, set[str]] = {}
    all_detail_relpaths: set[str] = set()
    for spu_pk, detail in details_by_spu.items():
        paths = _extract_detail_media_relpaths(detail)
        detail_relpaths_by_spu[spu_pk] = paths
        all_detail_relpaths.update(paths)

    assets_by_relpath: dict[str, MediaAsset] = {}
    if all_detail_relpaths:
        for asset in MediaAsset.objects.filter(relative_path__in=all_detail_relpaths):
            assets_by_relpath[asset.relative_path] = asset
            all_asset_pks.add(asset.pk)

    assets_by_pk: dict[int, MediaAsset] = {
        a.pk: a for a in MediaAsset.objects.filter(pk__in=all_asset_pks)
    }
    variants_by_asset: dict[int, list[MediaVariant]] = {}
    for mv in MediaVariant.objects.filter(asset_id__in=all_asset_pks).order_by("pk"):
        variants_by_asset.setdefault(mv.asset_id, []).append(mv)

    records: list[dict] = []
    counts = {
        "spu": 0,
        "sku": 0,
        "offer": 0,
        "spu_detail": 0,
        "spu_video": 0,
        "spu_source_identity": 0,
        "sku_source_identity": 0,
        "offer_source_identity": 0,
        "spu_translation_en_gb": 0,
        "spu_media_usage": 0,
        "sku_media_usage": 0,
        "price_snapshot": 0,
        "inventory_ledger": 0,
        "media_asset_distinct": len(assets_by_pk),
        "missing_requested_spus": len(missing_requested),
    }

    for spu in ordered_spus:
        counts["spu"] += 1
        spu_asset_pks: set[int] = set()

        brand_data = None
        if spu.brand is not None:
            brand_data = {
                "name": spu.brand.name,
                "normalized_name": spu.brand.normalized_name,
                "slug": spu.brand.slug,
                "website_url": spu.brand.website_url,
                "status": spu.brand.status,
            }

        product_cat_data = None
        if spu.product_category is not None:
            pc = spu.product_category
            parent_data = None
            if pc.parent is not None:
                parent_data = {
                    "source_system": pc.parent.catalog.source_system,
                    "source_id": pc.parent.source_id,
                    "name": pc.parent.name,
                    "depth": pc.parent.depth,
                    "path": pc.parent.path,
                }
            product_cat_data = {
                "source_system": pc.catalog.source_system,
                "source_id": pc.source_id,
                "name": pc.name,
                "depth": pc.depth,
                "path": pc.path,
                "parent": parent_data,
            }

        en_trans = en_trans_by_spu.get(spu.pk)
        en_trans_data = None
        if en_trans is not None:
            counts["spu_translation_en_gb"] += 1
            en_trans_data = {
                "locale": ALLOWED_SOURCE_LOCALE,
                "title": en_trans.title,
                "subtitle": en_trans.subtitle,
                "description": en_trans.description,
            }

        spu_ident_list = []
        for si in spu_ids_by_spu.get(spu.pk, []):
            counts["spu_source_identity"] += 1
            src_cat = None
            if si.source_category is not None:
                src_cat = {
                    "source_system": si.source_category.catalog.source_system,
                    "source_id": si.source_category.source_id,
                }
            spu_ident_list.append(
                {
                    "source_system": si.source_system,
                    "source_id": si.source_id,
                    "source_url": si.source_url,
                    "source_category": src_cat,
                    "first_seen_at": _dt_str(si.first_seen_at),
                    "last_seen_at": _dt_str(si.last_seen_at),
                }
            )

        spu_usage_list = []
        for u in spu_usages_by_spu.get(spu.pk, []):
            counts["spu_media_usage"] += 1
            spu_asset_pks.add(u.asset_id)
            spu_usage_list.append(
                {
                    "asset_sha256": u.asset.sha256,
                    "role": u.role,
                    "sort_order": u.sort_order,
                }
            )

        sku_list = []
        for sku in skus_by_spu.get(spu.pk, []):
            counts["sku"] += 1
            sku_ident_list = []
            for si in sku_ids_by_sku.get(sku.pk, []):
                counts["sku_source_identity"] += 1
                sku_ident_list.append(
                    {
                        "source_system": si.source_system,
                        "source_id": si.source_id,
                        "source_url": si.source_url,
                        "first_seen_at": _dt_str(si.first_seen_at),
                        "last_seen_at": _dt_str(si.last_seen_at),
                    }
                )

            sku_usage_list = []
            for u in sku_usages_by_sku.get(sku.pk, []):
                counts["sku_media_usage"] += 1
                spu_asset_pks.add(u.asset_id)
                sku_usage_list.append(
                    {
                        "asset_sha256": u.asset.sha256,
                        "role": u.role,
                        "sort_order": u.sort_order,
                    }
                )

            offer_list = []
            for offer in offers_by_sku.get(sku.pk, []):
                counts["offer"] += 1
                offer_ident_list = []
                for oi in offer_ids_by_offer.get(offer.pk, []):
                    counts["offer_source_identity"] += 1
                    offer_ident_list.append(
                        {
                            "source_system": oi.source_system,
                            "source_id": oi.source_id,
                            "source_url": oi.source_url,
                            "first_seen_at": _dt_str(oi.first_seen_at),
                            "last_seen_at": _dt_str(oi.last_seen_at),
                        }
                    )

                ps_list = []
                for ps in snapshots_by_offer.get(offer.pk, []):
                    counts["price_snapshot"] += 1
                    ps_list.append(
                        {
                            "currency_code": ps.currency.code,
                            "current_price": _dec_str(ps.current_price),
                            "list_price": _dec_str(ps.list_price),
                            "promotion_label": ps.promotion_label,
                            "observed_at": _dt_str(ps.observed_at),
                            "source_url": ps.source_url,
                        }
                    )

                il_list = []
                for il in ledgers_by_offer.get(offer.pk, []):
                    counts["inventory_ledger"] += 1
                    il_list.append(
                        {
                            "quantity_delta": il.quantity_delta,
                            "balance_after": il.balance_after,
                            "reason": il.reason,
                            "idempotency_key": il.idempotency_key,
                            "reference_type": il.reference_type,
                            "reference_id": il.reference_id,
                            "note": il.note,
                        }
                    )

                offer_list.append(
                    {
                        "public_id": _norm_uuid(offer.public_id),
                        "merchant_public_id": offer.merchant.public_id,
                        "merchant_slug": offer.merchant.slug,
                        "merchant_display_name": offer.merchant.display_name,
                        "market_code": offer.market.code,
                        "currency_code": offer.currency.code,
                        "current_price": _dec_str(offer.current_price),
                        "list_price": _dec_str(offer.list_price),
                        "promotion_label": offer.promotion_label,
                        "local_inventory": offer.local_inventory,
                        "source_availability": offer.source_availability,
                        "cost_price": _dec_str(offer.cost_price),
                        "listed_at": _dt_str(offer.listed_at),
                        "removed_at": _dt_str(offer.removed_at),
                        "removed_by_platform": offer.removed_by_platform,
                        "suspected_stale_since": _dt_str(offer.suspected_stale_since),
                        "stale_confirmations": offer.stale_confirmations,
                        "status": offer.status,
                        "source_identities": offer_ident_list,
                        "price_snapshots": ps_list,
                        "inventory_ledgers": il_list,
                    }
                )

            sku_list.append(
                {
                    "public_id": _norm_uuid(sku.public_id),
                    "specification": sku.specification,
                    "specification_signature": sku.specification_signature,
                    "gtin": sku.gtin,
                    "merchant_sku": sku.merchant_sku,
                    "weight_grams": _dec_str(sku.weight_grams),
                    "length_mm": sku.length_mm,
                    "width_mm": sku.width_mm,
                    "height_mm": sku.height_mm,
                    "status": sku.status,
                    "specification_merge_managed": sku.specification_merge_managed,
                    "source_identities": sku_ident_list,
                    "media_usages": sku_usage_list,
                    "offers": offer_list,
                }
            )

        detail = details_by_spu.get(spu.pk)
        detail_data = None
        if detail is not None:
            counts["spu_detail"] += 1
            for relpath in detail_relpaths_by_spu.get(spu.pk, set()):
                asset = assets_by_relpath.get(relpath)
                if asset is not None:
                    spu_asset_pks.add(asset.pk)
            detail_data = {
                "content_sections": detail.content_sections,
                "content_source": detail.content_source,
                "specification_tables": detail.specification_tables,
                "specifications": detail.specifications,
                "spec_options": detail.spec_options,
                "ai_summary": detail.ai_summary,
                "ai_summary_title": detail.ai_summary_title,
                "ai_summary_tags": detail.ai_summary_tags,
                "rating_average": _dec_str(detail.rating_average),
                "rating_count": detail.rating_count,
                "rating_distribution": detail.rating_distribution,
                "sale_amount": detail.sale_amount,
                "comment_count_display": detail.comment_count_display,
                "source_observed_at": _dt_str(detail.source_observed_at),
            }

        video_list = []
        for v in videos_by_spu.get(spu.pk, []):
            counts["spu_video"] += 1
            spu_asset_pks.add(v.video_id)
            if v.poster_id:
                spu_asset_pks.add(v.poster_id)
            video_list.append(
                {
                    "video_sha256": v.video.sha256,
                    "poster_sha256": v.poster.sha256 if v.poster else None,
                    "duration_ms": v.duration_ms,
                    "source_video_id": v.source_video_id,
                    "source_url": v.source_url,
                    "sort_order": v.sort_order,
                }
            )

        media_assets_data = [
            _serialize_asset(assets_by_pk[apk], variants_by_asset.get(apk, []))
            for apk in sorted(spu_asset_pks)
            if apk in assets_by_pk
        ]

        records.append(
            {
                "spu": {
                    "public_id": _norm_uuid(spu.public_id),
                    "brand": brand_data,
                    "local_category_slug": (
                        spu.local_category.slug if spu.local_category is not None else None
                    ),
                    "product_category": product_cat_data,
                    "model_number": spu.model_number,
                    "gtin": spu.gtin,
                    "status": spu.status,
                    "cost_price": _dec_str(spu.cost_price),
                    "retail_price": _dec_str(spu.retail_price),
                    "is_activity": spu.is_activity,
                    "merchant_category": spu.merchant_category,
                    "description": spu.description,
                    "image_urls": spu.image_urls,
                    "specs": spu.specs,
                },
                "spu_translation_en_gb": en_trans_data,
                "spu_source_identities": spu_ident_list,
                "spu_media_usages": spu_usage_list,
                "skus": sku_list,
                "spu_detail": detail_data,
                "spu_videos": video_list,
                "media_assets": media_assets_data,
            }
        )

    return records, counts


class Command(BaseCommand):
    help = "Export dev-only SPUs and related master data to JSONL for sync_products_from_dev_20261202."

    def add_arguments(self, parser):
        parser.add_argument(
            "--gap-file",
            required=True,
            help="Path to gap.json containing 'dev_only_spu_public_ids' (or a JSON list of public_ids).",
        )
        parser.add_argument(
            "--out",
            required=True,
            help="Output JSONL file path.",
        )

    def handle(self, *args, **options):
        gap_path = Path(options["gap_file"]).expanduser().resolve()
        if not gap_path.exists():
            raise CommandError(f"gap file not found: {gap_path}")

        raw = json.loads(gap_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and "dev_only_spu_public_ids" in raw:
            public_ids = list(raw["dev_only_spu_public_ids"])
        elif isinstance(raw, list):
            public_ids = list(raw)
        else:
            raise CommandError("gap file must be a list or dict with 'dev_only_spu_public_ids'.")

        records, counts = export_spu_records(public_ids)

        out_path = Path(options["out"]).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", encoding="utf-8", newline="\n") as fh:
            for rec in records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

        self.stdout.write(
            f"Exported {len(records)} SPUs to {out_path}\n"
            + json.dumps(counts, ensure_ascii=False, indent=2)
        )
