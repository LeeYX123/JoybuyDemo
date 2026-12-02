"""迭代07 S-32 / S-33：Crisp 删除同步（删整段对话 / 删单条消息）。

背景（文档 377-460、608-720 行）：

- Crisp Website Hooks 会投递 ``session:removed``（客服点了【删除对话】）与
  ``message:removed``（删单条，payload 只带 ``fingerprint`` + ``session_id``，无正文）；
- 用户拍板口径是**彻底无痕**：不进审计、不留软删标记、不建墓碑表 —— 删除后数据库
  里查不到该会话存在过的任何痕迹；
- 消息定位**不靠正文**（同文会误删），而是用 ``crisp_mirror._numeric_fingerprint``
  反算：该函数是确定性的 ``sha256(thread_key:message_id)`` 前 48 bit，出站时用的
  投递键就在 ``CrispMirrorLog.message_id``（正文 = 消息主键，图片 = ``{id}:img:{i}``），
  所以拿到事件里的 fingerprint 就能反推出「是哪条消息的正文 / 第几张图」
  （文档 34.2/34.3 已实测：``256276714109031`` → ``message_id=51``）。

本模块只做「Crisp 事件 → 我方数据」的映射与删除，不碰 HTTP；端点见
``views_crisp_webhook``。所有删除都是幂等的：重复投递时第二次已无可删对象，
是空操作；乱序到达时靠「按 thread_key 补扫」再查一遍残留。

P0 契约（2026-12-02 迭代07 第九章）：webhook **只入队**（``queue_delete_event``，
< 1 秒返回 200），物理删除由 ``manage.py run_crisp_delete_jobs`` 延迟
``CRISP_DELETE_DELAY_SECONDS`` 秒后调用 ``handle_event`` 执行；入队前后各有一次
熔断检查，异常批量转人工（``CrispDeleteJob.status=HELD``）。

安全边界（文档 9.9 / 9.11）：
- 日志**只打 id / 计数**，绝不打消息正文；
- 删除后不写任何「已删除」元数据（不建审计、不改状态字段做墓碑）；
- 端点侧必须先过 HMAC 验签（``views_crisp_webhook``），再校验 ``website_id`` 与
  「命中真实数据」；错签一律 200 丢弃、绝不进入删除。

在途消息防复活（两道闸）：
1. 删除期间 ``freeze_thread`` 置内存标记，``crisp_mirror.mirror_message`` 见到标记直接跳过；
2. ``crisp_mirror`` 的 ``transaction.on_commit`` 回调在镜像前还会 ``filter(pk=...).exists()``，
   消息行已被本模块删掉时同样跳过 —— 不会再建会话/重建映射（不需要 ``deleted_at`` 标记）。
"""

import logging
import threading
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import F, Q, Value
from django.db.models.functions import Greatest
from django.utils import timezone

from merchant_ops import chat_events, crisp_mirror
from merchant_ops.models import (
    CrispDeleteJob,
    CrispMirrorLog,
    CrispMirrorSession,
    MerchantChatMessage,
    MerchantChatThread,
    SupportChatMessage,
    SupportChatThread,
    SupportConversation,
    SupportMessage,
)

logger = logging.getLogger(__name__)

EVENT_SESSION_REMOVED = "session:removed"
EVENT_MESSAGE_REMOVED = "message:removed"
SUPPORTED_EVENTS = frozenset({EVENT_SESSION_REMOVED, EVENT_MESSAGE_REMOVED})

# 与 ``crisp_mirror`` 完全同源：图片投递键后缀 / 线程前缀，绝不另起一套口径。
IMAGE_PART_SUFFIX = crisp_mirror.IMAGE_PART_SUFFIX
THREAD_PREFIX_BUYER_PLATFORM = crisp_mirror.META_THREAD_BUYER_PLATFORM  # bp
THREAD_PREFIX_BUYER_MERCHANT = crisp_mirror.META_THREAD_BUYER_MERCHANT  # bm
THREAD_PREFIX_MERCHANT_PLATFORM = crisp_mirror.META_THREAD_MERCHANT_PLATFORM  # merchant
THREAD_PREFIX_GUEST_PLATFORM = "bpg"

# 补扫轮数：删除与「乱序/并发插入」赛跑时再查一遍残留，最多 3 轮（幂等，不会再删错）。
MAX_PURGE_PASSES = 3

# 删除原因（只进日志，不落库 —— "不留痕"）。
REASON_SESSION_REMOVED = "crisp_session_removed"
REASON_MESSAGE_REMOVED = "crisp_message_removed"

# 一条 job 最多执行几次（失败重试上限，文档 9.8：>3 次不再重试，转人工看 last_error）。
MAX_JOB_ATTEMPTS = 3

# 熔断窗口（秒）：窗口内同类型删除事件超阈值 → 停止自动执行。
CIRCUIT_WINDOW_SECONDS = 60

# 指标计数器（django.core.cache）：只统计，不含任何正文。
METRIC_SIGNATURE_FAILED = "signature_failed"
METRIC_UNKNOWN_SESSION = "unknown_session"
METRIC_UNMAPPED_FINGERPRINT = "unmapped_fingerprint"
METRIC_DELETED_SESSION = "deleted_session"
METRIC_DELETED_MESSAGE = "deleted_message"
METRIC_CIRCUIT_OPEN = "circuit_open"
METRIC_WEBHOOK_EVENT = "webhook_event"
METRIC_DUPLICATE = "duplicate_event"
METRIC_KEYS = (
    METRIC_SIGNATURE_FAILED,
    METRIC_UNKNOWN_SESSION,
    METRIC_UNMAPPED_FINGERPRINT,
    METRIC_DELETED_SESSION,
    METRIC_DELETED_MESSAGE,
    METRIC_CIRCUIT_OPEN,
    METRIC_WEBHOOK_EVENT,
    METRIC_DUPLICATE,
)
_METRIC_PREFIX = "crisp_delete:metric:"


