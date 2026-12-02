from django.conf import settings
from django.contrib import admin
from django.urls import path, re_path

from accounts_buyers import activity_views
from accounts_buyers.urls import urlpatterns as buyer_urlpatterns
from accounts_staff.urls import urlpatterns as staff_urlpatterns
from cart import cart_views
from catalog import detail_views, search_views
from checkout import checkout_views
from common import admin_views, views
from content import views as content_views
from media.views import serve_media_file
from merchant_ops.urls import urlpatterns as merchant_ops_urlpatterns
from merchants import public_views as merchant_public_views
from offers import views as offer_views
from orders import order_views
from reviews import review_views

handler400 = "common.errors.bad_request"
handler404 = "common.errors.not_found"
handler500 = "common.errors.server_error"

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/v1/", views.api_root, name="api-root"),
    path("api/v1/health", views.HealthView.as_view(), name="health"),
    path("api/v1/storefront/home", content_views.storefront_home, name="storefront-home"),
    path(
        "api/v1/channel-banners",
        content_views.channel_banners,
        name="storefront-channel-banners",
    ),
    path(
        "api/v1/cms/channel-page-cards",
        content_views.channel_page_cards,
        name="storefront-channel-page-cards",
    ),
    path(
        "api/v1/channels/<str:code>/modules",
        content_views.channel_modules,
        name="storefront-channel-modules",
    ),
    path(
        "api/v1/activity-pages/<str:kind>/<str:external_id>",
        content_views.activity_page,
        name="storefront-activity-page",
    ),
    path("api/v1/categories", search_views.category_tree, name="category-tree"),
    path("api/v1/markets", offer_views.storefront_markets, name="storefront-markets"),
    path("api/v1/search", search_views.storefront_search, name="storefront-search"),
    path("api/v1/recommendations", search_views.recommendations, name="recommendations"),
    path(
        "api/v1/merchants/search",
        merchant_public_views.merchant_search,
        name="merchant-search",
    ),
    path(
        # C-14：路径参数允许商家编号（JYM…）或 slug，两者都指向同一家店
        # （解析见 merchants.public_views._resolve_public_merchant）。
        "api/v1/merchants/<str:identifier>",
        merchant_public_views.merchant_detail,
        name="merchant-public-detail",
    ),
    path(
        # 批次 CB2 同款合并：旧商品 id 的别名查询（storefront 301 用）。
        "api/v1/products/aliases/<uuid:old_public_id>",
        detail_views.product_alias,
        name="product-alias",
    ),
    path(
        "api/v1/products/<uuid:public_id>",
        detail_views.product_detail,
        name="product-detail",
    ),
    path("api/v1/cart", cart_views.cart_detail, name="cart-detail"),
    path("api/v1/cart/items", cart_views.cart_items, name="cart-items"),
    path(
        "api/v1/cart/items/<uuid:item_public_id>",
        cart_views.cart_item_detail,
        name="cart-item-detail",
    ),
    path("api/v1/cart/merge", cart_views.cart_merge, name="cart-merge"),
    path("api/v1/addresses", checkout_views.address_list, name="address-list"),
    path("api/v1/checkout/quote", checkout_views.checkout_quote, name="checkout-quote"),
    path(
        "api/v1/admin/search-documents",
        admin_views.AdminSearchDocumentsView.as_view(),
        name="admin-search-documents",
    ),
    path(
        "api/v1/admin/catalog/spus/<uuid:spu_public_id>/overrides",
        admin_views.AdminOverrideDiffView.as_view(),
        name="admin-override-diff",
    ),
    path(
        "api/v1/admin/offers",
        admin_views.AdminOfferSearchView.as_view(),
        name="admin-offer-search",
    ),
    path(
        "api/v1/admin/offers/<uuid:offer_public_id>/inventory",
        admin_views.AdminInventoryAdjustView.as_view(),
        name="admin-inventory-adjust",
    ),
    path("api/v1/admin/reviews", admin_views.AdminReviewsView.as_view(), name="admin-reviews"),
    path(
        "api/v1/admin/crawlers/accounts",
        admin_views.AdminCrawlerAccountsView.as_view(),
        name="admin-crawl-accounts",
    ),
    path(
        "api/v1/admin/crawlers/accounts/<uuid:account_public_id>/actions",
        admin_views.AdminCrawlerAccountActionsView.as_view(),
        name="admin-crawl-account-actions",
    ),
    path(
        "api/v1/admin/crawlers/accounts/<uuid:account_public_id>",
        admin_views.AdminCrawlerAccountDetailView.as_view(),
        name="admin-crawl-account-detail",
    ),
    path(
        "api/v1/admin/crawlers/account-groups",
        admin_views.AdminCrawlerAccountGroupsView.as_view(),
        name="admin-crawl-account-groups",
    ),
    path(
        "api/v1/admin/crawlers/source-tree",
        admin_views.AdminCrawlerSourceTreeView.as_view(),
        name="admin-crawl-source-tree",
    ),
    path(
        "api/v1/admin/crawlers/jobs",
        admin_views.AdminCrawlJobsView.as_view(),
        name="admin-crawl-jobs",
    ),
    path(
        "api/v1/admin/crawlers/jobs/<uuid:job_public_id>",
        admin_views.AdminCrawlJobDetailView.as_view(),
        name="admin-crawl-job-detail",
    ),
    path(
        "api/v1/admin/crawlers/jobs/<uuid:job_public_id>/actions",
        admin_views.AdminCrawlJobActionsView.as_view(),
        name="admin-crawl-job-actions",
    ),
    path(
        "api/v1/admin/content/pages",
        admin_views.AdminContentPagesView.as_view(),
        name="admin-content-pages",
    ),
    path("api/v1/admin/buyers", admin_views.AdminBuyersView.as_view(), name="admin-buyers"),
    path("api/v1/admin/orders", admin_views.AdminOrdersView.as_view(), name="admin-orders"),
    path("api/v1/orders", order_views.order_list_create, name="orders"),
    # 2026-11-27 全站编号改造：订单号 JYO+YYYYMMDD+6 位随机，用 str 转换器。
    path("api/v1/orders/<str:public_id>", order_views.order_detail, name="order-detail"),
    path(
        "api/v1/orders/<str:public_id>/confirm-receipt",
        order_views.order_confirm_receipt,
        name="order-confirm-receipt",
    ),
    path(
        "api/v1/orders/<str:public_id>/payment-attempt",
        order_views.payment_attempt,
        name="payment-attempt",
    ),
    path("api/v1/buyer/favourites", activity_views.favourites, name="buyer-favourites"),
    path("api/v1/buyer/wallet", activity_views.wallet, name="buyer-wallet"),
    path(
        "api/v1/buyer/recently-viewed",
        activity_views.recently_viewed,
        name="buyer-recently-viewed",
    ),
    path(
        "api/v1/products/<uuid:public_id>/reviews",
        review_views.product_reviews,
        name="product-reviews",
    ),
    *buyer_urlpatterns,
    *staff_urlpatterns,
    *merchant_ops_urlpatterns,
]

# ---------------------------------------------------------------------------
# 迭代07 C-14 / C-15：关注商家（be-growth-follow 追加）
#
# 只做**末尾追加**（并行改动冲突最小）：关注 / 取关（未登录 401）与
# 「我关注的商家」列表；详情接口的 `is_following`/`follower_count` 走上面
# 已有的 merchant-public-detail。
# ---------------------------------------------------------------------------
urlpatterns += [
    path(
        "api/v1/merchants/<str:identifier>/follow",
        merchant_public_views.merchant_follow,
        name="merchant-follow",
    ),
    path(
        "api/v1/account/followed-merchants",
        merchant_public_views.merchant_followed_list,
        name="buyer-followed-merchants",
    ),
]

urlpatterns += [
    path("api/v1/<path:unmatched>", views.api_not_found, name="api-not-found"),
]

if settings.DEBUG:
    # Development convenience only; production Nginx serves /media/ directly.
    urlpatterns.append(re_path(r"^media/(?P<path>.*)$", serve_media_file))
