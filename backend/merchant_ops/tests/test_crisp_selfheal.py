"""迭代07 S-31 P0（Crisp 会话失效自愈）+ S-30 方案 B（改名刷新标题）测试。

全部 HTTP 都 mock，**绝不真连 Crisp**。覆盖：

- ``is_session_invalid`` 的失败分类（404/410/400+文案 才是失效；401/403/429/5xx 不是）；
- 404 → 重建 1 次 → 重发 1 次成功，映射 ``rebuild_count=1``，日志含 ``session recreated``；
- 429 / 401 / 403 / 500 → **不重建**，消息 ``crisp_status=failed``、``last_error`` 有摘要；
- 10 条并发打同一失效会话 → 只重建 1 次（``rebuild_count`` 只 +1）；
- 60s 冷却内再次失效 → 不重建；
- ``rebuild_count>=5`` 且 10min 内 → ``BROKEN`` 且不重建；
- ``refresh_titles_for_buyer`` 对 ``bp:``/``bm:`` 两类会话都 PATCH 新昵称，单条失败隔离。
"""

import time
from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from accounts_buyers.models import BuyerAccount
from merchant_ops import crisp_mirror
from merchant_ops.crisp_mirror import (
    STATUS_FAILED,
    STATUS_SENT,
    CrispRequestError,
    is_session_invalid,
    mirror_message,
)
from merchant_ops.models import CrispMirrorSession

CONFIGURED = {
    "CRISP_WEBSITE_ID": "website-123",
    "CRISP_WEBSITE_TOKEN": "website-token",
    "CRISP_PLUGIN_ID": "",
    "CRISP_PLUGIN_TOKEN": "",
    "CRISP_API_TOKEN_ID": "",
    "CRISP_API_TOKEN_KEY": "",
    "CRISP_API_TIER": "website",
}

THREAD_KEY = "merchant:MER001001"
OLD_SESSION = "sid-old"
NEW_SESSION = "sid-new"


def _error(status: int) -> CrispRequestError:
    return CrispRequestError(f"POST x -> HTTP {status} body={{...}}", status=status)


class IsSessionInvalidTests(TestCase):
    """失败分类：只有「会话真的不存在」才允许重建。"""

    def test_404_and_410_are_invalid(self):
        self.assertTrue(is_session_invalid(404, ""))
        self.assertTrue(is_session_invalid(410, ""))

    def test_400_with_explicit_markers_is_invalid(self):
        for body in (
            '{"reason":"not_found"}',
            "The route does not exist",
            '{"message":"invalid session"}',
            "session not found",
        ):
            self.assertTrue(is_session_invalid(400, body), body)

    def test_plain_400_is_not_invalid(self):
        self.assertFalse(is_session_invalid(400, '{"reason":"invalid_data"}'))

    def test_credentials_rate_limit_and_server_errors_are_not_invalid(self):
        for status in (401, 403, 429, 500, 502, 503, 422):
            self.assertFalse(is_session_invalid(status, "the route does not exist"), status)

    def test_network_error_without_status_is_not_invalid(self):
        self.assertFalse(is_session_invalid(None, "POST x -> <urlopen error timed out>"))
        self.assertFalse(is_session_invalid("", "POST x -> timed out"))


