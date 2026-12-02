# 商家端聊天实时到达（WebSocket）—— S-09

> 决策来源：DC-03 已拍板「商家端聊天用 WebSocket，不用轮询」。
> 本文是**上线手册**：路径为什么长这样、Nginx 怎么改、进程怎么起、怎么回滚。
> 代码入口：`backend/merchant_ops/chat_events.py`（发布）、
> `backend/merchant_ops/consumers.py`（消费端）、`backend/config/asgi.py`（ASGI 入口）。

## 1. 一句话结论

HTTP 接口行为**一点没变**：消息照旧落库、照旧返回 201。落库成功后额外调一次
`merchant_ops.chat_events.publish_message(shop, thread=..., thread_id=..., thread_public_id=..., payload=...)`，
把消息塞进 channel layer 的店铺分组 `merchant_chat_<merchant.pk>`；已连上的商家端
浏览器收到 `{"type":"message",...}` 后直接渲染，不再等 5–10s 轮询。

开关 `CHAT_WS_ENABLED` **默认 False**：
- 关闭时消费端 `close(4403)`、`publish_message` 直接 return（连 channel layer 都不 import），
  现有 HTTP / WSGI 行为逐字节不变；
- 打开前必须先做第 5 节的 Nginx 改动，否则浏览器连不上（Nginx 会把 Upgrade 当普通
  HTTP 转给 gunicorn，拿到 400/502，前端连 4403 都收不到，比轮询更难排查）。

## 2. 路径：为什么是 `/api/v1/ws/merchant/chat` 而不是 `/ws/merchant/chat`

商家端的员工会话 cookie 叫 `joybuy_staff_session`，它的 **path 是 `/api/v1/`**
（`settings.STAFF_SESSION_COOKIE_PATH`）。浏览器只对「path 前缀匹配」的请求带 cookie：

| 方案 | 结果 |
| --- | --- |
| `/ws/merchant/chat` | 握手请求**不带 cookie** → 只能把会话 token 塞进 query 串 |
| `/api/v1/ws/merchant/chat` ✅ | 握手自动带 cookie，鉴权只认 Cookie |

query 串会进 Nginx access log、浏览器历史、Referer，等于把长期令牌明文落盘，
需求明确禁止。**所以 WS 路径跟着 cookie path 走**，这是硬约束：
改路径就必须同步改 `STAFF_SESSION_COOKIE_PATH`，否则线上全部 4401。

## 3. 协议（字段名和前端已实现的版本逐字一致，改动必须两端同步）

服务端 → 客户端：

```json
{"type": "hello", "shop_id": "<merchant.public_id>", "last_seq": 123}
{"type": "message", "thread": "merchant", "thread_id": 17,
 "thread_public_id": "<MerchantChatThread.public_id>",
 "message": {"id": 123, "seq": 123, "sender_kind": "buyer", "body": "...",
             "image_url": "", "image_urls": [], "created_at": "...", "read_at": null}}
{"type": "removed", "event": "conversation:removed", "thread": "merchant",
 "thread_id": 17, "thread_public_id": "<MerchantChatThread.public_id>", "payload": {}}
{"type": "removed", "event": "message:removed", "thread": "merchant",
 "thread_id": 17, "thread_public_id": "<MerchantChatThread.public_id>",
 "payload": {"message_id": "456", "image_index": 1}}
{"type": "pong", "t": 1795425803438}
{"type": "error", "code": "BAD_PAYLOAD", "message": "..."}
```

客户端 → 服务端：

```json
{"type": "ping"}
{"type": "subscribe", "thread": "merchant"}
```

约定：

- `thread` 只有两个值：`merchant` = 买家 ↔ 商家（`MerchantChatThread`），
  `support` = 商家 ↔ 平台客服（`SupportConversation`）。
- `message` 与对应 REST 接口的结构一致（`seq` 是额外字段，= 消息自增主键）。
- **匹配会话请优先用 `thread_public_id`**（UUID 字符串）：它就是 REST 列表里那条会话的
  `id`（`/merchant/chats` 的 `thread.public_id`、`/merchant/conversations` 的
  `conversation.public_id`），前端直接 `c.id === thread_public_id` 即可命中。
- `thread_id` 是**会话主键（int）**，不是 REST 里的 `thread.id`（UUID）。它只在前端
  拿不到 UUID 时兜底 / 用于调试 —— 2026-12-02 集成发现：只按 `thread_id` 比对会
  **永远匹配不上**，实时插入会静默退化成每推一条就 REST 全量补拉，所以新代码请用
  `thread_public_id`。
- `removed` 事件（迭代07 S-32 / S-33）：Crisp 侧删除对话 / 删除单条消息后的推送。
  - `event=conversation:removed`：整段对话已**物理删除**，前端按会话 id 移除列表项，
    若正打开该会话则提示「该会话已结束」并退回列表（详情接口会返回 404）；
  - `event=message:removed`：删掉一条消息 → 按 `payload.message_id` 移除气泡；
    若带 `payload.image_index` 则表示**只删了该消息第 i 张图**（消息还在），
    只刷新图片区、不要删气泡；
  - 事件只是「尽快变化」的提示，**以 REST 差集为准**（WS 可能丢事件）。
