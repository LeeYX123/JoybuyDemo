# 23 · 政策页链接治理巡检清单（文档05 C2-04 / C2-05）

- **日期**：2026-12-01
- **需求来源**：《功能需求迭代文档05.md》C2-04（政策页链接治理：跳不了的一律不可点）+ C2-05（退货与退款页多余模块删除）
- **范围（v1.15 扩范围后）**：`/help/*` 全部政策文章（支付类 5 篇 + 退货类 11 篇）+ 帮助清单页 + `/pages/*` 静态说明页 + 页脚政策链接
- **例外**：`mailto:` 邮箱链接不在治理范围内，保持可点

## 一、判定规则与实现方式

| 判定 | 触发条件 | 渲染结果 |
|------|----------|----------|
| 保持可点 | 目标是本地真实路由（`/help/<slug>`、`/pages/<slug>`，slug 命中 `helpPages` 或 `csArticles` 注册表） | `<a>`，同窗口跳转 |
| 保持可点（改写为本地页） | 目标是真站域名下**本地已有对应页**的路径（如 `https://www.joyfumi.com/help/privacy-policy`、`.../customer-service/Returns & Refunds`） | 改写成 `/help/<slug>` 后渲染 `<a>` |
| 保持可点（站外白名单） | 真实存在且与场景相关的外部站点（当前仅 cookie 政策里的 `allaboutcookies.org`） | `<a target="_blank" rel="noopener">` |
| mailto 例外 | `mailto:` 开头 | 保持 `<a>`（唤起邮件客户端） |
| **降级纯文本** | 无本地页 / 只能回站根 / 空 `href` / `#` / 错拼域名 / 无法确认的外链 | `<span>`：不可点击、无下划线、无手型光标、不可聚焦（`<span>` 天然不进 Tab 序列） |

实现方式：新增统一判定层 `storefront/content/help/policyLinks.js`（`resolvePolicyLink()` + `decorateBlocks()`），渲染层 `CsArticlePage.vue`、`HelpCenter.vue` 统一走该层，**不逐篇手改正文数据**（正文 `href` 原值保留，便于多语种回归与再审）。

## 二、汇总统计

| 项 | 数量 |
|----|------|
| 扫描页面 | **28 条路由**（`/help/*` 23 条：支付 5 + 退货 11 + 政策 5 + 清单页 2；`/pages/*` 5 条：about-us / contact-us / joyplus / payment-and-invoice / returns-and-refunds）+ **页脚 3 列 9 条链接**（`/pages/<slug>` 与 `/help/<slug>` 同源，不重复计数） |
| 扫描链接（含全部语种 en/zh/ja/ko/de/fr/nl） | **229 条** |
| 保持可点（本地路由，其中 15 条由真站网址改写） | 135 条 |
| 保持可点（站外白名单，新窗口 + noopener） | 6 条 |
| mailto 例外（保持可点） | 51 条 |
| **降级纯文本** | **37 条** |

## 三、逐页明细

> 每页表头含该页扫到的链接总数；「xN」= 该链接在全部语种文件中的出现次数（en/zh 逐条核对，ja/ko/de/fr/nl 同款）。

### 3.1 `/help/*` 支付类（5 篇）

| 页面 | 链接文案 | 当前目标 | 判定 | 处理 |
|------|----------|----------|------|------|
| `/help/payment-methods`（0 条） | — | — | 无链接 | 无需处理 |
| `/help/update-payment`（0 条） | — | — | 无链接 | 无需处理 |
| `/help/download-invoice`（0 条） | — | — | 无链接 | 无需处理 |
| `/help/apply-coupon`（0 条） | — | — | 无链接 | 无需处理 |
| `/help/payment-declined`（0 条） | — | — | 无链接 | 无需处理 |

### 3.2 `/help/*` 退货类（11 篇）