@override_settings(**CONFIGURED)
class SessionSelfHealTests(TestCase):
    """发送路径：404 自愈；其它失败不重建。"""

    def setUp(self):
        patcher = mock.patch.object(crisp_mirror, "RETRY_DELAY_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        meta_get = mock.patch.object(
            crisp_mirror, "_http_get", return_value={"data": {"nickname": "已有昵称"}}
        )
        self.get_http = meta_get.start()
        self.addCleanup(meta_get.stop)
        patch = mock.patch.object(crisp_mirror, "_http_patch", return_value={})
        self.patch_http = patch.start()
        self.addCleanup(patch.stop)
        crisp_mirror._META_READY.clear()
        self.addCleanup(crisp_mirror._META_READY.clear)
        self.session = CrispMirrorSession.objects.create(
            thread_key=THREAD_KEY, session_id=OLD_SESSION
        )

    def _payload_kwargs(self, message_id="9001"):
        return {
            "thread_key": THREAD_KEY,
            "sender_kind": "merchant",
            "sender_name": "演示店铺",
            "body": "在吗",
            "occurred_at": None,
            "message_id": message_id,
            "session_nickname": "🟠 MER001001 → JoyBuy客服",
            "session_data": {"thread": "merchant", "scenario": "商家咨询平台"},
            "session_segments": ["商家咨询平台"],
        }

    def test_404_rebuilds_once_resends_and_logs(self):
        responses = [
            _error(404),  # 首次发送（第 1 次尝试）
            _error(404),  # 首次发送（重试，仍 404）
            {"error": False, "data": {"session_id": NEW_SESSION}},  # 建新会话
            {},  # 新会话开场 from=user 消息
            {},  # 重发本条（只 1 次）
        ]
        with mock.patch.object(crisp_mirror, "_http_post", side_effect=responses) as http:
            with self.assertLogs("merchant_ops.crisp_mirror", level="WARNING") as logs:
                result = mirror_message(**self._payload_kwargs())

        self.assertEqual(result["status"], STATUS_SENT)
        self.assertEqual(result["session_id"], NEW_SESSION)
        self.assertEqual(http.call_count, 5)
        # 第 3 次是建会话（payload=None），第 5 次是重发正文。
        self.assertIsNone(http.call_args_list[2].args[1])
        self.assertEqual(http.call_args_list[4].args[1]["content"], "在吗")

        self.session.refresh_from_db()
        self.assertEqual(self.session.session_id, NEW_SESSION)
        self.assertEqual(self.session.rebuild_count, 1)
        self.assertEqual(self.session.status, CrispMirrorSession.Status.ACTIVE)
        self.assertIsNotNone(self.session.rebuild_at)
        self.assertTrue(
            any("crisp session recreated" in line for line in logs.output), logs.output
        )

    def test_rate_limit_429_does_not_rebuild(self):
        with mock.patch.object(
            crisp_mirror, "_http_post", side_effect=_error(429)
        ) as http:
            result = mirror_message(**self._payload_kwargs("9002"))

        self.assertEqual(result["status"], STATUS_FAILED)
        self.assertEqual(http.call_count, 2)  # 1 次 + 1 次重试，没有重建请求
        self.session.refresh_from_db()
        self.assertEqual(self.session.session_id, OLD_SESSION)
        self.assertEqual(self.session.rebuild_count, 0)
        self.assertIn("HTTP 429", self.session.last_error)

    def test_credentials_401_does_not_rebuild_and_alerts(self):
        with mock.patch.object(crisp_mirror, "_http_post", side_effect=_error(401)):
            with self.assertLogs("merchant_ops.crisp_mirror", level="ERROR") as logs:
                result = mirror_message(**self._payload_kwargs("9003"))

        self.assertEqual(result["status"], STATUS_FAILED)
        self.session.refresh_from_db()
        self.assertEqual(self.session.session_id, OLD_SESSION)
        self.assertEqual(self.session.rebuild_count, 0)
        self.assertIn("HTTP 401", self.session.last_error)
        self.assertTrue(
            any("crisp credentials rejected" in line for line in logs.output), logs.output
        )

    def test_server_error_500_does_not_rebuild(self):
        with mock.patch.object(crisp_mirror, "_http_post", side_effect=_error(500)):
            result = mirror_message(**self._payload_kwargs("9004"))

        self.assertEqual(result["status"], STATUS_FAILED)
        self.session.refresh_from_db()
        self.assertEqual(self.session.session_id, OLD_SESSION)
        self.assertEqual(self.session.rebuild_count, 0)
        self.assertIn("HTTP 500", self.session.last_error)

    def test_cooldown_blocks_second_rebuild_within_60s(self):
        CrispMirrorSession.objects.filter(pk=self.session.pk).update(
            rebuild_count=1, rebuild_at=timezone.now() - timedelta(seconds=10)
        )
        with mock.patch.object(crisp_mirror, "_http_post", side_effect=_error(404)):
            result = mirror_message(**self._payload_kwargs("9005"))

        self.assertEqual(result["status"], STATUS_FAILED)
        self.session.refresh_from_db()
        self.assertEqual(self.session.session_id, OLD_SESSION)
        self.assertEqual(self.session.rebuild_count, 1)
        self.assertIn("cooldown", self.session.last_error)

    def test_breaker_opens_after_five_rebuilds_within_window(self):
        CrispMirrorSession.objects.filter(pk=self.session.pk).update(
            rebuild_count=5, rebuild_at=timezone.now() - timedelta(seconds=120)
        )
        with mock.patch.object(crisp_mirror, "_http_post", side_effect=_error(404)):
            with self.assertLogs("merchant_ops.crisp_mirror", level="ERROR") as logs:
                result = mirror_message(**self._payload_kwargs("9006"))

        self.assertEqual(result["status"], STATUS_FAILED)
        self.session.refresh_from_db()
        self.assertEqual(self.session.session_id, OLD_SESSION)
        self.assertEqual(self.session.rebuild_count, 5)
        self.assertEqual(self.session.status, CrispMirrorSession.Status.BROKEN)
        self.assertTrue(
            any("circuit open" in line for line in logs.output), logs.output
        )

    def test_rebuild_timeout_marks_stale_and_fails(self):
        """总超时（建会话超预算）只置 STALE + 失败，不无限等。"""

        CrispMirrorSession.objects.filter(pk=self.session.pk).update(
            rebuild_at=None, rebuild_count=0
        )
        with mock.patch.object(crisp_mirror, "REBUILD_TOTAL_TIMEOUT_SECONDS", 0):
            with mock.patch.object(crisp_mirror, "_http_post", side_effect=_error(404)):
                result = mirror_message(**self._payload_kwargs("9007"))

        self.assertEqual(result["status"], STATUS_FAILED)
        self.session.refresh_from_db()
        self.assertEqual(self.session.session_id, OLD_SESSION)
        self.assertEqual(self.session.status, CrispMirrorSession.Status.STALE)


