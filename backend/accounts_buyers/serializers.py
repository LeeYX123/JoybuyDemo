from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from accounts_buyers.models import VerificationCode
from accounts_buyers.normalization import normalize_identifier, normalize_target


class VerificationCodeRequestSerializer(serializers.Serializer):
    channel = serializers.CharField(max_length=16)
    target = serializers.CharField(max_length=254)
    purpose = serializers.CharField(max_length=24, default="REGISTER")

    def validate(self, attrs):
        channel = attrs["channel"].strip().upper()
        purpose = attrs["purpose"].strip().upper()
        if channel not in VerificationCode.Channel.values:
            raise serializers.ValidationError({"channel": "Use email or phone."})
        # C-08（迭代文档07）：注销类流程里还多了 PASSWORD_RESET（忘记密码）。
        # 白名单之外一律拒绝，避免调用方用未知 purpose 写入验证码表。
        if purpose not in (
            VerificationCode.Purpose.REGISTER,
            VerificationCode.Purpose.PASSWORD_RESET,
        ):
            raise serializers.ValidationError({"purpose": "Unsupported verification purpose."})
        try:
            target = normalize_target(channel, attrs["target"])
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"target": exc.messages}) from exc
        attrs["channel"] = channel
        attrs["target"] = target
        attrs["purpose"] = purpose
        return attrs


class BuyerRegisterSerializer(VerificationCodeRequestSerializer):
    verification_code = serializers.RegexField(r"^\d{6}$")
    password = serializers.CharField(write_only=True, trim_whitespace=False, max_length=128)

    def validate_password(self, value):
        try:
            validate_password(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return value


class BuyerPasswordResetRequestSerializer(serializers.Serializer):
    """C-08 忘记密码第一步：只收邮箱（购物端账号即邮箱）。"""

    email = serializers.CharField(max_length=254)

    def validate_email(self, value):
        try:
            return normalize_target("EMAIL", value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc


class BuyerPasswordResetSerializer(BuyerPasswordResetRequestSerializer):
    """C-08 忘记密码第二步：邮箱 + 6 位验证码 + 新密码（两次）。

    新密码强度**不在这里校验**：C-08 口径（8–30、剔除全部空格、不限字符集、
    不得等于账号）统一由 ``accounts_buyers.password_policy.validate_new_password``
    负责，视图层拿到规范化后的明文再交给它，错误码与「设置/修改密码」完全一致。
    """

    code = serializers.RegexField(r"^\d{6}$")
    new_password = serializers.CharField(write_only=True, trim_whitespace=False, max_length=128)
    confirm_password = serializers.CharField(
        write_only=True, trim_whitespace=False, max_length=128, required=False
    )


class BuyerLoginSerializer(serializers.Serializer):
    identifier = serializers.CharField(max_length=254)
    password = serializers.CharField(write_only=True, trim_whitespace=False, max_length=128)

    def validate_identifier(self, value):
        try:
            field, normalized = normalize_identifier(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        self.context["identifier_field"] = field
        return normalized
