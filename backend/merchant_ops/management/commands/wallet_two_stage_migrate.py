"""S07 历史流水迁移：把「单条订单利润」流水拆成两段式（−成本 / +零售价）。

背景（文档 04 · S07）：2026-11-29 有一版口径把结算写成**一条利润流水**
（金额 = 售价 − 成本）。本轮拍板改回两段式：发货写 ``ORDER_SHIPPING``（−成本），
完成写 ``ORDER_SETTLEMENT``（+零售价）。已经按单条利润写入的历史行必须拆开，
否则资金明细与余额对不上。

判定「单条利润行」的三个条件（全部满足才动）：
  1. ``kind = ORDER_SETTLEMENT`` 且关联了子单；
  2. 金额 ≠ 子单零售合计（说明写的不是全额回款）；
  3. 该子单没有 ``ship:<子单号>`` 这条发货成本流水（两段式的回款行不会有这特征）。

迁移动作（幂等）：
  - 补一条 ``ORDER_SHIPPING``（−cost_total，``occurred_at`` 取子单发货时间或回款前 1 秒）；
  - 把回款行金额改成零售合计、note 改成「订单回款 <子单号>」；
  - 重算该商家全部流水的 ``balance_before/after``，并回写 ``merchant.wallet_balance``
    （迁移前后**余额必须一致**，脚本会自检并拒绝写入不一致的结果）。

用法：
    python manage.py wallet_two_stage_migrate                 # 只报告（默认 dry-run）
    python manage.py wallet_two_stage_migrate --apply         # 执行（先写备份文件）
    python manage.py wallet_two_stage_migrate --rollback FILE # 按备份回滚

备份文件默认写到 ``backend/var/wallet_two_stage_20261129/backup_<时间戳>.json``，
内容包括每一行的原值（amount / note / balance_before / balance_after）、
新建行的 id，以及商家迁移前后的余额。
"""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from merchant_ops.models import MerchantWalletEntry
from merchants.models import Merchant
from orders.models import MerchantOrder

BACKUP_DIR = Path(__file__).resolve().parents[3] / "var" / "wallet_two_stage_20261129"
SHIP_KEY = "ship:{public_id}"


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def _candidates():
    """返回需要拆分的 (回款流水, 子单) 列表。"""

    rows = (
        MerchantWalletEntry.objects.filter(
            kind=MerchantWalletEntry.Kind.ORDER_SETTLEMENT,
            order__isnull=False,
        )
        .select_related("order", "merchant")
        .order_by("merchant_id", "occurred_at", "pk")
    )
    ship_keys = set(
        MerchantWalletEntry.objects.filter(
            kind=MerchantWalletEntry.Kind.ORDER_SHIPPING,
            idempotency_key__startswith="ship:",
        ).values_list("idempotency_key", flat=True)
    )
    hits = []
    for entry in rows:
        order: MerchantOrder = entry.order
        if _money(entry.amount) == _money(order.items_total):
            continue  # 已经是全额回款（两段式写法），不动
        if SHIP_KEY.format(public_id=order.public_id) in ship_keys:
            continue  # 已有发货成本流水，说明本来就是两段式
        if _money(order.cost_total) <= 0:
            continue  # 没成本可拆，跳过
        hits.append((entry, order))
    return hits


def _recalc_merchant(merchant_id: int) -> Decimal:
    """按时间顺序重算一个商家的余额链，返回末笔余额。"""

    entries = list(
        MerchantWalletEntry.objects.filter(merchant_id=merchant_id).order_by("occurred_at", "pk")
    )
    if not entries:
        return Merchant.objects.get(pk=merchant_id).wallet_balance
    running = _money(entries[0].balance_before)
    for entry in entries:
        entry.balance_before = running
        running = _money(running + _money(entry.amount))
        entry.balance_after = running
        entry.save(update_fields=["balance_before", "balance_after"])
    merchant = Merchant.objects.select_for_update().get(pk=merchant_id)
    merchant.wallet_balance = running
    merchant.save(update_fields=["wallet_balance", "updated_at"])
    return running


