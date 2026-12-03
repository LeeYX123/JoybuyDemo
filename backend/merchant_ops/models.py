"""商家经营域：钱包、提现、保证金、售后、平台活动与推荐返佣。

这些表在需求文档里各自独立，但都挂在 ``Merchant`` 下，且共用同一套
资金/记账口径，所以收在同一个应用里，避免跨应用循环依赖。
"""

import uuid
from decimal import Decimal

from django.db import models
from django.db.models import Q

from common.ids import new_after_sale_public_id, save_with_public_id_retry


def _money(**kwargs):
    kwargs.setdefault("max_digits", 18)
    kwargs.setdefault("decimal_places", 4)
    return models.DecimalField(**kwargs)


class MerchantWalletEntry(models.Model):
    """统一资金明细：充值、提现、订单利润回款、推荐返佣、余额调整。

    一张表承载商家端「统一资金明细」和管理端「资金流水」，避免像原型那样
    拆成多张表后统计口径不一致。金额收入为正、支出为负。

    2026-11-29 口径：钱包余额 = 商家已赚取的可提现利润。发货不再预扣成本，
    新订单只在结算时写一条 ``ORDER_SETTLEMENT``（金额 = 售价 − 成本）。
    ``ORDER_SHIPPING`` 仅存在于历史流水（旧口径「-成本 + 全额回款」）。
    """

    class Kind(models.TextChoices):
        RECHARGE = "RECHARGE", "充值入账"
        WITHDRAWAL = "WITHDRAWAL", "提现申请"
        ORDER_SHIPPING = "ORDER_SHIPPING", "订单发货"
        ORDER_SETTLEMENT = "ORDER_SETTLEMENT", "订单回款"
        REFERRAL_COMMISSION = "REFERRAL_COMMISSION", "推荐返佣"
        ADJUSTMENT = "ADJUSTMENT", "余额调整"

    class State(models.TextChoices):
        COMPLETED = "COMPLETED", "已完成"
        PENDING = "PENDING", "处理中"
        FAILED = "FAILED", "失败"

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    merchant = models.ForeignKey(
        "merchants.Merchant",
        on_delete=models.PROTECT,
        related_name="wallet_entries",
    )
    kind = models.CharField(max_length=32, choices=Kind.choices)
    state = models.CharField(max_length=16, choices=State.choices, default=State.COMPLETED)
    currency = models.CharField(max_length=3, default="CNY")
    amount = _money()
    balance_before = _money(default=Decimal("0"))
    balance_after = _money(default=Decimal("0"))
    order = models.ForeignKey(
        "orders.MerchantOrder",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="wallet_entries",
    )
    withdrawal = models.ForeignKey(
        "merchant_ops.MerchantWithdrawal",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="wallet_entries",
    )
    note = models.CharField(max_length=255, blank=True, default="")
    # S08（2026-11-29）：充值单号（RC+日期+序号），两端（管理端资金流水 / 商家端
    # 资金明细）显示同一个号、可按号搜；仅充值类写入，其余流水为空。
    serial = models.CharField(max_length=32, unique=True, null=True, blank=True)
    idempotency_key = models.CharField(max_length=120, unique=True, null=True, blank=True)
    occurred_at = models.DateTimeField()
    created_by = models.ForeignKey(
        "accounts_staff.StaffAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="merchant_wallet_entries",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "merchant_wallet_entry"
        ordering = ["-occurred_at", "-pk"]
        indexes = [
            models.Index(
                fields=["merchant", "kind", "occurred_at"],
                name="mwallet_merchant_kind_idx",
            ),
            models.Index(fields=["occurred_at"], name="mwallet_occurred_idx"),
        ]


class MerchantWithdrawal(models.Model):
    class Method(models.TextChoices):
        BANK = "BANK", "银行卡"
        CHAIN = "CHAIN", "数字货币链上转账"

    class State(models.TextChoices):
        PENDING = "PENDING", "待审核"
        REJECTED = "REJECTED", "已打回"
        APPROVED = "APPROVED", "审核通过"
        TRANSFERRING = "TRANSFERRING", "转账中"
        FAILED = "FAILED", "转账失败"
        PAID = "PAID", "已到账"

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    merchant = models.ForeignKey(
        "merchants.Merchant",
        on_delete=models.PROTECT,
        related_name="withdrawals",
    )
    method = models.CharField(max_length=8, choices=Method.choices)
    currency = models.CharField(max_length=3, default="CNY")
    amount = _money()
    fee = _money(default=Decimal("0"))
    net_amount = _money(default=Decimal("0"))
    state = models.CharField(max_length=16, choices=State.choices, default=State.PENDING)

    bank_name = models.CharField(max_length=120, blank=True, default="")
    bank_account = models.CharField(max_length=64, blank=True, default="")
    bank_holder = models.CharField(max_length=120, blank=True, default="")
    bank_branch = models.CharField(max_length=160, blank=True, default="")
    bank_code = models.CharField(max_length=40, blank=True, default="")

    coin = models.CharField(max_length=8, blank=True, default="")
    network = models.CharField(max_length=16, blank=True, default="")
    # 2026-12-02（用户拍板）：链上转账地址**不校验格式**、允许任意文本，上限 1000 字符。
    chain_address = models.CharField(max_length=1000, blank=True, default="")

    reference = models.CharField(max_length=160, blank=True, default="")
    reason = models.CharField(max_length=255, blank=True, default="")
    # 申请时已占用可用余额；退回只发生一次，避免重复加钱。
    balance_reserved = models.BooleanField(default=True)
    returned = models.BooleanField(default=False)
    approved_at = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        "accounts_staff.StaffAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_withdrawals",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "merchant_withdrawal"
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name="withdrawal_amount_positive"),
            models.CheckConstraint(condition=Q(fee__gte=0), name="withdrawal_fee_nonnegative"),
        ]
        indexes = [
            models.Index(fields=["state", "created_at"], name="withdrawal_state_idx"),
            models.Index(fields=["merchant", "created_at"], name="withdrawal_merchant_idx"),
        ]

    @property
    def is_open(self) -> bool:
        return self.state in {
            self.State.PENDING,
            self.State.APPROVED,
            self.State.TRANSFERRING,
        }


