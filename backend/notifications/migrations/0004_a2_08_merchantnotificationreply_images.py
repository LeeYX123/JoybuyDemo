"""迭代05 A2-08（兼 X2-06 #7）：好评通知回复支持带图。

回复图片以 **URL 数组** 存在 ``MerchantNotificationReply.images``，
不把 Base64 塞进 ``content``。历史回复一律为空数组，前端按无图渲染。
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("notifications", "0003_merchantnotification_order"),
    ]

    operations = [
        migrations.AddField(
            model_name="merchantnotificationreply",
            name="images",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AlterField(
            model_name="merchantnotificationreply",
            name="content",
            field=models.CharField(blank=True, default="", max_length=1000),
        ),
    ]
