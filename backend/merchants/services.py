import hashlib
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts_staff.models import StaffAccount
from merchants.models import Merchant, MerchantMembership, MerchantSourceMapping

IMPORT_FALLBACK_SLUG = "joybuy-self-operated-import"
IMPORT_FALLBACK_NAME = "Joybuy自营"

# 2026-11-30 用户拍板：全平台商品都是**平台自营直售**，商家只是把商品挂到
# 自己的店铺卖。所以「Joybuy自营」= 这条系统导入商家，无商家上下文的下单
# 一律归它。dev/产线这条种子行都是 pk=1（见 merchants/migrations/0002），
# 全站没有单独的自营标记字段，判定口径就是 ``merchant_id == 1``。
SELF_OPERATED_MERCHANT_ID = 1

# 成本价减免百分比的上限（含）：文档 04 M05 v1.1「0 < 折扣 ≤ 100」。
# 折扣 100 → 成本价 0（遗留 6 待评审），本组按文档口径实现，不收窄到 99.99。
DISCOUNT_RATE_MAX = Decimal("100")
DISCOUNT_RATE_QUANTUM = Decimal("0.01")


def get_import_fallback_merchant() -> Merchant:
    return Merchant.objects.get(slug=IMPORT_FALLBACK_SLUG, is_system=True)


def _import_merchant_queryset():
    """爬虫导入链路取商家的查询：只 SELECT 导入端真正用到的列。

    导入端只用 ``merchant.pk``（挂 Offer 外键）和 ``display_name``（身份冲突
    提示文案），不读 ``public_id``。但历史事故（2026-11-22 08:40 UTC，58 条商品
    导入整条失败）证明读整行会连带解码可选列：``Merchant.public_id`` 由
    UUIDField 迁移为 CharField（MER+6 位）后，仍在运行的导入进程内存里还是旧
    模型元数据（UUIDField），MySQL 后端 ``convert_uuidfield_value`` 会直接
    ``uuid.UUID('MER001000')`` → ``ValueError('badly formed hexadecimal UUID
    string')``，异常在 ``import_staging_product`` 建任何对象之前抛出，整条导入
    被记成不可重试的失败。收窄 SELECT 后，导入不再依赖展示列的存取：一个可选
    字段的格式/元数据问题不再拖垮整批导入。
    """

    return Merchant.objects.only("pk", "display_name")


def _import_merchant(pk) -> Merchant:
    return _import_merchant_queryset().get(pk=pk)


def _source_merchant_slug(source_system: str, source_seller_id: str) -> str:
    fingerprint = hashlib.sha256(f"{source_system}:{source_seller_id}".encode()).hexdigest()[:24]
    return f"source-{fingerprint}"


def resolve_import_merchant(
    *,
    source_system: str,
    source_seller_id: str | None,
    source_name: str = "",
    source_url: str = "",
) -> Merchant:
    normalized_system = source_system.strip().casefold()
    if not normalized_system:
        raise ValueError("source_system is required")

    normalized_seller_id = (source_seller_id or "").strip()
    if not normalized_seller_id:
        return _import_merchant_queryset().get(slug=IMPORT_FALLBACK_SLUG, is_system=True)

    # 注意：不要 select_related("merchant")、也不要 existing.merchant——两者都会
    # SELECT 整行商家并解码 public_id 等展示列（见 _import_merchant_queryset）。
    existing = MerchantSourceMapping.objects.filter(
        source_system=normalized_system,
        source_seller_id=normalized_seller_id,
    ).first()
    if existing:
        fields = []
        if existing.source_name != source_name.strip():
            existing.source_name = source_name.strip()
            fields.append("source_name")
        if existing.source_url != source_url.strip():
            existing.source_url = source_url.strip()
            fields.append("source_url")
        existing.last_seen_at = timezone.now()
        fields.extend(["last_seen_at", "updated_at"])
        existing.save(update_fields=fields)
        return _import_merchant(existing.merchant_id)

    try:
        with transaction.atomic():
            merchant, _ = _import_merchant_queryset().get_or_create(
                slug=_source_merchant_slug(normalized_system, normalized_seller_id),
                defaults={
                    "display_name": source_name.strip()
                    or f"Imported seller {normalized_seller_id}",
                    "merchant_type": Merchant.Type.SOURCE_VIRTUAL,
                    "onboarding_status": Merchant.OnboardingStatus.ACTIVE,
                    "is_system": True,
                    "activated_at": timezone.now(),
                },
            )
            MerchantSourceMapping.objects.create(
                merchant=merchant,
                source_system=normalized_system,
                source_seller_id=normalized_seller_id,
                source_name=source_name.strip(),
                source_url=source_url.strip(),
                last_seen_at=timezone.now(),
            )
            return merchant
    except IntegrityError:
        merchant_id = (
            MerchantSourceMapping.objects.filter(
                source_system=normalized_system,
                source_seller_id=normalized_seller_id,
            )
            .values_list("merchant_id", flat=True)
            .get()
        )
        return _import_merchant(merchant_id)


