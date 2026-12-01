"""购物端会话「滑动空闲过期」（2026-12-01）。

用户要求：三端登录态从「固定时长过期」改成「活动即续期，闲置 3 天过期」。
本文件锁定买家端的 6 条口径：
1. 新建会话的有效期 ≈ now + SESSION_IDLE_TTL_SECONDS（3 天，±1 分钟）；
2. 「活动中」：距上次活动超过节流窗口 → resolve 成功且 expires_at 被续到 now + 3 天；
3. 「刚活动过」但剩余有效期不足一个完整空闲窗口 → 同样续期（兼容 8h/14d 老会话）；
4. 闲置 2 天 23 小时 → 仍在窗口内，继续有效；
5. 闲置 3 天 1 小时（expires_at 已过）→ resolve 返回 None，且不会把已过期会话复活；
6. 会话 cookie 的 max_age 是浏览器侧兜底值 SESSION_COOKIE_LIFETIME_SECONDS。
"""

from datetime import timedelta

from django.conf import settings
from django.http import HttpResponse
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts_buyers.models import BuyerAccount, BuyerSession
from accounts_buyers.services import (
    create_buyer_session,
    resolve_buyer_session,
    set_buyer_session_cookie,
)

IDLE_TTL = timedelta(seconds=settings.SESSION_IDLE_TTL_SECONDS)
THROTTLE = timedelta(minutes=5)