# ---------------------------------------------------------------------------
# 配置（全部走 settings，异常/缺失一律回落到安全默认值）
# ---------------------------------------------------------------------------


def webhook_secret() -> str:
    """Plugin Hooks 的 signing secret；空串 = 未配置（端点必须拒收删除事件）。"""

    return str(getattr(settings, "CRISP_WEBHOOK_SECRET", "") or "").strip()


def allow_unsigned_webhook() -> bool:
    """过渡开关（``CRISP_ALLOW_UNSIGNED``，默认 False）。

    产线仍从 Website Hooks（无签名头）投递时临时置 True：无签名请求按「未验签」
    接受并记 warning；**有签名但错签一律丢弃**，与本开关无关。
    """

    return bool(getattr(settings, "CRISP_ALLOW_UNSIGNED", False))


def expected_website_id() -> str:
    """我方配置的 Crisp website id（端点据此校验，空串 = 未配置）。"""

    return str(getattr(settings, "CRISP_WEBSITE_ID", "") or "").strip()


def delete_sync_enabled() -> bool:
    """总开关；关闭时 job 直接 SKIPPED（只记录不删除）。"""

    return bool(getattr(settings, "CRISP_DELETE_SYNC_ENABLED", True))


def delete_delay_seconds() -> int:
    """入队到物理删除之间的延迟窗口（秒）。"""

    try:
        return max(int(getattr(settings, "CRISP_DELETE_DELAY_SECONDS", 60)), 0)
    except (TypeError, ValueError):
        return 60


def circuit_limit(event: str) -> int:
    """该事件的 60 秒熔断阈值（会话 3 / 消息 20）。"""

    if event == EVENT_SESSION_REMOVED:
        name, default = "CRISP_DELETE_CIRCUIT_SESSION_PER_MIN", 3
    else:
        name, default = "CRISP_DELETE_CIRCUIT_MESSAGE_PER_MIN", 20
    try:
        return max(int(getattr(settings, name, default)), 0)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# 指标（cache 计数器；缓存不可用绝不影响删除链路）
# ---------------------------------------------------------------------------


def bump_metric(name: str, delta: int = 1) -> None:
    """计数器 +delta；缓存异常只记 warning（不阻断 webhook / 删除）。"""

    key = f"{_METRIC_PREFIX}{name}"
    try:
        cache.add(key, 0, None)
        cache.incr(key, delta)
    except Exception:  # noqa: BLE001 - 指标是旁路，永不影响主流程
        logger.warning(
            "crisp delete metric bump failed",
            extra={"event": "crisp_delete_metric_failed", "metric": name},
        )


def crisp_delete_metrics() -> dict:
    """当前计数器快照（管理端「客服同步」页 / 健康检查读取）。"""

    metrics: dict[str, int] = {}
    for name in METRIC_KEYS:
        try:
            value = cache.get(f"{_METRIC_PREFIX}{name}")
        except Exception:  # noqa: BLE001 - 同上
            value = None
        metrics[name] = int(value or 0)
    return metrics


# ---------------------------------------------------------------------------
# 断链路标记（S-32：先断链路 → 删数据 → 最后删映射）
# ---------------------------------------------------------------------------

_FROZEN_LOCK = threading.Lock()
_FROZEN_THREAD_KEYS: set[str] = set()


def freeze_thread(thread_key: str) -> None:
    """标记该线程「禁止再镜像」（内存态，不落库 —— 不留下任何痕迹）。"""

    key = str(thread_key or "").strip()
    if not key:
        return
    with _FROZEN_LOCK:
        _FROZEN_THREAD_KEYS.add(key)


def unfreeze_thread(thread_key: str) -> None:
    key = str(thread_key or "").strip()
    with _FROZEN_LOCK:
        _FROZEN_THREAD_KEYS.discard(key)


def is_thread_frozen(thread_key: str) -> bool:
    """``crisp_mirror`` 在真正发 HTTP 前查这个标记（在途消息防复活的第一道闸）。"""

    key = str(thread_key or "").strip()
    if not key:
        return False
    with _FROZEN_LOCK:
        return key in _FROZEN_THREAD_KEYS


# ---------------------------------------------------------------------------
# 事件队列（webhook 只入队，删除交给 run_crisp_delete_jobs）
# ---------------------------------------------------------------------------


def dedupe_key_for(event: str, session_id: str, fingerprint) -> str:
    """幂等键：``(event, session_id, fingerprint)``（文档 9.8）。"""

    return f"{event}:{str(session_id or '').strip()}:{fingerprint if fingerprint not in (None, '') else ''}"


def _coerce_fingerprint(value) -> int | None:
    try:
        if value in (None, ""):
            return None
        if isinstance(value, bool):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def recent_job_count(event: str, *, window_seconds: int = CIRCUIT_WINDOW_SECONDS) -> int:
    """最近窗口内该事件的 job 数（SKIPPED 不计；含刚插入的这条）。"""

    since = timezone.now() - timedelta(seconds=window_seconds)
    return (
        CrispDeleteJob.objects.filter(event=event, created_at__gte=since)
        .exclude(status=CrispDeleteJob.Status.SKIPPED)
        .count()
    )


def circuit_open(event: str, *, window_seconds: int = CIRCUIT_WINDOW_SECONDS) -> bool:
    """熔断判据：窗口内同类型 job 数 > 阈值（3 个会话 / 20 条消息）。"""

    return recent_job_count(event, window_seconds=window_seconds) > circuit_limit(event)