class MerchantFinanceNode(models.Model):
    """资金流水的状态时间节点（迭代04 M09）。

    管理端「资金流水 → 详情」按业务类型展示节点：提现（申请/审核/转账/到账，
    打回与转账失败是终态节点）、充值（申请/入账）、回款/发货/返佣/调整（发生
    时间）。节点挂在**资金流水行**上（一行 = 一个抽屉），历史单据由数据迁移
    按已有时刻回填。

    时间允许人工修改（拍板：多角色可改），但必须写 ``AuditLog``，且不允许
    时序倒挂（后一节点不得早于前一节点）。``source`` 记录该节点是否被改过，
    ``operator`` 是产生该节点的操作人（商家申请时为空）。
    """

    class Source(models.TextChoices):
        PROVISIONED = "PROVISIONED", "系统生成"
        EDITED = "EDITED", "人工修改"

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    wallet_entry = models.ForeignKey(
        "merchant_ops.MerchantWalletEntry",
        on_delete=models.CASCADE,
        related_name="finance_nodes",
    )
    # 提现类节点额外指向提现单，便于跨视图核对；非提现流水为空。
    withdrawal = models.ForeignKey(
        "merchant_ops.MerchantWithdrawal",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="finance_nodes",
    )
    node_code = models.CharField(max_length=32)
    label = models.CharField(max_length=32)
    occurred_at = models.DateTimeField()
    operator = models.ForeignKey(
        "accounts_staff.StaffAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="merchant_finance_nodes",
    )
    source = models.CharField(max_length=16, choices=Source.choices, default=Source.PROVISIONED)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "merchant_finance_node"
        ordering = ["occurred_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["wallet_entry", "node_code"],
                name="mfinance_node_entry_code_uniq",
            )
        ]
        indexes = [
            models.Index(fields=["wallet_entry", "occurred_at"], name="mfinance_node_entry_idx")
        ]


class MerchantDepositEntry(models.Model):
    """保证金记录。保证金余额本身存在 ``Merchant.deposit_balance``。"""

    class Kind(models.TextChoices):
        INITIAL = "INITIAL", "首次缴纳"
        RECHARGE = "RECHARGE", "保证金充值"
        ADJUSTMENT = "ADJUSTMENT", "余额调整"

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    merchant = models.ForeignKey(
        "merchants.Merchant",
        on_delete=models.PROTECT,
        related_name="deposit_entries",
    )
    kind = models.CharField(max_length=16, choices=Kind.choices)
    amount = _money()
    balance_before = _money(default=Decimal("0"))
    balance_after = _money(default=Decimal("0"))
    currency = models.CharField(max_length=3, default="CNY")
    related_id = models.CharField(max_length=100, blank=True, default="")
    note = models.CharField(max_length=255, blank=True, default="")
    created_by = models.ForeignKey(
        "accounts_staff.StaffAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="merchant_deposit_entries",
    )
    occurred_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "merchant_deposit_entry"
        ordering = ["-occurred_at", "-pk"]
        indexes = [models.Index(fields=["merchant", "occurred_at"], name="mdeposit_merchant_idx")]


