"""A2-01：商家加 ``unsuspended_at``，支撑「解封后 24h 冷却不自动封店」。

- 只加一列（空 = 从未解封 / 已手动封店清零），不改既有数据；
- 冷却判定见 ``merchants.services.suspend_merchant_if_overdue``，
  该字段**不对外暴露**（不新增任何接口字段）。
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("merchants", "0012_rename_self_operated_merchant"),
    ]

    operations = [
        migrations.AddField(
            model_name="merchant",
            name="unsuspended_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