def queue_delete_event(event: str, data: dict) -> dict:
    """端点唯一入口：**只入队，绝不删除**。

    返回 ``{"ok": True, "queued": bool, "action": ...}``；其中 ``action`` 与
    文档 9.9 的动作口径一致：``queued`` / ``duplicate`` / ``skipped`` /
    ``unknown_session`` / ``circuit_open`` / ``invalid``。
    """

    data = data if isinstance(data, dict) else {}
    session_id = str(data.get("session_id") or "").strip()
    fingerprint = _coerce_fingerprint(data.get("fingerprint"))

    if event not in SUPPORTED_EVENTS:
        return {"ok": True, "queued": False, "action": "ignored", "reason": "unsupported_event"}
    if not session_id:
        return {"ok": True, "queued": False, "action": "invalid", "reason": "missing_session_id"}
    if event == EVENT_MESSAGE_REMOVED and fingerprint is None:
        # 没有指纹就无法定位（禁止按正文/时间猜删），直接丢弃并计数。
        return {
            "ok": True,
            "queued": False,
            "action": "invalid",
            "reason": "missing_fingerprint",
        }

    # ``session:removed`` 且我方没有该会话映射 = 没有数据可删，不入队（省一次后台空跑）。
    # ``message:removed`` 例外：未映射会话仍要靠 ``crisp_fingerprint`` 兜底命中，必须入队。
    if event == EVENT_SESSION_REMOVED and not thread_key_for_session(session_id):
        bump_metric(METRIC_UNKNOWN_SESSION)
        return {"ok": True, "queued": False, "action": "unknown_session"}

    now = timezone.now()
    dedupe_key = dedupe_key_for(event, session_id, fingerprint)
    disabled = not delete_sync_enabled()
    status = (
        CrispDeleteJob.Status.SKIPPED if disabled else CrispDeleteJob.Status.PENDING
    )
    try:
        # savepoint：重复投递触发的 IntegrityError 不能污染外层事务（TestCase /
        # ATOMIC_REQUESTS 下会变成 "current transaction is aborted"）。
        with transaction.atomic():
            job = CrispDeleteJob.objects.create(
                event=event,
                session_id=session_id[:64],
                fingerprint=fingerprint,
                dedupe_key=dedupe_key[:160],
                status=status,
                scheduled_at=now + timedelta(seconds=delete_delay_seconds()),
                result_detail={"enqueued_action": "skipped" if disabled else "queued"},
            )
    except IntegrityError:
        bump_metric(METRIC_DUPLICATE)
        return {"ok": True, "queued": False, "duplicate": True, "action": "duplicate"}

    if disabled:
        return {
            "ok": True,
            "queued": False,
            "action": "skipped",
            "reason": "delete_sync_disabled",
            "job_id": job.pk,
            "job_status": job.status,
        }

    if circuit_open(event):
        job.status = CrispDeleteJob.Status.HELD
        job.last_error = "circuit open: too many deletes in window"
        job.result_action = "circuit_open"
        job.result_detail = {**job.result_detail, "enqueued_action": "circuit_open"}
        job.save(update_fields=["status", "last_error", "result_action", "result_detail"])
        bump_metric(METRIC_CIRCUIT_OPEN)
        logger.error(
            "crisp delete circuit open",
            extra={
                "event": "crisp_delete_circuit_open",
                "crisp_event": event,
                "session_id": session_id,
                "fingerprint": fingerprint,
                "limit": circuit_limit(event),
            },
        )
        return {
            "ok": True,
            "queued": False,
            "action": "circuit_open",
            "job_id": job.pk,
            "job_status": job.status,
        }

    logger.info(
        "crisp delete job queued",
        extra={
            "event": "crisp_delete_job_queued",
            "crisp_event": event,
            "session_id": session_id,
            "fingerprint": fingerprint,
            "job_id": job.pk,
            "scheduled_at": job.scheduled_at.isoformat(),
        },
    )
    return {
        "ok": True,
        "queued": True,
        "action": "queued",
        "job_id": job.pk,
        "job_status": job.status,
        "scheduled_at": job.scheduled_at.isoformat(),
    }


def _action_of_result(event: str, result: dict) -> str:
    """把 ``handle_event`` 的返回值压成短标签（写 ``result_action``）。"""

    kind = "session" if event == EVENT_SESSION_REMOVED else "message"
    if not result.get("ok"):
        return f"failed_{kind}"
    if result.get("deleted"):
        return f"deleted_{kind}"
    reason = str(result.get("reason") or "")
    if reason in {"fingerprint_unresolved", "unmapped_fingerprint"}:
        return "unmapped_fingerprint"
    if reason == "no_session_mapping":
        return "unknown_session"
    return f"noop_{kind}"


def _json_safe(value):
    """``result_detail`` 只留可序列化字段（绝不写正文：这些字典里本来也没有）。"""

    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def execute_job(job: CrispDeleteJob) -> dict:
    """执行一条 job（幂等）：成功 → DONE + result_action；失败 → FAILED + attempts+1。"""

    result = handle_event(
        job.event, {"session_id": job.session_id, "fingerprint": job.fingerprint}
    )
    job.executed_at = timezone.now()
    if result.get("ok"):
        job.status = CrispDeleteJob.Status.DONE
        job.last_error = ""
        job.result_action = _action_of_result(job.event, result)[:64]
    else:
        job.status = CrispDeleteJob.Status.FAILED
        job.attempts += 1
        job.last_error = str(result.get("reason") or "execution failed")[:2000]
        job.result_action = _action_of_result(job.event, result)[:64]
    job.result_detail = _json_safe(result)
    job.save(
        update_fields=[
            "status",
            "attempts",
            "last_error",
            "result_action",
            "result_detail",
            "executed_at",
        ]
    )
    return result


