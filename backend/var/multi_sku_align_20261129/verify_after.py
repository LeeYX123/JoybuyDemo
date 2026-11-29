"""多规格一致化 · 对齐后复核（只读）。

复核口径（docs/22 R6 / F1）：
1. 不存在「部分规格在售」的商家×SPU：``0 < 在售规格数 < 可售规格数`` → 0；
2. 对每个有在售规格的组合，``在售规格数 == 可售规格数``（回滚/漏补会暴露）；
3. 额外报告「在售 > 可售」（说明有规格既被平台下架又在售，数据不一致）。

范围与 ``report_partial.py`` 一致：SPU ACTIVE、SKU ACTIVE、商家接单中、
排除 IMPORT_FALLBACK 兜底账号。范围外商家的组合单独计数，不混入结论。

产物：``verify_after.json``。退出码：0 = 通过；1 = 存在未对齐组合。

用法（在 backend/ 目录下）：
    ../.venv/Scripts/python.exe -I var/multi_sku_align_20261129/verify_after.py
"""

import json
import os
import sys
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent
BASE = OUT_DIR.parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

import importlib.util  # noqa: E402

from django.utils import timezone  # noqa: E402


def _load_report_module():
    if "_multi_sku_report" in sys.modules:
        return sys.modules["_multi_sku_report"]
    path = OUT_DIR / "report_partial.py"
    spec = importlib.util.spec_from_file_location("_multi_sku_report", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_multi_sku_report"] = module
    spec.loader.exec_module(module)
    return module


def verify(*, include_import_fallback: bool = False) -> dict:
    report = _load_report_module()
    collection = report.collect_partial_pairs(include_import_fallback=include_import_fallback)
    stats = collection.get("stats", [])
    in_scope = [row for row in stats if row["in_scope"]]
    partial = [row for row in in_scope if 0 < row["listed_count"] < row["listable_count"]]
    over = [row for row in in_scope if row["listed_count"] > row["listable_count"]]
    equal = [row for row in in_scope if row["listed_count"] == row["listable_count"]]
    return {
        "generated_at": timezone.now().isoformat(),
        "include_import_fallback": include_import_fallback,
        "pairs_checked": len(in_scope),
        "pairs_equal": len(equal),
        "partial_pairs": len(partial),
        "over_listed_pairs": len(over),
        "out_of_scope_partial_pairs": collection["excluded"]["pairs"],
        "out_of_scope_by_merchant_type": collection["excluded"]["by_merchant_type"],
        "partial_examples": [
            {
                "merchant_id": row["merchant_id"],
                "spu_public_id": str(row["spu"]),
                "listed": row["listed_count"],
                "listable": row["listable_count"],
            }
            for row in partial[:20]
        ],
        "over_listed_examples": [
            {
                "merchant_id": row["merchant_id"],
                "spu_public_id": str(row["spu"]),
                "listed": row["listed_count"],
                "listable": row["listable_count"],
            }
            for row in over[:20]
        ],
        "passed": not partial and not over,
    }


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--include-import-fallback",
        action="store_true",
        help="把 IMPORT_FALLBACK（自营兜底账号）也纳入复核（默认排除）",
    )
    args = parser.parse_args()

    result = verify(include_import_fallback=args.include_import_fallback)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    (OUT_DIR / "verify_after.json").write_text(text, encoding="utf-8")
    print(text)
    if not result["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
