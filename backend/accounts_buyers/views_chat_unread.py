"""购物端聊天未读聚合（2026-12-01 修复：右下角【客服】/【联系商家】没有未读红标）。

端点：``GET /api/v1/account/chat/unread``

为什么单开一条**轻量聚合**接口：右下角入口每 30–60s 轮询一次，绝不能复用
``/support-chat/messages`` 或 ``/merchant-chat/threads/<id>/messages``——那两个接口
会拉全量/增量消息、还会 **写库**（``mark_read`` 清零未读、``pull_*`` 拉 Crisp），
轮询它们等于"看一眼就把未读吃掉"，红标永远亮不起来。

契约（买家登录态或游客 ``X-Guest-Id`` 都可用，均 200）::

    {
      "support_unread": 0,          # 平台客服会话的 buyer_unread（无会话 → 0）
      "merchant_unread": 0,         # 该买家所有商家会话 buyer_unread 之和（无会话 → 0）
      "support_thread_id": "…|null",   # 客服线程 public_id（前端仅作标识，无会话 → null）
      "merchant_thread_id": "…|null"   # 最近活跃的商家线程 public_id（无会话 → null）
    }

约束（验收硬要求）：

* **只读**：本文件不写 ``read_at`` / ``buyer_unread`` / ``last_seen``，也不触发 Crisp
  同步，调多少次都不改变任何行；
* **不做 N+1**：商家侧用 ``Sum`` 一次聚合，客服侧按唯一键 ``buyer`` / ``guest_id`` 取一行；
* **游客**：只按 ``guest_id`` 找自己的客服线程（``buyer`` 为空），商家会话需要登录
  才能发起，游客恒为 0；拿不到身份的匿名请求返回全 0 而不是 401——入口轮询失败时
  前端只会静默保留上次数字，返回 0 更省事（也不会在页面上弹错）。

刻意**不加缓存**：这就是两条带索引的聚合查询，成本远低于缓存读写；加 5–10s 缓存反而
会让"打开会话后红标立刻归 0"延迟可见，并让测试互相串味。
"""

from django.db.models import Sum
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from merchant_ops.models import MerchantChatThread, SupportChatThread

# 与 ``views_support_chat._guest_id`` 同口径：请求头 ``X-Guest-Id``，最长 64。
GUEST_ID_MAX = 64


def _guest_id(request) -> str:
    raw = request.META.get("HTTP_X_GUEST_ID")
    if not raw:
        raw = request.query_params.get("guest_id")
    return str(raw or "").strip()[:GUEST_ID_MAX]


def _support_unread(thread) -> int:
    return int(getattr(thread, "buyer_unread", 0) or 0)


class BuyerChatUnreadView(APIView):
    """两个聊天入口的未读数聚合（只读、免 CSRF、游客可用）。"""

    # 与 ``views_support_chat.GuestFriendlyChatAPIView`` 同样不继承买家 CSRF 基类：
    # 游客首次进站没有 csrftoken，GET 也必须能用；身份边界仍是"买家会话或 X-Guest-Id"。
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        buyer = getattr(request, "buyer_account", None)

        support_unread = 0
        support_thread_id = None
        merchant_unread = 0
        merchant_thread_id = None

        if buyer is not None:
            thread = (
                SupportChatThread.objects.filter(buyer=buyer)
                .only("public_id", "buyer_unread")
                .first()
            )
            if thread is not None:
                support_unread = _support_unread(thread)
                support_thread_id = str(thread.public_id)

            threads = MerchantChatThread.objects.filter(buyer=buyer)
            total = threads.aggregate(total=Sum("buyer_unread"))["total"]
            merchant_unread = int(total or 0)
            latest_id = (
                threads.order_by("-last_message_at", "-pk")
                .values_list("public_id", flat=True)
                .first()
            )
            merchant_thread_id = str(latest_id) if latest_id else None
        else:
            guest_id = _guest_id(request)
            if guest_id:
                thread = (
                    SupportChatThread.objects.filter(buyer__isnull=True, guest_id=guest_id)
                    .only("public_id", "buyer_unread")
                    .first()
                )
                if thread is not None:
                    support_unread = _support_unread(thread)
                    support_thread_id = str(thread.public_id)

        return Response(
            {
                "support_unread": support_unread,
                "merchant_unread": merchant_unread,
                "support_thread_id": support_thread_id,
                "merchant_thread_id": merchant_thread_id,
            }
        )
