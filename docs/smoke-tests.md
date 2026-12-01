# 三端部署后冒烟测试（SMK）

> 用途：**每次部署完成后必须执行的只读门禁**。它不是回归全量套件，只回答一个问题：这次部署有没有把三端的「入口 / 数据接口 / 关键页面」打坏。
> 背景事故：2026-11-30 产线 `/api/v1/categories` 返回 500（模型字段/迁移未入库），购物端顶部导航与分类页全空。`S03` 就是为这类事故设的守门用例。

## 1. 文件与命令

| 项 | 位置 |
| --- | --- |
| Playwright 配置 | 根目录 `playwright.smoke.config.js`（无 `webServer`，对已部署环境跑） |
| 用例 | `tests/smoke/storefront.smoke.spec.js`、`merchant.smoke.spec.js`、`admin.smoke.spec.js` |
| 公共工具 | `tests/smoke/helpers.js`（URL 注入、状态码/JSON 断言、console 错误收集、CSRF 登录） |
| 结果 | `var/smoke-results/`（失败截图）、`var/smoke-report/`（HTML 报告，`open: 'never'`） |

```bash
# 产线（默认域名，匿名只读用例）
npm run smoke

# 任意已部署环境（例如预发/回滚验证）
SMOKE_WWW_URL=https://www.joyfumi.com \
SMOKE_MERCHANT_URL=https://merchant.joyfumi.com \
SMOKE_ADMIN_URL=https://www.joyfumi.com/admin18vm6u4b83sf/ \
npm run smoke
```

配置固定：`workers: 1`、`retries: 0`（门禁必须确定性，失败不重试）、`timeout: 45s`、只跑 `chromium`、失败截图 `only-on-failure`。

### 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `SMOKE_WWW_URL` | `https://www.joyfumi.com` | 购物端源站 |
| `SMOKE_MERCHANT_URL` | `https://merchant.joyfumi.com` | 商家端源站（`/api/v1/*` 同源） |
| `SMOKE_ADMIN_URL` | `https://www.joyfumi.com/admin18vm6u4b83sf/` | 管理端入口，必须以 `/` 结尾 |
| `SMOKE_STAFF_EMAIL` / `SMOKE_STAFF_PASSWORD` | 空 | 可选；设置后启用 `M04`，否则 `test.skip`。**必须是「有买家身份 + 已 APPROVED 店铺申请」的账号**（走真实入口：买家登录 → `merchant-console-session`）；纯 staff 账号（如 `chiq@joybuy.test`，管理员直建、无 `BuyerAccount`）会让 M04 在 `POST /api/v1/auth/buyer/login` 返回 **401**。产线可用 `123456789@joybuy.com` / `123456789`。 |
| `SMOKE_ADMIN_EMAIL` / `SMOKE_ADMIN_PASSWORD` | 空 | 可选；设置后启用 `A05`，否则 `test.skip` |

- 未设置可选凭据的环境变量时，`M04`/`A05` 显示为 skipped，**不计为失败**。
- 凭据只用于登录后的只读 GET；`M04` 会创建一个会话，`A05` 会登录管理端，均不写业务数据。

### 本地 dev 运行

dev 三端口：购物端 `3000`、管理端 `5173`、商家端 `5174`、后端 `8000`（后端由两个 Vite 代理 `/api`）。

```bash
SMOKE_WWW_URL=http://127.0.0.1:3000 \
SMOKE_MERCHANT_URL=http://127.0.0.1:5174 \
SMOKE_ADMIN_URL=http://127.0.0.1:5173/ \
npx playwright test --config playwright.smoke.config.js
```

> **dev 管理端不要带 `/admin18vm6u4b83sf/` 前缀**：该前缀来自产线构建的 `vite --base`，dev server 没有 base；带前缀打开只会落到 SPA fallback 的 404 视图，`A01` 找不到密码框。产线默认值仍带前缀，不受影响。

### 退出码

| 退出码 | 含义 | 门禁动作 |
| --- | --- | --- |
| `0` | 全部 passed（skipped 允许） | 允许结束部署 |
| `1` | 至少一条 failed/flaky/超时 | **禁止结束部署**：回滚或修复后重跑 |
| 非 0（缺少浏览器等） | 环境/安装问题 | 先修执行环境，不能当作通过 |

失败明细看终端 `list` reporter；需要浏览器现场时打开 `var/smoke-report/index.html`，失败截图在 `var/smoke-results/`。

## 2. 用例目录

所有用例**只读**：只做 GET/登录，不下单、不改商家/商品/钱包/售后数据，不写任何业务记录。`S13` 并入每个购物端页面用例：页面加载后断言浏览器 `console.error` 与 `pageerror` 均为 0。

