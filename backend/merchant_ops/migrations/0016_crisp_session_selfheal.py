"""迭代07 S-31 P0：Crisp 会话状态机字段（会话失效自愈）。

``CrispMirrorSession`` 新增：``status``（active/stale/rebuilding/broken）、
``last_ok_at``、``last_verified_at``（P1 对账用，本期只建字段）、
``rebuild_count``、``last_error``（截断存摘要）、``rebuild_at``（冷却判断）。
历史数据默认 ``status=active``、``rebuild_count=0``，行为与改造前一致。
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("merchant_ops", "0015_chat_message_images_guest_support"),
    ]

    operations = [
        migrations.AddField(
            model_name="crispmirrorsession",
            name="last_error",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="crispmirrorsession",
            name="last_ok_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="crispmirrorsession",
            name="last_verified_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="crispmirrorsession",
            name="rebuild_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="crispmirrorsession",
            name="rebuild_count",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="crispmirrorsession",
            name="status",
            field=models.CharField(
                choices=[
                    ("active", "正常"),
                    ("stale", "待核对"),
                    ("rebuilding", "重建中"),
                    ("broken", "已熔断"),
                ],
                db_index=True,
                default="active",
                max_length=16,
            ),
        ),
    ]