@override_settings(**CONFIGURED)
class ConcurrentRebuildTests(TestCase):
    """10 条消息同时打同一个失效会话：只允许重建 1 次。

    并发互斥靠「条件 UPDATE 抢占 REBUILDING」+ 映射唯一约束（生产 MySQL 上还有
    ``select_for_update``）。这里直接对状态机函数做断言：第 1 条拿到重建权并写回
    新 session_id，其余 9 条命中 ``fresh`` 分支 —— 直接用新会话发送，不再重建。
    另外单独断言：行处于 ``REBUILDING`` 时第二个请求抢不到（等到 deadline 变
    ``waiting``），卡死超过 30s 的 ``REBUILDING`` 才允许接手。
    """

    def setUp(self):
        retry = mock.patch.object(crisp_mirror, "RETRY_DELAY_SECONDS", 0)
        retry.start()
        self.addCleanup(retry.stop)
        meta_get = mock.patch.object(
            crisp_mirror, "_http_get", return_value={"data": {"nickname": "已有昵称"}}
        )
        self.get_http = meta_get.start()
        self.addCleanup(meta_get.stop)
        self.session = CrispMirrorSession.objects.create(
            thread_key=THREAD_KEY, session_id=OLD_SESSION
        )
        crisp_mirror._META_READY.clear()
        self.addCleanup(crisp_mirror._META_READY.clear)

    def test_ten_callers_rebuild_only_once_and_reuse_new_session(self):
        created: list[str] = []

        def fake_post(path, payload, timeout=None):
            if path.endswith("/conversation"):
                created.append(f"sid-new-{len(created) + 1}")
                return {"data": {"session_id": created[-1]}}
            # 旧会话一律 404（会话已被 Crisp 删除）；新会话直接 202。
            if f"/{OLD_SESSION}/" in path:
                raise _error(404)
            return {}

        meta = {
            "nickname": "🟠 MER001001 → JoyBuy客服",
            "email": "",
            "data": None,
            "segments": None,
        }
        with mock.patch.object(crisp_mirror, "_http_post", side_effect=fake_post):
            with mock.patch.object(crisp_mirror, "patch_conversation_meta", return_value=True):
                results = [
                    crisp_mirror._send_message_to_session(
                        THREAD_KEY,
                        OLD_SESSION,
                        {"type": "text", "content": f"msg-{index}"},
                        meta,
                    )
                    for index in range(10)
                ]

        self.assertEqual(len(created), 1, created)
        self.assertEqual(results, [created[0]] * 10, results)
        self.session.refresh_from_db()
        self.assertEqual(self.session.session_id, created[0])
        self.assertEqual(self.session.rebuild_count, 1)
        self.assertEqual(self.session.status, CrispMirrorSession.Status.ACTIVE)

    def test_rebuilding_row_blocks_second_rebuild(self):
        CrispMirrorSession.objects.filter(pk=self.session.pk).update(
            status=CrispMirrorSession.Status.REBUILDING
        )

        session, action = crisp_mirror._claim_rebuild(
            THREAD_KEY, OLD_SESSION, time.monotonic() + 0.05
        )

        self.assertEqual(action, "waiting")
        self.assertEqual(session.session_id, OLD_SESSION)

    def test_stale_rebuilding_row_can_be_claimed(self):
        CrispMirrorSession.objects.filter(pk=self.session.pk).update(
            status=CrispMirrorSession.Status.REBUILDING,
            updated_at=timezone.now() - timedelta(seconds=120),
        )

        session, action = crisp_mirror._claim_rebuild(
            THREAD_KEY, OLD_SESSION, time.monotonic() + 2
        )

        self.assertEqual(action, "claimed")
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, CrispMirrorSession.Status.REBUILDING)


