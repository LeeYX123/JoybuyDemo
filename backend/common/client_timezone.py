"""客户端时区上下文 —— **2026-12-01 用户口径变更后已停用（仅保留兼容壳）**。

2026-12-01 用户拍板：**全平台统一按平台时区展示**（``settings.TIME_ZONE`` =
``Europe/London``，``USE_TZ=True``），购物端 / 商家端 / 管理端一致；请求头
``X-Client-Timezone`` 不再参与任何展示或输入换算（前端发不发都无所谓）。

因此本模块已降级为兼容壳：

- ``ClientTimezoneMiddleware`` 不再注册（见 ``config/settings.py``），请求头被忽略；
- ``get_client_timezone()`` **恒返回 None**：万一还有残留调用点，序列化层会走
  ``timezone.localtime(value)``（= 平台时区），不会再按客户端时区偏移；
- ``set_client_timezone()`` 是空操作，仅为历史测试 / 脚本的 import 不崩而保留。

时间口径（唯一正确写法）：
- 展示：``django.utils.timezone.localtime(value)`` → 带 offset 的 ISO；
- 输入：naive 字符串按平台时区解释（``timezone.make_aware(value)``，不带参数
  即用 ``settings.TIME_ZONE``）；带 offset 的先转平台时区再存 UTC；
- 存储与业务判定：一律 UTC（``timezone.now()``）。
"""

from contextvars import ContextVar

# 保留 ContextVar 只为历史代码 ``from common.client_timezone import ...`` 不报错。
_client_timezone = ContextVar("client_timezone", default=None)


def set_client_timezone(name: str | None) -> None:  # noqa: ARG001 - 兼容壳
    """空操作：客户端时区自 2026-12-01 起不再参与展示（保留签名避免 import 崩）。"""


def get_client_timezone():
    """恒返回 None：展示一律用平台时区（``settings.TIME_ZONE``）。"""

    return None


class ClientTimezoneMiddleware:
    """已停用的中间件（未注册）。保留类定义仅为兼容，不会读请求头。"""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)