def get_active_membership(*, staff: StaffAccount, merchant: Merchant) -> MerchantMembership | None:
    if not merchant.is_active:
        return None
    return (
        MerchantMembership.objects.select_related("role", "merchant")
        .filter(
            staff=staff,
            merchant=merchant,
            status=MerchantMembership.Status.ACTIVE,
        )
        .first()
    )


def has_merchant_permission(
    *, staff: StaffAccount, merchant: Merchant, permission_code: str
) -> bool:
    membership = get_active_membership(staff=staff, merchant=merchant)
    if membership is None:
        return False
    return membership.role.permissions.filter(code=permission_code).exists()


def accessible_merchant_ids(staff: StaffAccount, permission_code: str):
    return MerchantMembership.objects.filter(
        staff=staff,
        status=MerchantMembership.Status.ACTIVE,
        merchant__onboarding_status=Merchant.OnboardingStatus.ACTIVE,
        role__permissions__code=permission_code,
    ).values_list("merchant_id", flat=True)


# --------------------------------------------------------------------------
# 平台管理后台「商家管理」（A02）
# --------------------------------------------------------------------------


class MerchantAdminError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400):
        self.code = code
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def parse_discount_rate(raw, *, label: str = "折扣") -> Decimal:
    """成本价减免百分比的唯一校验口径（文档 04 M05 v1.1）。

    必填且 **0 < 值 ≤ 100**，允许两位小数；留空 / 0 / 负数 / 超 100 一律拒绝。
    入驻审核（MerchantApplication 审批、商家列表审核）与「编辑商家」都调用本函数，
    不允许出现第二套解释。数据库字段仍是 nullable（只允许存量 NULL 存在），
    业务录入侧不再写 NULL。
    """

    if raw is None or str(raw).strip() == "":
        raise MerchantAdminError("DISCOUNT_REQUIRED", f"{label}不能为空。")
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise MerchantAdminError("DISCOUNT_INVALID", f"{label}必须是数字。") from exc
    if not value.is_finite():
        raise MerchantAdminError("DISCOUNT_INVALID", f"{label}必须是数字。")
    if value.as_tuple().exponent < -2:
        raise MerchantAdminError("DISCOUNT_PRECISION", f"{label}最多保留两位小数。")
    if value <= 0:
        raise MerchantAdminError("DISCOUNT_NOT_POSITIVE", f"{label}必须大于 0。")
    if value > DISCOUNT_RATE_MAX:
        raise MerchantAdminError("DISCOUNT_OUT_OF_RANGE", f"{label}取值范围为 0 < {label} ≤ 100。")
    return value.quantize(DISCOUNT_RATE_QUANTUM)


def discount_missing(merchant: Merchant) -> bool:
    """是否存在「待补折扣」：任一折扣为 NULL（存量）或 ≤ 0。

    这样的商家不允许新增上架（见 merchant_ops.listing_services），管理端商家
    列表标【待补折扣】并支持筛选；在售商品保持不动。
    """

    for field in ("discount_rate", "activity_discount_rate"):
        value = getattr(merchant, field)
        if value is None or Decimal(str(value)) <= 0:
            return True
    return False


