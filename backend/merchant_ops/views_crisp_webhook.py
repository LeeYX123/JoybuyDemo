"""迭代07 第九章（S-32 / S-33）：Crisp **Plugin Hooks** 接收端。

端点 ``POST /api/v1/webhooks/crisp``，只做「验签 → 校验 → 入队 → 200」，
**绝不在请求里删数据**（文档 9.3：必须 1 秒内返回 200–299，超时会触发 Crisp 停投、
期间事件永久丢失）。真正的物理删除由 ``manage.py run_crisp_delete_jobs`` 在延迟窗口
（``CRISP_DELETE_DELAY_SECONDS``）之后执行，见 ``crisp_delete_sync.queue_delete_event``。

验签（文档 9.4，**方括号是字面量，最容易漏**）::

    ts   = headers["X-Crisp-Request-Timestamp"]      # 毫秒（< 1e12 视为秒）
    sig  = headers["X-Crisp-Signature"]              # hex
    msg  = f"[{ts};{raw_body}]"                      # 必须读原始字节，禁止先 json 再序列化
    ok   = hmac.compare_digest(hmac_sha256(secret, msg), sig)

返回码口径（错签也必须 200，否则 Crisp 会反复重投甚至暂停投递）：

- 错签 → 200 + ``reason=bad_signature``（只日志 + 计数，不删任何数据）；
- 缺签（没有 ``X-Crisp-*`` 两个头）→ 200 + ``reason=missing_signature``，
  **除非**过渡开关 ``CRISP_ALLOW_UNSIGNED=true``（产线还没把 Website Hooks 切到
  Plugin Hooks）：此时按「未验签」接受并记 ``warning("...unsigned accepted (transition)")``；
  有签名但错签**永远丢弃**，与开关无关；
- 时间戳与本机差 > 5 分钟（重放）→ 200 + ``reason=stale_timestamp``；
- ``CRISP_WEBHOOK_SECRET`` 未配置 → 200 + ``reason=no_secret`` + ``logger.error``；
- body > 32KB → 200 + ``reason=payload_too_large``；
- ``website_id`` 不匹配 → 200 + 不入队 + 计数；
- 非 POST → 405（DRF 自动）、非 ``application/json`` → 415（这类不会触发重投）。

安全边界：本端点免登录 / 免 CSRF（Crisp 服务器不可能带我方 session），因此签名是
唯一可信来源；日志只打 ``event`` / ``session_id`` / ``fingerprint`` / 动作，**绝不打
消息正文**（与「彻底无痕」一致，文档 9.9）。
"""

import hashlib
import hmac
import json
import logging
import time

from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from merchant_ops import crisp_delete_sync

logger = logging.getLogger(__name__)

# 文档 9.3：只接受 POST + application/json，body ≤ 32KB。
MAX_PAYLOAD_BYTES = 32 * 1024
TIMESTAMP_HEADER = "X-Crisp-Request-Timestamp"
SIGNATURE_HEADER = "X-Crisp-Signature"
# 与本机时间差 > 5 分钟视为重放（文档 9.4）。
MAX_CLOCK_SKEW_SECONDS = 300


def _media_type(request) -> str:
    return str(request.content_type or "").split(";")[0].strip().lower()