class BuyerSessionSlidingTests(TestCase):
    def setUp(self):
        self.account = BuyerAccount(email="sliding@example.test", status="ACTIVE")
        self.account.set_password("StrongPass!234")
        self.account.save()

    def _new_session(self):
        token, session = create_buyer_session(
            account=self.account, ip_address="127.0.0.1", user_agent="test"
        )
        return token, session

    def _rewrite(self, session, *, last_seen_at, expires_at):
        """直接改库，模拟「上次活动 / 剩余有效期」的历史状态。"""
        BuyerSession.objects.filter(pk=session.pk).update(
            last_seen_at=last_seen_at, expires_at=expires_at
        )
        session.refresh_from_db()
        return session

    # ------------------------------------------------------------------
    # 1. 新建会话 = now + 3 天
    # ------------------------------------------------------------------
    def test_new_session_expires_in_three_days(self):
        before = timezone.now()
        _token, session = self._new_session()
        after = timezone.now()

        expected_low = before + IDLE_TTL - timedelta(minutes=1)
        expected_high = after + IDLE_TTL + timedelta(minutes=1)
        self.assertGreaterEqual(session.expires_at, expected_low)
        self.assertLessEqual(session.expires_at, expected_high)
        # last_seen_at 与创建时间同一时刻，说明刚建的会话还没触发续期。
        self.assertAlmostEqual(
            session.last_seen_at.timestamp(), session.created_at.timestamp(), delta=5
        )

    # ------------------------------------------------------------------
    # 2. 活动中（距上次活动 10 分钟）→ 续到 now + 3 天
    # ------------------------------------------------------------------
    def test_active_session_is_renewed_to_full_idle_window(self):
        token, session = self._new_session()
        now = timezone.now()
        self._rewrite(
            session,
            last_seen_at=now - timedelta(minutes=10),
            # 剩余 1 小时：续期前远短于 3 天
            expires_at=now + timedelta(hours=1),
        )

        resolved = resolve_buyer_session(token)

        self.assertIsNotNone(resolved)
        session.refresh_from_db()
        self.assertGreaterEqual(session.expires_at, timezone.now() + IDLE_TTL - timedelta(minutes=1))
        self.assertLessEqual(session.expires_at, timezone.now() + IDLE_TTL + timedelta(minutes=1))
        # 内存对象与库同步，调用方拿到的 session 也是新值。
        self.assertEqual(resolved.expires_at, session.expires_at)
        self.assertGreaterEqual(session.last_seen_at, now)

    # ------------------------------------------------------------------
    # 3. 刚活动过（last_seen_at=now）但剩余有效期只有 1 小时 → 走第二个条件续期
    # ------------------------------------------------------------------
    def test_short_remaining_lifetime_is_upgraded_even_when_just_seen(self):
        token, session = self._new_session()
        now = timezone.now()
        # 模拟库里既有的老会话：8 小时绝对过期，且刚刚被访问过。
        self._rewrite(
            session,
            last_seen_at=now,
            expires_at=now + timedelta(hours=1),
        )

        resolved = resolve_buyer_session(token)

        self.assertIsNotNone(resolved)
        session.refresh_from_db()
        self.assertGreaterEqual(session.expires_at, timezone.now() + IDLE_TTL - timedelta(minutes=1))
        self.assertGreater(session.expires_at, now + timedelta(hours=1))

    def test_fresh_session_is_not_rewritten_on_every_request(self):
        """节流：刚建好的会话（恰好满 3 天剩余）不应每次都写库。"""
        token, session = self._new_session()
        original_expires_at = session.expires_at
        original_last_seen_at = session.last_seen_at

        self.assertIsNotNone(resolve_buyer_session(token))

        session.refresh_from_db()
        self.assertEqual(session.expires_at, original_expires_at)
        self.assertEqual(session.last_seen_at, original_last_seen_at)

    # ------------------------------------------------------------------
    # 4. 闲置 2 天 23 小时 → 仍有效（并续满）
    # ------------------------------------------------------------------
    def test_idle_two_days_23_hours_is_still_valid(self):
        token, session = self._new_session()
        now = timezone.now()
        idle_for = timedelta(days=2, hours=23)
        self._rewrite(
            session,
            last_seen_at=now - idle_for,
            expires_at=now - idle_for + IDLE_TTL,
        )

        resolved = resolve_buyer_session(token)

        self.assertIsNotNone(resolved)
        session.refresh_from_db()
        self.assertGreater(session.expires_at, timezone.now() + IDLE_TTL - THROTTLE)
        self.assertGreater(session.last_seen_at, now - idle_for)

    # ------------------------------------------------------------------
    # 5. 闲置 3 天 1 小时 → 失效，且不会被复活
    # ------------------------------------------------------------------
    def test_idle_beyond_three_days_is_rejected_and_not_revived(self):
        token, session = self._new_session()
        now = timezone.now()
        idle_for = timedelta(days=3, hours=1)
        expired_at = now - idle_for + IDLE_TTL  # 一小时前就过期了
        self._rewrite(session, last_seen_at=now - idle_for, expires_at=expired_at)

        self.assertIsNone(resolve_buyer_session(token))

        session.refresh_from_db()
        self.assertEqual(session.expires_at, expired_at)
        self.assertIsNone(session.revoked_at)

    # ------------------------------------------------------------------
    # 6. cookie 生存期 = 浏览器侧兜底值（真正的过期判定在 DB）
    # ------------------------------------------------------------------
    def test_session_cookie_max_age_uses_browser_fallback_lifetime(self):
        response = HttpResponse()

        set_buyer_session_cookie(response, "dummy-token")

        cookie = response.cookies[settings.BUYER_SESSION_COOKIE_NAME]
        self.assertEqual(int(cookie["max-age"]), settings.SESSION_COOKIE_LIFETIME_SECONDS)
        self.assertEqual(int(cookie["max-age"]), 400 * 24 * 3600)
        self.assertTrue(cookie["httponly"])

    @override_settings(SESSION_IDLE_TTL_SECONDS=3600)
    def test_idle_ttl_is_configurable(self):
        """env / settings 覆盖后，建会话与续期都跟着变小。"""
        before = timezone.now()
        token, session = self._new_session()

        self.assertLessEqual(session.expires_at, before + timedelta(seconds=3600) + timedelta(minutes=1))

        now = timezone.now()
        self._rewrite(
            session,
            last_seen_at=now - timedelta(minutes=10),
            expires_at=now + timedelta(minutes=5),
        )
        self.assertIsNotNone(resolve_buyer_session(token))
        session.refresh_from_db()
        self.assertLessEqual(session.expires_at, timezone.now() + timedelta(seconds=3600) + timedelta(minutes=1))