def generate_referral_code() -> str:
    import secrets

    while True:
        code = f"M{secrets.token_hex(4).upper()}"
        if not Merchant.objects.filter(referral_code=code).exists():
            return code


def ensure_referral_code(merchant: Merchant) -> str:
    if merchant.referral_code:
        return merchant.referral_code
    code = generate_referral_code()
    Merchant.objects.filter(pk=merchant.pk).update(referral_code=code)
    merchant.referral_code = code
    return code


def _unique_slug(display_name: str) -> str:
    from django.utils.text import slugify

    base = slugify(display_name, allow_unicode=False) or "merchant"
    candidate = base[:90]
    suffix = 1
    while Merchant.objects.filter(slug=candidate).exists():
        suffix += 1
        candidate = f"{base[:84]}-{suffix}"
    return candidate


def create_merchant(
    *,
    display_name: str,
    legal_name: str = "",
    avatar_url: str = "",
    admission_approved: bool = False,
    require_deposit: bool = False,
    deposit_required=None,
    ban_after_days: int = 4,
    referrer_code: str = "",
) -> Merchant:
    """管理端补录商家（正式入驻申请由用户端提交，这里供演示与迁移补数据）。

    迭代02：``referrer_code`` 非空即为邀请入驻——按推荐码找到邀请者并建立
    推荐绑定（MerchantReferral）；码无效不阻断入驻，返回后由调用方提示。
    """
    from merchant_ops.models import MerchantReferral

    name = (display_name or "").strip()
    if not name:
        raise MerchantAdminError("NAME_REQUIRED", "店铺名称不能为空。")
    if len(name) > 160:
        raise MerchantAdminError("NAME_TOO_LONG", "店铺名称不能超过 160 个字符。")
    if ban_after_days < 1:
        raise MerchantAdminError("BAN_DAYS_INVALID", "未发货封店天数至少为 1 天。")

    status = (
        Merchant.OnboardingStatus.ACTIVE
        if admission_approved
        else Merchant.OnboardingStatus.PENDING_REVIEW
    )
    merchant = Merchant.objects.create(
        slug=_unique_slug(name),
        display_name=name,
        legal_name=legal_name.strip(),
        avatar_url=avatar_url.strip(),
        onboarding_status=status,
        admission_approved=admission_approved,
        admission_reviewed_at=timezone.now() if admission_approved else None,
        activated_at=timezone.now() if admission_approved else None,
        deposit_enabled=require_deposit,
        deposit_required=deposit_required if require_deposit else None,
        deposit_initial_paid=not require_deposit,
        ban_after_days=ban_after_days,
        referral_code=generate_referral_code(),
    )
    # 迭代02：邀请入驻——填了推荐码即与邀请者建立绑定关系（不阻断入驻）。
    # 2026-12-02（S-28 用户实测：邀请人列表里没有新商家）：入驻申请里的邀请码是
    # 用户手填的，大小写/首尾空格都可能不一致（码本身是 ``M`` + 大写十六进制），
    # 原来按 ``referral_code=code`` 精确匹配，``maaa06427`` 这类输入直接静默不绑定。
    # 这里改为去空格 + 忽略大小写匹配；仍然无效的码照旧不阻断入驻。
    code = (referrer_code or "").strip()
    if code:
        referrer = (
            Merchant.objects.filter(referral_code__iexact=code).exclude(pk=merchant.pk).first()
            or Merchant.objects.filter(referral_code__iexact=code.upper())
            .exclude(pk=merchant.pk)
            .first()
        )
        if referrer is not None:
            MerchantReferral.objects.get_or_create(
                referee=merchant,
                defaults={"referrer": referrer, "code_used": referrer.referral_code or code},
            )
    return merchant


