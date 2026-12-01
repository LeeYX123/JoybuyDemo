import uuid

from django.db import models
from django.db.models import Q


class Currency(models.Model):
    code = models.CharField(max_length=3, unique=True)
    name = models.CharField(max_length=80)
    symbol = models.CharField(max_length=8)
    exponent = models.PositiveSmallIntegerField(default=2)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "currency"
        ordering = ["code"]


class Locale(models.Model):
    """A language/region combination exposed by one or more markets."""

    code = models.CharField(max_length=16, unique=True)
    language_code = models.CharField(max_length=8)
    region_code = models.CharField(max_length=8)
    name = models.CharField(max_length=100)
    native_name = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "locale"
        ordering = ["code"]


class Market(models.Model):
    code = models.CharField(max_length=8, unique=True)
    name = models.CharField(max_length=100)
    default_locale = models.CharField(max_length=16)
    time_zone = models.CharField(max_length=64)
    default_currency = models.ForeignKey(
        Currency,
        on_delete=models.PROTECT,
        related_name="default_for_markets",
    )
    # Price values and stored ISO currencies remain untouched. The storefront
    # intentionally renders the configured display symbol without conversion.
    display_currency_symbol = models.CharField(max_length=8, default="$")
    offer_fallback_market = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="offer_fallback_dependants",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "market"
        ordering = ["code"]


class MarketLocale(models.Model):
    market = models.ForeignKey(Market, on_delete=models.CASCADE, related_name="locale_options")
    locale = models.ForeignKey(Locale, on_delete=models.PROTECT, related_name="market_options")
    is_default = models.BooleanField(default=False)
    sort_order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "market_locale"
        constraints = [
            models.UniqueConstraint(
                fields=["market", "locale"],
                name="market_locale_unique",
            )
        ]
        ordering = ["market", "sort_order", "locale__code"]


class Offer(models.Model):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        ACTIVE = "ACTIVE", "Active"
        INACTIVE = "INACTIVE", "Inactive"

    class SourceAvailability(models.TextChoices):
        UNKNOWN = "UNKNOWN", "Unknown"
        IN_STOCK = "IN_STOCK", "In stock"
        OUT_OF_STOCK = "OUT_OF_STOCK", "Out of stock"
        UNAVAILABLE = "UNAVAILABLE", "Unavailable"

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    merchant = models.ForeignKey(
        "merchants.Merchant",
        on_delete=models.PROTECT,
        related_name="offers",
    )
    sku = models.ForeignKey("catalog.Sku", on_delete=models.PROTECT, related_name="offers")
    market = models.ForeignKey(Market, on_delete=models.PROTECT, related_name="offers")
    currency = models.ForeignKey(Currency, on_delete=models.PROTECT, related_name="offers")
    current_price = models.DecimalField(max_digits=18, decimal_places=4)
    list_price = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    promotion_label = models.CharField(max_length=120, blank=True, default="")
    local_inventory = models.PositiveIntegerField(default=9999)
    source_availability = models.CharField(
        max_length=24,
        choices=SourceAvailability.choices,
        default=SourceAvailability.UNKNOWN,
    )
    # --- 店铺商品关系（平台 A04 / 商家 M02-M03）---
    # 成本价在商家上架时从商品池快照，发货扣款与订单利润都以它为准；
    # 商品池后续调价不会回写已上架的旧关系。
    cost_price = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    listed_at = models.DateTimeField(null=True, blank=True)
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by_platform = models.BooleanField(default=False)
    # Full-refresh staleness tracking (WP-19): set when a refresh run did not
    # see the offer; after consecutive confirmations the source is treated
    # as UNAVAILABLE. History is never deleted.
    suspected_stale_since = models.DateTimeField(null=True, blank=True)
    stale_confirmations = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "offer"
        constraints = [
            models.UniqueConstraint(
                fields=["merchant", "sku", "market", "currency"],
                name="offer_merchant_sku_market_unique",
            ),
            models.CheckConstraint(
                condition=Q(current_price__gte=0),
                name="offer_current_price_nonnegative",
            ),
            models.CheckConstraint(
                condition=Q(list_price__isnull=True) | Q(list_price__gte=models.F("current_price")),
                name="offer_list_price_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["market", "status", "source_availability"],
                name="offer_market_status_idx",
            ),
            models.Index(fields=["merchant", "status"], name="offer_merchant_status_idx"),
            models.Index(fields=["sku", "status"], name="offer_sku_status_idx"),
            # 2026-11-28 商家端「本店在售」列表性能：ORDER BY listed_at DESC, id DESC
            # + merchant/status 等值过滤。缺它时 9,193 条 offer 要整行 filesort
            # （prod EXPLAIN ANALYZE 单页 1,110ms）；本索引可反向扫描直接取前 20 行。
            models.Index(
                fields=["merchant", "status", "listed_at", "id"],
                name="offer_mch_status_listed_idx",
            ),
            # 2026-11-29 管理端「商家商品管理」列表性能：列表按 updated_at DESC, id DESC
            # 排序（全表 3.4 万行）。缺它时 MySQL 每页都要把整表塞进临时表 filesort
            # （dev EXPLAIN ANALYZE 单条 SQL 443ms，占接口 439ms 的 98%）；本索引可
            # 反向扫描直接取前 12 行。status tab（ACTIVE 84% / INACTIVE 15%）扫描
            # 极少行即可凑够一页，故不另建 status 前缀索引（省一份写成本）。
            models.Index(fields=["updated_at", "id"], name="offer_updated_id_idx"),
        ]

    @property
    def display_inventory(self) -> str:
        """库存展示串（「N」/「999+」）。

        G-02（2026-12-02 拍板，DC-05）：**三端一律不展示库存**，任何面向用户的
        序列化都不要再读这个属性（购物车/直购快照的 ``inventory_display`` 已
        统一置 ``None``）。属性本身保留，仅因为后台/脚本可能还在读；数据列
        ``local_inventory`` 保留不删，但下单链路已不再读写它。
        """

        return "999+" if self.local_inventory >= 999 else str(self.local_inventory)