# ---------------------------------------------------------------------------
# 线程定位
# ---------------------------------------------------------------------------


def thread_key_for_session(session_id: str) -> str:
    """``session_id`` → ``CrispMirrorSession.thread_key``；没有映射返回空串。"""

    sid = str(session_id or "").strip()
    if not sid:
        return ""
    row = (
        CrispMirrorSession.objects.filter(session_id=sid)
        .values_list("thread_key", flat=True)
        .first()
    )
    return str(row or "")


def _thread_prefix(thread_key: str) -> str:
    return str(thread_key or "").partition(":")[0]


def message_model_for_thread(thread_key: str):
    """线程 → 消息模型；未知前缀返回 ``None``。"""

    prefix = _thread_prefix(thread_key)
    if prefix == THREAD_PREFIX_BUYER_MERCHANT:
        return MerchantChatMessage
    if prefix in {THREAD_PREFIX_BUYER_PLATFORM, THREAD_PREFIX_GUEST_PLATFORM}:
        return SupportChatMessage
    if prefix == THREAD_PREFIX_MERCHANT_PLATFORM:
        return SupportMessage
    return None


def _bm_filter(thread_key: str) -> dict:
    """``bm:`` 线程的过滤条件（buyer / merchant 的 public_id）。"""

    _prefix, _, rest = str(thread_key or "").partition(":")
    buyer_id, _, merchant_id = rest.partition(":")
    return {
        "buyer__public_id": buyer_id.strip(),
        "merchant__public_id": merchant_id.strip(),
    }


def _thread_targets(thread_key: str) -> list:
    """thread_key → 该线程的主表行（``merchant:`` 线程可能有多条会话）。"""

    prefix, _, rest = str(thread_key or "").partition(":")
    rest = rest.strip()
    if not rest:
        return []
    try:
        if prefix == THREAD_PREFIX_BUYER_MERCHANT:
            kwargs = _bm_filter(thread_key)
            if not kwargs["merchant__public_id"]:
                return []
            return list(MerchantChatThread.objects.filter(**kwargs))
        if prefix == THREAD_PREFIX_BUYER_PLATFORM:
            return list(SupportChatThread.objects.filter(buyer__public_id=rest))
        if prefix == THREAD_PREFIX_GUEST_PLATFORM:
            return list(
                SupportChatThread.objects.filter(buyer__isnull=True, guest_id=rest)
            )
        if prefix == THREAD_PREFIX_MERCHANT_PLATFORM:
            return list(
                SupportConversation.objects.filter(
                    merchant__public_id=rest,
                    kind=SupportConversation.Kind.PLATFORM_SUPPORT,
                )
            )
    except (ValidationError, ValueError, TypeError):
        # public_id 不是合法 UUID：就是「没有该线程」，不做任何删除（防误删）。
        return []
    return []


def _messages_queryset(thread_key: str):
    """线程内的消息 queryset；未知线程返回 ``None``。"""

    model = message_model_for_thread(thread_key)
    if model is None:
        return None
    thread_ids = [row.pk for row in _thread_targets(thread_key)]
    if not thread_ids:
        return model.objects.none()
    if model is SupportMessage:
        return model.objects.filter(conversation_id__in=thread_ids)
    return model.objects.filter(thread_id__in=thread_ids)


def _images_of(row) -> list[str]:
    """消息行的图片数组（三个模型字段名不同，统一成 list）。"""

    if isinstance(row, SupportMessage):
        return [str(url) for url in (row.images or []) if str(url or "").strip()]
    urls = [
        str(url) for url in (getattr(row, "image_urls", None) or []) if str(url or "").strip()
    ]
    if not urls and getattr(row, "image_url", ""):
        urls = [row.image_url]
    return urls


def _body_of(row) -> str:
    if isinstance(row, SupportMessage):
        return str(row.text or "")
    return str(getattr(row, "body", "") or "")


def _set_images(row, urls: list[str]) -> None:
    """回写图片数组（``MerchantChatMessage`` 还要同步首图字段）。"""

    if isinstance(row, SupportMessage):
        row.images = list(urls)
        row.save(update_fields=["images"])
        return
    row.image_urls = list(urls)
    update_fields = ["image_urls"]
    if hasattr(row, "image_url"):
        row.image_url = urls[0] if urls else ""
        update_fields.append("image_url")
    row.save(update_fields=update_fields)


# ---------------------------------------------------------------------------
# S-32：整段对话删除
# ---------------------------------------------------------------------------


def _empty_counts() -> dict:
    return {"messages": 0, "threads": 0, "sessions": 0, "logs": 0}


def delete_conversation_by_session(
    session_id: str, *, reason: str = REASON_SESSION_REMOVED
) -> dict:
    """``session:removed``：按 ``session_id`` 找 thread_key 并彻底清空该线程。"""

    thread_key = thread_key_for_session(session_id)
    if not thread_key:
        # 没有映射 = 不是我方镜像过的会话（或已经删过一轮）。幂等空操作。
        logger.info(
            "crisp delete synced",
            extra={
                "event": "crisp_delete_synced",
                "kind": "session",
                "session_id": str(session_id or ""),
                "thread_key": "",
                "deleted": False,
                "reason": reason,
            },
        )
        return {
            "ok": True,
            "kind": "session",
            "thread_key": "",
            "deleted": False,
            "counts": _empty_counts(),
        }
    return delete_thread(thread_key, reason=reason)


