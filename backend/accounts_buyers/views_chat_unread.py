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
      "merchant_unreads": {"<merchant_slug>": 0},  # 按商家维度的未读（2026-12-03）
      "support_thread_id": "…|null",   # 客服线程 public_id（前端仅作标识，无会话 → null）
      "merchant_thread_id": "…|null"   # 最近活跃的商家线程 public_id（无会话 → null）
    }

``?sync=1``（2026-12-03，面板关闭时的未读发现）：先对「当前主体的客服线程」与
「该买家近 7 天有动静的商家线程（≤5 条）」各做一次 Crisp 入站拉取
（``merchant_ops.crisp_inbound.pull_*``，线程级 5s 节流 + 2s 墙钟预算 + 失败静默），
再聚合未读。**只追加对方的新消息，绝不清零任何未读数**——所以仍然是"读一眼不会
把红标吃掉"。不带该参数时行为与以前完全一致（纯只读）。

约束（验收硬要求）：

* **只读**：本文件不写 ``read_at`` / ``buyer_unread`` / ``last_seen``，也不触发 Crisp
  同步，调多少次都不改变任何行；
* **不做 N+1**：商家侧用 ``Sum`` 一次聚合，客服侧按 ``buyer`` / ``guest_id`` 的
  并集取 ≤2 行再聚合（fix6 2026-12-01 口径修正：游客建的线程在买家登录后仍计入）；
* **游客**：只按 ``guest_id`` 找自己的客服线程（``buyer`` 为空），商家会话需要登录
  才能发起，游客恒为 0；拿不到身份的匿名请求返回全 0 而不是 401——入口轮询失败时
  前端只会静默保留上次数字，返回 0 更省事（也不会在页面上弹错）。

