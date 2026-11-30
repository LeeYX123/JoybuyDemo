from django.db import migrations


class Migration(migrations.Migration):
    """合并 catalog 双叶节点（2026-11-30 生产修复）。

    产线在 i18n 链入库前已应用 0025_spu_admin_list_indexes（依赖 0022），
    而 i18n 链 0023/0024 也依赖 0022，导致 migration graph 出现两个叶子节点，
    ``manage.py migrate`` 直接报 "Conflicting migrations detected; multiple leaf
    nodes"。本合并节点同时依赖两个叶子，使 graph 恢复单叶；不执行任何 DDL。
    """

    dependencies = [
        ("catalog", "0024_localcategory_name_de_fr_nl_ko"),
        ("catalog", "0025_spu_admin_list_indexes"),
    ]

    operations = []