class AfterSale(models.Model):
    class Kind(models.TextChoices):
        COMPLAINT = "COMPLAINT", "用户投诉"
        RETURN = "RETURN", "退货订单"

    class State(models.TextChoices):
        PENDING = "PENDING", "待处理"
        PROCESSING = "PROCESSING", "处理中"
        PLATFORM = "PLATFORM", "平台介入中"
        COMPLETED = "COMPLETED", "已完成"
        REJECTED = "REJECTED", "已驳回"

    class Decision(models.TextChoices):
        INVESTIGATE = "INVESTIGATE", "继续核实"
        COMPLETE = "COMPLETE", "完成处理"
        REJECT_RETURN = "REJECT_RETURN", "驳回退货申请"

    # 对外售后编号：JYA + YYYYMMDD + 6 位随机（见 common.ids）；主键仍是 bigint。
    public_id = models.CharField(
        max_length=32, unique=True, editable=False, default=new_after_sale_public_id
    )
    merchant = models.ForeignKey(
        "merchants.Merchant",
        on_delete=models.PROTECT,
        related_name="after_sales",
    )
    order = models.ForeignKey(
        "orders.Order",
        on_delete=models.PROTECT,
        related_name="after_sales",
    )
    merchant_order = models.ForeignKey(
        "orders.MerchantOrder",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="after_sales",
    )
    kind = models.CharField(max_length=16, choices=Kind.choices)
    state = models.CharField(max_length=16, choices=State.choices, default=State.PENDING)
    issue = models.TextField(blank=True, default="")
    progress = models.CharField(max_length=255, blank=True, default="")
    result = models.TextField(blank=True, default="")
    platform_decision = models.CharField(
        max_length=16, choices=Decision.choices, blank=True, default=""
    )
    proof = models.JSONField(default=list, blank=True)
    currency = models.CharField(max_length=3, default="CNY")
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "after_sale"
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["merchant", "state"], name="aftersale_merchant_idx"),
            models.Index(fields=["state", "created_at"], name="aftersale_state_idx"),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            return super().save(*args, **kwargs)
        return save_with_public_id_retry(
            self,
            kind="after_sale",
            save_fn=super().save,
            args=args,
            kwargs=kwargs,
        )


class AfterSaleEvent(models.Model):
    class Actor(models.TextChoices):
        MERCHANT = "MERCHANT", "商家"
        PLATFORM = "PLATFORM", "平台"
        BUYER = "BUYER", "买家"
        SYSTEM = "SYSTEM", "系统"

    after_sale = models.ForeignKey(
        AfterSale,
        on_delete=models.CASCADE,
        related_name="events",
    )
    actor = models.CharField(max_length=16, choices=Actor.choices, default=Actor.SYSTEM)
    actor_label = models.CharField(max_length=120, blank=True, default="")
    action = models.CharField(max_length=64)
    content = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "after_sale_event"
        ordering = ["created_at", "pk"]
        indexes = [models.Index(fields=["after_sale", "created_at"], name="aftersale_event_idx")]


class MerchantActivity(models.Model):
    """平台活动。``is_referral`` 为真的那条是推荐返佣常驻活动。"""

    class Kind(models.TextChoices):
        PERMANENT = "PERMANENT", "常驻活动"
        LIMITED = "LIMITED", "限时活动"

    class State(models.TextChoices):
        ONGOING = "ONGOING", "进行中"
        ENDED = "ENDED", "已结束"

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    title = models.CharField(max_length=160)
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.PERMANENT)
    state = models.CharField(max_length=16, choices=State.choices, default=State.ONGOING)
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    description = models.TextField(blank=True, default="")
    image_url = models.URLField(max_length=1000, blank=True, default="")
    is_referral = models.BooleanField(default=False)
    sort_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "merchant_activity"
        ordering = ["sort_order", "-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(end_date__isnull=True) | Q(end_date__gte=models.F("start_date")),
                name="activity_date_order",
            )
        ]


class MerchantActivityParticipation(models.Model):
    """商家参与某活动的记录（迭代05 S2-16：活动参与记录的唯一数据源）。

    参与（报名/加入）成功即写入一行；活动结束后**记录保留**，只按活动状态
    推导「已结束」；``left_at`` 非空表示商家主动退出（状态「已退出」）。
    """

    activity = models.ForeignKey(
        MerchantActivity,
        on_delete=models.CASCADE,
        related_name="participations",
    )
    merchant = models.ForeignKey(
        "merchants.Merchant",
        on_delete=models.CASCADE,
        related_name="activity_participations",
    )
    joined_at = models.DateTimeField(auto_now_add=True)
    # 迭代05 S2-16：商家主动退出活动的时间（空 = 仍在参与）。
    left_at = models.DateTimeField(null=True, blank=True)
    exposure_added = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "merchant_activity_participation"
        constraints = [
            models.UniqueConstraint(
                fields=["activity", "merchant"],
                name="activity_participation_unique",
            )
        ]
        ordering = ["-joined_at", "-pk"]


