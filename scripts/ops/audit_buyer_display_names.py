"""只读审计：买家用户名（``BuyerAccount.display_name``）一致性。

背景（批次 5，2026-12-03）：管理端【用户端管理】的用户名直接读
``BuyerAccount.display_name``，购物端改名接口 ``PATCH /api/v1/account/profile``
写的也是这一列，所以不存在「两份名字要同步」的问题。本脚本只做**只读统计**，
用于确认历史数据里是否存在需要回填的账号：

1. ``empty_display_name``：从未生成过用户名（老账号，登录后由 ``ensure_display_name``
   补生成；管理端列表会显示「无用户名」副行）。
2. ``identity_name_differs``：三方登录（Google/Facebook）注册时抓到的头像昵称
   ``BuyerIdentity.display_name`` 与账号展示名不同。这是**设计如此**——展示名走
   ``user+4位数字+4位小写字母`` 规则，用户改名后也只改账号列；identity 里的名字
   只是三方档案快照，不参与任何展示。

用法::

    python scripts/ops/audit_buyer_display_names.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _bootstrap() -> None:
    for parent in Path(__file__).resolve().parents:
        if (parent / "backend" / "manage.py").exists():
            sys.path.insert(0, str(parent / "backend"))
            break
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django

    django.setup()


def main() -> int:
    _bootstrap()

    from accounts_buyers.models import BuyerAccount, BuyerIdentity

    total = BuyerAccount.objects.count()
    empty = BuyerAccount.objects.filter(display_name="").count()
    identities = BuyerIdentity.objects.select_related("account").all()
    identity_differs = [
        {
            "buyer": str(identity.account.public_id),
            "provider": identity.provider,
            "identity_name": identity.display_name,
            "account_display_name": identity.account.display_name,
        }
        for identity in identities
        if (identity.display_name or "") != (identity.account.display_name or "")
    ]

    # 展示名与邮箱/手机号都不冲突地重叠不构成问题；这里只报「同一展示名被多个账号使用」
    # 供运营参考（用户名不唯一是既定口径，命中多条不是错误）。
    duplicates = {}
    for name in (
        BuyerAccount.objects.exclude(display_name="")
        .values_list("display_name", flat=True)
        .iterator()
    ):
        duplicates[name] = duplicates.get(name, 0) + 1

    report = {
        "total_buyers": total,
        "empty_display_name": empty,
        "identity_name_differs": {
            "count": len(identity_differs),
            "rows": identity_differs,
            "needs_backfill": False,
            "note": "identity 是三方向档快照，不参与展示；以 BuyerAccount.display_name 为准。",
        },
        "shared_display_names": sum(1 for count in duplicates.values() if count > 1),
        "needs_backfill": False,
        "note": (
            "改名接口写的就是 BuyerAccount.display_name，管理端列表/详情读同一列，"
            "没有快照或缓存需要回填。空用户名会在该账号下次登录时自动生成。"
        ),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
