"""文档 04 M10：商品池「未分类」筛选与默认排序。

口径（文档第二节，唯一）：**未分类 = SPU 主类目为空**，这里的「主类目」就是
商品池「品类」列用的 ``Spu.local_category``（平台类目树节点），与商家端
固定品类 ``merchant_category``、爬取类目 ``product_category`` 无关。

覆盖三条验收：
1. 默认排序：有类目的行在前（时间倒序），未分类整体排在最后，未分类内部
   同样时间倒序；分页边界一致（未分类只出现在尾部页面）。
2. ``category=__uncategorized__`` 只返回主类目为空的商品，条数与查库一致。
3. 该排序在其它筛选（状态 tab / 未分类筛选本身）下同样成立。

这些断言都走真实接口（``GET /api/v1/admin/products``），确保排序发生在 SQL
层而不是前端当前页。
"""

from decimal import Decimal

from catalog.models import Spu, SpuTranslation
from merchant_ops.tests.test_admin_commerce import CommerceTestBase

POOL_URL = "/api/v1/admin/products"
UNCATEGORIZED = "__uncategorized__"


class ProductPoolUncategorizedTests(CommerceTestBase):
    def make_spu(self, title, *, category=None, status=Spu.Status.ACTIVE):
        spu = Spu.objects.create(
            local_category=category,
            status=status,
            cost_price=Decimal("10.00"),
            retail_price=Decimal("20.00"),
        )
        SpuTranslation.objects.create(spu=spu, locale="zh-CN", title=title)
        # 一行一个规格：每个 SPU 配一条 SKU，列表里就是一行。
        spu.skus.create(specification={}, specification_signature="default")
        return spu

    def list_rows(self, query=""):
        response = self.client.get(f"{POOL_URL}?{query}" if query else POOL_URL)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_uncategorized_filter_only_returns_products_without_main_category(self):
        self.make_spu("有类目 A", category=self.category)
        self.make_spu("有类目 B", category=self.category)
        self.make_spu("未分类 A")
        self.make_spu("未分类 B")
        self.make_spu("未分类 C")

        payload = self.list_rows(f"category={UNCATEGORIZED}")

        self.assertEqual(payload["total"], 3)
        self.assertEqual(
            {item["name"] for item in payload["items"]}, {"未分类 A", "未分类 B", "未分类 C"}
        )
        # 行数据里主类目为空 → 前端据此渲染【未分类】标签。
        self.assertTrue(all(item["category"] is None for item in payload["items"]))

        # 未分类是保留值，不影响普通品类筛选（仍按整棵子树匹配）。
        normal = self.list_rows(f"category={self.category.public_id}")
        self.assertEqual(normal["total"], 2)
        self.assertEqual({item["name"] for item in normal["items"]}, {"有类目 A", "有类目 B"})

    def test_uncategorized_filter_count_matches_database(self):
        for index in range(4):
            self.make_spu(f"有类目 {index}", category=self.category)
        for index in range(2):
            self.make_spu(f"未分类 {index}")

        payload = self.list_rows(f"category={UNCATEGORIZED}&page_size=1")

        self.assertEqual(payload["total"], Spu.objects.filter(local_category__isnull=True).count())
        self.assertEqual(payload["total"], 2)

    def test_default_sort_puts_uncategorized_last_across_pages(self):
        # 5 个有类目 + 3 个未分类，page_size=4 → 两页：第 1 页全有类目，
        # 第 2 页 = 1 个有类目 + 3 个未分类（分页边界）。
        categorized = [
            self.make_spu(f"有类目 {index}", category=self.category) for index in range(5)
        ]
        uncategorized = [self.make_spu(f"未分类 {index}") for index in range(3)]

        first = self.list_rows("page=1&page_size=4")
        self.assertEqual(first["total"], 8)
        self.assertEqual(len(first["items"]), 4)
        self.assertTrue(all(item["category"] is not None for item in first["items"]))
        # 有类目内部：按时间倒序（后建的在前，id 倒序）。
        self.assertEqual(
            [item["name"] for item in first["items"]],
            ["有类目 4", "有类目 3", "有类目 2", "有类目 1"],
        )

        second = self.list_rows("page=2&page_size=4")
        names = [item["name"] for item in second["items"]]
        self.assertEqual(names[0], "有类目 0")
        # 未分类整体在后，且内部按时间倒序（未分类 2 最新 → 未分类 0 最旧）。
        self.assertEqual(names[1:], ["未分类 2", "未分类 1", "未分类 0"])
        self.assertTrue(all(item["category"] is None for item in second["items"][1:]))

        # 未分类数量与库一致，且所有未分类行都在排序结果的尾部。
        self.assertEqual(
            len(uncategorized), Spu.objects.filter(local_category__isnull=True).count()
        )
        self.assertEqual(len(categorized), 5)

    def test_uncategorized_group_keeps_time_desc(self):
        self.make_spu("未分类 旧")
        self.make_spu("未分类 新")

        for query in (f"category={UNCATEGORIZED}", "status=ACTIVE"):
            payload = self.list_rows(f"{query}&page_size=20")
            names = [item["name"] for item in payload["items"]]
            if query.startswith("category"):
                self.assertEqual(names, ["未分类 新", "未分类 旧"])
            else:
                # 默认列表：两个未分类都在，顺序仍是时间倒序。
                self.assertEqual(names[-2:], ["未分类 新", "未分类 旧"])

    def test_status_filter_keeps_uncategorized_last(self):
        self.make_spu("草稿 有类目", category=self.category, status=Spu.Status.DRAFT)
        self.make_spu("在售 有类目", category=self.category, status=Spu.Status.ACTIVE)
        self.make_spu("草稿 未分类", status=Spu.Status.DRAFT)

        payload = self.list_rows("status=DRAFT&page_size=20")

        self.assertEqual(payload["total"], 2)
        self.assertEqual(
            [item["name"] for item in payload["items"]], ["草稿 有类目", "草稿 未分类"]
        )
        self.assertIsNone(payload["items"][-1]["category"])