- `seq` 单调递增，前端按 `(thread, seq)` **去重 + 排序**；`hello.last_seq` 只是
  「服务端已产生过消息」的粗略水位（跨表不可比），不能拿它做全量去重。
- 心跳：客户端每 25–30s 发 `{"type":"ping"}`，服务端只回 `pong`（**不主动 ping**，
  省心跳）。空闲连接由 Nginx `proxy_read_timeout` 兜底断开，前端断线重连。
- `subscribe` 可选：切 tab 时收敛推送范围（只收该线程的消息），**不重建连接**；
  不订阅 = 两条线程都推。

关闭码：

| code | 含义 | 前端动作 |
| --- | --- | --- |
| `4401` | 未登录 / 会话过期 / 账号没有店铺 | 提示「请重新登录」，不自动重试 |
| `4403` | 服务端未启用 WS，或该店铺无权限 | **退回 10s 轮询** |

## 4. 服务端实现（改了哪些文件）

| 文件 | 作用 |
| --- | --- |
| `backend/config/settings.py` | `CHAT_WS_ENABLED` / `CHAT_WS_PATH` / `CHAT_WS_LAYER_BACKEND` / `CHAT_WS_REDIS_URL`；按需把 `daphne`（必须排在 `django.contrib.staticfiles` **之前**）与 `channels` 加进 `INSTALLED_APPS`；`CHANNEL_LAYERS` |
| `backend/config/asgi.py` | `ProtocolTypeRouter`：`http` = 原 Django ASGI app，`websocket` = `URLRouter(websocket_urlpatterns)`；没装 channels 时退回纯 HTTP |
| `backend/merchant_ops/consumers.py` | `MerchantChatConsumer`：cookie → `resolve_staff_session` → 店铺 → 组 `merchant_chat_<pk>` |
| `backend/merchant_ops/routing.py` | `path("api/v1/ws/merchant/chat", ...)`（`URLRouter` 会去掉前导 `/`，别写成 `/api/...`） |
| `backend/merchant_ops/chat_events.py` | `publish_message()`：唯一发布出口，异常全吞 + 记日志 |
| `views_merchant_chat.py` / `views_support.py` / `crisp_inbound.py` | 落库成功之后各调一次 `publish_message` |

推送触发点（都在**消息落库之后**，且 `try/except` 隔离）：

1. 买家 → 商家：`BuyerMerchantChatMessagesView.post`
2. 平台客服 → 商家：`AdminSupportConversationDetailView.post`（action=reply）
3. Crisp 客服回复镜像：`crisp_inbound._store_platform_reply`（`merchant:` 线程）
4. Crisp 客服回复镜像：`crisp_inbound._store_merchant_chat_reply`（`bm:` 线程）

**多副本必须接 Redis**：channel layer 就是跨进程消息总线。`CHAT_WS_LAYER_BACKEND=memory`
（dev/test 默认）只在**单进程**内有效 —— 扩到多进程/多机时，A 实例 publish 的消息
B 实例上的连接永远收不到，而且**不报错**。扩建前必须先切 `redis`。

## 5. 上线前置清单（**代码合了不等于能用**）

### 5.1 Nginx（必做）

`/api/v1/ws/` 必须比 `/api/` 更精确（Nginx 前缀 location 走「最长匹配」，
`location /api/v1/ws/` 天然优先于 `location /api/`，不会被它吞掉；**不要**用
`location ~ ^/api` 这种正则 location —— 正则优先于前缀，会把 WS 也一起接走）：

```nginx
# WebSocket：商家端聊天（必须放在 /api/ 之外单独一段，且不能写成正则 location）
location /api/v1/ws/ {
    proxy_pass http://127.0.0.1:8001;          # daphne/uvicorn 的端口
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 3600s;                   # 空闲连接兜底：1h
    proxy_send_timeout 3600s;
    proxy_buffering off;
}

# 其余 API 保持原样（gunicorn :8000）
location /api/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    # 注意：这里**不要**写 proxy_set_header Connection "";  —— 它是给
    # keepalive upstream 用的，一旦被 WS 段继承/覆盖会直接 400
    # "Connection header must be upgrade"。
}
```

顺序要点：`location /api/v1/ws/` 必须写在 `location /api/` **之前或之后都行**
（前缀匹配与书写顺序无关，只与长度有关），但两段都不能被任何 `location ~`
正则命中；`proxy_set_header Connection` 只在 WS 段里设成 `"upgrade"`。

### 5.2 进程拓扑（二选一）

**拓扑 A（推荐，回滚最快）：HTTP 仍走 gunicorn，WS 单独一个 ASGI 进程**

```bash
# HTTP：完全不变
gunicorn config.wsgi:application -b 127.0.0.1:8000 -w 4 -k gthread --threads 4

# WS：只接 /api/v1/ws/，Nginx 反代到 8001
CHAT_WS_ENABLED=1 CHAT_WS_LAYER_BACKEND=redis \
  daphne -b 127.0.0.1 -p 8001 config.asgi:application
# 或： uvicorn config.asgi:application --host 127.0.0.1 --port 8001 --workers 1
```