| 页面 | 链接文案 | 当前目标 | 判定 | 处理 |
|------|----------|----------|------|------|
| `/help/statutory-rights`（14 条） | Our Return Policy / 退货政策（x7） | `/help/our-return-policy` | 保持可点 | 不变（本地真实路由） |
| | Return Exceptions / 不符合无理由退货的场景（x7） | `/help/return-exceptions` | 保持可点 | 不变 |
| `/help/our-return-policy`（27 条） | Return Exceptions（x7） | `/help/return-exceptions` | 保持可点 | 不变 |
| | your statutory rights（x6） | `/help/statutory-rights` | 保持可点 | 不变 |
| | **Terms & Conditions / 条款与条件（x7）** | `https://www.joyfumi.com/help/giftcard-terms-conditions` | **降级纯文本** | 礼品卡段落改为 `<span>`，点击无反应、无下划线、无手型光标（C2-04 指明缺陷） |
| | How do I return an item for a refund?（x7） | `/help/return-request` | 保持可点 | 不变 |
| `/help/return-exceptions`（6 条） | Return Policy（x6） | `/help/our-return-policy` | 保持可点 | 不变 |
| `/help/wrong-return`（20 条） | Return Policy / Our return policy（x13） | `/help/our-return-policy` | 保持可点 | 不变 |
| | Return exceptions（x7） | `/help/return-exceptions` | 保持可点 | 不变 |
| `/help/refunds-overview`（0 条） | — | — | 无链接 | 无需处理 |
| `/help/return-request`（0 条） | — | — | 无链接 | 无需处理 |
| `/help/return-window`（14 条） | How do I return an item for a refund?（x7） | `/help/return-request` | 保持可点 | 不变 |
| | Refund Timing and Amount（x7） | `/help/refunds-overview` | 保持可点 | 不变 |
| `/help/return-method`（0 条） | — | — | 无链接 | 无需处理 |
| `/help/return-pickup-reschedule`（0 条） | — | — | 无链接 | 无需处理 |
| `/help/return-refund`（13 条） | Return Policy / 退货政策（x13） | `/help/our-return-policy` | 保持可点 | 不变 |
| `/help/submit-complaint`（0 条） | — | — | 无链接 | 无需处理 |

### 3.3 `/help/*` 政策页（5 篇，走 HelpCenter 版式）

| 页面 | 链接文案 | 当前目标 | 判定 | 处理 |
|------|----------|----------|------|------|
| `/help/privacy-policy`（44 条） | www.joyfumi.com（x2） | `https://www.joyfumi.com` | **降级纯文本** | 站根无信息量（点了回首页）→ `<span>` |
| | Joybuyfumi@gmail.com（x36） | `mailto:Joybuyfumi@gmail.com` | mailto 例外 | 保持 `<a>` |
| | Terms of Use / 使用条款（x2） | `/pages/terms-of-use` | 保持可点 | 不变（本地真实路由） |
| | Cookies Policy / Cookie Policy / Cookie 政策（x4） | `/pages/cookie-policy` | 保持可点 | 不变 |
| `/help/terms-conditions`（36 条） | （空文案段，x1） | `https://www.joyfumi.com/hc/en-us` | **降级纯文本** | 无本地页 → 空 `<span>`（原文案由紧随的 "clicking here" 段承载，已不可点） |
| | clicking here（x6） | `https://www.joyfumi.com/customer-service-centre` | **降级纯文本** | 本地无 customer-service-centre 页 → `<span>` |
| | www.joyfumi.com（x6） | `https://www.joyfumi.com` | **降级纯文本** | 站根 → `<span>` |
| | Joybuyfumi@gmail.com（x6） | `mailto:Joybuyfumi@gmail.com` | mailto 例外 | 保持 `<a>` |
| | （空文案段，x1） | `https://www.joyfumi.com/hc/en-us/articles/43253173737497-Joybuy-After-sales-Policy` | **降级纯文本** | 无本地页 → `<span>` |
| | After Sales Policy.（x6） | `https://www.joyfumi.com/customer-service/Returns%20&%20Refunds` | 保持可点（改写） | 改写为 `/help/returns-and-refunds` |
| | Privacy Policy / 《隐私政策》（x8） | `https://www.joyfumi.com/help/privacy-policy` | 保持可点（改写） | 改写为 `/help/privacy-policy` |
| | 《Cookies政策》（x1） | `https://www.joyfumi.com/help/cookie-policy` | 保持可点（改写） | 改写为 `/help/cookie-policy` |
| | 《Cookies政策》（x1） | `/pages/cookie-policy` | 保持可点 | 不变 |
| `/help/cookie-policy`（25 条） | www.joyfumi.com（x6） | `https://www.joyfumi.com/` | **降级纯文本** | 站根 → `<span>` |
| | www.joyfumi.com（x1） | `w.www.joyfumi.com` | **降级纯文本** | 错拼域名（无协议、非可解析 URL）→ `<span>` |
| | Privacy Policy（x6） | `/pages/privacy-policy` | 保持可点 | 不变 |
| | Term of Use（x6） | `/pages/terms-conditions` | 保持可点 | 不变 |
| | www.allaboutcookies.org（x6） | `https://allaboutcookies.org/` | 保持可点（站外白名单） | `target="_blank"` + `rel="noopener"` |
| `/help/terms-of-use`（28 条） | www.joyfumi.com（x7） | `https://www.joyfumi.com` | **降级纯文本** | 站根 → `<span>` |
| | Joybuyfumi@gmail.com（x7） | `mailto:Joybuyfumi@gmail.com` | mailto 例外 | 保持 `<a>` |
| | Privacy Policy / 隐私政策（x7） | `/pages/privacy-policy` | 保持可点 | 不变 |
| | Cookie Policy / Cookie 政策的约束（x7） | `/pages/cookie-policy` | 保持可点 | 不变 |
| `/help/accessibility-statement`（2 条） | Joybuyfumi@gmail.com（x2） | `mailto:Joybuyfumi@gmail.com` | mailto 例外 | 保持 `<a>` |

