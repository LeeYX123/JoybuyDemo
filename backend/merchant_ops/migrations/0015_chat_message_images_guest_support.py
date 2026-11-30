"""迭代05：聊天消息多图 + 游客客服（C2-03 / X2-06 6.4）。

1. ``SupportMessage.images``：商家来信会话（管理端客服回复）一条消息多图；
2. ``SupportChatMessage.image_urls``：买家/游客 ↔ 平台客服一条消息多图；
3. ``SupportChatThread.buyer`` 改为可空 + 新增 ``guest_id``：未登录游客也能有
   客服会话（同一 guest_id 复用一条线程，且不与买家账号合并）。
   ``MerchantChatMessage.image_urls`` 在 0014 已加，这里不重复。
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("merchant_ops", "0014_merchant_chat_image_urls"),
    ]

    operations = [
        migrations.AddField(
            model_name="supportmessage",
            name="images",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="supportchatmessage",
            name="image_urls",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AlterField(
            model_name="supportchatthread",
            name="buyer",
            field=models.OneToOneField(
                blank=True,
                null=True,
                on_delete=models.deletion.CASCADE,
                related_name="support_chat_thread",
                to="accounts_buyers.buyeraccount",
            ),
        ),
        migrations.AddField(
            model_name="supportchatthread",
            name="guest_id",
            field=models.CharField(blank=True, db_index=True, default="", max_length=64),
        ),
        migrations.AddConstraint(
            model_name="supportchatthread",
            constraint=models.UniqueConstraint(
                condition=models.Q(("guest_id", ""), _negated=True),
                fields=("guest_id",),
                name="support_chat_thread_guest_unique",
            ),
        ),
    ]
