"""回填 ``SpuDetail.important_info_tables``（2026-12-03）。

真站「Important Information」是两列表格；历史爬虫把它拍平进了
``content_sections``。本命令只从**原始结构**回填，绝不从拍平文本反解：

* ``--html-dir``：目录下 ``<source_id>.html`` / ``<public_id>.html`` 原始详情页，
  优先读 DOM ``<table>``，其次读 flight ``wareTextImportantInfo`` 的 HTML；
* ``--table-json`` + ``--spu``：已经按原始结构解析好的表格 JSON
  （单个表格对象或表格数组），供小批量/抽样回填；
* 默认 DRY_RUN，只有 ``--apply`` 才写库；``--report`` 输出 JSON 清单。

没有原始 HTML / 表格 JSON 时命令只统计候选、不写任何行——本地
``var/crawl_exports/**`` 的 dataset 只有拍平后的 product.json，不能用来回填。
"""

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from catalog.models import Spu, SpuDetail, SpuSourceIdentity

IMPORTANT_TITLES = {"important information", "重要信息"}


def _has_important_section(detail) -> bool:
    for section in detail.content_sections or []:
        if not isinstance(section, dict):
            continue
        if str(section.get("title") or "").strip().lower() in IMPORTANT_TITLES:
            return True
    return False


def _looks_like_table(detail) -> bool:
    """仅用于影响面估算：全段落、>=7 个块，符合「标题+表头+成对行」。"""

    for section in detail.content_sections or []:
        if not isinstance(section, dict):
            continue
        if str(section.get("title") or "").strip().lower() not in IMPORTANT_TITLES:
            continue
        blocks = section.get("blocks") or []
        if len(blocks) >= 7 and all(
            isinstance(block, dict) and block.get("type") == "paragraph" for block in blocks
        ):
            return True
    return False


def _tables_from_html(path: Path) -> list[dict]:
    from joybuy_crawler.parsers.joybuy_uk import (
        _important_info_tables_from_flight,
        extract_dom_important_info_tables,
    )
    from parsel import Selector

    html = path.read_text(encoding="utf-8", errors="ignore")
    tables = extract_dom_important_info_tables(Selector(html))
    if not tables:
        tables = _important_info_tables_from_flight(html)
    return tables


def _normalize_tables(value) -> list[dict]:
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    return [
        table for table in value if isinstance(table, dict) and table.get("rows")
    ]


