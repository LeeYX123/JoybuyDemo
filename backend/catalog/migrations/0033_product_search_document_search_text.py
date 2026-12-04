"""购物端中文关键词检索：``product_search_document.search_text``（单文档双语，2026-12-04）。

背景：``product_search_document`` 全库只有 en-GB 文档、``title`` 是英文，
``storefront_search`` 找不到 zh-CN 文档就回退 en-GB，用中文关键词 MATCH 英文
标题 → 中文搜索恒为 0（``q=瑜伽锻炼套装`` → 0）。

方案（用户 2026-12-04 拍板「方案 1」）：**不按 locale 另建文档**（2026-11-26
试过 55 条本地化文档，把德语搜索 32→0，已回滚），而是在同一行上加一列
``search_text`` = 英文 title + 该 SPU 的中文标题 + 品牌名，检索时中文关键词
走 ``search_text LIKE``，英文仍走 ``MATCH(title)``，保持「一 SPU × market ×
locale 一条文档」。

迁移步骤：
1. 先加可空列（MySQL 8 strict 模式不允许直接给已有行加 NOT NULL longtext + 无默认值）；
2. 把存量行回填成空串（真正的双语内容由后续数据脚本/重建流程写入）；
3. 改为 NOT NULL（Django 对 TextField 不发 DB DEFAULT，故必须分步）；
4. MySQL 建 ``FULLTEXT(search_text) WITH PARSER ngram``（与 0031 同口径）。
   SQLite（测试库）不建索引，检索自动回退 LIKE。

注意：本索引是为后续 ``MATCH`` 预留；当前中文分支用 ``LIKE '%词%'``（ngram
下前缀通配 ``+term*`` 不可靠，2 字中文词也短于 ngram_token_size 的边界）。
"""

from django.db import migrations, models

INDEX_NAME = "psd_search_text_ft"


def fill_empty(apps, schema_editor):
    """存量行回填空串：保证后续 ``AlterField``（NOT NULL）不报错。"""

    ProductSearchDocument = apps.get_model("catalog", "ProductSearchDocument")
    ProductSearchDocument.objects.using(schema_editor.connection.alias).filter(
        search_text__isnull=True
    ).update(search_text="")


def create_fulltext_index(apps, schema_editor):
    if schema_editor.connection.vendor != "mysql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            f"ALTER TABLE product_search_document "
            f"ADD FULLTEXT INDEX {INDEX_NAME} (search_text) WITH PARSER ngram"
        )


def drop_fulltext_index(apps, schema_editor):
    if schema_editor.connection.vendor != "mysql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f"ALTER TABLE product_search_document DROP INDEX {INDEX_NAME}")


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0032_sku_variant_price"),
    ]

    operations = [
        migrations.AddField(
            model_name="productsearchdocument",
            name="search_text",
            field=models.TextField(blank=True, null=True),
        ),
        migrations.RunPython(fill_empty, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="productsearchdocument",
            name="search_text",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.RunPython(create_fulltext_index, drop_fulltext_index),
    ]
