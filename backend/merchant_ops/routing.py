"""WebSocket 路由（S-09）。

只挂一条：``/api/v1/ws/merchant/chat``。注意 ``URLRouter`` 会先把 ``scope["path"]``
的**前导斜杠去掉**再匹配，所以这里写不带前导斜杠的 ``path()``；写成 ``/api/...``
会永远匹配不上。

路径带 ``/api/v1/`` 前缀不是随手写的：商家端 staff 会话 cookie 的 path 就是
``/api/v1/``，改路径就必须同步改 ``STAFF_SESSION_COOKIE_PATH``，否则握手不带
cookie、鉴权永远 4401（详见 ``docs/merchant-chat-ws.md``）。
"""

from django.urls import path

from merchant_ops.consumers import MerchantChatConsumer

websocket_urlpatterns = [
    path("api/v1/ws/merchant/chat", MerchantChatConsumer.as_asgi()),
]