class OfferSourceIdentity(models.Model):
    offer = models.ForeignKey(Offer, on_delete=models.PROTECT, related_name="source_identities")
    source_system = models.CharField(max_length=50)
    source_id = models.CharField(max_length=160)
    source_url = models.URLField(max_length=1000, blank=True, default="")
    first_seen_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "offer_source_identity"
        constraints = [
            models.UniqueConstraint(
                fields=["source_system", "source_id"],
                name="offer_source_identity_unique",
            )
        ]
        indexes = [models.Index(fields=["offer", "source_system"], name="offer_source_lookup_idx")]


class PriceSnapshot(models.Model):
    offer = models.ForeignKey(Offer, on_delete=models.CASCADE, related_name="price_snapshots")
    currency = models.ForeignKey(Currency, on_delete=models.PROTECT, related_name="price_snapshots")
    current_price = models.DecimalField(max_digits=18, decimal_places=4)
    list_price = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    promotion_label = models.CharField(max_length=120, blank=True, default="")
    observed_at = models.DateTimeField()
    source_url = models.URLField(max_length=1000, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "price_snapshot"
        ordering = ["-observed_at", "-pk"]
        indexes = [models.Index(fields=["offer", "observed_at"], name="price_offer_observed_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["offer", "observed_at"],
                name="price_snapshot_observation_unique",
            ),
            models.CheckConstraint(
                condition=Q(current_price__gte=0),
                name="price_snapshot_nonnegative",
            ),
            models.CheckConstraint(
                condition=Q(list_price__isnull=True) | Q(list_price__gte=models.F("current_price")),
                name="price_snapshot_list_valid",
            ),
        ]


class InventoryLedger(models.Model):
    class Reason(models.TextChoices):
        INITIAL_IMPORT = "INITIAL_IMPORT", "Initial import"
        MANUAL_ADJUSTMENT = "MANUAL_ADJUSTMENT", "Manual adjustment"
        RESERVATION = "RESERVATION", "Reservation"
        RELEASE = "RELEASE", "Release"
        CORRECTION = "CORRECTION", "Correction"

    offer = models.ForeignKey(Offer, on_delete=models.PROTECT, related_name="inventory_ledger")
    quantity_delta = models.IntegerField()
    balance_after = models.PositiveIntegerField()
    reason = models.CharField(max_length=32, choices=Reason.choices)
    idempotency_key = models.CharField(max_length=100, unique=True, null=True, blank=True)
    actor = models.ForeignKey(
        "accounts_staff.StaffAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="inventory_adjustments",
    )
    request_id = models.UUIDField(null=True, blank=True)
    reference_type = models.CharField(max_length=50, blank=True, default="")
    reference_id = models.CharField(max_length=100, blank=True, default="")
    note = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "inventory_ledger"
        ordering = ["created_at", "pk"]
        indexes = [models.Index(fields=["offer", "created_at"], name="inventory_offer_created_idx")]
