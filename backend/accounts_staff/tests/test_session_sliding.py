"""商家端 / 管理端员工会话「滑动空闲过期」（2026-12-01）。

三端口径一致：3 天内没有任何请求才失效，任何一次活动都续满 3 天。
商家端员工（STAFF cookie）与管理端员工（ADMIN cookie）共用同一个 resolve
与同一个空闲窗口，本文件锁定：
1. 新建会话的有效期 ≈ now + SESSION_IDLE_TTL_SECONDS（±1 分钟）；
2. 「活动中」→ resolve 成功且 expires_at 续到 now + 3 天；
3. 「刚活动过」但剩余有效期不足一个完整窗口（老 8h 会话）→ 同样续期；
4. 闲置 2 天 23 小时 → 仍有效；
5. 闲置 3 天 1 小时 → resolve 返回 None，不会被复活；
6. 商家端 STAFF cookie 与 管理端 ADMIN cookie 的 max_age 都是浏览器侧兜底值。
"""

from datetime import timedelta

from django.conf import settings
from django.http import HttpResponse
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts_staff.models import StaffAccount, StaffSession
from accounts_staff.services import (
    create_staff_session,
    resolve_staff_session,
    set_admin_session_cookie,
    set_staff_session_cookie,
)

IDLE_TTL = timedelta(seconds=settings.SESSION_IDLE_TTL_SECONDS)
THROTTLE = timedelta(minutes=5)


class StaffSessionSlidingTests(TestCase):
    def setUp(self):
        self.staff = StaffAccount(email="sliding-staff@example.test", display_name="Sliding Staff")
        self.staff.set_password("StrongPass!234")
        self.staff.save()

    def _new_session(self):
        token, session = create_staff_session(
            staff=self.staff, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )
        return token, session

    def _rewrite(self, session, *, last_seen_at, expires_at):
        StaffSession.objects.filter(pk=session.pk).update(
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

        self.assertGreaterEqual(session.expires_at, before + IDLE_TTL - timedelta(minutes=1))
        self.assertLessEqual(session.expires_at, after + IDLE_TTL + timedelta(minutes=1))

    # ------------------------------------------------------------------
    # 2. 活动中 → 续到 now + 3 天
    # ------------------------------------------------------------------
    def test_active_session_is_renewed_to_full_idle_window(self):
        token, session = self._new_session()
        now = timezone.now()
        self._rewrite(
            session,
            last_seen_at=now - timedelta(minutes=10),
            expires_at=now + timedelta(hours=1),
        )

        resolved = resolve_staff_session(token)

        self.assertIsNotNone(resolved)
        session.refresh_from_db()
        self.assertGreaterEqual(
            session.expires_at, timezone.now() + IDLE_TTL - timedelta(minutes=1)
        )
        self.assertLessEqual(session.expires_at, timezone.now() + IDLE_TTL + timedelta(minutes=1))
        self.assertEqual(resolved.expires_at, session.expires_at)
        self.assertGreaterEqual(session.last_seen_at, now)

    # ------------------------------------------------------------------
    # 3. 刚活动过但只剩 1 小时（老 8h 绝对过期会话）→ 升级成 3 天滑窗口
    # ------------------------------------------------------------------
    def test_short_remaining_lifetime_is_upgraded_even_when_just_seen(self):
        token, session = self._new_session()
        now = timezone.now()
        self._rewrite(session, last_seen_at=now, expires_at=now + timedelta(hours=1))

        resolved = resolve_staff_session(token)

        self.assertIsNotNone(resolved)
        session.refresh_from_db()
        self.assertGreaterEqual(
            session.expires_at, timezone.now() + IDLE_TTL - timedelta(minutes=1)
        )
        self.assertGreater(session.expires_at, now + timedelta(hours=1))

    def test_fresh_session_is_not_rewritten_on_every_request(self):
        token, session = self._new_session()
        original_expires_at = session.expires_at
        original_last_seen_at = session.last_seen_at

        self.assertIsNotNone(resolve_staff_session(token))

        session.refresh_from_db()
        self.assertEqual(session.expires_at, original_expires_at)
        self.assertEqual(session.last_seen_at, original_last_seen_at)

    # ------------------------------------------------------------------
    # 4. 闲置 2 天 23 小时 → 仍有效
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

        resolved = resolve_staff_session(token)

        self.assertIsNotNone(resolved)
        session.refresh_from_db()
        self.assertGreater(session.expires_at, timezone.now() + IDLE_TTL - THROTTLE)

    # ------------------------------------------------------------------
    # 5. 闲置 3 天 1 小时 → 失效且不复活
    # ------------------------------------------------------------------
    def test_idle_beyond_three_days_is_rejected_and_not_revived(self):
        token, session = self._new_session()
        now = timezone.now()
        idle_for = timedelta(days=3, hours=1)
        expired_at = now - idle_for + IDLE_TTL
        self._rewrite(session, last_seen_at=now - idle_for, expires_at=expired_at)

        self.assertIsNone(resolve_staff_session(token))

        session.refresh_from_db()
        self.assertEqual(session.expires_at, expired_at)
        self.assertIsNone(session.revoked_at)

    # ------------------------------------------------------------------
    # 6. 两个 setter 的 max_age 都是浏览器侧兜底值
    # ------------------------------------------------------------------
    def test_staff_cookie_max_age_uses_browser_fallback_lifetime(self):
        response = HttpResponse()

        set_staff_session_cookie(response, "dummy-token")

        cookie = response.cookies[settings.STAFF_SESSION_COOKIE_NAME]
        self.assertEqual(int(cookie["max-age"]), settings.SESSION_COOKIE_LIFETIME_SECONDS)
        self.assertEqual(int(cookie["max-age"]), 400 * 24 * 3600)
        self.assertTrue(cookie["httponly"])

    def test_admin_cookie_max_age_uses_browser_fallback_lifetime(self):
        response = HttpResponse()

        set_admin_session_cookie(response, "dummy-token")

        cookie = response.cookies[settings.STAFF_ADMIN_SESSION_COOKIE_NAME]
        self.assertEqual(int(cookie["max-age"]), settings.SESSION_COOKIE_LIFETIME_SECONDS)
        self.assertEqual(int(cookie["max-age"]), 400 * 24 * 3600)
        self.assertTrue(cookie["httponly"])

    @override_settings(SESSION_IDLE_TTL_SECONDS=3600)
    def test_idle_ttl_is_configurable(self):
        before = timezone.now()
        token, session = self._new_session()

        self.assertLessEqual(
            session.expires_at, before + timedelta(seconds=3600) + timedelta(minutes=1)
        )

        now = timezone.now()
        self._rewrite(
            session,
            last_seen_at=now - timedelta(minutes=10),
            expires_at=now + timedelta(minutes=5),
        )
        self.assertIsNotNone(resolve_staff_session(token))
        session.refresh_from_db()
        self.assertLessEqual(
            session.expires_at, timezone.now() + timedelta(seconds=3600) + timedelta(minutes=1)
        )
