"""C-17 已售数量重跑脚本：dry-run 不写库、CSV 有差异、二次执行无新增。"""

import csv
import json
import shutil
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase

from catalog.management.commands.reroll_sold_counts import parse_sold_amount, sold_label
from catalog.models import Spu, SpuDetail
from merchants.models import Merchant


class SoldAmountParseTests(TestCase):
    def test_parse(self):
        self.assertEqual(parse_sold_amount("3"), 3)
        self.assertEqual(parse_sold_amount("100+"), 100)
        self.assertEqual(parse_sold_amount("1.4k+"), 1400)
        self.assertEqual(parse_sold_amount("12k+"), 12000)
        self.assertIsNone(parse_sold_amount(""))
        self.assertIsNone(parse_sold_amount("—"))

    def test_labels(self):
        self.assertEqual(sold_label(100), "100+")
        self.assertEqual(sold_label(1000), "1k+")
        self.assertEqual(sold_label(12000), "12k+")


class RerollSoldCountsTests(TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="c17-"))
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.csv_path = self.tmpdir / "reroll.csv"
        self.merchant = Merchant.objects.create(
            slug="c17-shop", display_name="C17 店", onboarding_status="ACTIVE"
        )
        self.small = self._detail("3", rating_count=0)
        self.big = self._detail("2k+", rating_count=300)
        self.empty = self._detail("", rating_count=0)

    def _detail(self, sale_amount, *, rating_count):
        spu = Spu.objects.create(status=Spu.Status.ACTIVE, merchant_category="HOME")
        return SpuDetail.objects.create(
            spu=spu,
            sale_amount=sale_amount,
            rating_count=rating_count,
            rating_average=None if not rating_count else "4.50",
        )

    def _run(self, *args):
        out = StringIO()
        call_command("reroll_sold_counts", *args, csv=str(self.csv_path), stdout=out, stderr=out)
        return json.loads(out.getvalue().strip().splitlines()[-1])

    def test_dry_run_reports_and_does_not_write(self):
        payload = self._run("--dry-run")
        self.assertFalse(payload["applied"])
        self.assertEqual(payload["affected"], 1)
        self.assertEqual(payload["already_ge_10"], 1)
        self.assertEqual(payload["non_numeric_or_empty"], 1)

        self.small.refresh_from_db()
        self.assertEqual(self.small.sale_amount, "3")  # 未写库

        rows = list(csv.DictReader(self.csv_path.open(encoding="utf-8-sig")))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["old_sale_amount"], "3")
        self.assertNotEqual(rows[0]["old_sale_amount"], rows[0]["new_sale_amount"])
        self.assertGreaterEqual(int(rows[0]["tier"]), 100)
        self.assertGreaterEqual(int(rows[0]["new_rating_count"]), 5)

    def test_apply_is_idempotent(self):
        first = self._run("--apply")
        self.assertTrue(first["applied"])
        self.small.refresh_from_db()
        self.assertTrue(self.small.sale_amount.endswith("+"))
        self.assertEqual(parse_sold_amount(self.small.sale_amount) >= 100, True)
        self.assertGreaterEqual(self.small.rating_count, 5)
        self.assertGreaterEqual(float(self.small.rating_average), 3.9)

        applied_value = self.small.sale_amount
        second = self._run("--apply")
        self.assertEqual(second["affected"], 0)  # 二次执行无新增
        self.small.refresh_from_db()
        self.assertEqual(self.small.sale_amount, applied_value)

    def test_untouched_above_threshold(self):
        self._run("--apply")
        self.big.refresh_from_db()
        self.assertEqual(self.big.sale_amount, "2k+")
        self.assertEqual(self.big.rating_count, 300)

    def test_same_seed_same_result(self):
        self._run("--dry-run", "--seed", "7")
        first = [
            row["new_sale_amount"]
            for row in csv.DictReader(self.csv_path.open(encoding="utf-8-sig"))
        ]
        self._run("--dry-run", "--seed", "7")
        second = [
            row["new_sale_amount"]
            for row in csv.DictReader(self.csv_path.open(encoding="utf-8-sig"))
        ]
        self.assertEqual(first, second)