刻意**不加缓存**：这就是两条带索引的聚合查询，成本远低于缓存读写；加 5–10s 缓存反而
会让"打开会话后红标立刻归 0"延迟可见，并让测试互相串味。
"""

from datetime import timedelta

from django.db.models import Q
from django.utils import timezone
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from merchant_ops.crisp_inbound import pull_merchant_chat, pull_support_chat
from merchant_ops.models import MerchantChatThread, SupportChatThread

# 与 ``views_support_chat._guest_id`` 同口径：请求头 ``X-Guest-Id``，最长 64。
GUEST_ID_MAX = 64

# ``?sync=1`` 的入站拉取范围（2026-12-03）：只看最近 7 天有消息的商家线程，最多 5 条。
# 买家日常会话数很少；设上限是为了让每次轮询的 Crisp 请求数有硬上限（单次拉取
# 还有 2s 墙钟预算），后台入口轮询永远是"轻量"的。
SYNC_MERCHANT_WINDOW_DAYS = 7
SYNC_MERCHANT_MAX_THREADS = 5


def _guest_id(request) -> str:
    raw = request.META.get("HTTP_X_GUEST_ID")
    if not raw:
        raw = request.query_params.get("guest_id")
    return str(raw or "").strip()[:GUEST_ID_MAX]


def _fresh(thread, horizon) -> bool:
    """商家线程是否落在本次入站拉取的时间窗内（无消息时按 updated_at 兜底）。"""
    moment = thread.last_message_at or thread.updated_at
    return bool(moment and moment >= horizon)


class BuyerChatUnreadView(APIView):
    """两个聊天入口的未读数聚合（只读、免 CSRF、游客可用）。"""

    # 与 ``views_support_chat.GuestFriendlyChatAPIView`` 同样不继承买家 CSRF 基类：
    # 游客首次进站没有 csrftoken，GET 也必须能用；身份边界仍是"买家会话或 X-Guest-Id"。
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        buyer = getattr(request, "buyer_account", None)
        guest_id = _guest_id(request)
        want_sync = str(request.query_params.get("sync") or "").strip().lower() in {
            "1",
            "true",
            "yes",
        }

        support_unread = 0
        support_thread_id = None
        merchant_unread = 0
        merchant_thread_id = None
        merchant_unreads = {}

        # fix6（2026-12-01 问题 3）未读口径修正：客服线程按「登录买家 **或**
        # 请求携带的 X-Guest-Id」取并集。此前只按 buyer 找，导致「游客身份建的
        # 会话（buyer=null、guest_id 有值）在用户登录后轮询恒为 0」——前端
        # SupportChatLauncher 一直带 X-Guest-Id，接口却忽略它，口径矛盾。
        # 两者同时命中（登录买家还带着旧 guest 头）时把两条线程的 buyer_unread
        # 相加（≤2 行），thread_id 取最近活跃的那条；仍严格只读。
        support_q = Q()
        if buyer is not None:
            support_q |= Q(buyer=buyer)
        if guest_id:
            support_q |= Q(guest_id=guest_id)
        support_threads = list(SupportChatThread.objects.filter(support_q)) if support_q else []
        merchant_threads = []
        if buyer is not None:
            merchant_threads = list(
                MerchantChatThread.objects.filter(buyer=buyer).select_related("buyer", "merchant")
            )

        # 面板关闭时也要能发现"客服刚回的那条"：Crisp 的人工回复只有被"拉"过才落库，
        # 而拉取原先只挂在 GET messages（= 打开面板）上，于是关着面板时未读永远是 0。
        # 这里按需（sync=1）先入站拉一次，再聚合；拉取失败静默、只影响本次数字。
        if want_sync:
            # pull_thread 自己会吞掉网络/Crisp 异常；这里再兜一层，保证"拉取出意外"
            # 也不会把 5xx 甩给右下角入口的定时轮询（红标宁可晚一拍，不能报错）。
            for thread in support_threads:
                try:
                    pull_support_chat(thread)
                except Exception:  # noqa: BLE001 - 轮询路径必须永远 200
                    continue
            horizon = timezone.now() - timedelta(days=SYNC_MERCHANT_WINDOW_DAYS)
            # 从没发过消息的线程用 updated_at 兜底（否则永远进不了拉取窗口）。
            recent = sorted(
                (t for t in merchant_threads if _fresh(t, horizon)),
                key=lambda t: t.last_message_at or t.updated_at,
                reverse=True,
            )[:SYNC_MERCHANT_MAX_THREADS]
            for thread in recent:
                try:
                    pull_merchant_chat(thread)
                except Exception:  # noqa: BLE001 - 同上
                    continue
            # 拉取可能改写了未读/最后消息时间 → 重新取一次（仍只有 1~2 条查询）。
            if support_q:
                support_threads = list(SupportChatThread.objects.filter(support_q))
            if buyer is not None:
                merchant_threads = list(
                    MerchantChatThread.objects.filter(buyer=buyer).select_related(
                        "buyer", "merchant"
                    )
                )

        if support_threads:
            support_unread = sum(int(t.buyer_unread or 0) for t in support_threads)
            latest = max(
                support_threads,
                key=lambda t: (t.last_message_at or t.created_at, t.pk),
            )
            support_thread_id = str(latest.public_id)

        if merchant_threads:
            merchant_unread = sum(int(t.buyer_unread or 0) for t in merchant_threads)
            for thread in merchant_threads:
                slug = thread.merchant.slug if thread.merchant_id else ""
                count = int(thread.buyer_unread or 0)
                # 只回有未读的商家：前端据此判断"当前页面的商家有没有红标"，
                # 0 值条目没有意义、还会让 payload 随会话数无限膨胀。
                if slug and count > 0:
                    merchant_unreads[slug] = merchant_unreads.get(slug, 0) + count
            latest_thread = max(
                merchant_threads,
                key=lambda t: (t.last_message_at or t.created_at, t.pk),
            )
            merchant_thread_id = str(latest_thread.public_id)

        return Response(
            {
                "support_unread": support_unread,
                "merchant_unread": merchant_unread,
                # 2026-12-03：未读按商家维度返回，前端切商家时只认自己那条
                # （否则 A 店的角标会挂到 B 店的【联系商家】上）。
                "merchant_unreads": merchant_unreads,
                "support_thread_id": support_thread_id,
                "merchant_thread_id": merchant_thread_id,
            }
        )