**拓扑 B（单进程 ASGI 同时接 HTTP + WS）**：`daphne -b 127.0.0.1 -p 8000 config.asgi:application`，
Nginx 一个 upstream 全接管。只有确认 Nginx 已按 5.1 改好、且 `CHANNEL_LAYERS` 已接
Redis 才切；否则 HTTP 静态化/超时行为都会跟着变，回滚成本高，**不推荐首发**。

> dev 环境：`CHAT_WS_ENABLED=1` 时 `INSTALLED_APPS` 会自动挂 `daphne`，`manage.py runserver`
> 直接支持 WebSocket；默认 False 时 runserver 仍是原来的 WSGI 行为。

### 5.3 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `CHAT_WS_ENABLED` | `0` | 总开关；0 = 消费端 4403 + 完全不推送 |
| `CHAT_WS_LAYER_BACKEND` | dev/test `memory`，其它 `redis` | 生产多副本**必须** `redis` |
| `CHAT_WS_REDIS_URL` | 取 `REDIS_URL`（缺省 `redis://127.0.0.1:63790/0`） | channel layer 专用可单独指到另一实例 |

## 6. 容量与连接数

- 商家端**每个在线商家 = 1 条连接**（一个浏览器标签一条；同一店铺多标签会各占一条）。
- 规划公式：`所需连接数 ≈ 峰值在线商家数 × 1 × 2`（留 2 倍余量给多标签、重连抖动）。
- 单进程上限经验值：daphne/uvicorn **单 worker 稳定 3k–5k 长连接**（每连接约占
  几十 KB 内存）；`worker 数 × 单 worker 连接上限 = 集群总容量`。
- 超过单进程上限就加 daphne 进程 + Nginx `upstream` 轮询（多个 8001/8002...），
  **前提是 `CHAT_WS_LAYER_BACKEND=redis`**，否则跨进程会丢消息。
- 反向压力：`capacity=1500`（每 channel 积压上限）、`expiry=10s`（Redis 里无人消费
  的消息 10s 后丢弃）已在 `settings.CHANNEL_LAYERS` 里设好，防止 Redis 被积压撑爆。

## 7. 回滚（一步）

```bash
# 1) 后端关开关并重启（拓扑 A 下可直接停掉 8001 的 daphne）
CHAT_WS_ENABLED=0
# 2) Nginx 的 /api/v1/ws/ 段可以保留（会 502），也可以一并删掉
```

关掉后：`publish_message` 立即 return（零开销）、消费端连上即 4403，前端按协议降级
成 10s 轮询，聊天功能**不回退**，只是延迟从实时变成最多 10s。数据库与 REST 完全不受影响，
不需要改表、不需要回滚迁移（本功能**没有迁移**）。

## 8. 验证

```bash
cd backend
DJANGO_DATABASE_ENGINE=sqlite DJANGO_CACHE_BACKEND=locmem \
  ../.venv/Scripts/python.exe manage.py test merchant_ops.tests.test_chat_ws --noinput
DJANGO_DATABASE_ENGINE=sqlite DJANGO_CACHE_BACKEND=locmem \
  ../.venv/Scripts/python.exe manage.py check          # 0 issue（CHAT_WS_ENABLED=1 时也要跑一遍）
```

用例覆盖：未登录 4401、开关关闭 4403、`hello` 带 `shop_id`/`last_seq`、`group_send`
→ `message`、`ping` → `pong`、`subscribe` 收敛范围、跨店隔离、`publish_message` 的
组名/事件结构/`seq` 补全、**推送炸了 HTTP 仍 201**。

真机联调（dev）：

```bash
CHAT_WS_ENABLED=1 CHAT_WS_LAYER_BACKEND=memory \
  ../.venv/Scripts/python.exe manage.py runserver 127.0.0.1:8002
# 浏览器控制台（同源带 cookie）：
# new WebSocket("ws://127.0.0.1:8002/api/v1/ws/merchant/chat")
```

## 9. 已知边界（别踩）

1. **没有迁移**：纯基建 + 发布逻辑，不回滚任何数据。
2. `hello.last_seq` 是跨表粗水位（`merchant` 与 `support` 两张消息表的自增 id 不可比），
   前端去重一律按 `(thread, seq)`。
3. 未知 WS 路径会被 `URLRouter` 抛 `ValueError`（channels 的既有行为），Nginx 只反代
   `/api/v1/ws/` 这一段即可，不要整站都转给 ASGI 进程。
4. 会话过期不会**主动**踢连接：连接建立时的鉴权有效即可，后续过期靠客户端收到 401 后
   自行关闭 / Nginx 超时；如需强制下线，重启 daphne 或加心跳校验。
5. WS 进程与 HTTP 进程是两套进程，**商家在线状态**（`touch_merchant_online`）仍由 HTTP
   请求维护，WS 连接本身不计入在线。