def _signature_matches(secret: str, timestamp: str, signature: str, raw: bytes) -> bool:
    """``HMAC-SHA256(secret, "[{ts};{body}]")`` 与请求头签名比较（常量时间）。"""

    if not timestamp or not signature:
        return False
    try:
        body_text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    message = f"[{timestamp};{body_text}]"
    expected = hmac.new(
        secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


def _normalize_timestamp(value) -> float | None:
    """时间戳归一化成秒；``< 1e12`` 视为秒，否则视为毫秒（文档 9.4）。"""

    try:
        stamp = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if stamp <= 0:
        return None
    return stamp if stamp < 1e12 else stamp / 1000.0


def _fingerprint_for_log(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class CrispWebhookView(APIView):
    """Crisp Plugin Hooks 入口（免登录 / 免 CSRF / HMAC 验签 / 只入队）。"""

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        raw = request.body or b""
        event = ""
        session_id = ""
        fingerprint = None
        signature_ok = False
        website_match = None

        # ---- 1) 报文形态（这两类不会触发 Crisp 重投，可以给 415） ----
        if _media_type(request) != "application/json":
            return self._respond(
                action="unsupported_media_type",
                status=415,
                body={"ok": False, "reason": "unsupported_media_type"},
            )
        if len(raw) > MAX_PAYLOAD_BYTES:
            return self._respond(
                action="payload_too_large",
                body={"ok": False, "reason": "payload_too_large"},
            )

        # ---- 2) 验签（必须先于任何业务判断；错签只丢掉，不删数据） ----
        secret = crisp_delete_sync.webhook_secret()
        timestamp = request.headers.get(TIMESTAMP_HEADER, "")
        signature = request.headers.get(SIGNATURE_HEADER, "").strip()
        signed = bool(timestamp) and bool(signature)

        if not signed and crisp_delete_sync.allow_unsigned_webhook():
            # 过渡期（CRISP_ALLOW_UNSIGNED=true）：产线还在用 Website Hooks，请求不带
            # 签名头。按「未验签」放行并留 warning；website_id +「命中真实数据」仍是
            # 兜底约束。切到 Plugin Hooks 并配好密钥后**必须把开关置 0**。
            logger.warning(
                "crisp webhook unsigned accepted (transition)",
                extra={
                    "event": "crisp_webhook_unsigned_accepted",
                    "remote_addr": request.META.get("REMOTE_ADDR", ""),
                },
            )
            signature_ok = False
        else:
            if not secret:
                # 没配置密钥就无法区分真伪：宁可一条不删，也要留 error 让运维补配置。
                logger.error(
                    "crisp webhook rejected: signing secret not configured",
                    extra={"event": "crisp_webhook_no_secret"},
                )
                return self._respond(
                    action="no_secret",
                    body={"ok": False, "reason": "no_secret"},
                )
            if not signed:
                crisp_delete_sync.bump_metric(crisp_delete_sync.METRIC_SIGNATURE_FAILED)
                crisp_delete_sync.bump_metric(crisp_delete_sync.METRIC_WEBHOOK_EVENT)
                return self._respond(
                    action="dropped_missing_signature",
                    body={"ok": False, "reason": "missing_signature"},
                )
            if not _signature_matches(secret, timestamp, signature, raw):
                # 有签名但验签失败：与过渡开关无关，一律丢弃（绝不放过错签）。
                crisp_delete_sync.bump_metric(crisp_delete_sync.METRIC_SIGNATURE_FAILED)
                crisp_delete_sync.bump_metric(crisp_delete_sync.METRIC_WEBHOOK_EVENT)
                return self._respond(
                    action="dropped_bad_signature",
                    body={"ok": False, "reason": "bad_signature"},
                    signature_ok=False,
                )
            signature_ok = True

        # ---- 3) 重放窗口（只看已验签的请求；无签名请求没有可比对的时间戳） ----
        if signature_ok:
            stamp = _normalize_timestamp(timestamp)
            if stamp is None or abs(time.time() - stamp) > MAX_CLOCK_SKEW_SECONDS:
                crisp_delete_sync.bump_metric(crisp_delete_sync.METRIC_WEBHOOK_EVENT)
                return self._respond(
                    action="stale_timestamp",
                    body={"ok": False, "reason": "stale_timestamp"},
                    signature_ok=signature_ok,
                )

        # ---- 4) 解析（签名已通过，这里的失败只可能是客户端 bug） ----
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._respond(
                action="invalid_json",
                status=415,
                body={"ok": False, "reason": "invalid_json"},
                signature_ok=signature_ok,
            )
        payload = payload if isinstance(payload, dict) else {}
        data = payload.get("data")
        data = data if isinstance(data, dict) else {}
        event = str(payload.get("event") or "").strip()
        session_id = str(data.get("session_id") or "").strip()
        fingerprint = _fingerprint_for_log(data.get("fingerprint"))

        # ---- 5) website_id（顶层或 data 内，任一匹配即可） ----
        website_id = str(payload.get("website_id") or data.get("website_id") or "").strip()
        expected = crisp_delete_sync.expected_website_id()
        if not expected:
            logger.error(
                "crisp webhook rejected: website id not configured",
                extra={"event": "crisp_webhook_no_website_id"},
            )
            return self._respond(
                action="no_website_id",
                body={"ok": False, "reason": "no_website_id"},
                event=event,
                session_id=session_id,
                fingerprint=fingerprint,
                signature_ok=signature_ok,
                website_match=False,
            )
        website_match = website_id == expected
        if not website_match:
            crisp_delete_sync.bump_metric(crisp_delete_sync.METRIC_WEBHOOK_EVENT)
            return self._respond(
                action="dropped_website_mismatch",
                body={"ok": False, "reason": "website_id_mismatch"},
                event=event,
                session_id=session_id,
                fingerprint=fingerprint,
                signature_ok=signature_ok,
                website_match=False,
            )

        crisp_delete_sync.bump_metric(crisp_delete_sync.METRIC_WEBHOOK_EVENT)
        if event not in crisp_delete_sync.SUPPORTED_EVENTS:
            # 其它事件（message:received / session:set_state …）只确认收到，不做事。
            return self._respond(
                action="ignored",
                body={"ok": True, "ignored": True, "event": event},
                event=event,
                session_id=session_id,
                fingerprint=fingerprint,
                signature_ok=signature_ok,
                website_match=True,
            )

        # ---- 6) 入队（绝不删除） ----
        result = crisp_delete_sync.queue_delete_event(event, data)
        return self._respond(
            action=str(result.get("action") or ""),
            body=result,
            event=event,
            session_id=session_id,
            fingerprint=fingerprint,
            signature_ok=signature_ok,
            website_match=True,
        )

    # ------------------------------------------------------------------
    def _respond(
        self,
        *,
        action: str,
        body: dict,
        status: int = 200,
        event: str = "",
        session_id: str = "",
        fingerprint=None,
        signature_ok: bool = False,
        website_match=None,
    ) -> Response:
        """每条请求一行结构化日志（文档 9.9），然后返回（错签也是 200）。"""

        logger.info(
            "crisp webhook",
            extra={
                "event": "crisp_webhook",
                "crisp_event": event,
                "session_id": session_id,
                "fingerprint": fingerprint,
                "signature_ok": signature_ok,
                "website_match": website_match,
                "action": action,
            },
        )
        return Response(body, status=status)
