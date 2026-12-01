"""买家密码规则校验：设置密码 / 修改密码共用一个口径。

2026-12-02 需求 C-08（迭代文档07，覆盖迭代文档05 C2-01）**放宽**了购物端口径：

* 长度 8–30；
* **不限字符集**——纯数字、纯字母、纯特殊字符、混合都允许；
* 空格视为误触：提交前**剔除全部空格**（不只是首尾），不报错；
* 两次输入需一致；不得与登录邮箱/账号相同（沿用旧口径，属身份限制而非强度）。

DC-07 明确要求「**仅购物端**」放宽：管理端 / 商家端的密码校验不经过本模块
（``merchant_ops.views_buyers`` 用的是它自己的 8–64 常量），所以这里放宽
不影响它们。

错误码保持向前兼容：``PASSWORD_REQUIRED`` / ``PASSWORD_TOO_SHORT`` /
``PASSWORD_TOO_LONG`` / ``PASSWORD_MISMATCH`` / ``PASSWORD_SAME_AS_ACCOUNT``
前端已按这些码做文案。``PASSWORD_WEAK`` 自 C-08 起不再抛出（保留常量以免
前端引用报错）。
"""

import re

PASSWORD_MIN_LENGTH = 8
# C-08：购物端上限 30（原 64）。管理端重设密码有自己的一份 8–64，不受影响。
MAX_PASSWORD_LENGTH = 30

# 只用于「剔除误触空格」，不参与强度判断。
_WHITESPACE = re.compile(r"\s+")
# 兼容保留：C-08 起不再强制字母 + 数字组合。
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


def strip_password_spaces(raw: str) -> str:
    """剔除密码里的**全部**空白（半角/全角空格、制表、换行），C-08 规则 1。"""

    return _WHITESPACE.sub("", str(raw or ""))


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
    """校验并返回新密码（已剔除空格）；不合规抛 :class:`PasswordPolicyError`。

    ``confirm=None`` 表示该入口没有「确认密码」字段。返回值为剔除空格后的
    明文——调用方必须用**返回值**去 ``set_password``，而不是请求原文。
    """

    password = strip_password_spaces(raw)
    if not password:
        raise PasswordPolicyError(CODE_REQUIRED, "请输入新密码。")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise PasswordPolicyError(CODE_TOO_SHORT, f"密码至少 {PASSWORD_MIN_LENGTH} 位。")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(CODE_TOO_LONG, f"密码不能超过 {MAX_PASSWORD_LENGTH} 位。")
    if confirm is not None and password != strip_password_spaces(confirm):
        raise PasswordPolicyError(CODE_MISMATCH, "两次输入的新密码不一致。")
    if password.lower() in _account_tokens(account):
        raise PasswordPolicyError(CODE_SAME_AS_ACCOUNT, "新密码不能与登录邮箱或账号相同。")
    return password