class GrowthCampaign(models.Model):
    """A-05 曝光 / 关注量「时间窗内随机分摊」活动。

    与 C-14 分账：曝光写 ``Merchant.exposure``；关注写 A-05 的人工调整计数
    ``Merchant.followers``（真实买家关注在 ``Merchant.follower_count``），
    展示时相加并标注来源。
    """

    class Metric(models.TextChoices):
        EXPOSURE = "EXPOSURE", "曝光量"
        FOLLOWER = "FOLLOWER", "关注量"

    class Status(models.TextChoices):
        SCHEDULED = "SCHEDULED", "待开始"
        RUNNING = "RUNNING", "进行中"
        DONE = "DONE", "已完成"
        TERMINATED = "TERMINATED", "已终止"

    merchant = models.ForeignKey(
        "merchants.Merchant",
        on_delete=models.CASCADE,
        related_name="growth_campaigns",
    )
    metric = models.CharField(max_length=16, choices=Metric.choices)
    target_total = models.PositiveIntegerField()
    # 时间窗（小时，允许 0.5 这类小数）与片粒度（秒，= 时间窗 / 片数）。
    window_hours = models.DecimalField(max_digits=8, decimal_places=2)
    slices_total = models.PositiveIntegerField(default=20)
    slice_seconds = models.PositiveIntegerField(default=60)
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.SCHEDULED, db_index=True
    )
    # 固定 seed：同 seed 同分摊结果（验收要求可复现）。
    seed = models.BigIntegerField(default=20261202)
    applied_total = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        "accounts_staff.StaffAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="growth_campaigns_created",
    )
    terminated_by = models.ForeignKey(
        "accounts_staff.StaffAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="growth_campaigns_terminated",
    )
    terminated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "growth_campaign"
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["merchant", "status"], name="growth_campaign_merchant_idx"),
            models.Index(fields=["status", "start_at"], name="growth_campaign_status_idx"),
        ]


class GrowthSlice(models.Model):
    """活动的一个时间片（``(campaign, index)`` 唯一 ⇒ 入账幂等的物理基础）。"""

    campaign = models.ForeignKey(
        GrowthCampaign,
        on_delete=models.CASCADE,
        related_name="slices",
    )
    index = models.PositiveIntegerField()
    planned = models.PositiveIntegerField(default=0)
    scheduled_at = models.DateTimeField()
    applied = models.BooleanField(default=False)
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "growth_slice"
        ordering = ["campaign", "index"]
        constraints = [
            models.UniqueConstraint(fields=["campaign", "index"], name="growth_slice_unique")
        ]
        indexes = [
            models.Index(fields=["applied", "scheduled_at"], name="growth_slice_pending_idx")
        ]


class ReferralProgram(models.Model):
    """推荐返佣规则，单行配置（阶梯 + 有效月数）。"""

    tiers = models.JSONField(default=list)
    valid_months = models.PositiveSmallIntegerField(default=12)
    updated_by = models.ForeignKey(
        "accounts_staff.StaffAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="referral_program_updates",
    )
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "referral_program"

    @classmethod
    def load(cls) -> "ReferralProgram":
        program = cls.objects.order_by("pk").first()
        if program is None:
            program = cls.objects.create(
                tiers=[
                    {"min": "0", "rate": "1"},
                    {"min": "10000", "rate": "2"},
                    {"min": "50000", "rate": "3"},
                ],
                valid_months=12,
            )
        return program