def _purge_once(thread_key: str, counts: dict) -> bool:
    """删一轮；返回是否真的删掉了东西（据此决定是否补扫）。

    顺序（文档 9.7，**顺序很重要**）：

    1. 断链路：``delete_thread`` 已先 ``freeze_thread`` 置内存标记（在途消息的镜像
       回调既查标记、又查消息行是否还在，双保险）；
    2. 删该线程全部消息（含图片引用）；
    3. 删线程主表；
    4. 删 ``CrispMirrorLog``（对账任务不会再补发）；
    5. **最后**删 ``CrispMirrorSession`` 映射 —— 必删，否则下次发消息会往死会话发。
    """

    touched = False

    # 1) 消息（含图片附件引用）→ 2) 主表行。
    targets = _thread_targets(thread_key)
    if targets:
        queryset = _messages_queryset(thread_key)
        if queryset is not None:
            deleted = queryset.count()
            if deleted:
                queryset.delete()
                counts["messages"] += deleted
                touched = True
        for target in targets:
            deleted, _detail = target.__class__.objects.filter(pk=target.pk).delete()
            if deleted:
                counts["threads"] += deleted
                touched = True

    # 3) 镜像日志（"不保留任何信息"）。
    deleted, _detail = CrispMirrorLog.objects.filter(thread_key=thread_key).delete()
    if deleted:
        counts["logs"] += deleted
        touched = True

    # 4) 映射最后删（孤儿映射「有映射、无本地线程」也在这里被清掉，不报错）。
    deleted, _detail = CrispMirrorSession.objects.filter(thread_key=thread_key).delete()
    if deleted:
        counts["sessions"] += deleted
        touched = True
    return touched


def _has_residual(thread_key: str) -> bool:
    """补扫判据：该 thread_key 是否还有残留行（映射 / 日志 / 主表 / 消息）。"""

    if CrispMirrorSession.objects.filter(thread_key=thread_key).exists():
        return True
    if CrispMirrorLog.objects.filter(thread_key=thread_key).exists():
        return True
    if _thread_targets(thread_key):
        return True
    queryset = _messages_queryset(thread_key)
    return bool(queryset is not None and queryset.exists())


def delete_thread(thread_key: str, *, reason: str = REASON_SESSION_REMOVED) -> dict:
    """按 thread_key 物理删除整段对话（消息 / 主表 / 映射 / 日志），并补扫残留。"""

    thread_key = str(thread_key or "").strip()
    counts = _empty_counts()
    if not thread_key or message_model_for_thread(thread_key) is None:
        return {
            "ok": True,
            "kind": "session",
            "thread_key": thread_key,
            "deleted": False,
            "counts": counts,
        }

    # 店铺组必须在删除**之前**解析：thread 行删掉后就查不到了（WS 事件会丢失）。
    ws_target = _ws_target(thread_key)
    # 先断链路：删除窗口内任何在途消息都不许再镜像（内存标记，不落库 = 无痕）。
    freeze_thread(thread_key)
    try:
        for _pass in range(MAX_PURGE_PASSES):
            try:
                with transaction.atomic():
                    _purge_once(thread_key, counts)
            except Exception:  # noqa: BLE001 - 删除失败必须留日志，不能吞成 200 假成功
                logger.exception(
                    "crisp delete sync failed",
                    extra={
                        "event": "crisp_delete_failed",
                        "kind": "session",
                        "thread_key": thread_key,
                        "reason": reason,
                    },
                )
                return {
                    "ok": False,
                    "kind": "session",
                    "thread_key": thread_key,
                    "deleted": False,
                    "counts": counts,
                }
            # 没有残留就稳定（重复投递走的就是「一轮啥也没删 + 无残留」）。
            if not _has_residual(thread_key):
                break
    finally:
        # 映射/消息都没了之后，防复活靠 ``crisp_mirror`` 的「消息行是否还在」校验，
        # 标记可以撤掉，避免进程内集合无限增长。
        unfreeze_thread(thread_key)

    deleted = any(counts.values())
    if deleted:
        bump_metric(METRIC_DELETED_SESSION)

    logger.info(
        "crisp delete synced",
        extra={
            "event": "crisp_delete_synced",
            "kind": "session",
            "thread_key": thread_key,
            "reason": reason,
            "deleted": deleted,
            **counts,
        },
    )
    if deleted:
        publish_conversation_removed(thread_key, target=ws_target)
    return {
        "ok": True,
        "kind": "session",
        "thread_key": thread_key,
        "deleted": deleted,
        "counts": counts,
    }


# ---------------------------------------------------------------------------
# S-33：单条消息删除（fingerprint 反算）
# ---------------------------------------------------------------------------


def _fingerprint_candidates(thread_key: str) -> set[str]:
    """该线程所有可能的投递键：``{id}`` 与 ``{id}:img:{i}``。"""

    model = message_model_for_thread(thread_key)
    if model is None:
        return set()
    candidates = {
        str(message_id)
        for message_id in CrispMirrorLog.objects.filter(thread_key=thread_key).values_list(
            "message_id", flat=True
        )
    }
    queryset = _messages_queryset(thread_key)
    for row in queryset or []:
        candidates.add(str(row.pk))
        for index in range(len(_images_of(row))):
            candidates.add(f"{row.pk}{IMAGE_PART_SUFFIX}{index}")
    return candidates


def resolve_fingerprint(thread_key: str, fingerprint) -> tuple[str, int | None] | None:
    """``fingerprint`` → ``(message_id, image_index|None)``；对不上返回 ``None``。

    反算范围（与文档 34.3 方案 C 一致，零 schema 变更、零 HTTP）：

    1. ``CrispMirrorLog`` 里该线程的全部投递键（``{id}`` 与 ``{id}:img:{i}``）；
    2. 该线程现存消息的主键 × 图片张数（投递日志被清掉时的兜底）。

    两个来源都只用 ``crisp_mirror._numeric_fingerprint``（同一个哈希，绝不另写一套）。
    """

    if message_model_for_thread(thread_key) is None:
        return None
    try:
        target = int(fingerprint)
    except (TypeError, ValueError):
        return None

    for candidate in _fingerprint_candidates(thread_key):
        if crisp_mirror._numeric_fingerprint(thread_key, candidate) != target:
            continue
        message_id, sep, index_text = candidate.partition(IMAGE_PART_SUFFIX)
        if sep and index_text.isdigit():
            return message_id, int(index_text)
        return candidate, None
    return None


