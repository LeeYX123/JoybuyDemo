# 生产部署注意事项（截至 2026-12-01，含迭代05 + 三轮实测修复 + 滑动会话）

> 本文档汇总**自上次部署以来**所有需要部署人员知道的变化。读完再动手；每个环节都引用了具体文档或命令。
> 相关阅读：`docs/21-activity-pages-deploy.md`（五样缺一不可的总纲）、`docs/BACKUP_AND_ROLLBACK.md`、`docs/smoke-tests.md`、根目录 `HANDOFF.md`。

## 0. 一句话总纲

**备份 → 迁移 → 后端 env/重启 → 三端构建发布 → `npm run smoke`（全绿才算部署完成）→ 手工清单抽查。**
本轮**没有**破坏性接口变更（全部向后兼容），但有**多处行为变化**（见 §3），冒烟之外必须按 §5 手工抽一遍。

## 1. 代码范围

- 本地 `main` 现领先远端 17 个提交，主题依次为：
  1. 迭代05 全量 52 条（购物端/管理端/商家端/后端，见 HANDOFF「迭代需求文档05 全量落地」）；
  2. 修复批 1（游客客服、聊天图片统一 10MB、Crisp 投递、子单号、`?merchant=` 等）；
  3. 修复批 2（三态 status 优先、节点时间时区、结算 `cart_item_ids`、Crisp dev 投递、商家端 9 条）；
  4. 滑动空闲过期（登录态 3 天闲置失效）；
  5. 商品池规格级价格 + 拆行 + 恢复保价；购物端未读红标。
- **部署前必须 `git pull` 到这批提交**，不要只挑部分——商品池/结算/商家端改动是交叉依赖的。

## 2. 后端 env 与配置（新增/变更）

| 变量 | 默认 | 说明 |
|---|---|---|
| `SESSION_IDLE_TTL_SECONDS` | `259200`（3 天） | 登录滑动空闲过期；**生产请勿设小于 1 小时** |
| `SESSION_COOKIE_LIFETIME_SECONDS` | `34560000`（400 天） | 浏览器侧兜底；真正的过期判定在 DB |
| `CRISP_MEDIA_PUBLIC_BASE_URL` | 生产默认 `https://www.joyfumi.com` | Crisp 文件消息的图片域名，**必须公网可达**（缩略图由 Crisp 服务端抓图生成） |
| `CRISP_MEDIA_ALLOW_LOCAL` | 生产默认 `false` | **生产必须保持 false**；true 会把 `127.0.0.1` 图片地址发进 Crisp（缩略图永远打不开） |
| `BUYER_SESSION_MAX_AGE_SECONDS` / `STAFF_SESSION_MAX_AGE_SECONDS` | 已废弃 | 保留兼容；**改它不再影响会话过期**，别再当开关用 |

- 已有图片上限统一 10MB（含聊天/活动/商品），游客上传限流 20 张/50MB 每小时 + 同 IP 60 张/小时（`CHAT_UPLOAD_LIMITED`）。
- `manage.py makemigrations --check` 应无变化；本轮**无新迁移**，但**上一次部署以来累积的迁移要全部 apply**：
  `media/0005 → merchants/0013 → merchant_ops/0013/0014/0015 → notifications/0004`（依赖顺序按文件头，直接 `manage.py migrate` 即可）。

## 3. 行为变化（要写进发布说明 / 客服话术）

1. **登录态**：改为滑动空闲过期——在用就一直登录，**闲置 3 天**才需重新登录（无绝对上限）；数据库中现存会话首次被访问会自动升级成 3 天滑窗，无需用户重登。
2. **订单三态**：一律 `status` 优先（`SHIPPED` 即已发货，哪怕 progress=0「待出库」）；买家端/商家端/管理端同源（`orders/states.py`）。
3. **订单节点时间**：文案改为「当前节点时间不能早于上一阶段节点的时间（发货时间 …）」；`NODE_IN_FUTURE` 只在真未来触发；naive 时间按客户端时区（`X-Client-Timezone`）解释。
4. **结算**：`POST /checkout/quote` 与 `POST /orders` 新增可选 `cart_item_ids`——**不传 = 整车（旧语义）**；下单后只移除已结算条目。
5. **资金流水 note** 改为白话（不再含内部 ID）；管理端资金审核状态有语义色。
6. **商品池**：一 SKU 一行；`sku_price` / `sku_cost` 为规格级价格（旧 `price/cost` 仍是 SPU 建议价，其它消费方不受影响）；**下架→恢复不再把规格价抹回 SPU 价**（这是数据安全修复）。
7. **商家端**：订单列表 `items_quantity_total` / `items_count` / `items` 为新契约字段；金额符号全部 `$`；资金明细状态列不再显示内部备注。

## 4. 前端构建（三端全部重建）

```bash
# 购物端
cd storefront && npm run build        # Nuxt
# 管理端（注意 base，Nginx 按 /admin18vm6u4b83sf/ 挂载）
cd admin-web && npx vite build --base=/admin18vm6u4b83sf/
# 商家端
cd merchant-web && npx vite build
```

- 管理端 `dist/` 对应 Nginx 的 `/admin18vm6u4b83sf/`；**不要**改 base。
- `/media/` 生产由 Nginx/后端直供（dev 的 Nuxt 代理只用于本地）。
- 构建产物里 `dist/images` 可能因沙箱 safe-delete 删不掉——**生产构建不受此影响**，那是本地 WorkBuddy 沙箱的限制。

## 5. 冒烟 + 手工清单（硬性）

1. `npm run smoke`（默认产线；全绿才算部署完成）。有账号就带 `SMOKE_ADMIN_EMAIL/PASSWORD`、`SMOKE_STAFF_EMAIL/PASSWORD` 跑深度用例；没凭据要在 HANDOFF 写明跳过。
2. 手工抽查（每条 1 分钟以内）：
   - 登录 → 看库 `expires_at ≈ now+3天`；连续操作不会掉线；
   - 游客打开客服 → 发图 → Crisp 收到 **file 消息且缩略图能显示**（生产域名可达即可）；
   - 购物车勾选 2/4 结算 → 付款后角标变 2、未勾选留在购物车；
   - 管理端推节点到「到达网点」→ 商家端详情 45s 内同步显示；
   - 商品池搜任一多规格商品 → 一规格一行、价格分规格；
   - 管理端整品下架 → 恢复 → 规格价**不变**；
   - 商家端切英文 → 页面一次性变英文（无混排中间态）。

## 6. 回滚

- 按 `docs/BACKUP_AND_ROLLBACK.md`；本轮无迁移，回滚只需回退代码 + 重建三端。
- 注意：回退到旧代码后，`expires_at` 是 3 天滑窗而旧代码按 `MAX_AGE` 校验（两者都用 `expires_at__gt=now` 比较，**不会互相破坏**）。

## 7. 已知限制 / 遗留

1. `test_joybuy`（MySQL 测试库）残留 + sqlite 下 `JSON_LENGTH` 不可用 → **只影响测试环境**，与生产无关。
2. `buyer_session` / `staff_session` 过期行**只增不删**（无 cron），建议部署后加定期清理（删 `expires_at < now() - 30 DAY`）。
3. Crisp dev 环境图片只能「点开看」是平台限制（缩略图由 Crisp 服务端抓图），生产正常。
4. `Spu.retail_price` 是爬虫「商品页原价」单值，仅作兜底/起售价——**不要**把它当规格售价或批量回填数据。
