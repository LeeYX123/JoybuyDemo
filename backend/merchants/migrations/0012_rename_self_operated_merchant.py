"""自营兜底商家对外改名：「Joybuy 自营导入」→「Joybuy自营」（2026-11-29）。

只改 ``slug='joybuy-self-operated-import'`` 这一行系统商家的 ``display_name``：
- 幂等：按 slug + is_system 过滤再 update，重复执行不会报错、不会产生新行；
- 可 reverse：回滚时把名字写回旧值，保证 forward/backward 对称；
- **不改 0002 历史迁移**（0002 仍按当时的旧名种子；新库跑完 0002 后由本迁移
  覆盖成新名）。

注意：这里刻意不碰 ``cart.services.JOYBUY_OFFICIAL_MERCHANT_NAME = "Joybuy"``，
那是购物车/下单里自营商品的对外店名（真实站「Sold and fulfilled by Joybuy」
口径），与商家管理/店铺展示名是两套文案。
"""

from django.db import migrations
from django.utils import timezone

SLUG = "joybuy-self-operated-import"
OLD_NAME = "Joybuy 自营导入"
NEW_NAME = "Joybuy自营"


def _rename(apps, display_name):
    merchant_model = apps.get_model("merchants", "Merchant")
    # auto_now 只在 save() 生效，queryset.update() 必须显式写 updated_at。
    merchant_model.objects.filter(slug=SLUG, is_system=True).update(
        display_name=display_name,
        updated_at=timezone.now(),
    )


def rename_to_new(apps, schema_editor):
    _rename(apps, NEW_NAME)


def rename_to_old(apps, schema_editor):
    _rename(apps, OLD_NAME)


class Migration(migrations.Migration):
    dependencies = [("merchants", "0011_merchant_public_id_jym_format")]

    operations = [
        migrations.RunPython(rename_to_new, rename_to_old),
    ]
