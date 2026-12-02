"""A-06（2026-12-02）：管理端三处「模块码」一致性检查。

同一份模块码要在三个地方出现，任何一处写错都会让守卫判权失败、把有权限的账号
弹到别的页面（用户实测：只授 `buyers.view` → 点「用户端管理」落到「商家管理」）：

1. 侧栏菜单：``admin-web/src/layouts/AdminLayout.vue`` 的 ``NAV`` 项 ``module``；
2. 路由元信息：``admin-web/src/router/index.js`` 的 ``meta.module``（守卫用）；
3. 后端模块目录：``backend/accounts_staff/modules.py`` 的权限根
   （``Module.view`` 去掉 ``.view``，例如 ``catalog.pool.view`` → ``catalog.pool``）。

本模块只做「解析 + 校验」，不引前端构建链（正则即可），可被 management
command 与单测共用。两处分层：

* :func:`collect_frontend_codes` —— 从两个前端文件解析出菜单项与路由模块码；
* :func:`validate_module_codes` —— 与 ``modules.py`` 对比，返回差异列表。

刻意保留的两类「白名单」，都带注释，避免把合理的结构判成错误：

* ``EXTRA_MODULE_CODES``：有独立权限码、但没有独立菜单项的页面分组
  （``catalog.products`` 商品目录/评价/内容管理、``cms.campaign`` 活动卡片/活动页）。
* ``HIDDEN_MODULE_CODES``：后端模块仍存在、菜单入口已下线或暂不开放
  （``cms.banners`` 首页轮播图已下线、``support`` 客服中心暂不开放、
  ``whitelist`` 未挂菜单）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

# 有权限码、但不需要独立菜单项的模块码（前端路由/菜单里出现属正常）。
EXTRA_MODULE_CODES = frozenset({"catalog.products", "cms.campaign"})

# 后端仍有模块、菜单入口下线/暂不开放的模块码（不出现在前端属正常）。
HIDDEN_MODULE_CODES = frozenset({"cms.banners", "support", "whitelist"})

_MENU_ITEM_RE = re.compile(
    r"\{\s*to:\s*'(?P<to>[^']+)'[^{}]*?module:\s*'(?P<module>[^']+)'",
    re.S,
)
_ROUTE_META_RE = re.compile(
    # body 不允许跨过下一条 ``path:``，否则 ``path: ''``（home）会把后面第一条带
    # module 的 meta 抢走，导致按路径对不上（首版就踩过这个坑）。
    r"path:\s*'(?P<path>[^']*)'(?P<body>(?:(?!path:).){0,400}?)meta:\s*\{[^}]*?module:\s*'(?P<module>[^']+)'",
    re.S,
)


@dataclass
class FrontendCodes:
    """前端解析结果：菜单项 ``(path, module)`` 与路由 ``path → module`` 映射。"""

    menu_items: list[tuple[str, str]] = field(default_factory=list)
    route_modules: dict[str, str] = field(default_factory=dict)

    @property
    def menu_modules(self) -> set[str]:
        return {module for _path, module in self.menu_items}

    @property
    def route_module_set(self) -> set[str]:
        return set(self.route_modules.values())


def _normalise_path(path: str) -> str:
    path = "/" + str(path or "").strip().strip("/")
    return path if path != "/" else "/"


def parse_menu_items(source: str) -> list[tuple[str, str]]:
    """``AdminLayout.vue`` → ``[('/merchants', 'merchants'), ...]``（按文件顺序）。"""

    return [
        (_normalise_path(match.group("to")), match.group("module"))
        for match in _MENU_ITEM_RE.finditer(source)
    ]


def parse_route_modules(source: str) -> dict[str, str]:
    """``router/index.js`` → ``{'/buyers': 'buyers', ...}``（同一路径多条取最后一条）。"""

    mapping: dict[str, str] = {}
    for match in _ROUTE_META_RE.finditer(source):
        mapping[_normalise_path(match.group("path"))] = match.group("module")
    return mapping


def collect_frontend_codes(admin_web: Path) -> FrontendCodes:
    layout = Path(admin_web) / "src" / "layouts" / "AdminLayout.vue"
    router = Path(admin_web) / "src" / "router" / "index.js"
    return FrontendCodes(
        menu_items=parse_menu_items(layout.read_text(encoding="utf-8")),
        route_modules=parse_route_modules(router.read_text(encoding="utf-8")),
    )


def backend_module_codes(modules) -> set[str]:
    """``modules.py`` 的权限根集合：``merchants.view`` → ``merchants``。"""

    return {module.view[: -len(".view")] for module in modules if module.view.endswith(".view")}


def validate_module_codes(frontend: FrontendCodes, modules) -> list[str]:
    """返回差异描述列表；空列表 = 三处一致。"""

    errors: list[str] = []
    backend_roots = backend_module_codes(modules)
    routes = frontend.route_modules

    # 1) 菜单项必须指向同模块码的路由（A-06 的直接防线：菜单 buyers vs 路由 staff.roles）。
    for path, module in frontend.menu_items:
        route_module = routes.get(path)
        if route_module is None:
            errors.append(f"菜单项 {path}（module={module}）找不到对应路由 meta.module")
        elif route_module != module:
            errors.append(
                f"菜单项 {path} 的 module={module} 与路由 meta.module={route_module} 不一致"
            )

    # 2) 菜单模块码必须能在路由里找到（避免菜单指向不存在的模块）。
    for module in sorted(frontend.menu_modules - frontend.route_module_set):
        errors.append(f"菜单模块码 {module} 没有出现在任何路由 meta.module 中")

    # 3) 路由模块码必须是后端已知模块（或白名单里的细分页面权限码）。
    for module in sorted(frontend.route_module_set - backend_roots - EXTRA_MODULE_CODES):
        errors.append(f"路由模块码 {module} 在 accounts_staff/modules.py 里没有对应模块")

    # 4) 后端模块必须有前端入口（菜单已下线的在 HIDDEN_MODULE_CODES 白名单里）。
    for module in sorted(backend_roots - frontend.route_module_set - HIDDEN_MODULE_CODES):
        errors.append(f"后端模块 {module} 在前端路由 meta.module 里没有对应项")

    return errors


def render_report(frontend: FrontendCodes, modules, errors: list[str]) -> str:
    """人类可读报告（命令输出 / 测试断言用）。"""

    backend_roots = backend_module_codes(modules)
    lines = [
        f"菜单项 {len(frontend.menu_items)} 个，模块码 {sorted(frontend.menu_modules)}",
        f"路由 meta.module {len(frontend.route_module_set)} 个：{sorted(frontend.route_module_set)}",
        f"后端模块 {len(backend_roots)} 个：{sorted(backend_roots)}",
        f"白名单：EXTRA={sorted(EXTRA_MODULE_CODES)} HIDDEN={sorted(HIDDEN_MODULE_CODES)}",
    ]
    if errors:
        lines.append(f"发现 {len(errors)} 处不一致：")
        lines.extend(f"  - {error}" for error in errors)
    else:
        lines.append("三处模块码一致（菜单 / 路由 meta.module / modules.py）。")
    return "\n".join(lines)
