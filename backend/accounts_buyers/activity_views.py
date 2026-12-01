import json

from django.http import JsonResponse
from django.utils import timezone

from accounts_buyers.models import Favourite, RecentlyViewed
from catalog.models import ProductSearchDocument, Spu
from common.platform_time import iso_platform
from offers.models import Market

PAGE_SIZE = 12
MAX_PAGE = 100


def _require_buyer(request):
    account = getattr(request, "buyer_account", None)
    if account is None:
        return None, JsonResponse(
            {
                "error": {"code": "AUTH_REQUIRED", "message": "Sign in required."},
                "request_id": getattr(request, "request_id", None),
            },
            status=401,
        )
    return account, None


def _serialize_cards(rows):
    # 收藏/最近浏览卡片需要商品图（真站心愿单卡 = 图 + 标题 + 价）。
    # 复用频道楼层的画廊解析（第一张 gallery 图，与请求 locale 无关）。
    from content.channel_module_services import _gallery_paths

    image_paths = _gallery_paths([row.spu_id for row in rows])
    market = Market.objects.filter(code="GB", is_active=True).first()
    # 评分/已售快照（ADR-0003）：批量取 SpuDetail，避免逐卡查库。
    from catalog.models import SpuDetail

    detail_stats = {
        row.spu_id: row
        for row in SpuDetail.objects.filter(spu_id__in={row.spu_id for row in rows}).only(
            "spu_id", "rating_average", "rating_count", "sale_amount"
        )
    }
    cards = []
    for row in rows:
        document = (
            ProductSearchDocument.objects.filter(spu=row.spu, market=market, is_searchable=True)
            .select_related("spu", "local_category")
            .first()
        )
        translation = row.spu.translations.order_by("pk").first()
        title = document.title if document else (translation.title if translation else "")
        detail = detail_stats.get(row.spu_id)
        cards.append(
            {
                "spu_public_id": str(row.spu.public_id),
                "title": title,
                "image_path": image_paths.get(row.spu_id, ""),
                "price_min": str(document.min_price) if document and document.min_price else None,
                # 2026-11-30 价格口径：收藏/最近浏览卡片展示后台零售价（与 PDP/
                # 成交价同源）；缺失时前端回退 price_min。
                "retail_price": (
                    str(row.spu.retail_price) if row.spu.retail_price is not None else None
                ),
                "currency": document.currency_code if document else "GBP",
                "rating_average": (
                    str(document.rating_average)
                    if document and document.rating_average is not None
                    else None
                ),
                "rating_count": document.rating_count if document else 0,
                "sold_amount": (detail.sale_amount or None) if detail else None,
                "added_at": iso_platform(
                    row.created_at
                    if getattr(row, "created_at", None)
                    else row.viewed_at
                ),
            }
        )
    return cards


def favourites(request):
    account, denied = _require_buyer(request)
    if denied:
        return denied

    if request.method == "GET":
        # The wishlist heart on every product card needs one cheap read of the
        # buyer's saved product ids; the paged card payload stays unchanged.
        if request.GET.get("ids_only") in {"1", "true", "yes"}:
            ids = list(
                Favourite.objects.filter(account=account)
                .order_by("-created_at", "pk")
                .values_list("spu__public_id", flat=True)
            )
            return JsonResponse({"spu_public_ids": [str(value) for value in ids]})
        try:
            page = max(1, min(int(request.GET.get("page", "1")), MAX_PAGE))
        except ValueError:
            page = 1
        queryset = Favourite.objects.filter(account=account).select_related("spu")
        total = queryset.count()
        offset = (page - 1) * PAGE_SIZE
        rows = list(queryset[offset : offset + PAGE_SIZE])
        return JsonResponse(
            {
                "page": page,
                "page_size": PAGE_SIZE,
                "total": total,
                "total_pages": (total + PAGE_SIZE - 1) // PAGE_SIZE,
                "items": _serialize_cards(rows),
            }
        )

    if request.method == "POST":
        try:
            body = json.loads(request.body or b"{}")
        except json.JSONDecodeError:
            return JsonResponse(
                {
                    "error": {"code": "BAD_REQUEST", "message": "Invalid JSON."},
                    "request_id": getattr(request, "request_id", None),
                },
                status=400,
            )
        spu_public_id = str(body.get("spu_public_id") or "").strip()
        spu = Spu.objects.filter(public_id=spu_public_id).first() if spu_public_id else None
        if spu is None:
            return JsonResponse(
                {
                    "error": {"code": "PRODUCT_NOT_AVAILABLE", "message": "Unknown product."},
                    "request_id": getattr(request, "request_id", None),
                },
                status=404,
            )
        _, created = Favourite.objects.get_or_create(account=account, spu=spu)
        return JsonResponse({"added": created}, status=201 if created else 200)

    if request.method == "DELETE":
        try:
            body = json.loads(request.body or b"{}")
        except json.JSONDecodeError:
            body = {}
        spu_public_id = str(body.get("spu_public_id") or "").strip()
        deleted, _ = Favourite.objects.filter(
            account=account, spu__public_id=spu_public_id
        ).delete()
        return JsonResponse({"removed": bool(deleted)})

    return JsonResponse(
        {
            "error": {"code": "METHOD_NOT_ALLOWED", "message": "Unsupported method."},
            "request_id": getattr(request, "request_id", None),
        },
        status=405,
    )