def _message_row(thread_key: str, message_id: str):
    """按主键取该线程里的消息行（``sender_kind`` 等不看，只按 pk 定位）。"""

    queryset = _messages_queryset(thread_key)
    if queryset is None:
        return None
    try:
        pk = int(message_id)
    except (TypeError, ValueError):
        return None
    return queryset.filter(pk=pk).first()


def _decrement_unread(row) -> None:
    """被删消息若未读 → 未读计数 −1（``Greatest(..., 0)`` 保证不为负）。

    计数器口径与写入方一致（``views_merchant_chat._touch_after_send`` /
    ``crisp_inbound._store_*``）：``merchant:`` 线程的未读是按已读时间实时算的，
    没有计数器可减，这里自然跳过。
    """

    if getattr(row, "read_at", None) is not None:
        return
    if isinstance(row, MerchantChatMessage):
        kind = row.sender_kind
        if kind == MerchantChatMessage.SenderKind.BUYER:
            fields = ["merchant_unread"]
        elif kind == MerchantChatMessage.SenderKind.MERCHANT:
            fields = ["buyer_unread"]
        else:  # support：买卖双方都算新消息（与入站写入一致）
            fields = ["buyer_unread", "merchant_unread"]
        MerchantChatThread.objects.filter(pk=row.thread_id).update(
            **{name: Greatest(F(name), Value(1)) - 1 for name in fields},
            updated_at=timezone.now(),
        )
        return
    if isinstance(row, SupportChatMessage):
        field = (
            "support_unread"
            if row.sender_kind == SupportChatMessage.SenderKind.BUYER
            else "buyer_unread"
        )
        SupportChatThread.objects.filter(pk=row.thread_id).update(
            **{field: Greatest(F(field), Value(1)) - 1},
            updated_at=timezone.now(),
        )


def _recalc_last_message(thread) -> None:
    """列表预览 / ``last_message_at`` 回退到**剩余**最新一条（没有则置空）。"""

    latest = thread.messages.order_by("-created_at", "-pk").first()
    thread.__class__.objects.filter(pk=thread.pk).update(
        last_message_at=getattr(latest, "created_at", None),
        updated_at=timezone.now(),
    )


def _purge_message_logs(thread_key: str, message_id: str) -> int:
    """删掉该消息的投递日志（正文键 + 全部 ``:img:{i}``），避免对账任务补发。"""

    deleted, _detail = CrispMirrorLog.objects.filter(thread_key=thread_key).filter(
        Q(message_id=message_id)
        | Q(message_id__startswith=f"{message_id}{IMAGE_PART_SUFFIX}")
    ).delete()
    return deleted


def write_back_fingerprint(thread_key: str, message_id: str, fingerprint) -> bool:
    """把 Crisp ``POST /message`` 响应里的 ``fingerprint`` 回写到消息行（best-effort）。

    用途：9.6 ② 的兜底定位（未映射会话的 ``message:removed`` 只能靠这一列命中）。
    规则：

    - 只回写纯 ``{id}`` 投递单元 —— 图片单元的指纹是 ``{id}:img:{i}``，写到消息行
      会让兜底路径误删整条消息；
    - 行必须属于该 ``thread_key``（``_message_row`` 已做线程隔离），且已有值不覆盖；
    - **拿不到指纹就不写、也不额外发请求**：反算主路径（①②③ 里的 ①）不依赖它，
      所以这里任何异常都只记日志。
    """

    key = str(thread_key or "").strip()
    if not key or IMAGE_PART_SUFFIX in str(message_id or ""):
        return False
    try:
        value = int(fingerprint)
    except (TypeError, ValueError):
        return False
    row = _message_row(key, message_id)
    if row is None or getattr(row, "crisp_fingerprint", None):
        return False
    try:
        row.__class__.objects.filter(pk=row.pk).update(crisp_fingerprint=value)
    except Exception:  # noqa: BLE001 - 回写失败不影响镜像/删除主链路
        logger.warning(
            "crisp fingerprint write-back failed",
            extra={
                "event": "crisp_fingerprint_writeback_failed",
                "thread_key": key,
                "message_id": str(message_id),
            },
        )
        return False
    return True


def delete_message_by_session_fingerprint(
    session_id: str, fingerprint, *, reason: str = REASON_MESSAGE_REMOVED
) -> dict:
    """``message:removed``：``session_id`` + ``fingerprint`` → 删我方那一条/一张图。

    三级定位（文档 9.6）：

    1. ``session_id → thread_key`` 再用 ``_numeric_fingerprint`` 反算（主路径）；
    2. 反算不中（或会话未知）→ 直接查 ``crisp_fingerprint = 事件指纹``（P1 兜底，
       覆盖「未映射会话」的事件）；
    3. 都不中 → 记 ``unmapped_fingerprint`` 告警 + 计数，**不删**（禁止按正文猜删）。
    """

    thread_key = thread_key_for_session(session_id)
    if thread_key:
        result = delete_message_by_fingerprint(thread_key, fingerprint, reason=reason)
        if result.get("deleted") or not result.get("ok"):
            return result
        fallback = _delete_by_stored_fingerprint(fingerprint, thread_key=thread_key, reason=reason)
        if fallback is not None:
            return fallback
        # 仍然不中：主路径已经记了 fingerprint_unresolved，这里再累计一次「未命中指纹」。
        bump_metric(METRIC_UNMAPPED_FINGERPRINT)
        return result

    # 会话未知（实测确有此类事件）：只能靠回写的 ``crisp_fingerprint`` 兜底。
    fallback = _delete_by_stored_fingerprint(fingerprint, thread_key="", reason=reason)
    if fallback is not None:
        return fallback
    bump_metric(METRIC_UNMAPPED_FINGERPRINT)
    logger.warning(
        "crisp delete message skipped: unmapped fingerprint",
        extra={
            "event": "crisp_delete_unmapped_fingerprint",
            "session_id": str(session_id or ""),
            "fingerprint": str(fingerprint),
            "reason": reason,
        },
    )
    return {
        "ok": True,
        "kind": "message",
        "thread_key": "",
        "deleted": False,
        "reason": "unmapped_fingerprint",
    }


