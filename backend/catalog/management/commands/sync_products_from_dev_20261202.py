"""Idempotent dev → prod product master-data sync (2026-12-02).

Reads a JSONL dump produced by ``export_products_for_sync_20261202`` and inserts
**only** dev-only SPUs (along with their SKUs, Offers, SpuDetail, SpuVideo,
all three source-identity tables, ``en-GB`` source title row, MediaAsset /
MediaVariant / MediaUsage, and search documents for newly created ACTIVE SPUs).

Hard safety guarantees:
- **Never modifies any existing SPU / SKU / Offer row** in the target database.
- **Never creates Merchants or LocalCategories**; unresolved ``local_category``
  slugs skip the entire SPU (listed in report); unresolved Offer merchants
  (matched by ``public_id`` first, then deterministic ``slug``) skip only that
  Offer (listed in report).
- **Never imports non-``en-GB`` translations** (zh/ja/ko/de/fr/nl excluded).
- **Batched ``transaction.atomic()``** (default 200 SPUs per batch) and fully
  idempotent: re-running skips already-existing SPU ``public_id``s with 0 writes.

Usage::

    # Dry-run (default, no DB writes)
    python manage.py sync_products_from_dev_20261202 \
        --map-file /tmp/dev_only_products.jsonl \
        --report /tmp/prod_prodsync_dryrun.json

    # Apply in 200-SPU atomic batches
    python manage.py sync_products_from_dev_20261202 \
        --map-file /tmp/dev_only_products.jsonl \
        --apply \
        --report /tmp/prod_prodsync_apply.json
"""

import json
import uuid
from collections import Counter
from decimal import Decimal
from pathlib import Path

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from catalog.models import (
    DELETED_PRODUCT_CATEGORY_SOURCE_IDS,
    Brand,
    LocalCategory,
    ProductCategory,
    Sku,
    SkuSourceIdentity,
    SourceCatalog,
    SourceCategory,
    Spu,
    SpuDetail,
    SpuSourceIdentity,
    SpuTranslation,
    SpuVideo,
    normalize_brand_name,
)
from catalog.product_services import _normalize_source_identity
from catalog.search_services import refresh_spu_search_documents
from media.models import MediaAsset, MediaUsage, MediaVariant
from merchants.models import Merchant
from offers.models import (
    Currency,
    InventoryLedger,
    Market,
    Offer,
    OfferSourceIdentity,
    PriceSnapshot,
)

ALLOWED_SOURCE_LOCALE = "en-GB"
DEFAULT_BATCH_SIZE = 200


def _norm_uuid(value) -> str:
    return str(value).replace("-", "").lower()


def _to_uuid(value: str) -> uuid.UUID:
    return uuid.UUID(_norm_uuid(value))


def _to_dec(value) -> Decimal | None:
    if value is None or value == "":
        return None
    return Decimal(str(value))


