"""迭代04 M02：历史一键下单任务迁移成 1 条明细。

旧任务（1 任务 = 1 offer + 1 quantity）在新表里补一条 ``AutoOrderTaskItem``，
任务上的旧字段保持原样（只读兼容一个版本）。没有 offer 的任务（如 offer 已
被删除且未落快照）不造明细，执行时按「没有商品明细」失败提示。
"""

from django.db import migrations


def backfill_items(apps, schema_editor):
    AutoOrderTask = apps.get_model("orders", "AutoOrderTask")
    AutoOrderTaskItem = apps.get_model("orders", "AutoOrderTaskItem")

    tasks = AutoOrderTask.objects.exclude(offer__isnull=True).filter(
        items__isnull=True
    )
    rows = [
        AutoOrderTaskItem(
            task_id=task.pk,
            offer_id=task.offer_id,
            product_title=task.product_title or "",
            specification=task.specification or {},
            quantity=task.quantity or 1,
            unit_price=task.unit_price,
        )
        for task in tasks.iterator()
    ]
    if rows:
        AutoOrderTaskItem.objects.bulk_create(rows)


def drop_items(apps, schema_editor):
    # 回滚只删除由本迁移补出的历史明细；新任务明细不应受影响（迁移回滚时
    # 新表本身随后由 0010 删除，这里不做区分）。
    AutoOrderTaskItem = apps.get_model("orders", "AutoOrderTaskItem")
    AutoOrderTaskItem.objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ("orders", "0010_doc04_auto_order_recipient_items"),
    ]

    operations = [
        migrations.RunPython(backfill_items, drop_items),
    ]