def _stored_fingerprint_hits(fingerprint: int, thread_key: str) -> list[tuple[str, str]]:
    """按 ``crisp_fingerprint`` 查候选消息行 → ``[(thread_key, message_pk)]``。

    三张消息表都查（``SupportMessage`` 是商家 ↔ 平台客服，另两张是买家侧），
    并做**线程隔离**：给了 ``thread_key`` 就只认该线程的行，避免跨会话误删。
    """

    rows: list[tuple[str, str]] = []
    for model, key_of in (
        (MerchantChatMessage, lambda row: crisp_mirror.thread_key_for_merchant_chat(row.thread)),
        (SupportChatMessage, lambda row: crisp_mirror.thread_key_for_support_chat(row.thread)),
        (SupportMessage, lambda row: crisp_mirror.thread_key_for_conversation(row.conversation)),
    ):
        for row in model.objects.filter(crisp_fingerprint=fingerprint):
            try:
                row_thread_key = key_of(row)
            except (ValidationError, ValueError, TypeError, AttributeError):
                continue
            if thread_key and row_thread_key != thread_key:
                continue
            rows.append((row_thread_key, str(row.pk)))
    return rows


def _delete_by_stored_fingerprint(fingerprint, *, thread_key: str, reason: str) -> dict | None:
    """兜底：按消息行上的 ``crisp_fingerprint`` 命中并整条删除；不中返回 ``None``。"""

    try:
        target = int(fingerprint)
    except (TypeError, ValueError):
        return None
    hits = _stored_fingerprint_hits(target, thread_key)
    if not hits:
        return None
    if len(hits) > 1:
        # 同一指纹命中多条（理论上唯一约束挡住了，但跨会话仍可能）：宁可不删也不误删。
        logger.warning(
            "crisp delete message ambiguous fingerprint",
            extra={
                "event": "crisp_delete_fingerprint_ambiguous",
                "fingerprint": str(fingerprint),
                "candidates": len(hits),
                "reason": reason,
            },
        )
        return None
    hit_thread_key, message_id = hits[0]
    return _delete_local_message(hit_thread_key, message_id, None, reason=reason)


def delete_message_by_fingerprint(
    thread_key: str, fingerprint, *, reason: str = REASON_MESSAGE_REMOVED
) -> dict:
    """按 fingerprint 反算命中后删除；对不上只 warning 跳过（绝不按时间+内容猜删）。"""

    thread_key = str(thread_key or "").strip()
    hit = resolve_fingerprint(thread_key, fingerprint)
    if hit is None:
        logger.warning(
            "crisp delete message skipped: fingerprint not resolved",
            extra={
                "event": "crisp_delete_message_unresolved",
                "thread_key": thread_key,
                "fingerprint": str(fingerprint),
                "reason": reason,
            },
        )
        return {
            "ok": True,
            "kind": "message",
            "thread_key": thread_key,
            "deleted": False,
            "reason": "fingerprint_unresolved",
        }

    message_id, image_index = hit
    return _delete_local_message(thread_key, message_id, image_index, reason=reason)


def _delete_local_message(
    thread_key: str, message_id: str, image_index: int | None, *, reason: str
) -> dict:
    result = {
        "ok": True,
        "kind": "message",
        "thread_key": thread_key,
        "message_id": message_id,
        "image_index": image_index,
        "deleted": False,
        "reason": "",
    }
    row = _message_row(thread_key, message_id)
    if row is None:
        # 已经删过（重复投递 / 乱序）：幂等空操作，但仍清一次投递日志。
        _purge_message_logs(thread_key, message_id)
        result["reason"] = "message_missing"
        logger.info(
            "crisp delete synced",
            extra={
                "event": "crisp_delete_synced",
                "kind": "message",
                "thread_key": thread_key,
                "message_id": message_id,
                "image_index": image_index,
                "deleted": False,
                "reason": reason,
            },
        )
        return result

    thread = row.conversation if isinstance(row, SupportMessage) else row.thread
    whole_removed = True
    try:
        with transaction.atomic():
            if image_index is None:
                row.delete()
            else:
                urls = _images_of(row)
                if image_index >= len(urls):
                    # 该图早已不在（重复投递）：幂等跳过，正文与其它图一条不动。
                    whole_removed = False
                else:
                    urls.pop(image_index)
                    _set_images(row, urls)
                    if not urls and not _body_of(row).strip():
                        # 删完既无图也无文 → 整条消息也该消失。
                        row.delete()
                    else:
                        whole_removed = False
            _decrement_unread(row)
            _purge_message_logs(thread_key, message_id)
            _recalc_last_message(thread)
    except Exception:  # noqa: BLE001 - 失败要留日志，不能假装成功
        logger.exception(
            "crisp delete sync failed",
            extra={
                "event": "crisp_delete_failed",
                "kind": "message",
                "thread_key": thread_key,
                "message_id": message_id,
                "reason": reason,
            },
        )
        return {**result, "ok": False}

    result["deleted"] = True
    result["message_removed"] = whole_removed
    bump_metric(METRIC_DELETED_MESSAGE)
    logger.info(
        "crisp delete synced",
        extra={
            "event": "crisp_delete_synced",
            "kind": "message",
            "thread_key": thread_key,
            "message_id": message_id,
            "image_index": image_index,
            "image_only": not whole_removed,
            "reason": reason,
        },
    )
    publish_message_removed(thread_key, message_id, image_index=image_index)
    return result