class MerchantReferral(models.Model):
    """推荐关系：referee 由 referrer 的推荐码带入，一人只能绑定一个推荐人。"""

    referrer = models.ForeignKey(
        "merchants.Merchant",
        on_delete=models.PROTECT,
        related_name="referrals_made",
    )
    referee = models.OneToOneField(
        "merchants.Merchant",
        on_delete=models.PROTECT,
        related_name="referral_source",
    )
    code_used = models.CharField(max_length=32, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "merchant_referral"
        constraints = [
            models.CheckConstraint(
                condition=~Q(referrer=models.F("referee")),
                name="referral_no_self_reference",
            )
        ]
        indexes = [models.Index(fields=["referrer", "created_at"], name="referral_referrer_idx")]


class ReferralCommission(models.Model):
    class State(models.TextChoices):
        # 2026-12-04 推荐返佣细则（docs/25-推荐返佣活动细则.md）：
        # 当月实时累计（ACCRUING）→ 每月 1 日核算（PENDING_PAY）→ 发放（PAID）。
        # PENDING_CALC 已废弃，只为兼容历史行保留，不再产生。
        ACCRUING = "ACCRUING", "累计中"
        PENDING_CALC = "PENDING_CALC", "待核算"
        PENDING_PAY = "PENDING_PAY", "待发放"
        PAID = "PAID", "已到账"

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    referral = models.ForeignKey(
        MerchantReferral,
        on_delete=models.PROTECT,
        related_name="commissions",
    )
    period = models.CharField(max_length=7)  # YYYY-MM，核算上一个自然月
    shipped_amount = _money(default=Decimal("0"))
    rate = models.DecimalField(max_digits=6, decimal_places=3, default=Decimal("0"))
    amount = _money(default=Decimal("0"))
    state = models.CharField(max_length=16, choices=State.choices, default=State.ACCRUING)
    calculated_at = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    paid_by = models.ForeignKey(
        "accounts_staff.StaffAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="referral_payouts",
    )
    wallet_entry = models.ForeignKey(
        MerchantWalletEntry,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="referral_commissions",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "referral_commission"
        ordering = ["-period", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["referral", "period"],
                name="referral_commission_period_unique",
            )
        ]
        indexes = [models.Index(fields=["state", "period"], name="commission_state_idx")]


class SupportConversation(models.Model):
    """商家侧会话（A12 客服中心 / M09 消息中心）。

    两类会话共用一张表、用 ``kind`` 区分：
    - ``PLATFORM_SUPPORT``：商家 ↔ 平台客服（充值、保证金、解封等），每个商家一条；
    - ``BUYER``：买家从某个商品发起的咨询，携带商品与订单上下文。
    文档明确「客服会话与好评通知是两套业务，不共享消息列表」，所以通知走
    ``notifications.MerchantNotification``，会话走这里。
    """

    class Kind(models.TextChoices):
        BUYER = "BUYER", "买家咨询"
        PLATFORM_SUPPORT = "PLATFORM_SUPPORT", "平台客服"

    class State(models.TextChoices):
        PENDING = "PENDING", "待回复"
        PROCESSING = "PROCESSING", "处理中"
        RESOLVED = "RESOLVED", "已解决"

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    merchant = models.ForeignKey(
        "merchants.Merchant",
        on_delete=models.CASCADE,
        related_name="support_conversations",
    )
    kind = models.CharField(max_length=24, choices=Kind.choices, default=Kind.BUYER)
    state = models.CharField(max_length=16, choices=State.choices, default=State.PENDING)
    buyer = models.ForeignKey(
        "accounts_buyers.BuyerAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="support_conversations",
    )
    peer_name = models.CharField(max_length=120, blank=True, default="")
    spu = models.ForeignKey(
        "catalog.Spu",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="support_conversations",
    )
    order = models.ForeignKey(
        "orders.Order",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="support_conversations",
    )
    merchant_last_read_at = models.DateTimeField(null=True, blank=True)
    platform_last_read_at = models.DateTimeField(null=True, blank=True)
    last_message_at = models.DateTimeField(null=True, blank=True)
    # 批次 AA：Crisp 入站同步的节流时间与毫秒游标（见 ``crisp_inbound``）。
    last_inbound_at = models.DateTimeField(null=True, blank=True)
    inbound_cursor_ms = models.BigIntegerField(null=True, blank=True)
    # 批次 AA 验收修正：每线程每分钟请求上限的计数窗口（5s 节流之外的兜底）。
    inbound_window_start = models.DateTimeField(null=True, blank=True)
    inbound_window_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "support_conversation"
        ordering = ["-last_message_at", "-pk"]
        indexes = [
            models.Index(fields=["merchant", "kind", "state"], name="support_conv_merchant_idx"),
            models.Index(fields=["state", "last_message_at"], name="support_conv_state_idx"),
        ]


class SupportMessage(models.Model):
    class Sender(models.TextChoices):
        BUYER = "BUYER", "买家"
        MERCHANT = "MERCHANT", "商家"
        PLATFORM = "PLATFORM", "平台客服"

    conversation = models.ForeignKey(
        SupportConversation,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    sender = models.CharField(max_length=16, choices=Sender.choices)
    author_label = models.CharField(max_length=120, blank=True, default="")
    text = models.TextField()
    # 迭代05 X2-06 6.4（2026-12-01）：商家来信会话也支持一条消息多图（≤9 张）。
    # 顺序即展示顺序；文字可为空（纯图片消息）。``text`` 保留不变。
    images = models.JSONField(default=list, blank=True)
    # 批次 AA：``source`` 区分本地产生（local）与 Crisp 回传（crisp）；
    # ``crisp_fingerprint`` 是 Crisp 消息的 number 指纹，用于入站去重（线程内唯一）。
    crisp_fingerprint = models.BigIntegerField(null=True, blank=True, db_index=True)
    source = models.CharField(max_length=8, default="local")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "support_message"
        ordering = ["created_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "crisp_fingerprint"],
                name="support_msg_conv_fp_unique",
            )
        ]
        indexes = [models.Index(fields=["conversation", "created_at"], name="support_msg_conv_idx")]


class MerchantChatThread(models.Model):
    """买家 ↔ 商家一对一会话（需求 19 / 批次 V2）。

    与 ``SupportConversation`` 是两套业务：后者是商家 ↔ 平台客服（以及历史的
    商品咨询），这里的 ``buyer`` 是真实买家账号，入口只在商城端「搜索到商家 →
    联系商家」。``(buyer, merchant)`` 唯一：同一买家对同一商家永远只有一个会话。
    """

    class Status(models.TextChoices):
        OPEN = "OPEN", "进行中"
        CLOSED = "CLOSED", "已关闭"

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    buyer = models.ForeignKey(
        "accounts_buyers.BuyerAccount",
        on_delete=models.CASCADE,
        related_name="merchant_chat_threads",
    )
    merchant = models.ForeignKey(
        "merchants.Merchant",
        on_delete=models.CASCADE,
        related_name="chat_threads",
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    buyer_unread = models.PositiveIntegerField(default=0)
    merchant_unread = models.PositiveIntegerField(default=0)
    last_message_at = models.DateTimeField(null=True, blank=True)
    # 批次 AA：Crisp 入站同步的节流时间与毫秒游标（见 ``crisp_inbound``）。
    last_inbound_at = models.DateTimeField(null=True, blank=True)
    inbound_cursor_ms = models.BigIntegerField(null=True, blank=True)
    # 批次 AA 验收修正：每线程每分钟请求上限的计数窗口（5s 节流之外的兜底）。
    inbound_window_start = models.DateTimeField(null=True, blank=True)
    inbound_window_count = models.PositiveIntegerField(default=0)
    # 需求 3（2026-11-29）：买家当前正在咨询的商品。同一买家同一商家只有一个
    # thread，所以这里是**覆盖式**快照——买家从 A 商品发消息就写 A，再换 B 商品
    # 发消息就覆盖成 B。``context_snapshot`` 存标题/主图/价格/品类，商品下架后
    # 商家端仍能展示（不依赖实时查商品）。public_id 为空串 = 没有商品上下文。
    context_spu_public_id = models.CharField(max_length=64, blank=True, default="")
    context_snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "merchant_chat_thread"
        ordering = ["-last_message_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["buyer", "merchant"], name="merchant_chat_thread_unique"
            )
        ]
        indexes = [
            models.Index(fields=["buyer", "last_message_at"], name="mchat_thread_buyer_idx"),
            models.Index(fields=["merchant", "last_message_at"], name="mchat_thread_merchant_idx"),
        ]


class MerchantChatMessage(models.Model):
    """买家 ↔ 商家消息。``crisp_status`` 只记录最近一次镜像结果，便于排查。

    ``sender_kind=support`` 是批次 AA 新增的"平台客服"发言：Crisp Inbox 里人工客服在
    ``bm:`` 线程的回复会回传到这条会话，买家/商家两端都按"客服回复"渲染。
    """

    class SenderKind(models.TextChoices):
        BUYER = "buyer", "买家"
        MERCHANT = "merchant", "商家"
        SUPPORT = "support", "平台客服"

    class CrispStatus(models.TextChoices):
        SENT = "sent", "已镜像"
        SKIPPED = "skipped", "未配置跳过"
        FAILED = "failed", "镜像失败"

    thread = models.ForeignKey(
        MerchantChatThread,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    sender_kind = models.CharField(max_length=8, choices=SenderKind.choices)
    body = models.CharField(max_length=2000)
    # 需求 2（2026-11-29）：图片消息。``body`` 可为空串（纯图片），但文字与图片
    # 至少有一个（接口层校验）。只存站内 /media/ 或 http(s) URL，不接受 data:。
    image_url = models.CharField(max_length=500, blank=True, default="")
    # 迭代文档05 X2-06 6.4（2026-12-01）：一条消息可带多图（单条 ≤9 张）。
    # ``image_url`` 保留为「首图」，供老前端与 Crisp 镜像继续读取；
    # 新代码读写 ``image_urls``（顺序即展示顺序）。
    image_urls = models.JSONField(default=list, blank=True)
    # 批次 AA：入站（Crisp 回传）来源与指纹；``bm:`` 线程目前只出站，字段留着备用。
    crisp_fingerprint = models.BigIntegerField(null=True, blank=True, db_index=True)
    source = models.CharField(max_length=8, default="local")
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)
    crisp_status = models.CharField(
        max_length=16, choices=CrispStatus.choices, null=True, blank=True, default=None
    )

    class Meta:
        db_table = "merchant_chat_message"
        ordering = ["created_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["thread", "crisp_fingerprint"], name="mchat_msg_thread_fp_unique"
            )
        ]
        indexes = [models.Index(fields=["thread", "created_at"], name="mchat_msg_thread_idx")]


