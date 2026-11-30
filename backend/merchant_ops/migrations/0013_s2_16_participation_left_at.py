"""迭代05 S2-16：活动参与记录支持「已退出」。

参与记录此前只写了「活动 + 商家 + 参与时间」，无法表达商家主动退出。
补一个可空 ``left_at``（空 = 仍在参与），状态由
「活动是否结束 + 是否退出」推导：进行中 / 已结束 / 已退出。
历史行一律为空，无需数据回填（等价于仍在参与）。
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("merchant_ops", "0012_support_chat_session_started"),
    ]

    operations = [
        migrations.AddField(
            model_name="merchantactivityparticipation",
            name="left_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