def recently_viewed(request):
    account, denied = _require_buyer(request)
    if denied:
        return denied

    if request.method == "GET":
        try:
            page = max(1, min(int(request.GET.get("page", "1")), MAX_PAGE))
        except ValueError:
            page = 1
        queryset = RecentlyViewed.objects.filter(account=account).select_related("spu")
        total = queryset.count()
        offset = (page - 1) * PAGE_SIZE
        rows = list(queryset[offset : offset + PAGE_SIZE])
        cards = _serialize_cards(rows)
        for card, row in zip(cards, rows):
            card["viewed_at"] = iso_platform(row.viewed_at)
        return JsonResponse(
            {
                "page": page,
                "page_size": PAGE_SIZE,
                "total": total,
                "total_pages": (total + PAGE_SIZE - 1) // PAGE_SIZE,
                "items": cards,
            }
        )

    if request.method == "DELETE":
        spu_public_id = request.GET.get("spu_public_id", "").strip()
        if spu_public_id:
            deleted, _ = RecentlyViewed.objects.filter(
                account=account, spu__public_id=spu_public_id
            ).delete()
            return JsonResponse({"removed": bool(deleted)})
        deleted, _ = RecentlyViewed.objects.filter(account=account).delete()
        return JsonResponse({"cleared": True, "removed": deleted})

    return JsonResponse(
        {
            "error": {"code": "METHOD_NOT_ALLOWED", "message": "Unsupported method."},
            "request_id": getattr(request, "request_id", None),
        },
        status=405,
    )


def record_view(spu, account):
    """Bump the recently-viewed marker; called from the detail view."""

    RecentlyViewed.objects.update_or_create(
        account=account,
        spu=spu,
        defaults={"viewed_at": timezone.now()},
    )


WALLET_PAGE_SIZE = 20


def wallet(request):
    """Read-only buyer balance + wallet entries (account sidebar "Joybuy 余额").

    充值/调整仍走平台管理端（需求 8-6 白名单口径）；买家侧只读。
    金额收入为正、消费为负，直接沿用 ``BuyerWalletEntry`` 的符号约定。
    """

    account, denied = _require_buyer(request)
    if denied:
        return denied

    if request.method != "GET":
        return JsonResponse(
            {
                "error": {"code": "METHOD_NOT_ALLOWED", "message": "Unsupported method."},
                "request_id": getattr(request, "request_id", None),
            },
            status=405,
        )

    try:
        page = max(1, min(int(request.GET.get("page", "1")), MAX_PAGE))
    except ValueError:
        page = 1
    queryset = account.wallet_entries.all()
    total = queryset.count()
    offset = (page - 1) * WALLET_PAGE_SIZE
    rows = list(queryset[offset : offset + WALLET_PAGE_SIZE])
    return JsonResponse(
        {
            "balance": str(account.balance),
            "page": page,
            "page_size": WALLET_PAGE_SIZE,
            "total": total,
            "total_pages": (total + WALLET_PAGE_SIZE - 1) // WALLET_PAGE_SIZE,
            "entries": [
                {
                    "public_id": str(row.public_id),
                    "kind": row.kind,
                    "amount": str(row.amount),
                    "balance_after": str(row.balance_after),
                    "note": row.note,
                    "occurred_at": iso_platform(row.occurred_at),
                }
                for row in rows
            ],
        }
    )
