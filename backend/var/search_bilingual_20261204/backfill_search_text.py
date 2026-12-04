"""购物端中文关键词检索：``product_search_document.search_text`` 一次性回填（2026-12-04）。

方案背景（用户 2026-12-04 拍板「按方案 1 做」，单文档双语）：

* ``product_search_document`` 全库只有 en-GB 文档、``title`` 是英文，中文关键词
  MATCH 英文标题 → 中文搜索恒为 0；
* **不按 locale 另建文档**（2026-11-26 试过 55 条本地化文档，德语搜索 32→0，已回滚），
  而是在同一行上加 ``search_text`` = 英文 ``title`` + 该 SPU 的中文标题
  （``SpuTranslation`` zh*，``zh-CN`` 优先，取第一条非空）+ 品牌名。

本脚本只做「填列」，**不重建文档**：不碰 ``title`` / 价格 / 族字段 / ``published_at``
（全量 ``rebuild_search_document`` 会把 ``published_at`` 重置成 now，改变
``sort=newest`` 口径）。文本格式统一走 ``catalog.search_services.build_search_text``，
中文标题批量取走 ``chinese_titles_for_spus``（禁止 N+1）。

用法（在 ``backend/`` 目录下）：

    ../.venv/Scripts/python.exe -I var/search_bilingual_20261204/backfill_search_text.py
    ../.venv/Scripts/python.exe -I var/search_bilingual_20261204/backfill_search_text.py --apply
    ../.venv/Scripts/python.exe -I var/search_bilingual_20261204/backfill_search_text.py --verify

产物（本目录，已 gitignore）：

* ``plan_summary.json``   DRY_RUN 计划计数
* ``backup_before.json``  apply 前被改动行的旧 ``search_text``（回滚依据）
* ``apply_summary.json``  apply 计数
* ``verify_after.json``   ``--verify`` 复核 + 中英文检索实测
"""

import argparse
import json
import os
import sys
import time
import traceback

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.db import connection, transaction  # noqa: E402

