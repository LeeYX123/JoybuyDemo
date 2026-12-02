"""把 dev 的 SPU 上下架状态（status）全量同步到产线（2026-12-02，用户拍板第 1 项）。

背景：产线还挂着 dev 已下架的商品（dev INACTIVE 5,022 / DRAFT 419，产线
INACTIVE 仅 2 / DRAFT 388）。本命令按 ``public_id``（32 位 hex）求共有 SPU，
把产线 status 对齐到 dev，**只更新既有共有 SPU**，不新增/删除任何 SPU 行
（dev-only 行是「商品主数据同步」任务的领域，碰到即跳过并计数）。

红线：**禁止裸 UPDATE spu.status**——必须复用既有「商品池 平台下架/上架」链路
（与 ``AdminProductPoolActionsView`` 的 unpublish / publish 完全同口径）：

- ``*→INACTIVE``（平台下架链路）：
  1. 该 SPU 全部 ACTIVE Offer → ``INACTIVE`` + ``removed_by_platform=True`` +
     ``removed_at=now``（级联留痕，历史行保留）；
  2. ``spu.status → INACTIVE``；
  3. ``refresh_spu_search_documents(spu)``（非 ACTIVE → 删除全部市场文档）。
- ``*→ACTIVE``（平台上架链路）：复用
  ``merchant_ops.views_catalog._activate_offers_on_publish``——复活
  ``DRAFT`` 与 ``removed_by_platform=True`` 的 Offer（商家接单中且已补折扣），
  价格快照原样保留；随后 ``spu.status → ACTIVE`` + 逐市场重建文档。
  商品没有任何可激活报价时（``PRODUCT_OFFER_MISSING``）按任务口径仍置
  status 并如实记录（区别于管理端接口的 400 中断）。
- ``*→DRAFT``：纯 status 更新 + 文档刷新（非 ACTIVE → 删除文档）。

幂等：status 已一致的 SPU 直接跳过，重复执行 0 变更；分批
``transaction.atomic``（默认 300 SPU/批）可断点续跑。

回滚：``--rollback-file`` 生成 SQL，逐 SPU 记旧 status、逐受影响 Offer 记
旧 ``status``/``removed_by_platform``/``removed_at``（上架链路按「调用前的
候选 Offer」快照，恢复到旧值对未变行是等值 no-op，安全）。

用法（dev 导出件为 JSONL，每行 ``{"public_id": "<32hex>", "status": "..."}``）：

- 预演（默认）：``python manage.py sync_spu_status_from_dev_20261202 --dev-file /tmp/dev_spu_status.jsonl``
- 写库：``... --apply --rollback-file /srv/backups/status_sync_rollback_20261202.sql``
- 报告：``--report /tmp/prod_status_apply.json``
"""

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from catalog.models import Spu
from catalog.search_services import refresh_spu_search_documents

VALID_STATUSES = {Spu.Status.ACTIVE, Spu.Status.INACTIVE, Spu.Status.DRAFT}
DEFAULT_BATCH_SIZE = 300
DEFAULT_SAMPLE = 10

AUDIT_ACTION = "SPU_STATUS_SYNCED_FROM_DEV"


def sql_str(value: str) -> str:
    """产线 mysql 是 ANSI_QUOTES 模式：字符串一律单引号并转义。"""

    return "'" + str(value).replace("\\", "\\\\").replace("'", "''") + "'"