def review_admission(
    merchant: Merchant,
    *,
    approved: bool,
    require_deposit: bool = False,
    deposit_required=None,
    ban_after_days: int = 4,
    discount_rate=None,
    activity_discount_rate=None,
) -> Merchant:
    """入驻审核。保证金启用/免缴在首次审核通过后永久锁定。

    ``discount_rate`` / ``activity_discount_rate`` 必须是已通过
    ``parse_discount_rate`` 校验的减免百分比（0 < 值 ≤ 100），审核通过时随
    入驻结论一起落库——审核表单必填，不允许再写出 NULL。
    """

    with transaction.atomic():
        locked = Merchant.objects.select_for_update().get(pk=merchant.pk)
        if locked.admission_reviewed_at is not None:
            raise MerchantAdminError(
                "ADMISSION_LOCKED",
                "该商家已完成入驻审核，保证金与封店天数规则不可再次修改。",
            )
        if ban_after_days < 1:
            raise MerchantAdminError("BAN_DAYS_INVALID", "未发货封店天数至少为 1 天。")

        if not approved:
            locked.onboarding_status = Merchant.OnboardingStatus.REJECTED
            locked.admission_approved = False
            locked.admission_reviewed_at = None
            locked.save(
                update_fields=[
                    "onboarding_status",
                    "admission_approved",
                    "admission_reviewed_at",
                    "updated_at",
                ]
            )
            return locked

        # 审核通过必须同时有折扣（M05）：数据库仍 nullable，但业务录入侧关闭 NULL。
        rate = parse_discount_rate(discount_rate, label="折扣")
        activity_rate = parse_discount_rate(activity_discount_rate, label="活动商品折扣")

        if require_deposit:
            amount = deposit_required
            if amount is None or amount <= 0:
                raise MerchantAdminError(
                    "DEPOSIT_AMOUNT_REQUIRED",
                    "启用保证金时必须填写大于 0 的应缴金额。",
                )
            locked.deposit_enabled = True
            locked.deposit_required = amount
            locked.deposit_initial_paid = False
            locked.onboarding_status = Merchant.OnboardingStatus.PENDING_DEPOSIT
        else:
            locked.deposit_enabled = False
            locked.deposit_required = None
            locked.deposit_initial_paid = True
            locked.onboarding_status = Merchant.OnboardingStatus.ACTIVE
            locked.activated_at = timezone.now()

        locked.admission_approved = True
        locked.admission_reviewed_at = timezone.now()
        locked.ban_after_days = ban_after_days
        locked.discount_rate = rate
        locked.activity_discount_rate = activity_rate
        locked.save(
            update_fields=[
                "deposit_enabled",
                "deposit_required",
                "deposit_initial_paid",
                "onboarding_status",
                "activated_at",
                "admission_approved",
                "admission_reviewed_at",
                "ban_after_days",
                "discount_rate",
                "activity_discount_rate",
                "updated_at",
            ]
        )
        return locked


def update_merchant_profile(
    merchant: Merchant,
    *,
    display_name=None,
    avatar_url=None,
    legal_name=None,
) -> Merchant:
    fields = []
    if display_name is not None:
        name = display_name.strip()
        if not name:
            raise MerchantAdminError("NAME_REQUIRED", "店铺名称不能为空。")
        if len(name) > 160:
            raise MerchantAdminError("NAME_TOO_LONG", "店铺名称不能超过 160 个字符。")
        merchant.display_name = name
        fields.append("display_name")
    if avatar_url is not None:
        merchant.avatar_url = avatar_url.strip()
        fields.append("avatar_url")
    if legal_name is not None:
        merchant.legal_name = legal_name.strip()
        fields.append("legal_name")
    if fields:
        merchant.save(update_fields=[*fields, "updated_at"])
    return merchant


