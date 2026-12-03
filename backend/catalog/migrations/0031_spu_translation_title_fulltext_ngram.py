"""商品标题 ngram FULLTEXT 索引（商品名搜索全站加速，2026-12-03）。

背景：``spu_translation.title`` 之前只有 ``(spu_id, locale)`` 唯一键，商品名
搜索全靠 ``title LIKE '%词%'`` 全表扫描（79.5k 行，实测子查询 270ms、商品池
列表首页 1.05s，外层 UNION 还要临时表 + filesort）。

本迁移只加一个索引，不做任何数据迁移：
``FULLTEXT(title) WITH PARSER ngram``。ngram 解析器让中文/英文都能按 3 字符
以上片段命中；Django 侧对应 ``search_utils`` 的 ``title__fulltext`` lookup。
SQLite 等非 MySQL 后端直接跳过（搜索自动回退 LIKE）。
"""

from django.db import connection, migrations

INDEX_NAME = "spu_translation_title_ft"


def create_fulltext_index(apps, schema_editor):
    if connection.vendor != "mysql":
        return
    with connection.cursor() as cursor:
        cursor.execute(
            f"ALTER TABLE spu_translation "
            f"ADD FULLTEXT INDEX {INDEX_NAME} (title) WITH PARSER ngram"
        )


def drop_fulltext_index(apps, schema_editor):
    if connection.vendor != "mysql":
        return
    with connection.cursor() as cursor:
        cursor.execute(f"ALTER TABLE spu_translation DROP INDEX {INDEX_NAME}")


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0030_spudetail_important_info_tables"),
    ]

    operations = [
        migrations.RunPython(create_fulltext_index, drop_fulltext_index),
    ]