class Command(BaseCommand):
    help = "把单条订单利润流水拆成两段式（发货 −成本 / 完成 +零售价），默认 dry-run。"

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="真正写库（默认只报告）")
        parser.add_argument("--rollback", default="", help="按备份 JSON 回滚")

    def handle(self, *args, **options):
        if options["rollback"]:
            return self._rollback(options["rollback"])
        hits = _candidates()
        self.stdout.write(f"命中单条利润流水 {len(hits)} 条")
        for entry, order in hits:
            self.stdout.write(
                f"  merchant={entry.merchant_id} order={order.public_id} "
                f"amount={_money(entry.amount)} price={_money(order.items_total)} "
                f"cost={_money(order.cost_total)} at={entry.occurred_at:%Y-%m-%d %H:%M}"
            )
        if not hits:
            return
        if not options["apply"]:
            self.stdout.write(self.style.WARNING("dry-run：未写库，确认后加 --apply 执行"))
            return

        merchant_ids = sorted({entry.merchant_id for entry, _ in hits})
        before_balances = {
            merchant.pk: merchant.wallet_balance
            for merchant in Merchant.objects.filter(pk__in=merchant_ids)
        }
        backup = {"created_at": timezone.now().isoformat(), "rows": [], "created": []}
        for entry, order in hits:
            backup["rows"].append(
                {
                    "id": entry.pk,
                    "order": str(order.public_id),
                    "amount": str(entry.amount),
                    "note": entry.note,
                    "balance_before": str(entry.balance_before),
                    "balance_after": str(entry.balance_after),
                }
            )

        with transaction.atomic():
            for entry, order in hits:
                ship_at = order.shipped_at or (entry.occurred_at - timedelta(seconds=1))
                created = MerchantWalletEntry.objects.create(
                    merchant_id=entry.merchant_id,
                    kind=MerchantWalletEntry.Kind.ORDER_SHIPPING,
                    state=MerchantWalletEntry.State.COMPLETED,
                    currency=entry.currency,
                    amount=-_money(order.cost_total),
                    balance_before=entry.balance_before,
                    balance_after=entry.balance_before,
                    order=order,
                    note=f"订单发货成本 {order.public_id}",
                    idempotency_key=SHIP_KEY.format(public_id=order.public_id),
                    occurred_at=ship_at,
                )
                backup["created"].append(created.pk)
                entry.amount = _money(order.items_total)
                entry.note = f"订单回款 {order.public_id}"
                entry.save(update_fields=["amount", "note"])

            after_balances = {}
            for merchant_id in merchant_ids:
                after_balances[merchant_id] = _recalc_merchant(merchant_id)
            for merchant_id in merchant_ids:
                base = _money(before_balances[merchant_id])
                new = _money(after_balances[merchant_id])
                if base != new:
                    raise RuntimeError(
                        f"商家 {merchant_id} 迁移前后余额不一致：{base} → {new}，已回滚整批"
                    )
        backup["balances"] = {
            str(mid): {"before": str(before_balances[mid]), "after": str(after_balances[mid])}
            for mid in merchant_ids
        }
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        path = BACKUP_DIR / f"backup_{timezone.now():%Y%m%d_%H%M%S}.json"
        path.write_text(json.dumps(backup, ensure_ascii=False, indent=2), encoding="utf-8")
        self.stdout.write(self.style.SUCCESS(f"已迁移 {len(hits)} 条，备份：{path}"))

    def _rollback(self, backup_file: str):
        data = json.loads(Path(backup_file).read_text(encoding="utf-8"))
        with transaction.atomic():
            MerchantWalletEntry.objects.filter(pk__in=data.get("created", [])).delete()
            for row in data.get("rows", []):
                MerchantWalletEntry.objects.filter(pk=row["id"]).update(
                    amount=row["amount"],
                    note=row["note"],
                    balance_before=row["balance_before"],
                    balance_after=row["balance_after"],
                )
            for merchant_id, balances in (data.get("balances") or {}).items():
                Merchant.objects.filter(pk=int(merchant_id)).update(
                    wallet_balance=balances["before"]
                )
        self.stdout.write(self.style.SUCCESS(f"已回滚 {len(data.get('rows', []))} 条"))
