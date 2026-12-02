"""A-06（2026-12-02）：管理端模块码一致性检查的单测。

覆盖三件事：
1. 仓库现状一致：``manage.py check_module_codes`` 退出码 0；
2. 人为造不一致（菜单 buyers vs 路由 staff.roles，即用户实测的那条 bug）→ 退出码 1
   并指出不一致项；
3. ``modules.py`` 里 buyers 模块的权限码仍是 ``buyers.view`` / ``buyers.manage``。
"""

from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings
from django.core.management import call_command
from django.test import SimpleTestCase

from accounts_staff.module_codes import (
    collect_frontend_codes,
    parse_menu_items,
    parse_route_modules,
    validate_module_codes,
)
from accounts_staff.modules import MODULES, MODULE_BY_CODE

LAYOUT_TEMPLATE = """<script setup>
const NAV = [
  { group: '交易管理', items: [
      { to: '/merchants', label: '商家管理', icon: 'store', module: 'merchants' },
      { to: '/buyers', label: '用户端管理', icon: 'users', module: '{buyers_module}' },
  ] },
]
</script>
"""

ROUTER_TEMPLATE = """const LANDING_CANDIDATES = [
  {{ path: '/merchants', module: 'merchants' }},
]

const router = createRouter({{
  history: createWebHistory(),
  routes: [
    {{
      path: '/',
      component: () => import('@/layouts/AdminLayout.vue'),
      children: [
        {{
          path: '',
          name: 'home',
          redirect: () => '{{}}',
        }},
        {{
          path: 'merchants',
          name: 'merchants',
          component: () => import('@/views/MerchantsView.vue'),
          meta: {{ title: '商家管理', module: 'merchants' }},
        }},
        {{
          path: 'buyers',
          name: 'buyers',
          component: () => import('@/views/BuyersView.vue'),
          meta: {{ title: '用户端管理', module: '{buyers_module}' }},
        }},
      ],
    }},
  ],
}})
"""


class ModuleCodeParserTests(SimpleTestCase):
    def test_parse_menu_items_returns_path_and_module(self):
        items = parse_menu_items(LAYOUT_TEMPLATE.replace("{buyers_module}", "buyers"))
        self.assertEqual(items, [("/merchants", "merchants"), ("/buyers", "buyers")])

    def test_parse_route_modules_ignores_landing_candidates_and_home(self):
        routes = parse_route_modules(ROUTER_TEMPLATE.replace("{buyers_module}", "buyers"))
        # LANDING_CANDIDATES 只有 path+module、没有 meta，不应被当成路由；
        # 根路由 '/'（home）没有 meta.module，也不应抢走子路由的 meta。
        self.assertEqual(routes, {"/merchants": "merchants", "/buyers": "buyers"})


class RealRepositoryCheckTests(SimpleTestCase):
    """仓库现状：三处模块码一致（构建期可直接挂这条命令）。"""

    def test_repository_is_consistent(self):
        out = StringIO()
        call_command("check_module_codes", stdout=out)
        report = out.getvalue()
        self.assertIn("三处模块码一致", report)

    def test_real_frontend_files_are_parsed(self):
        frontend = collect_frontend_codes(Path(settings.REPOSITORY_ROOT) / "admin-web")
        self.assertIn(("/buyers", "buyers"), frontend.menu_items)
        self.assertEqual(frontend.route_modules["/buyers"], "buyers")
        self.assertTrue(validate_module_codes(frontend, MODULES) == [])

    def test_buyers_module_permission_codes(self):
        """A-06 根因：buyers 模块的权限码必须是 buyers.view / buyers.manage。"""

        module = MODULE_BY_CODE["buyers"]
        self.assertEqual(module.label, "用户端管理")
        self.assertEqual((module.view, module.manage), ("buyers.view", "buyers.manage"))


class InconsistentModuleCodeTests(SimpleTestCase):
    def _write_fixture(self, directory: Path, *, layout_module: str, route_module: str) -> Path:
        (directory / "src" / "layouts").mkdir(parents=True)
        (directory / "src" / "router").mkdir(parents=True)
        (directory / "src" / "layouts" / "AdminLayout.vue").write_text(
            LAYOUT_TEMPLATE.replace("{buyers_module}", layout_module), encoding="utf-8"
        )
        (directory / "src" / "router" / "index.js").write_text(
            ROUTER_TEMPLATE.replace("{buyers_module}", route_module), encoding="utf-8"
        )
        return directory

    def test_menu_and_route_mismatch_fails_with_details(self):
        with TemporaryDirectory() as tmp:
            admin_web = self._write_fixture(
                Path(tmp), layout_module="buyers", route_module="staff.roles"
            )
            out = StringIO()
            with self.assertRaises(SystemExit) as raised:
                call_command("check_module_codes", "--admin-web", str(admin_web), stdout=out)
            self.assertEqual(raised.exception.code, 1)
            report = out.getvalue()
            self.assertIn("菜单项 /buyers 的 module=buyers 与路由 meta.module=staff.roles 不一致", report)
            self.assertIn("发现", report)

    def test_consistent_fixture_passes(self):
        """最小夹具只含两个模块，按同一份 modules 子集校验（避免「后端模块缺菜单」误报）。"""

        subset = [MODULE_BY_CODE["merchants"], MODULE_BY_CODE["buyers"]]
        with TemporaryDirectory() as tmp:
            admin_web = self._write_fixture(
                Path(tmp), layout_module="buyers", route_module="buyers"
            )
            frontend = collect_frontend_codes(admin_web)
        self.assertEqual(validate_module_codes(frontend, subset), [])

    def test_unknown_route_module_is_reported(self):
        frontend = collect_frontend_codes(Path(settings.REPOSITORY_ROOT) / "admin-web")
        frontend.route_modules["/ghost"] = "ghost.module"
        errors = validate_module_codes(frontend, MODULES)
        self.assertTrue(any("ghost.module" in error for error in errors))
