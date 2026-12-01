"""买家/游客 ↔ 平台客服统一会话（需求 21 / 批次 X / 迭代05 C2-03）。

全站右下角【客服】入口的后端：

- 买家侧 ``/api/v1/account/support-chat/*``：**所有登录买家**可用（**不要求白名单**），
  一个买家永远只有一条线程；未登录 401 ``BUYER_AUTH_REQUIRED``；
- 迭代05 C2-03：未登录游客用请求头 ``X-Guest-Id``（或 body ``guest_id``）也能用同一组
  接口：同一 guest_id 复用同一条线程、刷新可续，**绝不合并到任何买家账号**；
- 管理端 ``/api/v1/admin/support-chat/*``：放在 ``views_support.py``，沿用既有
  ``support.view`` / ``support.manage`` 权限；本文件只提供共用 payload/校验工具；
- Crisp 镜像 thread_key ``bp:{buyer_public_id}``，与 V2 的 ``bm:``（买家↔商家）、
  商家 ↔ 平台的 ``merchant:`` 完全隔离。

X2-06 6.4：一条消息可带多图（``image_urls``，单条 ≤9 张，文字可为空）。
购物端 24h 清理判定只认**服务端时间**，因此读消息接口必须回 ``server_time``。

复用 ``views_merchant_chat`` 的 ``after`` 解析、正文与多图校验，避免多套口径漂移。
"""

from datetime import timedelta

from django.db.models import F
from django.utils import timezone
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts_buyers.api_exceptions import BuyerApiError
from merchant_ops.api_utils import iso
from merchant_ops.crisp_inbound import pull_support_chat
from merchant_ops.crisp_mirror import merchant_chat_buyer_name, queue_support_chat_mirror
from merchant_ops.models import SupportChatMessage, SupportChatThread
from merchant_ops.views_merchant_chat import (
    _parse_after,
    _validated_message,
)

# 文档 04 C09：距「上一条消息」超过该时长，买家打开客服即开新会话（只前进
# ``session_started_at``，不物理删除历史；管理端仍能查到全部消息）。
SESSION_IDLE = timedelta(hours=24)

# C2-03：游客会话在管理端工作台的标题（原文照用，含箭头与连字符）。
GUEST_THREAD_TITLE = "游客->Joyb客服"
GUEST_ID_MAX = 64



def rotate_session_if_idle(thread: SupportChatThread) -> bool:
    """上一条消息超过 24 小时则开启新会话；返回是否发生了轮换。

    幂等：轮换后 ``session_started_at`` 已晚于最后一条消息，再次调用不会重复前推
    （除非此间又产生了新消息，而新消息会把 ``last_message_at`` 刷新，也就不会再命中）。
    """

    if thread.last_message_at is None:
        return False
    if timezone.now() - thread.last_message_at <= SESSION_IDLE:
        return False
    if thread.session_started_at and thread.session_started_at > thread.last_message_at:
        return False
    now = timezone.now()
    SupportChatThread.objects.filter(pk=thread.pk).update(session_started_at=now, updated_at=now)
    thread.session_started_at = now
    return True


def require_support_buyer(request):
    """只用买家会话，不做白名单门禁：所有登录买家都能联系平台客服。

    迭代05 C2-03：未登录游客不再 401，改由 ``resolve_support_principal()``
    按 ``X-Guest-Id`` 给一条游客线程（见下）。保留本函数给确实必须登录的路径用。
    """

    buyer = getattr(request, "buyer_account", None)
    if buyer is None:
        raise BuyerApiError(
            business_code="BUYER_AUTH_REQUIRED",
            message="请先登录后再操作。",
            status_code=401,
        )
    return buyer


def _guest_id(request) -> str:
    """游客标识：优先请求头 ``X-Guest-Id``，其次 body/query 的 ``guest_id``。"""

    raw = request.META.get("HTTP_X_GUEST_ID")
    if not raw:
        if request.method == "POST":
            raw = (request.data or {}).get("guest_id")
        else:
            raw = request.query_params.get("guest_id")
    return str(raw or "").strip()[:GUEST_ID_MAX]


def resolve_support_principal(request):
    """(buyer, guest_id)：买家会话优先；未登录时用游客标识（C2-03）。

    两者互斥：登录买家即使带 ``X-Guest-Id`` 也只认买家线程，不会把游客线程
    认领给账号；游客线程也永远不会挂到任何 ``BuyerAccount`` 上。
    """

    buyer = getattr(request, "buyer_account", None)
    if buyer is not None:
        return buyer, ""
    guest_id = _guest_id(request)
    if not guest_id:
        raise BuyerApiError(
            business_code="BUYER_AUTH_REQUIRED",
            message="请先登录后再操作。",
            status_code=401,
        )
    return None, guest_id


