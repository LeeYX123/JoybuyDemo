"""迭代07 S-32 / S-33：Crisp Website Hook 接收端（Crisp 侧删除事件 → 我方清理）。

端点 ``POST /api/v1/webhooks/crisp``，对应文档 441-460、621-720 行的实测结论：

- Website Hooks **没有** ``X-Crisp-Signature``（实测请求头里确实没有），所以不能验签，
  只能靠 ``website_id`` 校验（顶层与 ``data`` 里都带，取任一非空值比对
  ``settings.CRISP_WEBSITE_ID``）；
- 事件只处理 ``session:removed``（删整段对话）与 ``message:removed``（删单条），
  其它事件（``message:received`` 等）一律 200 忽略 —— Crisp 若收到非 2xx 会暂停投递
  约 1 分钟，期间事件永久丢失，所以这里绝不因为「不认识的事件」返回错误；
- 无登录、无 CSRF：Crisp 服务器不可能带我方 session/csrftoken，用
  ``authentication_classes = []`` + ``AllowAny``（DRF 视图本身 CSRF exempt）；
- 只做「校验 + 删除 + 200」，删除逻辑在 ``crisp_delete_sync``；异常一律记日志并返回
  200（含 ``deleted: false``），不把内部错误暴露给 Crisp，也不触发它重试风暴。

安全（文档 644-651）：没有签名意味着谁只要知道本 URL 就能伪造删除事件。缓解手段：
1. ``website_id`` 必须与我方配置完全一致（本文件）；
2. 事件里的 ``session_id`` 必须命中 ``CrispMirrorSession`` 才真的删（
   ``crisp_delete_sync``），未命中的伪造请求是空操作；
3. 删除本身幂等，重复/乱序投递不会误删第二条数据。
"""

import logging

from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from merchant_ops import crisp_delete_sync

logger = logging.getLogger(__name__)


class CrispWebhookView(APIView):
    """Crisp Website Hooks 入口（免登录 / 免 CSRF / 只校验 website_id）。"""

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        payload = request.data if isinstance(request.data, dict) else {}
        data = payload.get("data")
        data = data if isinstance(data, dict) else {}
        website_id = str(payload.get("website_id") or data.get("website_id") or "").strip()
        expected = crisp_delete_sync.expected_website_id()

        if not expected:
            # 未配置 website id 就无法校验来源：宁可拒收，也不做「谁都能删」的端点。
            logger.error(
                "crisp webhook rejected: website id not configured",
                extra={"event": "crisp_webhook_unconfigured"},
            )
            return Response(
                {"ok": False, "error": "crisp_not_configured"}, status=503
            )
        if website_id != expected:
            logger.warning(
                "crisp webhook rejected: website id mismatch",
                extra={
                    "event": "crisp_webhook_rejected",
                    "reason": "website_id_mismatch",
                },
            )
            return Response(
                {"ok": False, "error": "website_id_mismatch"}, status=403
            )

        event = str(payload.get("event") or "").strip()
        if event not in crisp_delete_sync.SUPPORTED_EVENTS:
            # 其它事件（message:received / session:set_state …）只确认收到，不做事。
            return Response({"ok": True, "ignored": True, "event": event})

        result = crisp_delete_sync.handle_event(event, data)
        if not result.get("ok"):
            logger.warning(
                "crisp webhook event rejected: %s",
                result.get("reason", ""),
                extra={
                    "event": "crisp_webhook_rejected",
                    "crisp_event": event,
                    "reason": result.get("reason", ""),
                },
            )
            return Response(result, status=400)
        return Response(result)