class Command(BaseCommand):
    help = "回填 SpuDetail.important_info_tables（默认 DRY_RUN，不写库）"

    def add_arguments(self, parser):
        parser.add_argument("--spu", type=int, action="append", default=[], help="只处理指定 SPU id，可重复")
        parser.add_argument("--source-id", action="append", default=[], help="按源站 source_id 定位 SPU，可重复")
        parser.add_argument("--html-dir", type=Path, help="原始详情页 HTML 目录（<source_id>.html）")
        parser.add_argument(
            "--table-json",
            type=Path,
            help="已解析好的表格 JSON（对象或数组），需配合 --spu",
        )
        parser.add_argument("--limit", type=int, default=0, help="最多处理多少个候选（0=全部）")
        parser.add_argument("--apply", action="store_true", help="真正写库；缺省为 DRY_RUN")
        parser.add_argument("--report", type=Path, help="把清单/结果写成 JSON")

    def handle(self, *args, **options):
        apply = bool(options["apply"])
        limit = int(options["limit"] or 0)
        spu_ids = list(options["spu"])
        for source_id in options["source_id"]:
            identity = (
                SpuSourceIdentity.objects.filter(source_system="joybuy_uk", source_id=source_id)
                .select_related("spu")
                .first()
            )
            if identity is None:
                raise CommandError(f"找不到 source_id={source_id} 的 SPU")
            spu_ids.append(identity.spu_id)

        candidates = SpuDetail.objects.select_related("spu").order_by("spu_id")
        if spu_ids:
            candidates = candidates.filter(spu_id__in=spu_ids)
        else:
            candidates = candidates.all()

        details = [detail for detail in candidates.iterator(chunk_size=1000) if _has_important_section(detail)]
        tableish = [detail for detail in details if _looks_like_table(detail)]
        missing = [detail for detail in details if not (detail.important_info_tables or [])]
        report = {
            "apply": apply,
            "candidates_with_important_section": len(details),
            "candidates_looking_like_table": len(tableish),
            "active_looking_like_table": Spu.objects.filter(
                id__in=[detail.spu_id for detail in tableish], status=Spu.Status.ACTIVE
            ).count(),
            "missing_structured_tables": len(missing),
            "table_like_spu_ids": [detail.spu_id for detail in tableish],
            "missing_structured_spu_ids": [detail.spu_id for detail in missing],
            "updated": [],
            "skipped": [],
        }

        if options["table_json"]:
            if len(spu_ids) != 1:
                raise CommandError("--table-json 需要且只能配合一个 --spu")
            payload = json.loads(options["table_json"].read_text(encoding="utf-8"))
            tables = _normalize_tables(payload)
            if not tables:
                raise CommandError("--table-json 里没有有效表格（需要 rows）")
            detail = SpuDetail.objects.filter(spu_id=spu_ids[0]).first()
            if detail is None:
                raise CommandError(f"SPU {spu_ids[0]} 没有 SpuDetail")
            self._write(detail, tables, apply=apply, report=report)
            self._finish(report, options)
            return

        html_dir = options["html_dir"]
        if not html_dir:
            self._finish(report, options)
            self.stdout.write(
                self.style.WARNING(
                    "未提供 --html-dir / --table-json：仅统计，未写任何行。"
                    "本地 crawl_exports 只有拍平后的 product.json，不能作为回填来源。"
                )
            )
            return
        if not html_dir.is_dir():
            raise CommandError(f"--html-dir 不是目录：{html_dir}")

        targets = missing[: limit or None]
        for detail in targets:
            source_id = (
                SpuSourceIdentity.objects.filter(
                    spu_id=detail.spu_id, source_system="joybuy_uk"
                )
                .values_list("source_id", flat=True)
                .first()
            )
            public_id = str(detail.spu.public_id)
            path = None
            for stem in (source_id, public_id):
                if not stem:
                    continue
                candidate = html_dir / f"{stem}.html"
                if candidate.is_file():
                    path = candidate
                    break
            if path is None:
                report["skipped"].append({"spu_id": detail.spu_id, "reason": "html_not_found"})
                continue
            tables = _tables_from_html(path)
            if not tables:
                report["skipped"].append(
                    {"spu_id": detail.spu_id, "reason": "no_table_in_html", "path": str(path)}
                )
                continue
            self._write(detail, tables, apply=apply, report=report)

        self._finish(report, options)

    def _write(self, detail, tables, *, apply, report):
        row_count = sum(len(table.get("rows") or []) for table in tables)
        if apply:
            with transaction.atomic():
                detail.important_info_tables = tables
                detail.save(update_fields=["important_info_tables", "updated_at"])
        report["updated"].append(
            {
                "spu_id": detail.spu_id,
                "public_id": str(detail.spu.public_id),
                "tables": len(tables),
                "rows": row_count,
                "applied": apply,
            }
        )
        self.stdout.write(
            f"{'APPLY' if apply else 'DRY_RUN'} spu={detail.spu_id} "
            f"tables={len(tables)} rows={row_count}"
        )

    def _finish(self, report, options):
        self.stdout.write(
            "候选（含 Important Information 区块）=%d，疑似表格=%d（ACTIVE %d），"
            "缺结构化表格=%d，本次写入=%d，跳过=%d"
            % (
                report["candidates_with_important_section"],
                report["candidates_looking_like_table"],
                report["active_looking_like_table"],
                report["missing_structured_tables"],
                len(report["updated"]),
                len(report["skipped"]),
            )
        )
        if options["report"]:
            options["report"].parent.mkdir(parents=True, exist_ok=True)
            options["report"].write_text(
                json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            self.stdout.write(f"报告：{options['report']}")