class SupportChatThread(models.Model):
    """买家/游客 ↔ 平台客服统一会话（需求 21 / 批次 X / 迭代05 C2-03）。

    **所有登录买家**都有一条（不需要白名单）：全站右下角【客服】入口即这条线程。
    与 ``MerchantChatThread``（买家 ↔ 商家）和 ``SupportConversation``（商家 ↔ 平台
    客服）完全独立；``buyer`` 唯一，一买家永远只有一条线程。

    迭代05 C2-03：**未登录游客**也能发起客服会话，用请求头 ``X-Guest-Id`` 标识，
    同一 guest_id 复用同一条线程（刷新可续），且**绝不合并到任何买家账号**——
    未登录时 ``buyer`` 为空、只写 ``guest_id``；登录后也不会把游客线程认领给买家。
    """

    class Status(models.TextChoices):
        OPEN = "OPEN", "进行中"
        CLOSED = "CLOSED", "已关闭"

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    buyer = models.OneToOneField(
        "accounts_buyers.BuyerAccount",
        on_delete=models.CASCADE,
        related_name="support_chat_thread",
        null=True,
        blank=True,
    )
    # C2-03：游客标识（浏览器本地生成，随请求头 X-Guest-Id 传上来）。
    # 买家会话恒为空串；两者互斥，不合并。
    guest_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    buyer_unread = models.PositiveIntegerField(default=0)
    support_unread = models.PositiveIntegerField(default=0)
    last_message_at = models.DateTimeField(null=True, blank=True)
    # 文档 04 C09：买家侧「新会话」起点。距上一条消息超过 24 小时打开客服时，
    # 只把该时间前推到 now（买家看到空对话区 + 欢迎语），历史消息一条不删，
    # 管理端仍按线程读全量消息。
    session_started_at = models.DateTimeField(null=True, blank=True)
    # 批次 AA：Crisp 入站同步的节流时间与毫秒游标（见 ``crisp_inbound``）。
    last_inbound_at = models.DateTimeField(null=True, blank=True)
    inbound_cursor_ms = models.BigIntegerField(null=True, blank=True)
    # 批次 AA 验收修正：每线程每分钟请求上限的计数窗口（5s 节流之外的兜底）。
    inbound_window_start = models.DateTimeField(null=True, blank=True)
    inbound_window_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "support_chat_thread"
        ordering = ["-last_message_at", "-pk"]
        constraints = [
            # C2-03：同一游客只有一条线程（买家线程的 guest_id 为空串，不参与约束）。
            models.UniqueConstraint(
                fields=["guest_id"],
                condition=~Q(guest_id=""),
                name="support_chat_thread_guest_unique",
            )
        ]
        indexes = [models.Index(fields=["last_message_at"], name="schat_thread_last_idx")]