from catalog.models import ProductSearchDocument  # noqa: E402
from catalog.search_normalize import normalize_query  # noqa: E402
from catalog.search_services import (  # noqa: E402
    build_search_text,
    chinese_titles_for_spus,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
PLAN_JSON = os.path.join(HERE, "plan_summary.json")
BACKUP_JSON = os.path.join(HERE, "backup_before.json")
APPLY_JSON = os.path.join(HERE, "apply_summary.json")
VERIFY_JSON = os.path.join(HERE, "verify_after.json")

BATCH_SIZE = 500
READ_CHUNK = 1000

#: 复核用的检索串（before/after 对照；英文是零回归基线）。
VERIFY_QUERIES = [
    "瑜伽锻炼套装",
    "便携式陶瓷材质风扇加热器",
    "金属制USB闪存盘",
    "冰箱",
    "咖啡机",
    "电视",
    "火星基地",
    "DAHTEC 2800W",
    "Yoga Workout Set",
    "iPhone",
    "Galaxy",
    "iPhone18",
    "usb32gb",
]


def db_info() -> str:
    name = settings.DATABASES["default"].get("NAME")
    host = settings.DATABASES["default"].get("HOST") or "localhost"
    port = settings.DATABASES["default"].get("PORT") or ""
    return f"{name} @ {host}:{port} (vendor={connection.vendor})"


def has_cjk(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text or "")


def iter_plan():
    """逐批产出 (pk, spu_id, title, brand_name, old_text, new_text, zh_title)。

    每 1,000 行一批：中文标题按批一次批量查（``chinese_titles_for_spus``）。
    """

    rows = ProductSearchDocument.objects.order_by("pk").values(
        "pk", "spu_id", "title", "brand_name", "search_text"
    )
    batch: list[dict] = []
    for row in rows.iterator(chunk_size=READ_CHUNK):
        batch.append(row)
        if len(batch) >= READ_CHUNK:
            yield from _with_titles(batch)
            batch = []
    if batch:
        yield from _with_titles(batch)


def _with_titles(batch: list[dict]):
    titles = chinese_titles_for_spus([row["spu_id"] for row in batch])
    for row in batch:
        zh_title = titles.get(row["spu_id"], "")
        new_text = build_search_text(row["title"] or "", zh_title, row["brand_name"] or "")
        yield (
            row["pk"],
            row["spu_id"],
            row["title"] or "",
            row["brand_name"] or "",
            row["search_text"] or "",
            new_text,
            zh_title,
        )


def plan() -> dict:
    counters = {
        "docs_total": 0,
        "docs_with_zh_title": 0,
        "docs_without_zh_title": 0,
        "docs_empty_title": 0,
        "docs_already_ok": 0,
        "docs_to_update": 0,
        "docs_with_cjk_after": 0,
        "docs_empty_search_text_after": 0,
    }
    samples: list[dict] = []
    for pk, spu_id, title, brand, old_text, new_text, zh_title in iter_plan():
        counters["docs_total"] += 1
        if zh_title:
            counters["docs_with_zh_title"] += 1
        else:
            counters["docs_without_zh_title"] += 1
        if not title:
            counters["docs_empty_title"] += 1
        if not new_text:
            counters["docs_empty_search_text_after"] += 1
        if has_cjk(new_text):
            counters["docs_with_cjk_after"] += 1
        if old_text == new_text:
            counters["docs_already_ok"] += 1
        else:
            counters["docs_to_update"] += 1
            if len(samples) < 5:
                samples.append(
                    {
                        "pk": pk,
                        "spu_id": spu_id,
                        "old": old_text[:120],
                        "new": new_text[:200],
                        "has_zh": bool(zh_title),
                    }
                )
    counters["samples"] = samples
    return counters


def apply() -> dict:
    counters = {"docs_total": 0, "docs_updated": 0, "batches": 0}
    backup: list[dict] = []
    pending: list[ProductSearchDocument] = []
    with transaction.atomic():
        for pk, _spu_id, _title, _brand, old_text, new_text, _zh in iter_plan():
            counters["docs_total"] += 1
            if old_text == new_text:
                continue
            pending.append(ProductSearchDocument(pk=pk, search_text=new_text))
            backup.append({"pk": pk, "old_search_text": old_text})
            if len(pending) >= BATCH_SIZE:
                ProductSearchDocument.objects.bulk_update(pending, ["search_text"])
                counters["docs_updated"] += len(pending)
                counters["batches"] += 1
                print(f"  updated {counters['docs_updated']} / batch {counters['batches']}")
                pending.clear()
        if pending:
            ProductSearchDocument.objects.bulk_update(pending, ["search_text"])
            counters["docs_updated"] += len(pending)
            counters["batches"] += 1
    with open(BACKUP_JSON, "w", encoding="utf-8") as handle:
        json.dump(backup, handle, ensure_ascii=False)
    return counters


def rollback() -> dict:
    with open(BACKUP_JSON, encoding="utf-8") as handle:
        backup = json.load(handle)
    restored = 0
    with transaction.atomic():
        for start in range(0, len(backup), BATCH_SIZE):
            chunk = backup[start : start + BATCH_SIZE]
            rows = [
                ProductSearchDocument(pk=item["pk"], search_text=item["old_search_text"])
                for item in chunk
            ]
            ProductSearchDocument.objects.bulk_update(rows, ["search_text"])
            restored += len(rows)
    return {"restored": restored}


def _search_total(query: str) -> dict:
    """按接口同一入口（``search_documents``）实测 total/首条/耗时。"""

    from catalog.search_services import search_documents
    from offers.models import Market

    market = Market.objects.get(code="GB")
    started = time.perf_counter()
    result = search_documents(market=market, query=query)
    elapsed_ms = (time.perf_counter() - started) * 1000
    items = result["items"]
    return {
        "query": query,
        "total": result["total"],
        "first_title": items[0]["title"] if items else None,
        "first_spu": items[0]["spu_public_id"] if items else None,
        "elapsed_ms": round(elapsed_ms, 1),
    }


def _fulltext_index() -> dict:
    if connection.vendor != "mysql":
        return {"vendor": connection.vendor, "fulltext_index": None}
    with connection.cursor() as cursor:
        cursor.execute(
            "SHOW INDEX FROM product_search_document WHERE Key_name = %s", ["psd_search_text_ft"]
        )
        rows = cursor.fetchall()
    return {
        "vendor": connection.vendor,
        "fulltext_index": "psd_search_text_ft",
        "columns": len(rows),
    }


def verify() -> dict:
    counters = {
        "docs_total": 0,
        "docs_empty_search_text": 0,
        "docs_mismatch_vs_build": 0,
        "docs_with_zh_but_text_missing_zh": 0,
        "docs_with_cjk": 0,
        "docs_without_zh_title": 0,
    }
    mismatches: list[dict] = []
    for pk, spu_id, _title, _brand, current, new_text, zh_title in iter_plan():
        counters["docs_total"] += 1
        if not zh_title:
            counters["docs_without_zh_title"] += 1
        if not current:
            counters["docs_empty_search_text"] += 1
        if current != new_text:
            counters["docs_mismatch_vs_build"] += 1
            if len(mismatches) < 10:
                mismatches.append(
                    {
                        "pk": pk,
                        "spu_id": spu_id,
                        "current": current[:120],
                        "expected": new_text[:160],
                    }
                )
        if zh_title and zh_title.strip() not in current:
            # 少数 zh 标题带首尾空格（实测 3 条），``build_search_text`` 会 strip，
            # 这里按 strip 后的口径比较。
            counters["docs_with_zh_but_text_missing_zh"] += 1
        if has_cjk(current):
            counters["docs_with_cjk"] += 1
    counters["mismatches_sample"] = mismatches
    counters["fulltext"] = _fulltext_index()
    counters["searches"] = [_search_total(query) for query in VERIFY_QUERIES]
    counters["searches_sample_normalized"] = {q: normalize_query(q) for q in VERIFY_QUERIES}
    counters["ok"] = (
        counters["docs_total"] > 0
        and counters["docs_empty_search_text"] == 0
        and counters["docs_mismatch_vs_build"] == 0
        and counters["docs_with_zh_but_text_missing_zh"] == 0
    )
    return counters


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--apply", action="store_true", help="写入 search_text（默认 DRY_RUN）")
    group.add_argument("--verify", action="store_true", help="复核填充率 + 检索实测（只读）")
    group.add_argument("--rollback", action="store_true", help="用 backup_before.json 还原")
    args = parser.parse_args()

    print(f"DB: {db_info()}")
    mode = (
        "APPLY"
        if args.apply
        else "VERIFY"
        if args.verify
        else "ROLLBACK"
        if args.rollback
        else "DRY_RUN"
    )
    print(f"mode: {mode}")
    started = time.perf_counter()
    try:
        if args.apply:
            counters = apply()
            target = APPLY_JSON
        elif args.verify:
            counters = verify()
            target = VERIFY_JSON
        elif args.rollback:
            counters = rollback()
            target = os.path.join(HERE, "rollback_summary.json")
        else:
            counters = plan()
            target = PLAN_JSON
        counters["elapsed_seconds"] = round(time.perf_counter() - started, 1)
        counters["db"] = db_info()
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(counters, handle, ensure_ascii=False, indent=2)
        print(
            json.dumps(
                {k: v for k, v in counters.items() if k != "searches"}, ensure_ascii=False, indent=2
            )
        )
        if "searches" in counters:
            print("--- searches ---")
            for row in counters["searches"]:
                print(
                    f"{row['query']:<26} total={row['total']:<6} "
                    f"{row['elapsed_ms']:>7.1f}ms  first={row['first_title']}"
                )
        print(f"wrote {target}")
        if args.verify:
            return 0 if counters["ok"] else 1
        return 0
    except Exception:  # noqa: BLE001 - 一次性脚本：失败要完整堆栈
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    sys.exit(main())