def message_payload(message: SupportChatMessage) -> dict:
    urls = list(message.image_urls or [])
    return {
        "id": message.pk,
        "sender_kind": message.sender_kind,
        "body": message.body,
        # X2-06 6.4：多图消息，``image_url`` 仍是首图（兼容旧前端/Crisp 镜像）。
        "image_url": urls[0] if urls else "",
        "image_urls": urls,
        "created_at": iso(message.created_at),
        "read_at": iso(message.read_at),
        # 迭代07 S-31 A4：镜像失败（含会话自愈失败）时前端显示「发送失败 + 重试」。
        "crisp_status": message.crisp_status or "",
    }


def buyer_thread_payload(thread: SupportChatThread) -> dict:
    return {
        "id": str(thread.public_id),
        "status": thread.status,
        "last_message_at": iso(thread.last_message_at),
        # 前端只渲染本会话消息；为空表示从未开过新会话（= 全量历史）。
        "session_started_at": iso(thread.session_started_at),
        # C2-03：购物端 24h 清理判定只认服务端时间（缺它就永远不清理）。
        "server_time": iso(timezone.now()),
        "buyer_unread": thread.buyer_unread,
        "created_at": iso(thread.created_at),
        # 游客会话在这里能区分出来（前端可显示「游客」角标）。
        "is_guest": thread.buyer_id is None,
    }



def _last_message_info(thread: SupportChatThread) -> tuple[str, str, list]:
    """最后一条消息的 (正文, sender_kind, 图片数组)；列表用 annotate 预取避免 N+1。"""

    if hasattr(thread, "last_message_body"):
        return (
            thread.last_message_body or "",
            thread.last_message_kind or "",
            [],
        )
    last = thread.messages.last()
    if last is None:
        return "", "", []
    return last.body, last.sender_kind, list(last.image_urls or [])


def admin_thread_payload(thread: SupportChatThread) -> dict:
    body, kind, last_images = _last_message_info(thread)

    buyer = thread.buyer
    if buyer is None:
        # C2-03：游客会话在管理端工作台显示固定标题「游客->Joyb客服」（原文照用），
        # 不暴露任何买家信息，也没有账号可挂。
        peer = {
            "id": "",
            "display_name": GUEST_THREAD_TITLE,
            "avatar_url": "",
            "email": "",
        }
    else:
        peer = {
            "id": str(buyer.public_id),
            "display_name": merchant_chat_buyer_name(buyer),
            # 买家账号暂无头像字段（与批次 V3 口径一致，前端用默认图）。
            "avatar_url": "",
            "email": (buyer.email or "").strip(),
        }
    return {
        "id": str(thread.public_id),
        "buyer": peer,
        # C2-03：游客标题同时平铺一份，工作台列表直接取 title 即可。
        "title": GUEST_THREAD_TITLE if buyer is None else peer["display_name"],
        "is_guest": buyer is None,
        "guest_id": thread.guest_id or "",
        "status": thread.status,
        "unread": thread.support_unread,
        "last_message": body,
        "last_message_kind": kind,
        "last_message_images": list(last_images or []),
        "last_message_at": iso(thread.last_message_at or thread.created_at),
        "created_at": iso(thread.created_at),
        # 24h 清理判定只认服务端时间。
        "server_time": iso(timezone.now()),
    }



def mark_read(thread: SupportChatThread, *, side: str) -> None:
    """打开会话即已读：把对方消息标 read_at 并清零本方未读。"""

    other_kind = (
        SupportChatMessage.SenderKind.SUPPORT
        if side == "buyer"
        else SupportChatMessage.SenderKind.BUYER
    )
    thread.messages.filter(sender_kind=other_kind, read_at__isnull=True).update(
        read_at=timezone.now()
    )
    if side == "buyer":
        SupportChatThread.objects.filter(pk=thread.pk).update(
            buyer_unread=0, updated_at=timezone.now()
        )
        thread.buyer_unread = 0
    else:
        SupportChatThread.objects.filter(pk=thread.pk).update(
            support_unread=0, updated_at=timezone.now()
        )
        thread.support_unread = 0


def touch_after_send(
    thread: SupportChatThread, message: SupportChatMessage, *, side: str
) -> SupportChatThread:
    """落库后更新最后消息时间 + 对方未读；返回刷新后的 thread。"""

    updates = {
        "last_message_at": message.created_at,
        "updated_at": timezone.now(),
    }
    queryset = SupportChatThread.objects.filter(pk=thread.pk)
    if side == "buyer":
        queryset.update(support_unread=F("support_unread") + 1, **updates)
    else:
        queryset.update(buyer_unread=F("buyer_unread") + 1, **updates)
    thread.refresh_from_db()
    return thread