@override_settings(**CONFIGURED)
class RefreshTitlesTests(TestCase):
    """S-30 方案 B：买家改名后刷新 bp:/bm: 两类会话标题。"""

    def setUp(self):
        retry = mock.patch.object(crisp_mirror, "RETRY_DELAY_SECONDS", 0)
        retry.start()
        self.addCleanup(retry.stop)
        self.buyer = BuyerAccount.objects.create(
            email="rename@joybuy.test", display_name="新名字"
        )
        self.bp = CrispMirrorSession.objects.create(
            thread_key=f"bp:{self.buyer.public_id}", session_id="sid-bp"
        )
        self.bm = CrispMirrorSession.objects.create(
            thread_key=f"bm:{self.buyer.public_id}:MER001001", session_id="sid-bm"
        )
        self.other = CrispMirrorSession.objects.create(
            thread_key="merchant:MER999999", session_id="sid-other"
        )
        get = mock.patch.object(
            crisp_mirror,
            "_http_get",
            return_value={"data": {"nickname": "旧名字 → JoyBuy客服"}},
        )
        self.get_http = get.start()
        self.addCleanup(get.stop)
        patch = mock.patch.object(crisp_mirror, "_http_patch", return_value={})
        self.patch_http = patch.start()
        self.addCleanup(patch.stop)
        crisp_mirror._META_READY.add("sid-bp")
        crisp_mirror._META_READY.add("sid-bm")
        self.addCleanup(crisp_mirror._META_READY.clear)

    def test_refreshes_bp_and_bm_titles_with_new_name(self):
        stats = crisp_mirror.refresh_titles_for_buyer(self.buyer)

        self.assertEqual(stats, {"total": 2, "updated": 2, "failed": 0})
        paths = [call.args[0] for call in self.patch_http.call_args_list]
        self.assertTrue(any("sid-bp" in path for path in paths), paths)
        self.assertTrue(any("sid-bm" in path for path in paths), paths)
        self.assertFalse(any("sid-other" in path for path in paths), paths)
        bodies = [call.args[1] for call in self.patch_http.call_args_list]
        self.assertIn("新名字", bodies[0]["nickname"])
        self.assertIn("JoyBuy客服", bodies[0]["nickname"])
        self.assertIn("新名字", bodies[1]["nickname"])
        self.assertIn("MER001001", bodies[1]["nickname"])

    def test_force_bypasses_ready_cache(self):
        self.assertEqual(crisp_mirror._backfill_conversation_meta("sid-bp", "旧名字"), False)
        # 非 force：命中 _META_READY 直接返回，不发 PATCH。
        self.patch_http.assert_not_called()

        ok = crisp_mirror._backfill_conversation_meta(
            "sid-bp", "🟢 新名字 → JoyBuy客服", force=True
        )
        self.assertTrue(ok)
        self.patch_http.assert_called_once()

    def test_single_patch_failure_does_not_block_other_sessions(self):
        def fake_patch(path, payload, timeout=None):
            if "sid-bp" in path:
                raise CrispRequestError("PATCH -> HTTP 500", status=500)
            return {}

        self.patch_http.side_effect = fake_patch

        with self.assertLogs("merchant_ops.crisp_mirror", level="WARNING") as logs:
            stats = crisp_mirror.refresh_titles_for_buyer(self.buyer)

        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["updated"], 1)
        self.assertEqual(stats["failed"], 1)
        self.assertTrue(
            any("crisp title refresh failed" in line for line in logs.output), logs.output
        )

    def test_crash_in_one_session_does_not_propagate(self):
        def fake_patch(path, payload, timeout=None):
            if "sid-bp" in path:
                raise RuntimeError("boom")
            return {}

        self.patch_http.side_effect = fake_patch

        stats = crisp_mirror.refresh_titles_for_buyer(self.buyer)

        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["updated"], 1)