class Command(BaseCommand):
    help = "按 public_id 把产线共有 SPU 的 status 对齐 dev（复用平台下架/上架链路，幂等分批）。"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dev-file",
            required=True,
            metavar="PATH",
            help="dev 导出件（JSONL：每行 {\"public_id\": \"<32hex>\", \"status\": \"...\"}）。",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="真正写库；缺省只做 dry-run 预演。",
        )
        parser.add_argument(
            "--rollback-file",
            default="",
            metavar="PATH",
            help="apply 模式下生成回滚 SQL（逐 SPU 旧 status + 逐 Offer 旧 removed_by_platform 等）。",
        )
        parser.add_argument(
            "--report",
            default="",
            metavar="PATH",
            help="把计划/执行统计写为 UTF-8 JSON。",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=DEFAULT_BATCH_SIZE,
            metavar="N",
            help=f"每批 atomic 的 SPU 数（默认 {DEFAULT_BATCH_SIZE}）。",
        )
        parser.add_argument(
            "--sample",
            type=int,
            default=DEFAULT_SAMPLE,
            metavar="N",
            help=f"报告里每种转移的样例 public_id 数（默认 {DEFAULT_SAMPLE}）。",
        )

    # ------------------------------------------------------------------ input

    def _load_dev_status(self, path: str) -> tuple[dict[str, str], dict[str, int]]:
        """读 dev 导出件：public_id(32hex 小写) → status；坏状态值单独计数。"""

        dev: dict[str, str] = {}
        bad_status: dict[str, int] = {}
        with Path(path).open(encoding="utf-8") as handle:
            for lineno, line in enumerate(handle, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                    pid = str(record["public_id"]).replace("-", "").strip().lower()
                    status = str(record["status"]).strip().upper()
                except (json.JSONDecodeError, KeyError, AttributeError) as exc:
                    raise CommandError(f"dev 文件第 {lineno} 行解析失败: {exc}") from exc
                if len(pid) != 32:
                    raise CommandError(f"dev 文件第 {lineno} 行 public_id 不是 32 位 hex: {pid!r}")
                if status not in VALID_STATUSES:
                    bad_status[status] = bad_status.get(status, 0) + 1
                    continue
                dev[pid] = status
        return dev, bad_status

    # ---------------------------------------------------------------- handlers

    def _apply_unlist(self, spu, *, now) -> tuple[int, list[dict]]:
        """平台下架链路（= AdminProductPoolActionsView unpublish 级联）。"""

        from offers.models import Offer

        cascading = list(
            Offer.objects.filter(sku__spu=spu, status=Offer.Status.ACTIVE).values(
                "id", "status", "removed_by_platform", "removed_at"
            )
        )
        if cascading:
            Offer.objects.filter(sku__spu=spu, status=Offer.Status.ACTIVE).update(
                status=Offer.Status.INACTIVE,
                removed_by_platform=True,
                removed_at=now,
                updated_at=now,
            )
        spu.status = Spu.Status.INACTIVE
        spu.save(update_fields=["status", "updated_at"])
        rollback_rows = [
            {
                "offer_id": row["id"],
                "status": row["status"],
                "removed_by_platform": row["removed_by_platform"],
                "removed_at": row["removed_at"],
            }
            for row in cascading
        ]
        return len(cascading), rollback_rows

    def _apply_publish(self, spu, *, now) -> tuple[int, int, int, list[dict]]:
        """平台上架链路（= AdminProductPoolActionsView publish）。

        返回 ``(activated_offers, skipped_offers, no_offer_flag, rollback_rows)``。
        没有任何可激活报价时管理端接口会 400 中断；同步场景按任务口径仍置
        status，``no_offer_flag=1`` 如实记录。
        """

        from merchant_ops.views_catalog import StaffApiError, _activate_offers_on_publish
        from offers.models import Offer

        # 快照上架链路的候选 Offer（DRAFT / removed_by_platform=True 且非 ACTIVE），
        # 供回滚 SQL 记旧值；未实际被改动的行恢复旧值是等值 no-op。
        candidates = list(
            Offer.objects.filter(sku__spu=spu)
            .exclude(status=Offer.Status.ACTIVE)
            .filter(status=Offer.Status.DRAFT)
            .values("id", "status", "removed_by_platform", "removed_at")
        )
        candidates += list(
            Offer.objects.filter(sku__spu=spu, removed_by_platform=True)
            .exclude(status=Offer.Status.ACTIVE)
            .exclude(status=Offer.Status.DRAFT)
            .values("id", "status", "removed_by_platform", "removed_at")
        )
        rollback_rows = [
            {
                "offer_id": row["id"],
                "status": row["status"],
                "removed_by_platform": row["removed_by_platform"],
                "removed_at": row["removed_at"],
            }
            for row in candidates
        ]
        no_offer = 0
        try:
            activated = _activate_offers_on_publish(spu)
            skipped = len(candidates) - activated
        except StaffApiError:
            # 商品池接口语义是「无可激活报价」400（无 Offer，或仅剩封店/未补折扣
            # 商家的报价）；同步按任务口径仍置 status，如实计入
            # publish_without_activatable_offers，候选报价计入 offer_activation_skipped。
            activated = 0
            skipped = len(candidates)
            no_offer = 1
        spu.status = Spu.Status.ACTIVE
        spu.save(update_fields=["status", "updated_at"])
        return activated, skipped, no_offer, rollback_rows

    def _apply_draft(self, spu) -> int:
        """纯 status 更新（→DRAFT）：先落状态再刷新文档（非 ACTIVE → 删除）。"""

        spu.status = Spu.Status.DRAFT
        spu.save(update_fields=["status", "updated_at"])
        return refresh_spu_search_documents(spu)

    # ------------------------------------------------------------------- main

    def handle(self, *args, **options):
        apply_mode = bool(options["apply"])
        dev_file = options["dev_file"]
        batch_size = int(options["batch_size"])
        if batch_size <= 0:
            raise CommandError("--batch-size 必须 > 0")
        sample_limit = int(options["sample"])
        rollback_path = options["rollback_file"] or ""
        report_path = options["report"] or ""

        dev, bad_status = self._load_dev_status(dev_file)
        self.stdout.write(f"dev 导出件 {dev_file}: {len(dev)} 个 SPU（坏状态 {bad_status or '无'}）")

        plans: list[dict] = []
        skip_dev_absent = 0
        prod_total = 0
        transition_counts: dict[str, int] = {}
        samples: dict[str, list[str]] = {}

        for spu in Spu.objects.all().order_by("pk").iterator():
            prod_total += 1
            pid = spu.public_id.hex  # UUID.hex = 32 位小写 hex
            target = dev.get(pid)
            if target is None:
                skip_dev_absent += 1  # dev-only 缺席：商品主数据同步任务的领域，不碰
                continue
            if spu.status == target:
                continue  # 已一致：幂等跳过
            transition = f"{spu.status}->{target}"
            transition_counts[transition] = transition_counts.get(transition, 0) + 1
            if len(samples.get(transition, [])) < sample_limit:
                samples.setdefault(transition, []).append(pid)
            plans.append({"spu_pk": spu.pk, "transition": transition})

        stats = {
            "mode": "apply" if apply_mode else "dry-run",
            "dev_file": dev_file,
            "dev_entries": len(dev),
            "dev_bad_status": bad_status,
            "prod_total": prod_total,
            "dev_absent_skipped": skip_dev_absent,
            "planned": dict(sorted(transition_counts.items())),
            "planned_total": sum(transition_counts.values()),
            "already_consistent": prod_total - skip_dev_absent - sum(transition_counts.values()),
            "applied": {},
            "offer_cascade_removed": 0,
            "offers_restored": 0,
            "offer_activation_skipped": 0,
            "publish_without_activatable_offers": 0,
            "docs_deleted": 0,
            "spus_doc_rebuilt": 0,
            "batches": 0,
            "rollback_file": "",
            "rollback_spu_rows": 0,
            "rollback_offer_rows": 0,
            "samples": samples,
        }

        if not apply_mode:
            self._finish_report(stats, report_path, dry_run=True)
            return

        now = timezone.now()
        rollback_spus: list[dict] = []  # [{public_id, status}]
        rollback_offers: list[dict] = []
        applied_counts: dict[str, int] = {}

        for start in range(0, len(plans), batch_size):
            batch = plans[start : start + batch_size]
            pks = [item["spu_pk"] for item in batch]
            by_pk = {item["spu_pk"]: item["transition"] for item in batch}
            with transaction.atomic():
                for spu in Spu.objects.filter(pk__in=pks).order_by("pk"):
                    transition = by_pk[spu.pk]
                    target = transition.split("->", 1)[1]
                    rollback_spus.append({"public_id": spu.public_id.hex, "status": spu.status})
                    if target == Spu.Status.INACTIVE:
                        cascaded, offer_rows = self._apply_unlist(spu, now=now)
                        rollback_offers.extend(offer_rows)
                        stats["offer_cascade_removed"] += cascaded
                        stats["docs_deleted"] += refresh_spu_search_documents(spu)
                    elif target == Spu.Status.ACTIVE:
                        activated, skipped, no_offer, offer_rows = self._apply_publish(
                            spu, now=now
                        )
                        rollback_offers.extend(offer_rows)
                        stats["offers_restored"] += activated
                        stats["offer_activation_skipped"] += skipped
                        stats["publish_without_activatable_offers"] += no_offer
                        if refresh_spu_search_documents(spu) == 0:
                            stats["spus_doc_rebuilt"] += 1
                    else:  # →DRAFT
                        stats["docs_deleted"] += self._apply_draft(spu)
                    applied_counts[transition] = applied_counts.get(transition, 0) + 1
            stats["batches"] += 1
            self.stdout.write(
                f"  批次 {stats['batches']}: 已处理 {min(start + batch_size, len(plans))}/{len(plans)}"
            )

        stats["applied"] = dict(sorted(applied_counts.items()))
        if rollback_path:
            self._write_rollback(rollback_path, rollback_spus, rollback_offers)
            stats["rollback_file"] = rollback_path
            stats["rollback_spu_rows"] = len(rollback_spus)
            stats["rollback_offer_rows"] = len(rollback_offers)
        self._audit(dict(stats))
        self._finish_report(stats, report_path, dry_run=False)

    # ------------------------------------------------------------------ output

    def _write_rollback(self, path: str, rollback_spus: list[dict], rollback_offers: list[dict]) -> None:
        lines = [
            "-- sync_spu_status_from_dev_20261202 回滚 SQL",
            f"-- 生成时间 {timezone.now().isoformat()}",
            f"-- SPU {len(rollback_spus)} 行 / Offer {len(rollback_offers)} 行",
            "-- 注意：本文件只恢复 spu.status 与 offer 的旧值；搜索文档需按市场",
            "-- 重跑 refresh_spu_search_documents（或整体用整库 dump 恢复）。",
            "SET FOREIGN_KEY_CHECKS=0;",
            "START TRANSACTION;",
        ]
        for row in rollback_spus:
            lines.append(
                f"UPDATE `spu` SET `status`={sql_str(row['status'])} "
                f"WHERE `public_id`={sql_str(row['public_id'])};"
            )
        for row in rollback_offers:
            removed_at = (
                "NULL" if row["removed_at"] is None else sql_str(row["removed_at"].isoformat())
            )
            lines.append(
                f"UPDATE `offer` SET `status`={sql_str(row['status'])}, "
                f"`removed_by_platform`={1 if row['removed_by_platform'] else 0}, "
                f"`removed_at`={removed_at} WHERE `id`={int(row['offer_id'])};"
            )
        lines.append("COMMIT;")
        lines.append("SET FOREIGN_KEY_CHECKS=1;")
        Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _audit(self, stats: dict) -> None:
        from audit.services import record_audit_entry

        record_audit_entry(
            actor=None,
            action=AUDIT_ACTION,
            target_type="spu",
            target_id="bulk",
            reason="sync_spu_status_from_dev_20261202 management command",
            before_state={},
            after_state=stats,
        )

    def _finish_report(self, stats: dict, report_path: str, *, dry_run: bool) -> None:
        if report_path:
            Path(report_path).write_text(
                json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        mode = "DRY RUN（未写库；写库请加 --apply）" if dry_run else "APPLIED"
        self.stdout.write(self.style.MIGRATE_HEADING(f"SPU status dev→prod 同步 [{mode}]"))
        for key in (
            "dev_entries",
            "prod_total",
            "dev_absent_skipped",
            "already_consistent",
            "planned",
            "planned_total",
            "applied",
            "offer_cascade_removed",
            "offers_restored",
            "offer_activation_skipped",
            "publish_without_activatable_offers",
            "docs_deleted",
            "spus_doc_rebuilt",
            "batches",
            "rollback_file",
            "rollback_spu_rows",
            "rollback_offer_rows",
        ):
            self.stdout.write(f"  {key}: {stats[key]}")
        for transition, pids in stats["samples"].items():
            self.stdout.write(f"  样例 {transition}: {', '.join(pids[:5])}")