def set_merchant_suspension(merchant: Merchant, *, suspended: bool, reason: str = "") -> Merchant:
    """管理端手动封店 / 解封。

    05 A2-01：解封时记 ``unsuspended_at``（解封后 24h 内自动封店判定全部跳过）；
    手动封店时把 ``unsuspended_at`` 清空——冷却计时归零，下次解封重新算 24h。
    """

    with transaction.atomic():
        locked = Merchant.objects.select_for_update().get(pk=merchant.pk)
        if suspended:
            if locked.onboarding_status != Merchant.OnboardingStatus.ACTIVE:
                raise MerchantAdminError("MERCHANT_NOT_ACTIVE", "只有接单中的商家可以封店。")
            locked.onboarding_status = Merchant.OnboardingStatus.SUSPENDED
            locked.suspended_at = timezone.now()
            locked.suspend_reason = reason or "订单超时未发货"
            # 手动封店 → 冷却计时清零（A2-01 第 2 条）。
            locked.unsuspended_at = None
        else:
            if locked.onboarding_status != Merchant.OnboardingStatus.SUSPENDED:
                raise MerchantAdminError("MERCHANT_NOT_SUSPENDED", "该商家当前不是封店状态。")
            locked.onboarding_status = Merchant.OnboardingStatus.ACTIVE
            locked.suspended_at = None
            locked.suspend_reason = ""
            # A2-01：解封时刻落库，24h 冷却从此刻起算（不对外展示）。
            locked.unsuspended_at = timezone.now()
            # 解封后履约计时从此刻重新起算。
            from orders.models import MerchantOrder

            MerchantOrder.objects.filter(
                merchant=locked,
                status=MerchantOrder.Status.PENDING,
            ).update(fulfillment_reset_at=timezone.now())
        locked.save(
            update_fields=[
                "onboarding_status",
                "suspended_at",
                "suspend_reason",
                "unsuspended_at",
                "updated_at",
            ]
        )
        return locked


def deduct_credit(merchant: Merchant, *, points, note: str = "") -> Merchant:
    """扣减信誉分（100 分制，下限 0）。

    WP-42 文档拍板：超额扣减按 0 钳制（不再报错拒绝）；扣至 0 后系统
    不做任何自动处理、不自动封店，是否封店由人工在管理端操作。
    """

    from decimal import Decimal

    amount = Decimal(str(points or 0))
    if amount <= 0:
        raise MerchantAdminError("CREDIT_POINTS_INVALID", "扣分数必须为正数。")
    with transaction.atomic():
        locked = Merchant.objects.select_for_update().get(pk=merchant.pk)
        locked.credit_score = max(Decimal("0"), locked.credit_score - amount)
        locked.save(update_fields=["credit_score", "updated_at"])
        return locked


def _bump_daily_stat(merchant: Merchant, *, stat_date=None, **deltas) -> None:
    """upsert 当日统计行（曝光/关注/订单量），供趋势图使用。"""
    from django.db.models import F

    from merchants.models import MerchantDailyStat

    date = stat_date or timezone.localdate()
    row, created = MerchantDailyStat.objects.get_or_create(
        merchant=merchant, stat_date=date, defaults={key: value for key, value in deltas.items()}
    )
    if not created and deltas:
        fields = {key: F(key) + value for key, value in deltas.items()}
        MerchantDailyStat.objects.filter(pk=row.pk).update(**fields)


def touch_merchant_online(merchant: Merchant, *, now=None) -> None:
    """商家端任何动作都记为在线（迭代02 管理端 §2）。

    展示口径：每 10 分钟刷新一次——距上次记录不足 10 分钟不写库，
    避免商家端每个请求都产生一次 UPDATE。
    """

    from datetime import timedelta

    now = now or timezone.now()
    if merchant.last_online_at is not None and now - merchant.last_online_at < timedelta(
        minutes=10
    ):
        return
    Merchant.objects.filter(pk=merchant.pk).update(last_online_at=now)


def add_followers(merchant: Merchant, *, count: int) -> Merchant:
    if count <= 0:
        raise MerchantAdminError("COUNT_INVALID", "新增关注必须是正整数。")
    today = timezone.localdate()
    with transaction.atomic():
        locked = Merchant.objects.select_for_update().get(pk=merchant.pk)
        if locked.follow_day != today:
            locked.follow_day = today
            locked.follow_delta = 0
        locked.followers += count
        locked.follow_delta += count
        locked.save(update_fields=["followers", "follow_delta", "follow_day", "updated_at"])
        _bump_daily_stat(locked, stat_date=today, followers_delta=count)
        return locked


