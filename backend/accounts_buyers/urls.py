from django.urls import path

from accounts_buyers import views, views_chat_media, views_chat_unread

urlpatterns = [
    path(
        "api/v1/auth/buyer/verification-codes",
        views.VerificationCodeView.as_view(),
        name="buyer-verification-code",
    ),
    path("api/v1/auth/buyer/register", views.BuyerRegisterView.as_view(), name="buyer-register"),
    path(
        "api/v1/auth/buyer/register/email",
        views.BuyerEmailRegisterView.as_view(),
        name="buyer-register-email",
    ),
    path("api/v1/auth/buyer/login", views.BuyerLoginView.as_view(), name="buyer-login"),
    path("api/v1/auth/buyer/logout", views.BuyerLogoutView.as_view(), name="buyer-logout"),
    # 首次设置登录密码（迭代文档05 C2-01）：三方账号无需旧密码，登录态必需。
    path(
        "api/v1/auth/buyer/set-password",
        views.BuyerSetPasswordView.as_view(),
        name="buyer-set-password",
    ),
    # 别名：前端若按账户页命名调用同一接口（同一视图，行为完全一致）。
    path(
        "api/v1/account/set-password",
        views.BuyerSetPasswordView.as_view(),
        name="buyer-set-password-alias",
    ),
    # 修改密码（2026-11-28）：已登录 EMAIL 买家；撤销全部会话后重签当前会话。
    path(
        "api/v1/account/change-password",
        views.BuyerChangePasswordView.as_view(),
        name="buyer-change-password",
    ),
    # 编辑名称（迭代文档04 C05）：PATCH，只接受 display_name。
    path(
        "api/v1/account/profile",
        views.BuyerDisplayNameView.as_view(),
        name="buyer-profile",
    ),
    # 语言偏好落库（迭代文档07 C-02）：POST {locale}，未登录返回 200 不写库。
    path(
        "api/v1/account/locale",
        views.BuyerLocaleView.as_view(),
        name="buyer-locale",
    ),
    # 忘记密码（迭代文档07 C-08）：发码 + 用码重置，两步分开。
    path(
        "api/v1/auth/buyer/password/reset/request",
        views.BuyerPasswordResetRequestView.as_view(),
        name="buyer-password-reset-request",
    ),
    path(
        "api/v1/auth/buyer/password/reset",
        views.BuyerPasswordResetView.as_view(),
        name="buyer-password-reset",
    ),
    # 聊天图片上传（迭代文档05 X2-06 6.3 / C2-06 / C2-03）：登录买家与游客共用。
    path(
        "api/v1/account/chat/media",
        views_chat_media.BuyerChatMediaView.as_view(),
        name="buyer-chat-media",
    ),
    # 聊天未读聚合（2026-12-01 修复：右下角【客服】/【联系商家】红标）。只读、
    # 免 CSRF、游客可用；给前端 30–60s 轮询用，不碰已读状态。
    path(
        "api/v1/account/chat/unread",
        views_chat_unread.BuyerChatUnreadView.as_view(),
        name="buyer-chat-unread",
    ),
    path(
        "api/v1/auth/buyer/merchant-handoff",
        views.BuyerMerchantHandoffView.as_view(),
        name="buyer-merchant-handoff",
    ),
    path("api/v1/auth/buyer/session", views.BuyerSessionView.as_view(), name="buyer-session"),
    # 三方登录（docs/16）：providers 给前端渲染按钮，start/callback 是 OAuth 跳转链。
    path(
        "api/v1/auth/buyer/oauth/providers",
        views.OAuthProvidersView.as_view(),
        name="buyer-oauth-providers",
    ),
    # 登录页 email-first 第一步：只回答「这个邮箱/手机号是否已注册」（docs/17 §4）。
    path(
        "api/v1/auth/buyer/identifier/lookup",
        views.BuyerIdentifierLookupView.as_view(),
        name="buyer-identifier-lookup",
    ),
    path(
        "api/v1/auth/buyer/oauth/<str:provider>/start",
        views.OAuthStartView.as_view(),
        name="buyer-oauth-start",
    ),
    path(
        "api/v1/auth/buyer/oauth/<str:provider>/callback",
        views.OAuthCallbackView.as_view(),
        name="buyer-oauth-callback",
    ),
]
