# i18n 运维脚本（scripts/i18n/）

2026-12-01 引入，服务于商家端「渲染后 DOM 本地化」体系的补词与核验。
**这些脚本不参与运行时**，只用于补词、巡检与数据修补；产物写 `var/`（已 gitignore）。

## 1. `extract_missing.py` — 商家端漏词扫描

扫描 `merchant-web/src/folio/*.js` + `index.html` 的中文字面量，与 `locale-en.js` 词表比对。

```bash
cd backend && ../.venv/Scripts/python.exe ../scripts/i18n/extract_missing.py
```

输出到 `var/i18n_out/`：
- `missing_phrases.md`：分两段——「真正未翻译」与「PATTERNS 已覆盖」
- `missing_phrases.csv`：机读版，末列留空填译文
- `candidates.json` / `candidates_pattern_hit.json`：中间产物

**两个已修的解析坑（改脚本时别退回）**
1. 既有词表存在**一行写两个条目**（`'A': 'a',  商家工作台: 'B',`），逐行 `re.match` 只认第一个键 → 必须全文扫描。
2. 原文案常写成 `` `<b>处理过程</b>` ``，首版把含标签片段当噪声丢弃 → 漏 340 条。必须先按 `<[^>]*>` 切段取纯文本。

当前基线（2026-12-01）：candidates 910 / 词表覆盖 783 / PATTERNS 覆盖 27 / 真正未翻译 100（多为演示数据）。

## 2. `check_patterns.mjs` — 判定缺词是否已被正则覆盖

由 `extract_missing.py` 自动调用（需要 node 在 PATH）。也可单独用：

```bash
node scripts/i18n/check_patterns.mjs var/i18n_out/candidates.json
```

用真实 `translateZh()` 跑一遍，输出 `_pattern_hit.json`。**目的**：避免把 `第1周`、`近 累计 笔` 这类"变量片段的源文本"误报成缺译。

## 3. `fix_category_names.py` — 类目名"假翻译"修补

`local_category.name_zh/ko/de/fr/nl` 里有一批值**直接照抄 name_en**（非空值，既不回退也不进缺译统计）。脚本按白名单修正，幂等。

```bash
cd backend && ../.venv/Scripts/python.exe ../scripts/i18n/fix_category_names.py --dry-run  # 预演
cd backend && ../.venv/Scripts/python.exe ../scripts/i18n/fix_category_names.py            # 执行
```

规则：
- 只改「当前值 == 英文原文」的条目；已被人工改过的打印 `[keep]` 跳过。
- **同形词不改**（目标语言本来就同写法，硬改会造生造词）：
  `de: Smart Home / Laptops / Gaming`、`fr: Biscuits / Drones`、`nl: Drones / Water / Laptops / Gaming / Consoles`、`ko: DIY`。
- 4 条 `status=HIDDEN`（squash-cordial / cider / biscuits / vapes）改库但接口不下发，别当失败。

回滚：执行前先 `SELECT slug, name_zh, name_de, name_fr, name_nl FROM local_category WHERE slug IN (...)` 存快照。

## 4. 实机核验脚本（在 `var/merchant_i18n_20261201/`，未入库）

`verify_ui.mjs`（10 页巡检）、`verify_modal.mjs`（提现明细弹窗）、`probe_issues.mjs`（品类/详情/活动/钱包）、
`check_flash.mjs`（闪烁）、`check_placeholder.mjs`（属性）。

前置：签发商家会话并注入 cookie（见 `HANDOFF.md`「怎么进商家端」）：
```bash
cd backend && ../.venv/Scripts/python.exe manage.py shell -c "
from accounts_staff.services import create_staff_session
from accounts_staff.models import StaffAccount
s=StaffAccount.objects.get(email='123456@joybuy.com')
t,_=create_staff_session(staff=s, ip_address='127.0.0.1', user_agent='verify', totp_verified=True)
print('TOKEN='+t)"
TOKEN=<上一步输出> node var/merchant_i18n_20261201/verify_ui.mjs
```

**注意**：5174 未登录会跳 3000，**不要走登录表单**；也**不要在产线造提现记录**来验弹窗。