class TitleForBuyerThreadTests(TestCase):
    """标题重算只替换买家昵称，右侧与格式不动。"""

    def test_bp_title_keeps_platform_suffix(self):
        title = crisp_mirror.title_for_buyer_thread("bp:JYU123", "新名字")
        self.assertEqual(title, "🟢 新名字 → JoyBuy客服")

    def test_bm_title_keeps_merchant_public_id(self):
        title = crisp_mirror.title_for_buyer_thread("bm:JYU123:JYMABC", "新名字")
        self.assertEqual(title, "🟢 新名字 → 🟠 JYMABC")

    def test_unknown_thread_returns_empty(self):
        self.assertEqual(crisp_mirror.title_for_buyer_thread("merchant:MER1", "新名字"), "")


class MessagePayloadCrispStatusTests(TestCase):
    """A4：GET 消息接口把 ``crisp_status`` 一并下发（前端据此显示失败气泡）。"""

    def _message(self, **overrides):
        from types import SimpleNamespace

        base = dict(
            pk=1,
            sender_kind="buyer",
            body="hi",
            image_url="",
            image_urls=[],
            created_at=timezone.now(),
            read_at=None,
            crisp_status="failed",
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_merchant_chat_payload_carries_crisp_status(self):
        from merchant_ops.views_merchant_chat import _message_payload

        self.assertEqual(_message_payload(self._message())["crisp_status"], "failed")

    def test_support_chat_payload_carries_crisp_status(self):
        from merchant_ops.views_support_chat import message_payload

        self.assertEqual(message_payload(self._message())["crisp_status"], "failed")

    def test_empty_status_is_sent_as_empty_string(self):
        from merchant_ops.views_support_chat import message_payload

        self.assertEqual(
            message_payload(self._message(crisp_status=None))["crisp_status"], ""
        )