def buyer_thread(request) -> SupportChatThread:
    """当前主体的客服线程：买家按 ``buyer``，游客按 ``guest_id``（C2-03）。

    两者永不互认：登录买家不会拿到游客线程，游客也拿不到任何买家的线程。
    """

    buyer, guest_id = resolve_support_principal(request)
    if buyer is not None:
        query = {"buyer": buyer}
    else:
        query = {"buyer__isnull": True, "guest_id": guest_id}
    thread = SupportChatThread.objects.filter(**query).first()
    if thread is None:
        raise BuyerApiError(
            business_code="THREAD_NOT_FOUND",
            message="会话不存在，请先联系客服。",
            status_code=404,
        )
    return thread


def ensure_thread(request) -> tuple[SupportChatThread, bool]:
    """取（或首次创建）当前主体的线程；买家与游客各一套键（C2-03）。"""

    buyer, guest_id = resolve_support_principal(request)
    if buyer is not None:
        return SupportChatThread.objects.get_or_create(buyer=buyer)
    return SupportChatThread.objects.get_or_create(buyer=None, guest_id=guest_id)


# --------------------------------------------------------------------------
# 买家 / 游客侧 API（免白名单，游客用 X-Guest-Id）
# --------------------------------------------------------------------------


def _message_payload_from(payload) -> dict:
    """兼容三套字段名：``body`` / ``content``（购物端）/ ``text``。"""

    data = dict(payload or {})
    if not data.get("body"):
        data["body"] = data.get("content") or data.get("text") or ""
    return data


class GuestFriendlyChatAPIView(APIView):
    """游客可用的客服接口（C2-03）。

    刻意**不继承** ``BuyerCsrfAPIView``：那个基类用 ``csrf_protect`` 强制校验
    csrftoken，而游客首次点客服时既没有 Cookie 也没有 csrftoken，POST 会被 403。
    会话边界由"买家会话或 ``X-Guest-Id``"决定（拿不到别人的 guest_id 就读不到），
    DRF 视图本身对其它认证方式已是 CSRF exempt。
    """

    authentication_classes = []
    permission_classes = [AllowAny]


class BuyerSupportChatThreadView(GuestFriendlyChatAPIView):
    """POST 取（或首次创建）我的平台客服会话；空闲超 24h 时顺带开启新会话。

    C2-03：未登录游客传 ``X-Guest-Id``（或 body ``guest_id``）即可，刷新续用同一条。
    """

    def post(self, request):
        thread, created = ensure_thread(request)
        if not created and rotate_session_if_idle(thread):
            # 新会话不继承上一会话的买家未读数（对方仍在管理端可见全部消息）。
            SupportChatThread.objects.filter(pk=thread.pk).update(buyer_unread=0)
            thread.buyer_unread = 0
        return Response(
            {"thread": buyer_thread_payload(thread)},
            status=201 if created else 200,
        )


class BuyerSupportChatMessagesView(GuestFriendlyChatAPIView):
    """GET 消息（``after`` 增量，读后清零未读）/ POST 发消息。

    文档 04 C09：只返回当前会话（``session_started_at`` 之后）的消息；该字段为空
    时返回全部历史，兼容升级前的老会话。
    C2-03：游客同样可用；响应带 ``thread.server_time``（24h 清理只认服务端时间）。
    """

    def get(self, request):
        thread = buyer_thread(request)
        # 批次 AA（Q7(a)）：买家轮询顺带拉取 Crisp 里的人工回复 —— 线程节流 20s、
        # 限时 2s，失败静默，绝不影响本接口返回。
        pull_support_chat(thread)
        after = _parse_after(request.query_params.get("after"), BuyerApiError)
        queryset = thread.messages.all()
        if thread.session_started_at and after is None:
            queryset = queryset.filter(created_at__gte=thread.session_started_at)
        elif thread.session_started_at and after is not None:
            # 轮询游标可能停留在上一会话；两者取更晚者，既不回灌历史也不漏新消息。
            if after < thread.session_started_at:
                after = thread.session_started_at
        if after is not None:
            queryset = queryset.filter(created_at__gt=after)
        messages = list(queryset)
        mark_read(thread, side="buyer")
        return Response(
            {
                "thread": buyer_thread_payload(thread),
                # 顶层再给一份，前端不必层层取值（C2-03 硬需求）。
                "server_time": iso(timezone.now()),
                "messages": [message_payload(message) for message in messages],
            }
        )

    def post(self, request):
        thread = buyer_thread(request)
        body, image_urls = _validated_message(_message_payload_from(request.data), BuyerApiError)
        message = SupportChatMessage.objects.create(
            thread=thread,
            sender_kind=SupportChatMessage.SenderKind.BUYER,
            body=body,
            image_urls=image_urls,
        )
        touch_after_send(thread, message, side="buyer")
        # 落库后镜像到 Crisp（事务提交后才发，失败不影响本接口）。
        queue_support_chat_mirror(message)
        return Response(
            {
                "message": message_payload(message),
                "thread": buyer_thread_payload(thread),
            },
            status=201,
        )

