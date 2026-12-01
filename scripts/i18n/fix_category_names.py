"""类目名本地化修补（2026-12-01）。

位置：scripts/i18n/（入库）；输出/证据留在 var/。

背景：`local_category` 的 name_zh / name_ko / name_de / name_fr / name_nl 里，
有一批值**直接照抄了 name_en**（"假翻译"）。`catalog/search_views.serialize_category`
优先读 LocalCategoryTranslation，没有行时回退到 name_<lang>，于是中文页显示英文。

判定口径：
1. 真正未翻译 = 目标语言应有不同写法（本脚本修补）。
2. 同形词 = 该词在目标语言中本来就是同一个写法（Water / Biscuits(fr) / Laptops(de,nl) /
   Gaming(de,nl) / Smart Home(de) / Consoles(fr,nl) / Drones(fr,nl) / DIY(ko) / Water(nl)），
   强行改写会制造生造词，**保留原样**并记录，不算缺陷。

用法（幂等）：
    cd backend && ../.venv/Scripts/python.exe ../var/category_names_20261201/fix_category_names.py
    # 加 --dry-run 只看不写
"""

from __future__ import annotations

import os
import sys

import django

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "backend"))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from catalog.models import LocalCategory  # noqa: E402

# (slug, 字段, 英文原文, 新译名) —— 只放「真正需要改」的
FIXES = [
    # 中文（用户点名 3 条 + Networking Devices）
    ("robotics", "name_zh", "Robotics", "机器人"),
    ("drones", "name_zh", "Drones", "无人机系统"),
    ("networking-devices", "name_zh", "Networking Devices", "网络设备"),
    ("vr-simulation", "name_zh", "Virtual Reality & Simulation", "VR和模拟设备"),
    # 德语
    ("tvs", "name_de", "TVs", "Fernseher"),
    ("squash-cordial", "name_de", "Squash & Cordial", "Squash & Sirup"),
    ("diy-tools", "name_de", "DIY", "Heimwerken"),
    ("vr-simulation", "name_de", "Virtual Reality & Simulation", "Virtuelle Realität & Simulation"),
    # 法语
    ("batteries", "name_fr", "Batteries", "Piles et batteries"),
    ("consoles", "name_fr", "Consoles", "Consoles de jeux"),
    # 荷兰语
    ("beauty-personal-care", "name_nl", "Beauty", "Schoonheid"),
    ("premium-beauty", "name_nl", "Premium Beauty", "Premium schoonheid"),
    ("cider", "name_nl", "Cider", "Appelcider"),
    ("biscuits", "name_nl", "Biscuits", "Koekjes"),
    ("vapes", "name_nl", "Vapes", "E-sigaretten"),
    ("squash-cordial", "name_nl", "Squash & Cordial", "Siroop & limonade"),
    ("diy-tools", "name_nl", "DIY", "Doe-het-zelf"),
    ("controllers", "name_nl", "Controllers", "Gamecontrollers"),
]

# 同形词：目标语言就是同一写法，保留不改（仅记录，便于评审时解释）
HOMOGLYPHS = {
    "zh": [],
    "ko": ["DIY"],
    "de": ["Smart Home", "Laptops", "Gaming"],
    "fr": ["Biscuits", "Drones"],
    "nl": ["Drones", "Water", "Laptops", "Gaming", "Consoles"],
}


def main() -> None:
    dry = "--dry-run" in sys.argv
    changed = skipped = failed = 0
    for slug, field, expect_en, new_value in FIXES:
        row = LocalCategory.objects.filter(slug=slug).first()
        if row is None:
            print(f"[skip] slug 不存在: {slug}")
            skipped += 1
            continue
        current = getattr(row, field)
        if current not in (expect_en, ""):
            # 已经有人改成真翻译，不覆盖
            print(f"[keep] {slug}.{field} 已有值 {current!r}，跳过")
            skipped += 1
            continue
        print(f"[fix ] {slug}.{field}: {current!r} -> {new_value!r}")
        if not dry:
            setattr(row, field, new_value)
            row.save(update_fields=[field, "updated_at"])
        changed += 1

    print(f"\n合计 修改={changed} 跳过={skipped} 失败={failed} dry_run={dry}")
    print("同形词（保留原样，不算缺陷）:")
    for lang, words in HOMOGLYPHS.items():
        if words:
            print(f"  {lang}: {', '.join(words)}")


if __name__ == "__main__":
    main()