class SupportChatMessage(models.Model):
    """买家 ↔ 平台客服消息（``crisp_status`` 只记最近一次镜像结果）。"""

    class SenderKind(models.TextChoices):
        BUYER = "buyer", "买家"
        SUPPORT = "support", "平台客服"

    class CrispStatus(models.TextChoices):
        SENT = "sent", "已镜像"
        SKIPPED = "skipped", "未配置跳过"
        FAILED = "failed", "镜像失败"

    thread = models.ForeignKey(
        SupportChatThread,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    sender_kind = models.CharField(max_length=8, choices=SenderKind.choices)
    body = models.CharField(max_length=2000)
    # 迭代05 X2-06 6.4：买家/游客 ↔ 平台客服同样支持多图（≤9 张，顺序即展示顺序）。
    image_urls = models.JSONField(default=list, blank=True)
    # 批次 AA：Crisp 回传消息的来源与指纹（``(thread, crisp_fingerprint)`` 唯一去重）。
    crisp_fingerprint = models.BigIntegerField(null=True, blank=True, db_index=True)
    source = models.CharField(max_length=8, default="local")
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)
    crisp_status = models.CharField(
        max_length=16, choices=CrispStatus.choices, null=True, blank=True, default=None
    )

    class Meta:
        db_table = "support_chat_message"
        ordering = ["created_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["thread", "crisp_fingerprint"], name="schat_msg_thread_fp_unique"
            )
        ]
        indexes = [models.Index(fields=["thread", "created_at"], name="schat_msg_thread_idx")]


