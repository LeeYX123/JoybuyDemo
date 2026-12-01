"""平台时区时间展示工具 —— 三端时间展示的唯一口径。

2026-12-01 用户拍板：全平台统一按平台时区 ``settings.TIME_ZONE``
（``Europe/London``，``USE_TZ=True``）展示，购物端 / 商家端 / 管理端一致；
请求头 ``X-Client-Timezone`` 不再参与任何展示或输入换算。

口径约定：

- 存储与业务判定：一律 UTC（``timezone.now()``，数据库 ``datetime(6)``）。
- 展示：``timezone.localtime(value)`` → 带 offset 的 ISO。GMT 为 ``+00:00``，
  BST 为 ``+01:00``（同一绝对时刻自动多 1 小时墙上时间）。
- 输入：naive 字符串按平台时区解释（``timezone.make_aware``）；带 offset 的
  输入采信其绝对时刻。

本模块只做格式化，不改任何业务判定；内部用途（缓存键、文件名、日志、
持久化 JSON）必须继续用 UTC 的 ``isoformat()``，不要换成这里。
"""

from __future__ import annotations

from datetime import date, datetime

from django.utils import timezone


def _as_aware(value: datetime) -> datetime:
    """naive 按平台时区解释；aware 保持原绝对时刻（防御历史调用点）。"""

    if timezone.is_naive(value):
        return timezone.make_aware(value)
    return value


def iso_platform(value: datetime | date | None) -> str | None:
    """序列化为平台时区 ISO 字符串；``None`` 原样返回 ``None``。

    - ``datetime``：``timezone.localtime(value).isoformat()``，带 offset；
    - ``date``（非 datetime，如统计日）：直接 ``isoformat()``，日期不涉及时差。
    """

    if value is None:
        return None
    if isinstance(value, datetime):
        return timezone.localtime(_as_aware(value)).isoformat()
    return value.isoformat()


def strftime_platform(value: datetime | date | None, fmt: str) -> str | None:
    """按平台时区 ``strftime``；``None`` 原样返回 ``None``。"""

    if value is None:
        return None
    if isinstance(value, datetime):
        return timezone.localtime(_as_aware(value)).strftime(fmt)
    return value.strftime(fmt)


def aware_platform(value: datetime) -> datetime:
    """输入解析：naive 按平台时区 make_aware，aware 原样返回（绝对时刻）。"""

    return _as_aware(value)
