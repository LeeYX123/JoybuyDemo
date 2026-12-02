"""A-06（2026-12-02）：管理端三处模块码一致性检查命令。

    python manage.py check_module_codes            # 检查仓库里的 admin-web
    python manage.py check_module_codes --admin-web ../admin-web

退出码：一致 0；不一致 1（并列出每一条差异）。
构建/CI 里可挂这条命令，同类错（菜单 module 与路由 meta.module 写岔）不会复发。
"""

from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from accounts_staff.module_codes import (
    collect_frontend_codes,
    render_report,
    validate_module_codes,
)
from accounts_staff.modules import MODULES


class Command(BaseCommand):
    help = "Check that sidebar menu, router meta.module and accounts_staff/modules.py agree."

    def add_arguments(self, parser):
        parser.add_argument(
            "--admin-web",
            default=None,
            help="admin-web 目录（默认取仓库根下的 admin-web）。",
        )

    def handle(self, *args, **options):
        admin_web = (
            Path(options["admin_web"])
            if options.get("admin_web")
            else Path(settings.REPOSITORY_ROOT) / "admin-web"
        )
        if not (admin_web / "src" / "router" / "index.js").exists():
            raise CommandError(f"找不到前端路由文件：{admin_web / 'src' / 'router' / 'index.js'}")

        frontend = collect_frontend_codes(admin_web)
        errors = validate_module_codes(frontend, MODULES)
        self.stdout.write(render_report(frontend, MODULES, errors))
        if errors:
            raise SystemExit(1)