# ---------------------------------------------------------------------------
# WS 推送（S-09 通道）：WS 未上线 → no-op，前端靠 5s 轮询 diff
# ---------------------------------------------------------------------------


def _ws_target(thread_key: str):
    """thread_key → ``(shop, thread_kind, thread_pk, thread_public_id)``；查不到 → None。

    商家端只订阅自己店铺的组（``merchant_chat_<pk>``），所以 ``bp:`` / ``bpg:``
    线程没有可推的组（买家端还没有 WS 通道），直接 no-op。

    ``thread_public_id`` 是前端用来匹配本地会话的键（REST 列表里的 ``id`` 就是它；
    ``thread_id`` 是内部 int 主键，前端拿不到、也匹配不上）。
    """

    prefix = _thread_prefix(thread_key)
    try:
        if prefix == THREAD_PREFIX_BUYER_MERCHANT:
            thread = (
                MerchantChatThread.objects.select_related("merchant")
                .filter(**_bm_filter(thread_key))
                .first()
            )
            if thread is None:
                return None
            return thread.merchant, "merchant", thread.pk, str(thread.public_id)
        if prefix == THREAD_PREFIX_MERCHANT_PLATFORM:
            conversations = _thread_targets(thread_key)
            if not conversations:
                return None
            first = conversations[0]
            return first.merchant, "support", first.pk, str(first.public_id)
    except (ValidationError, ValueError, TypeError):
        return None
    return None


def _publish_removed(thread_key: str, *, event: str, payload: dict, target=None) -> None:
    """有 ``CHAT_WS_ENABLED`` 且能定位到店铺组才发；否则 no-op。

    推送失败只记日志（与 ``chat_events.publish_message`` 同一铁律：绝不影响删除本身）。

    ``target`` 允许调用方**在删除前**先解析好（整段对话删完就查不到 thread 行了，
    事后再解析必然拿不到店铺组 → 事件丢失）。
    """

    if not chat_events.ws_enabled():
        return
    if target is None:
        target = _ws_target(thread_key)
    if target is None:
        return
    shop, thread_kind, thread_id, thread_public_id = target
    message = {
        "type": "chat.removal",
        "event": event,
        "thread": thread_kind,
        "thread_id": int(thread_id),
        # 前端按 UUID 匹配本地会话（REST 列表的 id 就是它），int 主键仅兜底。
        "thread_public_id": str(thread_public_id or ""),
        "payload": dict(payload or {}),
    }
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        channel_layer = get_channel_layer()
        if channel_layer is None:
            return
        async_to_sync(channel_layer.group_send)(chat_events.group_name_for(shop), message)
    except Exception:  # noqa: BLE001 - 推送失败不能冒泡到删除流程/HTTP 响应
        logger.exception(
            "chat ws removal publish failed",
            extra={
                "event": "chat_ws_removal_failed",
                "thread": thread_kind,
                "thread_id": thread_id,
            },
        )


def publish_conversation_removed(thread_key: str, *, target=None) -> None:
    """``conversation:removed``：整段对话已删除（WS 未上线时为 no-op）。

    ``target`` = 删除**前**用 ``_ws_target(thread_key)`` 取到的 ``(shop, kind, pk)``；
    传 None 时按当前库状态现查（会话已删则自然 no-op）。
    """

    _publish_removed(
        thread_key, event="conversation:removed", payload={}, target=target
    )


def publish_message_removed(thread_key: str, message_id, *, image_index=None) -> None:
    """``message:removed``：单条（或某张图）已删除（WS 未上线时为 no-op）。

    ``image_index`` 非空表示只删了该消息的第 i 张图（消息仍在，前端需重渲染图片区）。
    """

    payload = {"message_id": str(message_id or "")}
    if image_index is not None:
        payload["image_index"] = int(image_index)
    _publish_removed(thread_key, event="message:removed", payload=payload)


# ---------------------------------------------------------------------------
# 事件入口（后台命令 ``run_crisp_delete_jobs`` 只调这一个）
# ---------------------------------------------------------------------------


def handle_event(event: str, data: dict) -> dict:
    """分派 ``session:removed`` / ``message:removed``；其它事件不进来。

    ``data`` 缺关键字段时返回 ``{"ok": False, "reason": ...}``（job 记 FAILED）。
    本函数**会真的删数据**，只允许由 ``execute_job`` / 测试直接调用；
    webhook 端点走 ``queue_delete_event``（只入队）。
    """

    data = data if isinstance(data, dict) else {}
    session_id = str(data.get("session_id") or "").strip()
    if event == EVENT_SESSION_REMOVED:
        if not session_id:
            return {"ok": False, "reason": "missing_session_id"}
        return delete_conversation_by_session(session_id)
    if event == EVENT_MESSAGE_REMOVED:
        fingerprint = data.get("fingerprint")
        if not session_id:
            return {"ok": False, "reason": "missing_session_id"}
        if fingerprint in (None, ""):
            return {"ok": False, "reason": "missing_fingerprint"}
        return delete_message_by_session_fingerprint(session_id, fingerprint)
    return {"ok": True, "ignored": True, "reason": "unsupported_event"}
