"""SKU 级规格价字段（2026-12-04 用户拍板）。

``sku.variant_price`` = 源站变体页上该规格的独立零售价；为空表示沿用
``spu.retail_price``。只加字段、不做数据迁移——存量回填由
``backend/var/variant_price_backfill_20261204/apply_backfill.py`` 执行
（读 PriceSnapshot，先 DRY_RUN，可 rollback）。
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("catalog", "0031_spu_translation_title_fulltext_ngram"),
    ]

    operations = [
        migrations.AddField(
            model_name="sku",
            name="variant_price",
            field=models.DecimalField(
                blank=True, decimal_places=4, max_digits=18, null=True
            ),
        ),
    ]
