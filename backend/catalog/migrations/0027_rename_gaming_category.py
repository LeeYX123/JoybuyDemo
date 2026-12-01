"""G-04（功能需求迭代文档07，2026-12-02）：品类改名 游戏 → 游戏与配件。

只改 ``local_category`` 里 slug=``games-accessories`` 这一行（一级类目），
子类目（Consoles / Controllers / Gaming Headsets …）名称不动。

决策 DC-06：中文「游戏与配件」，英文同步 ``Gaming & Accessories``（不再只是
``Gaming``）。其它语种沿用同一语义（原来是 ``Gaming`` 直译的补上「与配件」）。

幂等：只在字段当前仍是旧值时更新，重跑无副作用；reverse 用同一套路改回。
"""

from django.db import migrations

SLUG = "games-accessories"

# 字段 → (旧值, 新值)
FORWARD = {
    "name": ("Gaming", "Gaming & Accessories"),
    "name_en": ("Gaming", "Gaming & Accessories"),
    "name_zh": ("游戏", "游戏与配件"),
    "name_ja": ("ゲーム", "ゲーム＆アクセサリー"),
    "name_ko": ("게임", "게임 & 액세서리"),
    "name_de": ("Gaming", "Gaming & Zubehör"),
    "name_fr": ("Jeux vidéo", "Jeux vidéo et accessoires"),
    "name_nl": ("Gaming", "Gaming & accessoires"),
}


def _apply(apps, mapping):
    LocalCategory = apps.get_model("catalog", "LocalCategory")
    for field, (old, new) in mapping.items():
        # 只动仍然等于旧值的行：管理端手动改过的名字不覆盖。
        LocalCategory.objects.filter(slug=SLUG, **{field: old}).update(**{field: new})


def rename_forward(apps, schema_editor):
    _apply(apps, FORWARD)


def rename_backward(apps, schema_editor):
    _apply(apps, {field: (new, old) for field, (old, new) in FORWARD.items()})


class Migration(migrations.Migration):

    dependencies = [
        ("catalog", "0026_merge_20261130_0024_0025"),
    ]

    operations = [
        migrations.RunPython(rename_forward, rename_backward),
    ]
