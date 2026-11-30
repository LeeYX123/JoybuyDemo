"""买家密码强度校验：设置密码 / 修改密码 / 管理端重设共用一个口径（迭代文档05 C2-01）。

为什么要单独一个模块：C2-01 新增「设置登录密码」入口，要求强度规则与既有改密入口
**完全一致**（长度 / 复杂度 / 两次一致 / 不得与账号相同）。两边各写一套必然漂移，
所以校验只有这一份，错误码与文案也以这里为准。
"""

import re

PASSWORD_MIN_LENGTH = 8
MAX_PASSWORD_LENGTH = 64

_HAS_LETTER = re.compile(r"[A-Za-z]")
_HAS_DIGIT = re.compile(r"[0-9]")

# 前端已按这些码做文案，改动需同步前端（team-lead 2026-12-01 明确要求保留）。
CODE_REQUIRED = "PASSWORD_REQUIRED"
CODE_TOO_SHORT = "PASSWORD_TOO_SHORT"
CODE_TOO_LONG = "PASSWORD_TOO_LONG"
CODE_MISMATCH = "PASSWORD_MISMATCH"
CODE_WEAK = "PASSWORD_WEAK"
CODE_SAME_AS_ACCOUNT = "PASSWORD_SAME_AS_ACCOUNT"


class PasswordPolicyError(Exception):
    """密码不合规：带业务码与可直接展示的中文文案。"""

    def __init__(self, code: str, message: str, status_code: int = 400):
        self.code = code
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def _account_tokens(account) -> set[str]:
    """账号上「不能拿来当密码」的标识（邮箱、邮箱前缀、手机号、用户编号）。"""

    if account is None:
        return set()
    tokens = set()
    email = str(getattr(account, "email", "") or "").strip().lower()
    if email:
        tokens.add(email)
        local = email.split("@", 1)[0]
        if local:
            tokens.add(local)
    phone = str(getattr(account, "phone_e164", "") or "").strip()
    if phone:
        tokens.add(phone)
        tokens.add(phone.lstrip("+"))
    public_id = str(getattr(account, "public_id", "") or "").strip()
    if public_id:
        tokens.add(public_id.lower())
    return tokens


def validate_new_password(raw: str, *, confirm: str | None = None, account=None) -> str:
    """校验并返回新密码；不合规抛 :class:`PasswordPolicyError`。

    ``confirm=None`` 表示该入口没有「确认密码」字段（目前都用得到，留作扩展）。
    """

    password = str(raw or "")
    if not password.strip():
        raise PasswordPolicyError(CODE_REQUIRED, "请输入新密码。")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise PasswordPolicyError(CODE_TOO_SHORT, f"密码至少 {PASSWORD_MIN_LENGTH} 位。")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(CODE_TOO_LONG, f"密码不能超过 {MAX_PASSWORD_LENGTH} 位。")
    if confirm is not None and password != str(confirm or ""):
        raise PasswordPolicyError(CODE_MISMATCH, "两次输入的新密码不一致。")
    if not (_HAS_LETTER.search(password) and _HAS_DIGIT.search(password)):
        raise PasswordPolicyError(CODE_WEAK, "密码需同时包含字母和数字。")
    if password.strip().lower() in _account_tokens(account):
        raise PasswordPolicyError(CODE_SAME_AS_ACCOUNT, "新密码不能与登录邮箱或账号相同。")
    return password