### 3.4 帮助清单页 / `/pages/*` 静态说明页

| 页面 | 链接文案 | 当前目标 | 判定 | 处理 |
|------|----------|----------|------|------|
| `/help/returns-and-refunds`（0 条正文链接） | 11 篇文章行 + 联系邮箱 | `/help/<slug>`、`mailto:` | 保持可点 | 文章详情页均 200；C2-05 删除「类目查询」区块（详见第四节） |
| `/pages/returns-and-refunds`（同源别名） | 同上 | 同上 | 保持可点 | 同上 |
| `/help/payment-and-invoice`（0 条正文链接） | 5 篇文章行 + 联系邮箱 | `/help/<slug>`、`mailto:` | 保持可点 | 不变（含「类目查询」chip → `/pages/returns-and-refunds`，真实可达） |
| `/pages/payment-and-invoice`（同源别名） | 同上 | 同上 | 保持可点 | 不变 |
| `/pages/about-us`（4 条） | Learn more（x3，三个 pillar 各一处） | `#about-floors`（`@click.prevent` 拦掉了跳转） | 保持可点 | 目标锚点 `id="about-floors"` 真实存在 → 去掉 `@click.prevent`，恢复锚点跳转 |
| | 首页 / home（x1） | `/` | 保持可点 | 不变 |
| `/pages/contact-us`（2 条） | 成为商家 CTA（x1） | `/account/apply-shop`（未登录 → `/auth/login?next=/account/apply-shop`） | 保持可点 | 不变（受控跳转，非死链） |
| | 返回首页（x1） | `/` | 保持可点 | 不变 |
| `/pages/joyplus`（10 条） | View all（x1） | `#`（`@click.prevent`） | **降级纯文本** | 改 `<span>`，去掉下划线/手型光标，样式降为正文色 |
| | Terms（x1） | `#`（`@click.prevent`） | **降级纯文本** | 同上 |
| | 8 个 JoyPlus 商品卡 | `/p/<uuid>` | 保持可点 | 不变（抽查 2 条均 200） |

### 3.5 页脚政策链接（`components/AppFooter.vue`，9 条）

| 链接文案 | 当前目标 | 判定 | 处理 |
|----------|----------|------|------|
| Contact us（x1） | `/pages/contact-us` | 保持可点 | 不变 |
| About us（x1） | `/pages/about-us` | 保持可点 | 不变 |
| Cookies Policy（x1） | `/pages/cookie-policy` | 保持可点 | 不变 |
| Privacy policy（x1） | `/pages/privacy-policy` | 保持可点 | 不变 |
| Terms of Sale（x1） | `/pages/terms-conditions` | 保持可点 | 不变 |
| Terms of Use（x1） | `/pages/terms-of-use` | 保持可点 | 不变 |
| Accessibility Statement（x1） | `/pages/accessibility-statement` | 保持可点 | 不变 |
| Payment and invoice（x1） | `/pages/payment-and-invoice` | 保持可点 | 不变 |
| Returns and refunds（x1） | `/pages/returns-and-refunds` | 保持可点 | 不变 |

> 页脚 9 条全部落到本地真实路由（逐个 curl 200），无死链、无站根兜底 → 页脚无需改动。

## 四、C2-05 退货与退款页多余模块删除

- **页面**：`/help/returns-and-refunds`（= 页脚 `Returns and refunds` 指向的 `/pages/returns-and-refunds`，同一套渲染）
- **删除的模块**：「类目查询 / Browse by categories」整块（标题 + chip 列表）。04 C12 把该区块收敛到只剩【退货与退款】一项后，它变成"唯一选项 = 当前页自身"的原地打转链接（点 chip 只是重新渲染本页），属于该页多余模块。
- **保留内容**：面包屑 + 标题卡 + 11 篇退货与退款相关文章行 + 联系邮箱；右侧【24/7 客服】在 04 C11/C12 已移除（`hideServiceAside`）。
- **实现**：数据开关 `hideBrowseCategories: true`（`content/help/returns-and-refunds.js`）+ 渲染层 `v-if="!hideBrowseCategories"`（`components/CustomerServicePage.vue`）。**支付与发票页不受影响**（仍渲染类目 chip）。
- **布局重排**：该区块原为 `margin-top: 17px` 的独立块，移除后标题卡 → 文章卡片 → 联系行自然顺排，无横向/纵向空洞（`cs-page__header--solo` 主栏独占整行）。页面无目录/锚点结构，故无锚点需同步。