class CrispMirrorSession(models.Model):
    """本地线程标识 → Crisp conversation session_id 的唯一映射。

    Crisp 建会话接口没有幂等键、也不允许自定义 session_id，重试会产生重复会话，
    因此必须把首次创建结果落库：同一 ``thread_key`` 的所有消息复用同一个 session。

    迭代07 S-31（P0 会话失效自愈）：Crisp 侧会话可能被删除/合并导致 404，单靠
    ``session_id`` 无法判断映射是否还有效，因此这里记录会话状态机：
    ``ACTIVE`` 正常、``STALE`` 待核对（自愈超时，等 P1 对账）、``REBUILDING``
    正在重建（并发的其他请求等它）、``BROKEN`` 连续重建失败已熔断。
    冷却（``rebuild_at``）与熔断（``rebuild_count``）时间戳都落库，多进程一致。
    """

    class Status(models.TextChoices):
        ACTIVE = "active", "正常"
        STALE = "stale", "待核对"
        REBUILDING = "rebuilding", "重建中"
        BROKEN = "broken", "已熔断"

    thread_key = models.CharField(max_length=120, unique=True)
    session_id = models.CharField(max_length=64)
    # S-31：会话状态（默认 ACTIVE，历史数据迁移后同样是 ACTIVE）。
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.ACTIVE, db_index=True
    )
    last_ok_at = models.DateTimeField(null=True, blank=True)
    # P1 对账用（本期只建字段不写入，避免上线前误判）。
    last_verified_at = models.DateTimeField(null=True, blank=True)
    rebuild_count = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    rebuild_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "crisp_mirror_session"


class CrispMirrorLog(models.Model):
    """每条待镜像消息的投递记录（可观测 + 重试入口）。

    ``(thread_key, message_id)`` 唯一：本地消息主键天然幂等，重复触发只会有
    一条记录；状态为 ``SENT`` 时不再发 HTTP，``FAILED``/``SKIPPED`` 允许重试。
    """

    class Status(models.TextChoices):
        PENDING = "pending", "待发送"
        SKIPPED = "skipped", "未配置跳过"
        SENT = "sent", "已镜像"
        FAILED = "failed", "失败"

    thread_key = models.CharField(max_length=120)
    message_id = models.CharField(max_length=120)
    sender_kind = models.CharField(max_length=16)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    error = models.TextField(blank=True, default="")
    attempts = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "crisp_mirror_log"
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["thread_key", "message_id"], name="crisp_mirror_log_thread_msg"
            )
        ]
        indexes = [
            models.Index(fields=["status", "created_at"], name="crisp_mirror_log_status_idx")
        ]


class CrispDeleteJob(models.Model):
    """Crisp 删除事件队列（迭代07 第九章 S-32/S-33，P0）。

    ``POST /api/v1/webhooks/crisp`` 必须 1 秒内返回 200，所以端点**只入队**：
    验签 → 校验 → 去重 → 写本表 → 200。真正的物理删除由
    ``manage.py run_crisp_delete_jobs`` 在 ``scheduled_at``（入队时间 +
    ``CRISP_DELETE_DELAY_SECONDS``）之后执行 —— 延迟窗口内可撤销（最终态仍无痕）。

    **不存消息正文**：``session:removed`` / ``message:removed`` 的载荷本来就只有
    ``session_id`` + ``fingerprint``（文档 9.5），这里也不额外落任何内容字段；
    ``result_detail`` 只存计数摘要（删了几条消息/几个映射），供管理页与测试读取。
    """

    class Status(models.TextChoices):
        PENDING = "PENDING", "待执行"
        HELD = "HELD", "熔断挂起（转人工）"
        DONE = "DONE", "已执行"
        FAILED = "FAILED", "失败（未超重试上限）"
        SKIPPED = "SKIPPED", "已跳过（总开关关闭）"

    event = models.CharField(max_length=32, db_index=True)
    session_id = models.CharField(max_length=64, blank=True, default="")
    fingerprint = models.BigIntegerField(null=True, blank=True)
    # ``f"{event}:{session_id}:{fingerprint or ''}"``：同一删除事件重复投递只入队一次。
    dedupe_key = models.CharField(max_length=160, unique=True)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    scheduled_at = models.DateTimeField(db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    # 执行结果摘要（action 是短标签，detail 是计数），都不含消息正文。
    result_action = models.CharField(max_length=64, blank=True, default="")
    result_detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    executed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "crisp_delete_job"
        ordering = ["scheduled_at", "pk"]
        indexes = [models.Index(fields=["status", "scheduled_at"], name="crisp_delete_job_due_idx")]