### 购物端 SMK-S（匿名可跑）

| ID | 优先级 | 前置 | 步骤 | 预期 | 对应风险点 |
| --- | --- | --- | --- | --- | --- |
| S01 | P0 | 购物端可访问 | GET `/`；检查标题、`.brand__logo`、`.category-nav__link` | 200；标题含 Joybuy/Joyfumi；logo 可见；顶部导航分类项 **≥ 5** | 今天 categories 500 时导航整行变空 |
| S02 | P0 | 同上 | GET `/api/v1/health` | 200 且 JSON 可解析，不得 5xx | 后端/数据库/迁移整体不可用 |
| S03 | **P0 守门** | 同上 | GET `/api/v1/categories` | 200；`categories.length ≥ 11`；children 合计 **≥ 140**；第一项 `name`、`slug` 非空 | **今天产线事故**：模型字段/迁移没入库导致 500 |
| S04 | P0 | 同上 | GET `/c/home-living` | 200；`h1` 含 `Home & Living`（或「家居」）；页面 `a[href^="/c/"]` **≥ 10** | 分类页依赖 category 树，树空则子类全丢 |
| S05 | P0 | 同上 | GET `/search?q=iPhone18` | 200；`.product-card` ≥ 1；首个 `.product-card__title-link` 含 `iPhone` | 搜索索引/商品数据不可用 |
| S06 | P1 | 同上 | GET `/search?q=zzzzqqq` | 200；出现 `No results` 或 `没有找到`；`.product-card` 数量 **= 0** | 空态被随机商品/错误回退覆盖 |
| S07 | P0 | 搜索 API 有数据 | 先 GET `/api/v1/search?q=iPhone18` 取 `items[0].spu_public_id`，再打开 `/p/<public_id>` | 200；`.detail__title` 可见；`.detail__price` 含 `$`；`.detail__add` 可见 | PDP 详情接口/Offer 数据缺失 |
| S08 | P0 | 同上 | GET `/pages/payment-and-invoice` | 页面文本不含 `24/7`；`.cs-page__aside` = 0；`.cs-page__chip-text` **恰好 1 个**「Returns & Refunds/退货与退款」 | 文档04 C11/C12 未随部署上线 |
| S09 | P0 | 同上 | GET `/pages/returns-and-refunds` | 文本不含 `24/7`；`.cs-page__aside` = 0；`.cs-page__browse` = 0；`.cs-page__chip-text` = 0 | 退货页 C11/C12（`fdf33be`）+ 文档05 C2-05 是否已部署 |
| S10 | P0 | 未登录 | GET `/account` | 最终 URL 含 `/auth/login`（302 或前端跳转均可） | 登录态/鉴权发布后失效或白屏 |
| S11 | P1 | 购物端可访问 | GET `/merchants` | 200；`a[href^="/merchants/"]` ≥ 1 | 商家公开页/数据接口不可用 |
| S12 | P1 | 同上 | GET `/images/logo.png`、`/favicon.svg` | 均 200；content-type 分别 `image/png`、`image/svg+xml` | 静态资源/构建产物丢失 |
| S13 | P0 | 每个页面用例 | 监听 `console`(error) 与 `pageerror` | 页面用例结束前错误数 = 0 | 前端构建残缺、hydration 崩溃、接口 5xx 被吞 |

### 商家端 SMK-M

| ID | 优先级 | 前置 | 步骤 | 预期 | 对应风险点 |
| --- | --- | --- | --- | --- | --- |
| M01 | P0 | 商家端可访问 | 用 HTTP 请求（非浏览器跳转）GET `<merchant>/` | 200；HTML；含 SPA 根节点 `id="app"`；标题含「商家端」 | 构建产物/入口 HTML 丢失 |
| M02 | P0 | 同上 | GET `/orders`、`/wallet`、`/activities` | 均 200 且返回 HTML 壳（SPA fallback），不得 404 | nginx try_files/部署目录配错 |
| M03 | P0 | 未登录 | GET `/api/v1/merchant/session` | 200（`authenticated:false`）或 401/403；JSON 可解析；**不得 5xx** | 三端会话隔离后商家会话接口 500 |
| M04 | P1（可选） | 设置 `SMOKE_STAFF_EMAIL/PASSWORD` | 走真实入口：`POST /api/v1/auth/buyer/login`（字段 `identifier`+`password`）→ `POST /api/v1/account/merchant-console-session` → GET `overview/listings/orders/wallet` | 四接口 200；JSON 含 `merchant`+`stats`、`items`、`items`、`balance`+`totals`；未设 env 时 skip | 商家端数据接口/会话 handoff 失效 |

