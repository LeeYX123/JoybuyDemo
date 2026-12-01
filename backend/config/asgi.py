"""ASGI 入口（S-09 新增 WebSocket 分支，HTTP 分支保持不变）。

部署拓扑（两种，任选，**HTTP 都没必要改成 ASGI 单跑**）：

1. 现有拓扑 + 旁挂 WS 进程（推荐，回滚最快）::

       gunicorn config.wsgi:application -b 127.0.0.1:8000    # HTTP 不变
       daphne -b 127.0.0.1 -p 8001 config.asgi:application    # 只有 WS 走这里

   Nginx 只把 ``/api/v1/ws/`` 反代到 8001，其它 location 仍打 8000。
   ``CHAT_WS_ENABLED=0`` 时不启 WS 进程即可，前端退回 10s 轮询。

2. 单进程 ASGI（daphne/uvicorn 同时接 HTTP + WS）：只在确认 ``CHANNEL_LAYERS``
   已接 Redis、并按 ``docs/merchant-chat-ws.md`` 调好 Nginx 后再切。

**本文件不能让 WSGI 部署失效**：``config.wsgi.application`` 完全没动，``gunicorn
config.wsgi`` 照旧；下面是「装不上 channels 就退回纯 Django ASGI」的写法，
所以即使生产环境没装 channels，这个模块也能 import 成功。

注意 ``get_asgi_application()`` 必须先于任何业务 import（它负责
``django.setup()``），否则 ``merchant_ops.consumers`` 在 app registry 就绪前
import 模型会抛 ``AppRegistryNotReady``。
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

# HTTP 分支：与历史完全一致的 Django ASGI app。
django_asgi_app = get_asgi_application()

try:  # pragma: no cover - 取决于是否装了 channels（可选依赖）
    from channels.routing import ProtocolTypeRouter, URLRouter

    from merchant_ops.routing import websocket_urlpatterns
except ImportError:  # pragma: no cover
    # 没装 channels：保持老行为（纯 HTTP ASGI / WSGI 部署完全不受影响）。
    application = django_asgi_app
else:  # pragma: no cover
    application = ProtocolTypeRouter(
        {
            "http": django_asgi_app,
            # 鉴权不走 AuthMiddlewareStack：商家端用的是自定义 staff 会话 cookie
            # （joybuy_staff_session），与 django.contrib.sessions 无关。Cookie
            # 解析与 DB 校验都在 consumer 里做（同步 consumer 可直接用 ORM），
            # 握手失败按 4401/4403 关闭，前端据关闭码提示或降级。
            "websocket": URLRouter(websocket_urlpatterns),
        }
    )