## 五、验证记录

1. **ESLint**
   ```
   cd storefront && npx eslint content/help/policyLinks.js components/CsArticlePage.vue components/HelpCenter.vue \
     components/CustomerServicePage.vue content/help/returns-and-refunds.js pages/pages/joyplus.vue pages/pages/about-us.vue
   ```
   → 0 error / 0 warning。

2. **逐页可达性（SSR HTML 抽查，`curl -s --noproxy '*' http://localhost:3000<path>`）**

   | 检查项 | 方法 | 结果 |
   |--------|------|------|
   | 不再出现站根兜底链接 | 统计 `<main>` 内 `href` 含 `joyfumi.com` 的锚点 | `/help/our-return-policy`、`/help/terms-conditions`、`/help/cookie-policy`、`/help/terms-of-use` 均 **0**（en / zh / ja / ko 四语种各测一遍，均 0） |
   | 纯文本项不含 `<a href` | 定位【条款与条件】/【Terms & Conditions】段落 | `/help/our-return-policy`：`<span>条款与条件</span>`、`<span>Terms & Conditions</span>`（无 `<a>`） |
   | `mailto:` 仍是 `<a>` | 统计 `href="mailto:` | `/help/privacy-policy` 13 条、`/help/terms-conditions` 1 条、`/help/terms-of-use` 1 条、`/help/accessibility-statement` 1 条 |
   | 站外白名单外链 | 检查属性 | `/help/cookie-policy`：`<a href="https://allaboutcookies.org/" target="_blank" rel="noopener">` |
   | 改写后的本地互链可点 | 抽查目标 200 | `/help/terms-conditions` 实际输出锚点集合含 `/help/privacy-policy`、`/help/returns-and-refunds`；两条目标均 200 |
   | 无 `href="#"` | 统计 `<main>` 内 `href="#"` | `/pages/joyplus` 为 0（原 2 条已降级） |
   | 页脚不受影响 | 检查 `<footer>` | `/pages/cookie-policy` 等 5 页页脚 9 条 `/pages/*` 链接均 200 |

   访问过的页面（28 条路由）：`/help/` 23 页（5 支付 + 11 退货 + 5 政策 + 2 清单页）、`/pages/` 5 页（about-us、contact-us、joyplus、payment-and-invoice、returns-and-refunds）——除未登录 `/account/apply-shop` 按预期 302 到 `/auth/login` 外，全部 200。

3. **单元测试（定向，非全量 e2e）**
   ```
   cd storefront && npx vitest run tests/policy-links.test.js components/CustomerServicePage.test.js tests/help-pages.test.js
   ```
   → 3 files / 38 tests 全通过。新增 `tests/policy-links.test.js`（判定层 7 条用例：本地路由、mailto 例外、真站路径改写、礼品卡链接降级、白名单外链、`decorateBlocks` 纯文本化、全量正文链接无站根兜底）；
   `components/CustomerServicePage.test.js` 按 C2-05 更新为「退货页不渲染类目区块、支付页仍渲染」。

4. **未跑全量 e2e**（按任务纪律）。

## 六、未完成项 / 需拍板

1. **判定为"无法确认"而降级的 4 类外链**（如需放开请给具体 URL）：
   - `https://www.joyfumi.com/hc/en-us`、`/hc/en-us/articles/43253173737497-Joybuy-After-sales-Policy`（帮助中心门户，本地无对应页）
   - `https://www.joyfumi.com/customer-service-centre`（本地无此页）
   - `https://www.joyfumi.com/`、`https://www.joyfumi.com`（站根，无信息量）
   - `w.www.joyfumi.com`（错拼域名，无法解析）
2. **越出"只改清单"的 3 个文件（均为最小新增，需 team-lead 确认无并行冲突）**：
   - `components/CustomerServicePage.vue`：新增 `hideBrowseCategories` 开关 + `v-if`（3 行）。C2-05 的模块删除只能在该组件落到 `v-if`（数据侧无法删掉整块且不留空洞）；**纯新增、默认 false**，对支付与发票页零影响。若要回退，删这 2 处即可（数据开关留着也不生效）。
   - `components/CustomerServicePage.test.js`：原用例断言"退货页也有 1 个 chip"，与 C2-05 冲突 → 拆成"支付页仍渲染 / 退货页整块不渲染"两条。
   - `tests/policy-links.test.js`（新增）：判定层自检，防止后续把站根兜底链接加回来。
3. `mailto:` 链接的 `Joybuyfumi@gmail.com` 仍是占位邮箱（原批次口径），不在本次治理范围。