### 管理端 SMK-A

| ID | 优先级 | 前置 | 步骤 | 预期 | 对应风险点 |
| --- | --- | --- | --- | --- | --- |
| A01 | P0 | 管理端可访问 | 浏览器打开 `<admin>` | 200；渲染出 `input[type=password]` | 管理端构建/路由 base 配错、登录页白屏 |
| A02 | P0 | 同上 | GET 管理端 index.html，取出所有 `<script src>`（产线为 `/admin18vm6u4b83sf/assets/*.js`），逐个 GET | 至少 1 个；每个 200 且 content-type 含 `javascript` | 打包资源 404/被 SPA fallback 成 HTML |
| A03 | P0 | 未登录 | GET `/api/v1/admin/products` | 401/403；**不得 5xx** | 鉴权中间件/权限码发布后 500 |
| A04 | P1 | 同上 | 从 index.html 取 `link[rel=icon]`（兜底 `<admin>favicon.svg`）并 GET | 200；content-type 含 `image/svg+xml` | 管理端资源前缀/base 配错 |
| A05 | P1（可选） | 设置 `SMOKE_ADMIN_EMAIL/PASSWORD` | GET `/api/v1/admin/auth/session` 取 CSRF → POST `/api/v1/admin/auth/login`（`email`+`password`）→ GET `/api/v1/admin/products?page=1` | 登录 200；商品池 200 且 `items` 为数组；未设 env 时 skip | 管理端登录/RBAC/商品池接口失效 |

> 说明（与任务原描述的差异，均为读代码后的实际口径）：
> 1. **不存在 `/api/v1/merchant/login`**。商家端没有登录页，入口是购物端「切换商家端」→ `POST /api/v1/account/merchant-console-session`（`backend/merchant_ops/views_shop_application.py`），因此 M04 用「买家登录 + console-session」这条真实链路；商家 StaffAccount 在开店审核通过时复用买家密码（`password=buyer.password`），所以 `SMOKE_STAFF_EMAIL/PASSWORD` 即商家负责人的买家账号密码。
> 2. 管理端会话端点是 `/api/v1/admin/auth/session`，未登录时返回 **200 + `authenticated:false`**，不能用于 A03 的「必须 401/403」；A03 改用受 `StaffRbacPermission` 保护的 `/api/v1/admin/products`。
> 3. **S09 的 chip 断言是 0 而不是 1**：文档04 C12 先把类目查询收到只剩「退货与退款」一项，文档05 C2-05（HEAD 已含）又把整块「类目查询」从退货页移除（`hideBrowseCategories: true`）。按 HEAD 部署后该页 `.cs-page__browse` 与 `.cs-page__chip-text` 都应为 0；支付页仍保留 1 个 chip。

## 3. 部署后门禁流程

```text
部署（后端迁移 + 三端构建/静态发布）
        │
        ▼
npm run smoke            # 对本次部署目标，默认产线三端
        │
   ┌────┴─────────────────────────┐
   │ 退出码 0（skipped 允许）       │ 退出码 1（任一 failed）
   ▼                              ▼
允许结束部署                  立即回滚到上一版本
（记录报告路径与通过时间）      或按失败用例修复后重新部署
                              → 再次 npm run smoke
                              → 全绿前不得结束
```

硬性规则：

1. **不得跳过**：任何一条 P0 失败（S01–S05、S07–S10、M01–M03、A01–A03）都视为部署失败，禁止「先上线再补」。
2. **不得重跑碰运气**：配置 `retries: 0`；同一提交重复跑仍失败即真失败。
3. **不得改用例迎合现状**：若怀疑是用例口径过时（例如产品明确改了文案/结构），先改需求/代码并同步更新本文件和 spec，再重新部署验证；不允许当场放宽断言。
4. **回滚优先**：部署窗口内没有时间定位时先回滚，事后再用 `var/smoke-report/` + 失败截图复盘。
5. **凭据用例**：`M04`/`A05` 在 CI 或部署机上通过 secret 注入 `SMOKE_*`；本地无凭据时它们 skip，**不能**因此宣称「三端已全部验证」——需在交接里注明跳过项。

## 4. 已知基线

- 2026-12-01 对产线跑默认配置：`S09` 预期失败（产线尚未部署退货页 C11/C12：仍有 `.cs-page__aside`、`24/7` 文案和 7 个 chip），其余匿名用例通过。部署 HEAD 后 `S09` 应转绿（aside=0、browse 块=0）。
- 每次跑完把「命令 + 通过/失败/跳过数 + 失败用例 ID」写进根 `HANDOFF.md`。
