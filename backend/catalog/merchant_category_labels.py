"""``Spu.merchant_category``（商家端 11 个固定品类）的展示名本地化。

2026-12-04：原来这份英文映射在 ``merchant_ops.localization`` 里，购物端店铺页
接口（``merchants.public_views``）也要按请求语言下发同一个品类名，若直接让
``merchants`` 依赖 ``merchant_ops`` 会形成「低层 app 依赖高层 app」的倒挂。
映射下沉到这里（``catalog`` 拥有 ``Spu.MerchantCategory`` 枚举），两边共同引用：

- ``merchant_ops.localization``：商家端各接口（保留原函数名与签名）；
- ``merchants.public_views``：购物端店铺页商品卡的 ``merchant_category_label``。

中文/其它语言的默认行为零变化：非英文（含 ``zh-CN``）仍走
``Spu.merchant_category_label(value)``（Django TextChoices 中文 label）。
"""

from catalog.models import Spu

# 商家端 11 个固定品类的英文名 —— **必须与购物端一级品类口径一致**，
# 英文名照抄 ``catalog/management/commands/seed_standard_categories.py``
# 的 ``STANDARD_CATEGORIES``（购物端 header/品类面板同源）。
MERCHANT_CATEGORY_LABELS_EN = {
    "HOME": "Home & Living",
    "ELECTRONICS": "Electronics",
    "BEAUTY": "Beauty",
    "SMALL_APPLIANCE": "Home Appliances",
    "HEALTH": "Health & Wellness",
    "COMPUTER": "Computers & Accessories",
    "APPAREL": "Clothing & Accessories",
    "OUTDOOR": "Outdoor & Sports",
    "PET": "Pets",
    "BABY": "Toys, Baby and Kids",
    "GAMES": "Gaming & Accessories",
    # 「活动商品」是筛选标记，不是品类（base-3 的 platformCategories 里同样作为一项）。
    "ACTIVITY": "Activity",
    "未分类": "Uncategorized",
}


def catalog_language(locale) -> str:
    """取 locale 的语言前缀（``en-GB`` / ``en_US`` / ``en`` → ``en``）。"""

    value = str(locale or "").strip().lower().replace("_", "-")
    if not value:
        return ""
    # Accept-Language 形式（"en-GB,en;q=0.9"）只取第一项，防御调用方直传。
    value = value.split(",")[0].split(";")[0].strip()
    return value.split("-")[0]


def merchant_category_label(value: str, locale) -> str:
    """商家端固定品类 label 的本地化（商家端与购物端店铺页共用）。

    - 中文（``zh*`` / 未带语言）：**原样返回** ``Spu.merchant_category_label(value)``
      （零行为变化）；
    - 其它语言：回退链 请求语言 → 英文（固定品类只维护中/英两套文案，
      de/fr/nl/ja/ko 与 en 一样给英文名）。

    ``ACTIVITY``（「活动商品」筛选标记）不在 ``Spu.MerchantCategory`` 枚举里，
    单独给中英文名，不能落到 ``Spu.merchant_category_label``（会 ValueError）。
    """

    language = catalog_language(locale)
    is_chinese = language in ("", "zh")
    key = str(value or "").strip()
    if key == "ACTIVITY":
        return "活动商品" if is_chinese else MERCHANT_CATEGORY_LABELS_EN["ACTIVITY"]
    if is_chinese:
        return Spu.merchant_category_label(value)
    if not key:
        return MERCHANT_CATEGORY_LABELS_EN["未分类"]
    return MERCHANT_CATEGORY_LABELS_EN.get(key) or Spu.merchant_category_label(value)