def _to_dt(value, *, default=None):
    if not value:
        return default
    parsed = parse_datetime(str(value))
    if parsed is None:
        return default
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def _load_records(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text.startswith("["):
        data = json.loads(text)
        if not isinstance(data, list):
            raise CommandError("JSON map file must be an array or JSONL.")
        return data
    records = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            records.append(json.loads(stripped))
        except json.JSONDecodeError as exc:
            raise CommandError(f"Invalid JSON on line {lineno} of {path}: {exc}") from exc
    return records


def _resolve_brand_for_sync(
    brand_data: dict | None,
    *,
    brands_by_norm: dict[str, Brand],
    brands_by_slug: dict[str, Brand],
    apply: bool,
    counters: Counter,
) -> Brand | None:
    if not brand_data:
        return None
    norm = normalize_brand_name(brand_data.get("name") or brand_data.get("normalized_name") or "")
    if not norm:
        return None
    existing = brands_by_norm.get(norm)
    if existing is not None:
        return existing
    slug = (brand_data.get("slug") or "").strip()[:120]
    if slug and slug in brands_by_slug:
        return brands_by_slug[slug]

    counters["brand_new"] += 1
    if not apply:
        return None

    candidate_slug = slug or "brand"
    if Brand.objects.filter(slug=candidate_slug).exists():
        suffix = uuid.uuid4().hex[:6]
        candidate_slug = f"{candidate_slug[:113]}-{suffix}"
    brand = Brand.objects.create(
        name=brand_data["name"],
        slug=candidate_slug,
        website_url=brand_data.get("website_url") or "",
        status=brand_data.get("status") or Brand.Status.ACTIVE,
    )
    brands_by_norm[brand.normalized_name] = brand
    brands_by_slug[brand.slug] = brand
    return brand


def _resolve_product_category_for_sync(
    pc_data: dict | None,
    *,
    catalogs_by_sys: dict[str, SourceCatalog],
    prod_cats_by_key: dict[tuple[str, str], ProductCategory],
    apply: bool,
    counters: Counter,
    warnings: list[dict],
    spu_pub: str,
) -> ProductCategory | None:
    if not pc_data:
        return None
    sys_name = (pc_data.get("source_system") or "").strip().casefold()
    source_id = str(pc_data.get("source_id") or "").strip()
    if not sys_name or not source_id:
        return None

    # Respect 0ed anti-resurrection rule: deleted product_category nodes map to parent.
    if source_id in DELETED_PRODUCT_CATEGORY_SOURCE_IDS:
        parent_data = pc_data.get("parent")
        if parent_data:
            return _resolve_product_category_for_sync(
                parent_data,
                catalogs_by_sys=catalogs_by_sys,
                prod_cats_by_key=prod_cats_by_key,
                apply=apply,
                counters=counters,
                warnings=warnings,
                spu_pub=spu_pub,
            )
        return None

    existing = prod_cats_by_key.get((sys_name, source_id))
    if existing is not None:
        return existing

    catalog = catalogs_by_sys.get(sys_name)
    if catalog is None:
        warnings.append(
            {
                "spu_public_id": spu_pub,
                "reason": "missing_source_catalog_for_product_category",
                "source_system": sys_name,
                "source_id": source_id,
            }
        )
        return None

    parent_obj = None
    parent_data = pc_data.get("parent")
    if parent_data:
        parent_obj = _resolve_product_category_for_sync(
            parent_data,
            catalogs_by_sys=catalogs_by_sys,
            prod_cats_by_key=prod_cats_by_key,
            apply=apply,
            counters=counters,
            warnings=warnings,
            spu_pub=spu_pub,
        )

    counters["product_category_new"] += 1
    if not apply:
        # Track placeholder in dry-run so duplicate missing nodes are counted once.
        prod_cats_by_key[(sys_name, source_id)] = None  # type: ignore[assignment]
        return None

    node, _ = ProductCategory.objects.get_or_create(
        catalog=catalog,
        source_id=source_id,
        defaults={
            "parent": parent_obj,
            "name": pc_data.get("name") or source_id,
            "depth": int(pc_data.get("depth") or (1 if parent_obj else 0)),
            "path": pc_data.get("path") or f"/{source_id}/",
        },
    )
    prod_cats_by_key[(sys_name, source_id)] = node
    return node


def run_product_sync(
    records: list[dict],
    *,
    apply: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict:
    """Validate and optionally import dev-only SPU records in atomic batches."""

    now = timezone.now()

    # Load lookup tables once from target DB.
    existing_spu_pubs = {_norm_uuid(x) for x in Spu.objects.values_list("public_id", flat=True)}
    existing_sku_pubs = {_norm_uuid(x) for x in Sku.objects.values_list("public_id", flat=True)}
    existing_offer_pubs = {_norm_uuid(x) for x in Offer.objects.values_list("public_id", flat=True)}
    existing_spu_src = {
        (s.strip().casefold(), sid.strip())
        for s, sid in SpuSourceIdentity.objects.values_list("source_system", "source_id")
    }
    existing_sku_src = {
        (s.strip().casefold(), sid.strip())
        for s, sid in SkuSourceIdentity.objects.values_list("source_system", "source_id")
    }
    existing_offer_src = {
        (s.strip().casefold(), sid.strip())
        for s, sid in OfferSourceIdentity.objects.values_list("source_system", "source_id")
    }

    local_cats_by_slug = {c.slug: c for c in LocalCategory.objects.all()}
    merchants_by_pub = {m.public_id: m for m in Merchant.objects.all()}
    merchants_by_slug = {m.slug: m for m in Merchant.objects.all()}
    markets_by_code = {m.code: m for m in Market.objects.all()}
    currencies_by_code = {c.code: c for c in Currency.objects.all()}
    catalogs_by_sys = {c.source_system.strip().casefold(): c for c in SourceCatalog.objects.all()}
    source_cats_by_key = {
        (sc.catalog.source_system.strip().casefold(), sc.source_id.strip()): sc
        for sc in SourceCategory.objects.select_related("catalog").all()
    }
    prod_cats_by_key = {
        (pc.catalog.source_system.strip().casefold(), pc.source_id.strip()): pc
        for pc in ProductCategory.objects.select_related("catalog").all()
    }
    brands_by_norm = {b.normalized_name: b for b in Brand.objects.all()}
    brands_by_slug = {b.slug: b for b in Brand.objects.all()}

    # Pre-index media assets referenced across all records.
    needed_sha256s: set[str] = set()
    needed_relpaths: set[str] = set()
    needed_variant_relpaths: set[str] = set()
    for rec in records:
        for asset in rec.get("media_assets") or []:
            if asset.get("sha256"):
                needed_sha256s.add(asset["sha256"])
            if asset.get("relative_path"):
                needed_relpaths.add(asset["relative_path"])
            for v in asset.get("variants") or []:
                if v.get("relative_path"):
                    needed_variant_relpaths.add(v["relative_path"])

    assets_by_sha: dict[str, MediaAsset] = {}
    assets_by_relpath: dict[str, MediaAsset] = {}
    if needed_sha256s or needed_relpaths:
        for a in MediaAsset.objects.filter(sha256__in=needed_sha256s):
            assets_by_sha[a.sha256] = a
            assets_by_relpath[a.relative_path] = a
        missing_rel = needed_relpaths - set(assets_by_relpath.keys())
        if missing_rel:
            for a in MediaAsset.objects.filter(relative_path__in=missing_rel):
                assets_by_sha[a.sha256] = a
                assets_by_relpath[a.relative_path] = a

    existing_variant_relpaths: set[str] = set()
    if needed_variant_relpaths:
        existing_variant_relpaths = set(
            MediaVariant.objects.filter(relative_path__in=needed_variant_relpaths).values_list(
                "relative_path", flat=True
            )
        )
    existing_variant_keys: set[tuple[int, str, str]] = set()
    if assets_by_sha:
        existing_variant_keys = set(
            MediaVariant.objects.filter(asset_id__in=[a.pk for a in assets_by_sha.values()]).values_list(
                "asset_id", "preset", "format"
            )
        )

    spu_ct = ContentType.objects.get_for_model(Spu)
    sku_ct = ContentType.objects.get_for_model(Sku)

    counters: Counter = Counter()
    skipped_spus: list[dict] = []
    skipped_offers: list[dict] = []
    warnings: list[dict] = []
    created_spu_public_ids: list[str] = []
    seen_dryrun_assets: set[str] = set()
    seen_dryrun_variants: set[str] = set()
    merchant_match_mode: Counter = Counter()

    def _resolve_merchant(offer_data: dict) -> Merchant | None:
        mpub = (offer_data.get("merchant_public_id") or "").strip()
        if mpub and mpub in merchants_by_pub:
            merchant_match_mode["public_id"] += 1
            return merchants_by_pub[mpub]
        mslug = (offer_data.get("merchant_slug") or "").strip()
        if mslug and mslug in merchants_by_slug:
            merchant_match_mode["slug"] += 1
            return merchants_by_slug[mslug]
        return None

    def _process_one_spu(rec: dict) -> None:
        spu_data = rec["spu"]
        spu_pub = _norm_uuid(spu_data["public_id"])

        # 1. Idempotency: already exists in target DB -> skip completely.
        if spu_pub in existing_spu_pubs:
            counters["spu_skipped_already_exists"] += 1
            return

        # 2. LocalCategory slug resolution.
        local_cat_slug = spu_data.get("local_category_slug")
        local_cat_obj = None
        if local_cat_slug:
            local_cat_obj = local_cats_by_slug.get(local_cat_slug)
            if local_cat_obj is None:
                counters["spu_skipped_missing_local_category"] += 1
                skipped_spus.append(
                    {
                        "spu_public_id": spu_pub,
                        "reason": "missing_local_category",
                        "local_category_slug": local_cat_slug,
                    }
                )
                return

        # 3. SpuSourceIdentity collision check (never collide with existing SPU).
        spu_idents = rec.get("spu_source_identities") or []
        norm_spu_idents = []
        for si in spu_idents:
            sys_n, sid_n = _normalize_source_identity(si["source_system"], si["source_id"])
            if (sys_n, sid_n) in existing_spu_src:
                counters["spu_skipped_source_identity_conflict"] += 1
                skipped_spus.append(
                    {
                        "spu_public_id": spu_pub,
                        "reason": "spu_source_identity_conflict",
                        "source_system": sys_n,
                        "source_id": sid_n,
                    }
                )
                return
            norm_spu_idents.append((sys_n, sid_n, si))

        # 4. Brand & ProductCategory resolution.
        brand_obj = _resolve_brand_for_sync(
            spu_data.get("brand"),
            brands_by_norm=brands_by_norm,
            brands_by_slug=brands_by_slug,
            apply=apply,
            counters=counters,
        )
        prod_cat_obj = _resolve_product_category_for_sync(
            spu_data.get("product_category"),
            catalogs_by_sys=catalogs_by_sys,
            prod_cats_by_key=prod_cats_by_key,
            apply=apply,
            counters=counters,
            warnings=warnings,
            spu_pub=spu_pub,
        )

        # 5. Create SPU (or count in dry-run).
        spu_obj = None
        if apply:
            spu_obj = Spu.objects.create(
                public_id=_to_uuid(spu_pub),
                brand=brand_obj,
                local_category=local_cat_obj,
                product_category=prod_cat_obj,
                model_number=spu_data.get("model_number") or "",
                gtin=spu_data.get("gtin") or "",
                status=spu_data.get("status") or Spu.Status.DRAFT,
                # 2026-12-02（用户拍板）：**不搬 dev 的 cost_price**。
                # 成本价必须由「目标环境的商家折扣」推导，否则两个环境折扣不同时，
                # 同步会把 dev 的折扣结果写进产线，导致商家端成本与自身折扣不一致。
                cost_price=None,
                retail_price=_to_dec(spu_data.get("retail_price")),
                is_activity=bool(spu_data.get("is_activity", False)),
                merchant_category=spu_data.get("merchant_category") or "",
                description=spu_data.get("description") or "",
                image_urls=spu_data.get("image_urls") or [],
                specs=spu_data.get("specs") or [],
            )
        existing_spu_pubs.add(spu_pub)
        created_spu_public_ids.append(spu_pub)
        counters["spu_created"] += 1

        # 6. en-GB source translation ONLY.
        en_trans = rec.get("spu_translation_en_gb")
        if en_trans:
            locale_code = (en_trans.get("locale") or "").strip()
            if locale_code != ALLOWED_SOURCE_LOCALE:
                warnings.append(
                    {
                        "spu_public_id": spu_pub,
                        "reason": "rejected_non_en_gb_translation",
                        "locale": locale_code,
                    }
                )
            else:
                if apply:
                    SpuTranslation.objects.create(
                        spu=spu_obj,
                        locale=ALLOWED_SOURCE_LOCALE,
                        title=(en_trans.get("title") or "").strip(),
                        subtitle=en_trans.get("subtitle") or "",
                        description=en_trans.get("description") or "",
                    )
                counters["spu_translation_en_gb_created"] += 1

        # 7. SpuSourceIdentity rows.
        for sys_n, sid_n, si in norm_spu_idents:
            src_cat_obj = None
            src_cat_data = si.get("source_category")
            if src_cat_data:
                sc_key = (
                    (src_cat_data.get("source_system") or "").strip().casefold(),
                    str(src_cat_data.get("source_id") or "").strip(),
                )
                src_cat_obj = source_cats_by_key.get(sc_key)
                if src_cat_obj is None:
                    warnings.append(
                        {
                            "spu_public_id": spu_pub,
                            "reason": "missing_source_category",
                            "source_system": sc_key[0],
                            "source_id": sc_key[1],
                        }
                    )
            if apply:
                SpuSourceIdentity.objects.create(
                    spu=spu_obj,
                    source_system=sys_n,
                    source_id=sid_n,
                    source_url=si.get("source_url") or "",
                    source_category=src_cat_obj,
                    first_seen_at=_to_dt(si.get("first_seen_at"), default=now),
                    last_seen_at=_to_dt(si.get("last_seen_at"), default=now),
                )
            existing_spu_src.add((sys_n, sid_n))
            counters["spu_source_identity_created"] += 1

        # 8. MediaAsset & MediaVariant rows (reused by sha256/relative_path if already present).
        local_asset_map: dict[str, MediaAsset] = {}
        for asset_data in rec.get("media_assets") or []:
            sha = asset_data["sha256"]
            rel = asset_data["relative_path"]
            asset_obj = assets_by_sha.get(sha) or assets_by_relpath.get(rel)
            if asset_obj is not None:
                counters["media_asset_reused"] += 1
                local_asset_map[sha] = asset_obj
            else:
                if sha not in seen_dryrun_assets:
                    counters["media_asset_created"] += 1
                    seen_dryrun_assets.add(sha)
                if apply:
                    cand_pub = _to_uuid(asset_data["public_id"])
                    if MediaAsset.objects.filter(public_id=cand_pub).exists():
                        cand_pub = uuid.uuid4()
                    asset_obj = MediaAsset.objects.create(
                        public_id=cand_pub,
                        sha256=sha,
                        kind=asset_data["kind"],
                        relative_path=rel,
                        mime_type=asset_data.get("mime_type") or "",
                        extension=asset_data.get("extension") or "",
                        byte_size=int(asset_data.get("byte_size") or 0),
                        width=asset_data.get("width"),
                        height=asset_data.get("height"),
                        duration_ms=asset_data.get("duration_ms"),
                        source_url=asset_data.get("source_url") or "",
                        first_seen_at=_to_dt(asset_data.get("first_seen_at"), default=now),
                        last_seen_at=_to_dt(asset_data.get("last_seen_at"), default=now),
                        download_status=asset_data.get("download_status")
                        or MediaAsset.DownloadStatus.DOWNLOADED,
                        process_status=asset_data.get("process_status")
                        or MediaAsset.ProcessStatus.PROCESSED,
                        error_message=asset_data.get("error_message") or "",
                    )
                    assets_by_sha[sha] = asset_obj
                    assets_by_relpath[rel] = asset_obj
                    local_asset_map[sha] = asset_obj

            for v_data in asset_data.get("variants") or []:
                v_rel = v_data["relative_path"]
                if v_rel in existing_variant_relpaths or v_rel in seen_dryrun_variants:
                    continue
                if asset_obj is not None and (
                    asset_obj.pk,
                    v_data["preset"],
                    v_data["format"],
                ) in existing_variant_keys:
                    continue
                counters["media_variant_created"] += 1
                seen_dryrun_variants.add(v_rel)
                if apply and asset_obj is not None:
                    mv = MediaVariant.objects.create(
                        asset=asset_obj,
                        preset=v_data["preset"],
                        format=v_data["format"],
                        width=int(v_data.get("width") or 0),
                        relative_path=v_rel,
                        byte_size=int(v_data.get("byte_size") or 0),
                        status=v_data.get("status") or MediaVariant.Status.READY,
                        error_message=v_data.get("error_message") or "",
                    )
                    existing_variant_relpaths.add(v_rel)
                    existing_variant_keys.add((asset_obj.pk, mv.preset, mv.format))

        # 9. SPU MediaUsage rows.
        for u in rec.get("spu_media_usages") or []:
            sha = u["asset_sha256"]
            if apply:
                asset_obj = local_asset_map.get(sha) or assets_by_sha.get(sha)
                if asset_obj is None:
                    warnings.append(
                        {"spu_public_id": spu_pub, "reason": "missing_media_asset", "sha256": sha}
                    )
                    continue
                MediaUsage.objects.get_or_create(
                    asset=asset_obj,
                    content_type=spu_ct,
                    object_id=spu_obj.pk,
                    role=u["role"],
                    defaults={"sort_order": int(u.get("sort_order") or 0)},
                )
            counters["spu_media_usage_created"] += 1

        # 10. SpuDetail row.
        detail_data = rec.get("spu_detail")
        if detail_data:
            if apply:
                SpuDetail.objects.create(
                    spu=spu_obj,
                    content_sections=detail_data.get("content_sections") or [],
                    content_source=detail_data.get("content_source")
                    or SpuDetail.ContentSource.CRAWLER,
                    specification_tables=detail_data.get("specification_tables") or [],
                    specifications=detail_data.get("specifications") or [],
                    spec_options=detail_data.get("spec_options") or [],
                    ai_summary=detail_data.get("ai_summary") or "",
                    ai_summary_title=detail_data.get("ai_summary_title") or "",
                    ai_summary_tags=detail_data.get("ai_summary_tags") or [],
                    rating_average=_to_dec(detail_data.get("rating_average")),
                    rating_count=int(detail_data.get("rating_count") or 0),
                    rating_distribution=detail_data.get("rating_distribution") or {},
                    sale_amount=detail_data.get("sale_amount") or "",
                    comment_count_display=detail_data.get("comment_count_display") or "",
                    source_observed_at=_to_dt(detail_data.get("source_observed_at")),
                )
            counters["spu_detail_created"] += 1

        # 11. SpuVideo rows.
        for v in rec.get("spu_videos") or []:
            if apply:
                vid_asset = local_asset_map.get(v["video_sha256"]) or assets_by_sha.get(
                    v["video_sha256"]
                )
                if vid_asset is None:
                    warnings.append(
                        {
                            "spu_public_id": spu_pub,
                            "reason": "missing_video_asset",
                            "sha256": v["video_sha256"],
                        }
                    )
                    continue
                poster_sha = v.get("poster_sha256")
                poster_asset = (
                    (local_asset_map.get(poster_sha) or assets_by_sha.get(poster_sha))
                    if poster_sha
                    else None
                )
                SpuVideo.objects.create(
                    spu=spu_obj,
                    video=vid_asset,
                    poster=poster_asset,
                    duration_ms=v.get("duration_ms"),
                    source_video_id=v.get("source_video_id") or "",
                    source_url=v.get("source_url") or "",
                    sort_order=int(v.get("sort_order") or 0),
                )
            counters["spu_video_created"] += 1

        # 12. SKUs + SkuSourceIdentity + SKU MediaUsage + Offers + OfferSourceIdentity.
        has_active_offer = False
        for sku_data in rec.get("skus") or []:
            sku_pub = _norm_uuid(sku_data["public_id"])
            if sku_pub in existing_sku_pubs:
                counters["sku_skipped_already_exists"] += 1
                continue

            sku_obj = None
            if apply:
                sku_obj = Sku.objects.create(
                    public_id=_to_uuid(sku_pub),
                    spu=spu_obj,
                    specification=sku_data.get("specification") or {},
                    specification_signature=sku_data["specification_signature"],
                    gtin=sku_data.get("gtin") or "",
                    merchant_sku=sku_data.get("merchant_sku") or "",
                    weight_grams=_to_dec(sku_data.get("weight_grams")),
                    length_mm=sku_data.get("length_mm"),
                    width_mm=sku_data.get("width_mm"),
                    height_mm=sku_data.get("height_mm"),
                    status=sku_data.get("status") or Sku.Status.ACTIVE,
                    specification_merge_managed=bool(
                        sku_data.get("specification_merge_managed", False)
                    ),
                )
            existing_sku_pubs.add(sku_pub)
            counters["sku_created"] += 1

            for si in sku_data.get("source_identities") or []:
                sys_n, sid_n = _normalize_source_identity(si["source_system"], si["source_id"])
                if (sys_n, sid_n) in existing_sku_src:
                    warnings.append(
                        {
                            "spu_public_id": spu_pub,
                            "sku_public_id": sku_pub,
                            "reason": "sku_source_identity_conflict",
                            "source_system": sys_n,
                            "source_id": sid_n,
                        }
                    )
                    continue
                if apply:
                    SkuSourceIdentity.objects.create(
                        sku=sku_obj,
                        source_system=sys_n,
                        source_id=sid_n,
                        source_url=si.get("source_url") or "",
                        first_seen_at=_to_dt(si.get("first_seen_at"), default=now),
                        last_seen_at=_to_dt(si.get("last_seen_at"), default=now),
                    )
                existing_sku_src.add((sys_n, sid_n))
                counters["sku_source_identity_created"] += 1

            for u in sku_data.get("media_usages") or []:
                sha = u["asset_sha256"]
                if apply:
                    asset_obj = local_asset_map.get(sha) or assets_by_sha.get(sha)
                    if asset_obj is None:
                        warnings.append(
                            {
                                "spu_public_id": spu_pub,
                                "sku_public_id": sku_pub,
                                "reason": "missing_sku_media_asset",
                                "sha256": sha,
                            }
                        )
                        continue
                    MediaUsage.objects.get_or_create(
                        asset=asset_obj,
                        content_type=sku_ct,
                        object_id=sku_obj.pk,
                        role=u["role"],
                        defaults={"sort_order": int(u.get("sort_order") or 0)},
                    )
                counters["sku_media_usage_created"] += 1

            seen_offer_unique_keys: set[tuple[int, str, str]] = set()
            for offer_data in sku_data.get("offers") or []:
                offer_pub = _norm_uuid(offer_data["public_id"])
                if offer_pub in existing_offer_pubs:
                    counters["offer_skipped_already_exists"] += 1
                    continue

                merchant_obj = _resolve_merchant(offer_data)
                if merchant_obj is None:
                    counters["offer_skipped_missing_merchant"] += 1
                    skipped_offers.append(
                        {
                            "spu_public_id": spu_pub,
                            "sku_public_id": sku_pub,
                            "offer_public_id": offer_pub,
                            "reason": "missing_merchant",
                            "merchant_public_id": offer_data.get("merchant_public_id") or "",
                            "merchant_slug": offer_data.get("merchant_slug") or "",
                            "merchant_display_name": offer_data.get("merchant_display_name") or "",
                            "status": offer_data.get("status") or "",
                        }
                    )
                    continue

                market_obj = markets_by_code.get(offer_data["market_code"])
                currency_obj = currencies_by_code.get(offer_data["currency_code"])
                if market_obj is None or currency_obj is None:
                    counters["offer_skipped_missing_market_or_currency"] += 1
                    skipped_offers.append(
                        {
                            "spu_public_id": spu_pub,
                            "sku_public_id": sku_pub,
                            "offer_public_id": offer_pub,
                            "reason": "missing_market_or_currency",
                            "market_code": offer_data.get("market_code"),
                            "currency_code": offer_data.get("currency_code"),
                        }
                    )
                    continue

                uniq_key = (merchant_obj.pk, market_obj.code, currency_obj.code)
                if uniq_key in seen_offer_unique_keys:
                    counters["offer_skipped_duplicate_key"] += 1
                    continue
                seen_offer_unique_keys.add(uniq_key)

                offer_obj = None
                if apply:
                    offer_obj = Offer.objects.create(
                        public_id=_to_uuid(offer_pub),
                        merchant=merchant_obj,
                        sku=sku_obj,
                        market=market_obj,
                        currency=currency_obj,
                        current_price=_to_dec(offer_data["current_price"]),
                        list_price=_to_dec(offer_data.get("list_price")),
                        promotion_label=offer_data.get("promotion_label") or "",
                        local_inventory=int(offer_data.get("local_inventory", 9999)),
                        source_availability=offer_data.get("source_availability")
                        or Offer.SourceAvailability.UNKNOWN,
                        # 同上：成本价留空，由同步结束后的 reprice 按目标环境折扣重算。
                        cost_price=None,
                        listed_at=_to_dt(offer_data.get("listed_at")),
                        removed_at=_to_dt(offer_data.get("removed_at")),
                        removed_by_platform=bool(offer_data.get("removed_by_platform", False)),
                        suspected_stale_since=_to_dt(offer_data.get("suspected_stale_since")),
                        stale_confirmations=int(offer_data.get("stale_confirmations") or 0),
                        status=offer_data.get("status") or Offer.Status.DRAFT,
                    )
                existing_offer_pubs.add(offer_pub)
                counters["offer_created"] += 1
                if (offer_data.get("status") or "") == Offer.Status.ACTIVE:
                    has_active_offer = True

                for oi in offer_data.get("source_identities") or []:
                    sys_n, sid_n = _normalize_source_identity(oi["source_system"], oi["source_id"])
                    if (sys_n, sid_n) in existing_offer_src:
                        warnings.append(
                            {
                                "spu_public_id": spu_pub,
                                "offer_public_id": offer_pub,
                                "reason": "offer_source_identity_conflict",
                                "source_system": sys_n,
                                "source_id": sid_n,
                            }
                        )
                        continue
                    if apply:
                        OfferSourceIdentity.objects.create(
                            offer=offer_obj,
                            source_system=sys_n,
                            source_id=sid_n,
                            source_url=oi.get("source_url") or "",
                            first_seen_at=_to_dt(oi.get("first_seen_at"), default=now),
                            last_seen_at=_to_dt(oi.get("last_seen_at"), default=now),
                        )
                    existing_offer_src.add((sys_n, sid_n))
                    counters["offer_source_identity_created"] += 1

                for ps in offer_data.get("price_snapshots") or []:
                    ps_cur = currencies_by_code.get(ps["currency_code"])
                    if ps_cur is None:
                        continue
                    if apply:
                        PriceSnapshot.objects.get_or_create(
                            offer=offer_obj,
                            observed_at=_to_dt(ps["observed_at"], default=now),
                            defaults={
                                "currency": ps_cur,
                                "current_price": _to_dec(ps["current_price"]),
                                "list_price": _to_dec(ps.get("list_price")),
                                "promotion_label": ps.get("promotion_label") or "",
                                "source_url": ps.get("source_url") or "",
                            },
                        )
                    counters["price_snapshot_created"] += 1

                for il in offer_data.get("inventory_ledgers") or []:
                    if apply:
                        ikey = il.get("idempotency_key")
                        if ikey and InventoryLedger.objects.filter(idempotency_key=ikey).exists():
                            continue
                        InventoryLedger.objects.create(
                            offer=offer_obj,
                            quantity_delta=int(il["quantity_delta"]),
                            balance_after=int(il["balance_after"]),
                            reason=il["reason"],
                            idempotency_key=ikey,
                            reference_type=il.get("reference_type") or "",
                            reference_id=il.get("reference_id") or "",
                            note=il.get("note") or "",
                        )
                    counters["inventory_ledger_created"] += 1

        # 13. Rebuild search documents ONLY for newly created ACTIVE SPUs with ACTIVE offers.
        if (spu_data.get("status") or "") == Spu.Status.ACTIVE and has_active_offer:
            if apply:
                refresh_spu_search_documents(spu_obj)
            counters["search_doc_spus_rebuilt"] += 1

    # Execute in atomic batches.
    batch_size = max(1, int(batch_size))
    batches = 0
    for start in range(0, len(records), batch_size):
        chunk = records[start : start + batch_size]
        batches += 1
        if apply:
            with transaction.atomic():
                for rec in chunk:
                    _process_one_spu(rec)
        else:
            for rec in chunk:
                _process_one_spu(rec)

    return {
        "mode": "APPLY" if apply else "DRY_RUN",
        "input_records": len(records),
        "batches": batches,
        "batch_size": batch_size,
        "counts": dict(sorted(counters.items())),
        "merchant_match_mode": dict(merchant_match_mode),
        "skipped_spus_count": len(skipped_spus),
        "skipped_spus": skipped_spus,
        "skipped_offers_count": len(skipped_offers),
        "skipped_offers": skipped_offers,
        "warnings_count": len(warnings),
        "warnings": warnings[:100],
        "created_spu_public_ids": created_spu_public_ids,
    }


class Command(BaseCommand):
    help = "Sync dev-only SPU master data (SPU/SKU/Offer/Detail/Video/Identities/Media/en-GB) idempotently."

    def add_arguments(self, parser):
        parser.add_argument(
            "--map-file",
            required=True,
            help="Path to JSONL/JSON file produced by export_products_for_sync_20261202.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write changes to the database (default is DRY_RUN).",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=DEFAULT_BATCH_SIZE,
            help=f"SPUs per atomic transaction batch (default: {DEFAULT_BATCH_SIZE}).",
        )
        parser.add_argument(
            "--report",
            default="",
            help="Optional JSON report output path.",
        )

    def handle(self, *args, **options):
        map_path = Path(options["map_file"]).expanduser().resolve()
        if not map_path.exists():
            raise CommandError(f"map file not found: {map_path}")

        records = _load_records(map_path)
        apply = bool(options["apply"])
        report = run_product_sync(
            records,
            apply=apply,
            batch_size=options["batch_size"],
        )

        # 2026-12-02：cost_price 不再从 dev 搬，改为按**目标环境**的商家折扣重算。
        # 只重算本次新建的 SPU，避免把历史商品一起改写。
        if apply:
            from catalog.models import Spu  # noqa: PLC0415
            from merchant_ops.services import reprice_listed_offers  # noqa: PLC0415

            repriced = 0
            for public_id in report.get("created_spu_public_ids") or []:
                spu = Spu.objects.filter(public_id=public_id).first()
                if spu is not None:
                    repriced += reprice_listed_offers(spu=spu)
            report["repriced_offers"] = repriced

        if options["report"]:
            report_path = Path(options["report"]).expanduser().resolve()
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(
                json.dumps(report, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        summary = {k: v for k, v in report.items() if k != "created_spu_public_ids"}
        self.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2))