def add_exposure(merchant: Merchant, *, count: int) -> Merchant:
    """加曝光：总曝光度累加不清零；今日曝光度 = 当日累计新增，每天自动清零。"""
    if count <= 0:
        raise MerchantAdminError("COUNT_INVALID", "新增曝光必须是正整数。")
    today = timezone.localdate()
    with transaction.atomic():
        locked = Merchant.objects.select_for_update().get(pk=merchant.pk)
        if locked.exposure_day != today:
            locked.exposure_day = today
            locked.exposure_delta = 0
        locked.exposure += count
        locked.exposure_delta += count
        locked.save(update_fields=["exposure", "exposure_delta", "exposure_day", "updated_at"])
        _bump_daily_stat(locked, stat_date=today, exposure_delta=count)
        return locked


def follow_merchant(*, buyer, merchant: Merchant) -> tuple[Merchant, bool]:
    """买家关注商家（C-14）：幂等，重复关注不重复计数。

    真实关注写 ``MerchantFollower``（唯一约束保证幂等），并把冗余计数
    ``Merchant.follower_count`` +1；同时刷新「今日新增关注」与按天统计，
    保证商家端趋势曲线能看到这次增长。与 A-05 的人工调整（``followers``）
    分账：总量 = 两者相加。
    """

    from merchants.models import MerchantFollower

    created = False
    try:
        with transaction.atomic():
            _, created = MerchantFollower.objects.get_or_create(buyer=buyer, merchant=merchant)
    except IntegrityError:
        # 并发重复点击：唯一约束挡住第二次，等价于「已关注」。
        created = False

    today = timezone.localdate()
    with transaction.atomic():
        locked = Merchant.objects.select_for_update().get(pk=merchant.pk)
        if not created:
            return locked, False
        if locked.follow_day != today:
            locked.follow_day = today
            locked.follow_delta = 0
        locked.follower_count = int(locked.follower_count or 0) + 1
        locked.follow_delta = int(locked.follow_delta or 0) + 1
        locked.save(
            update_fields=["follower_count", "follow_delta", "follow_day", "updated_at"]
        )
        _bump_daily_stat(locked, stat_date=today, followers_delta=1)
        return locked, True


def unfollow_merchant(*, buyer, merchant: Merchant) -> tuple[Merchant, bool]:
    """买家取消关注（C-14）：幂等；计数不为负（钳制在 0）。"""

    from merchants.models import MerchantFollower

    with transaction.atomic():
        deleted, _ = MerchantFollower.objects.filter(buyer=buyer, merchant=merchant).delete()
        locked = Merchant.objects.select_for_update().get(pk=merchant.pk)
        if deleted and int(locked.follower_count or 0) > 0:
            locked.follower_count = int(locked.follower_count) - 1
            locked.save(update_fields=["follower_count", "updated_at"])
        return locked, bool(deleted)


def is_following(*, buyer, merchant: Merchant) -> bool:
    """当前买家是否已关注该商家（未登录恒 False）。"""

    if buyer is None:
        return False
    from merchants.models import MerchantFollower

    return MerchantFollower.objects.filter(buyer=buyer, merchant=merchant).exists()


AUTO_SUSPEND_REASON = "订单未处理超过设定天数，系统自动封店"

# 05 A2-01（拍板 3）：解封后的冷却窗口，窗口内不做任何自动封店。
UNSUSPEND_COOLDOWN_HOURS = 24


def in_unsuspend_cooldown(merchant: Merchant, *, now=None) -> bool:
    """商家是否处在「解封后 24h 冷却」窗口内。

    手动封店会把 ``unsuspended_at`` 清空，因此「手动封店后再解封」会自然
    重新计 24h；冷却只作用于**自动封店判定**，不影响发货/提现权限。
    """

    from datetime import timedelta

    if merchant.unsuspended_at is None:
        return False
    now = now or timezone.now()
    return now - merchant.unsuspended_at < timedelta(hours=UNSUSPEND_COOLDOWN_HOURS)


def unsuspend_cooldown(merchant: Merchant, *, now=None) -> dict:
    """管理端商家详情用的冷却三字段（只读，2026-12-01）。

    与 :func:`in_unsuspend_cooldown` / 自动封店任务用**同一个常量**
    ``UNSUSPEND_COOLDOWN_HOURS``，不另造口径：

    - ``unsuspended_at``：最近一次解封时刻（未解封过为 None）；
    - ``cooldown_until``：``unsuspended_at + 24h``（未解封过为 None）；
    - ``in_cooldown``：当前是否仍在窗口内。

    只给详情接口用，列表接口不展示冷却（此前已拍板）。
    """

    from datetime import timedelta

    now = now or timezone.now()
    unsuspended_at = merchant.unsuspended_at
    if unsuspended_at is None:
        return {"unsuspended_at": None, "cooldown_until": None, "in_cooldown": False}
    return {
        "unsuspended_at": unsuspended_at,
        "cooldown_until": unsuspended_at + timedelta(hours=UNSUSPEND_COOLDOWN_HOURS),
        "in_cooldown": in_unsuspend_cooldown(merchant, now=now),
    }


def suspend_merchant_if_overdue(
    merchant: Merchant, *, now=None, reason: str = ""
) -> Merchant | None:
    """对单个商家执行一次「未处理订单超时」自动封店判定（幂等）。

    判定口径（唯一副本，定时任务与「改天数即时生效」共用）：
    接单中（ACTIVE）+ 设置了 ``ban_after_days``，且存在【待处理】商家子单
    下单时间距当前 ≥ 该天数 → 封店。父单已取消（``Order.Status.CANCELED``）
    的子单不算商家超时（买家侧已无取消入口、历史未付款单统一转取消）。
    ``ban_after_days`` 为空不参与。已封店 / 其它状态直接返回 None，
    不重复计数、也不存在任何「封店→恢复」路径。

    05 A2-01：解封后 ``UNSUSPEND_COOLDOWN_HOURS`` 小时内一律跳过（返回 None），
    即冷却期内定时任务不封店、保存「封店天数」也不触发即时判定。

    返回被封店的商家实例；未命中返回 None。
    """

    from datetime import timedelta

    from orders.models import MerchantOrder, Order

    now = now or timezone.now()
    days = merchant.ban_after_days
    if days is None or merchant.onboarding_status != Merchant.OnboardingStatus.ACTIVE:
        return None
    # 05 A2-01：解封冷却窗口内，即使有超期订单也不自动封店。
    if in_unsuspend_cooldown(merchant, now=now):
        return None
    cutoff = now - timedelta(days=days)
    overdue = (
        MerchantOrder.objects.filter(
            merchant=merchant,
            status=MerchantOrder.Status.PENDING,
            created_at__lt=cutoff,
        )
        # 取消父单不算商家超时（2026-11-29）。
        .exclude(order__status=Order.Status.CANCELED)
        .exists()
    )
    if not overdue:
        return None
    # select_for_update 必须在事务里（autocommit 下会抛 TransactionManagementError，
    # 历史上的惰性清扫就是这样被 try/except 吞掉的）。
    with transaction.atomic():
        locked = Merchant.objects.select_for_update().get(pk=merchant.pk)
        if locked.onboarding_status != Merchant.OnboardingStatus.ACTIVE:
            return None
        locked.onboarding_status = Merchant.OnboardingStatus.SUSPENDED
        locked.suspended_at = now
        locked.suspend_reason = reason or AUTO_SUSPEND_REASON
        locked.save(
            update_fields=["onboarding_status", "suspended_at", "suspend_reason", "updated_at"]
        )
        return locked


def auto_suspend_overdue_merchants(*, now=None) -> list:
    """唯一的自动封店规则（WP-42 文档 M02 §6 / 管理端 §2）。

    对全部接单中且设置了封店天数的商家逐个调用
    ``suspend_merchant_if_overdue``，返回本轮真正被封店的商家列表
    （已封店的不重复计数）。``ban_after_days`` 为空的商家不参与。
    信誉分清零不触发本逻辑；本函数只封店、不解封。
    """

    now = now or timezone.now()
    suspended = []
    merchants = Merchant.objects.filter(
        onboarding_status=Merchant.OnboardingStatus.ACTIVE,
        ban_after_days__isnull=False,
    )
    for merchant in merchants:
        suspended_merchant = suspend_merchant_if_overdue(merchant, now=now)
        if suspended_merchant is not None:
            suspended.append(suspended_merchant)
    return suspended
