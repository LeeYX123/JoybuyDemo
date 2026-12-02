"""apply_category_cleanup_20261202 命令的单测（合成数据，不依赖 dev 脏数据）。

覆盖：
* 规则引擎（纯函数）：关键词优先级 / 排除词 / 大小写 / 边界（无标题、
  catch-all 规则、首条命中即停）；
* 命令端到端（合成类目 + 商品）：移动 + 删除 + 一级名统一 + 回滚 SQL 生成，
  并验证重复执行幂等（第二次计划 0 变更）。
"""

import json
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from catalog.management.commands.apply_category_cleanup_20261202 import (
    MOVE_RULES,
    first_matching_rule,
    rule_matches,
)
from catalog.models import (
    CategoryMapping,
    LocalCategory,
    ProductCategory,
    ProductSearchDocument,
    SourceCatalog,
    SourceCategory,
    Spu,
    SpuTranslation,
)
from offers.models import Currency, Market

RULE_BY_KEY = {rule.key: rule for rule in MOVE_RULES}


def assigned_rule(title: str | None, source_slug: str):
    """单个标题在其源类目的规则子集里的归属（与命令主流程同口径）。"""

    scoped = tuple(r for r in MOVE_RULES if r.source_slug == source_slug)
    return first_matching_rule({1: title}, scoped).get(1)


class RuleEngineTests(TestCase):
    """规则引擎纯函数测试。"""

    def test_tv_rule_hits_and_exclusions(self):
        tv = RULE_BY_KEY["tv-sets"]
        self.assertTrue(rule_matches(tv, "TCL 55V6C 55英寸 4K 电视"))
        self.assertTrue(rule_matches(tv, "Xiaomi TV A 43"))  # 大小写不敏感
        # 0ec 排除口径：支架/挂架/柜/底座/架 + 人工排除归纳的设备词
        self.assertFalse(rule_matches(tv, "电视壁挂支架 32-70寸 可调节"))
        self.assertFalse(rule_matches(tv, "电视挂架 通用"))
        self.assertFalse(rule_matches(tv, "简约电视柜 落地柜"))
        self.assertFalse(rule_matches(tv, "Bose 电视音箱"))
        self.assertFalse(rule_matches(tv, "ULTIMEA 电视音条"))
        self.assertFalse(rule_matches(tv, "ULTIMEA 电视扬声器"))
        self.assertFalse(rule_matches(tv, "Swan 电视清洁吸尘器"))

    def test_case_insensitive_matching(self):
        self.assertTrue(rule_matches(RULE_BY_KEY["womens-ml"], "ION8 500ML 水壶"))
        self.assertTrue(rule_matches(RULE_BY_KEY["pc-gaming-laptops"], "Acer 游戏本"))
        self.assertTrue(rule_matches(RULE_BY_KEY["pc-gaming-storage"], "SAMSUNG 980 NVMe"))
        self.assertTrue(rule_matches(RULE_BY_KEY["pc-gaming-storage"], "Kingston SSD"))

    def test_laptop_desk_priority_before_generic_table(self):
        # 「电脑桌」规则在「桌」之前：电脑桌命中第一条即归家具，不被 B 组抢走
        self.assertIs(assigned_rule("折叠笔记本电脑桌 便携", "laptops"), RULE_BY_KEY["laptop-desks"])
        self.assertIs(assigned_rule("笔记本电脑床桌 床上用", "laptops"), RULE_BY_KEY["laptop-beds"])
        self.assertIs(assigned_rule("带抽屉的收纳架", "laptops"), RULE_BY_KEY["laptop-beds"])

    def test_pc_gaming_priority_chain(self):
        # ① 套装/台式最优先：含键盘/鼠标/显示器也不被后面的规则抢走
        self.assertIs(
            assigned_rule("CyberPowerPC 游戏整机套装 含键盘鼠标显示器", "pc-gaming"),
            RULE_BY_KEY["pc-gaming-desktops"],
        )
        self.assertIs(assigned_rule("台式电脑 高配整机", "pc-gaming"), RULE_BY_KEY["pc-gaming-desktops"])
        # ② 显示器优先于 Acer（dev 口径：Acer 显示器不被 Acer 笔记本规则抢走）
        self.assertIs(assigned_rule("Acer 27英寸 显示器", "pc-gaming"), RULE_BY_KEY["pc-gaming-monitors"])
        self.assertIs(assigned_rule("曲面屏 144Hz 电竞屏", "pc-gaming"), RULE_BY_KEY["pc-gaming-monitors"])
        # ③ 笔记本
        self.assertIs(assigned_rule("MSI Stealth 18 游戏本", "pc-gaming"), RULE_BY_KEY["pc-gaming-laptops"])
        self.assertIs(assigned_rule("Acer 笔记本电脑 酷睿", "pc-gaming"), RULE_BY_KEY["pc-gaming-laptops"])
        # ④ 仅「屏幕」→ 显示器
        self.assertIs(assigned_rule("便携屏幕 触控", "pc-gaming"), RULE_BY_KEY["pc-gaming-screens"])
        # ⑤ 耳机（GAMES）
        self.assertIs(assigned_rule("游戏耳机 7.1 声道", "pc-gaming"), RULE_BY_KEY["pc-gaming-headsets"])
        # ⑥ 鼠标/键盘
        self.assertIs(assigned_rule("机械键盘 87键", "pc-gaming"), RULE_BY_KEY["pc-gaming-peripherals"])
        # 尾批：SSD（不含链上关键词才轮到）
        self.assertIs(assigned_rule("Samsung 980 PRO 1TB NVMe", "pc-gaming"), RULE_BY_KEY["pc-gaming-storage"])

    def test_first_hit_wins_and_no_title(self):
        # 一个商品只归第一条命中的规则；无标题不参与关键词规则
        self.assertIs(assigned_rule("游戏耳机 含麦克风", "pc-gaming"), RULE_BY_KEY["pc-gaming-headsets"])
        self.assertIsNone(assigned_rule(None, "pc-gaming"))
        self.assertIsNone(assigned_rule("", "pc-gaming"))

    def test_catch_all_rule_matches_everything(self):
        pet = RULE_BY_KEY["pet-health-to-parent"]
        self.assertTrue(rule_matches(pet, None))
        self.assertTrue(rule_matches(pet, ""))
        self.assertTrue(rule_matches(pet, "任意标题 Dorwest 洋甘菊"))

    def test_rules_only_apply_within_their_source_category(self):
        # 规则只在自己的源类目里生效：laptops 里含「Acer 笔记本」的商品
        # 不该被 pc-gaming 的规则抢走（否则会「搬回自己」还覆盖商家品类）
        self.assertIsNone(assigned_rule("Acer 笔记本电脑 酷睿", "laptops"))
        # laptops 内没有关键词命中的商品不动
        self.assertIsNone(assigned_rule("游戏本 RTX4060", "laptops"))
        # mens 的鞋规则只在 mens-clothing 生效
        self.assertIs(assigned_rule("运动鞋 透气", "mens-clothing"), RULE_BY_KEY["mens-shoes"])
        self.assertIsNone(assigned_rule("运动鞋 透气", "womens-clothing"))
        # womens 自己的关键词（鞋子/靴/拖鞋/大众高尔夫）才命中
        self.assertIs(assigned_rule("运动鞋 透气", "mens-clothing"), RULE_BY_KEY["mens-shoes"])

    def test_rules_are_ordered_by_priority(self):
        keys = [rule.key for rule in MOVE_RULES]
        self.assertLess(keys.index("pc-gaming-desktops"), keys.index("pc-gaming-monitors"))
        self.assertLess(keys.index("pc-gaming-monitors"), keys.index("pc-gaming-laptops"))
        self.assertLess(keys.index("pc-gaming-laptops"), keys.index("pc-gaming-screens"))
        self.assertLess(keys.index("pc-gaming-screens"), keys.index("pc-gaming-headsets"))
        self.assertLess(keys.index("pc-gaming-headsets"), keys.index("pc-gaming-peripherals"))
        self.assertLess(keys.index("pc-gaming-peripherals"), keys.index("pc-gaming-storage"))


class CommandRunTests(TestCase):
    """端到端：合成类目/商品 → --apply → 校验 → 第二次计划应为 0 变更。"""

    @classmethod
    def setUpTestData(cls):
        def mk_category(slug, name_zh, parent=None, depth=0):
            path = f"/{parent.pk}/{slug}/" if parent else f"/{slug}/"
            return LocalCategory.objects.create(
                slug=slug,
                name=slug,
                name_zh=name_zh,
                name_en=slug,
                parent=parent,
                depth=depth,
                path=path,
            )

        def mk_spu(category, title, merchant_category=""):
            spu = Spu.objects.create(local_category=category, merchant_category=merchant_category)
            if title is not None:
                SpuTranslation.objects.create(spu=spu, locale="zh-CN", title=title)
            return spu

        cls.pet_root = mk_category("pet-supplies", "宠物用品")
        cls.pet_health = mk_category("pet-health", "医疗保健与营养", cls.pet_root, 1)
        cls.laptops = mk_category("laptops", "笔记本电脑")
        cls.furniture = mk_category("furniture", "家具")
        cls.pc_gaming = mk_category("pc-gaming", "电脑游戏")
        cls.memory = mk_category("gaming-memory-storage", "游戏内存与存储")

        cls.pet_spu = mk_spu(cls.pet_health, "Dorwest 洋甘菊复合配方 30ml")
        cls.desk_spu = mk_spu(cls.laptops, "折叠笔记本电脑桌", "COMPUTER")
        cls.stay_spu = mk_spu(cls.laptops, "游戏本 RTX4060")  # 无关键词命中，应留在原地
        cls.pc_spu = mk_spu(cls.pc_gaming, "Samsung 980 PRO SSD", "GAMES")

        catalog, _ = SourceCatalog.objects.get_or_create(
            source_system="joybuy_uk", defaults={"display_name": "Joybuy UK"}
        )
        cls.sc_gaming = SourceCategory.objects.create(
            catalog=catalog,
            source_id="l2:3501",
            name_zh="电脑游戏",
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
        )
        cls.mapping = CategoryMapping.objects.create(
            local_category=cls.pc_gaming, source_category=cls.sc_gaming, is_primary=True
        )
        cls.node_parent = ProductCategory.objects.create(
            catalog=catalog, source_id="10", name="Gaming", depth=0, path="/10/"
        )
        cls.node_pc = ProductCategory.objects.create(
            catalog=catalog, source_id="5287", name="PC Gaming", depth=1, path="/10/5287/"
        )
        cls.node_pc.local_category = cls.pc_gaming
        cls.node_pc.save(update_fields=["local_category"])
        cls.node_167 = ProductCategory.objects.create(
            catalog=catalog,
            source_id="167",
            name="Dental Care Appliances",
            depth=1,
            path="/26/167/",
            parent=cls.node_parent,
        )
        cls.node_167_spu = Spu.objects.create(product_category=cls.node_167)

        currency = Currency.objects.create(code="TST", name="Test", symbol="T")
        cls.market = Market.objects.create(
            code="TST",
            name="Test Market",
            default_locale="zh-CN",
            time_zone="UTC",
            default_currency=currency,
        )
        cls.pc_doc = ProductSearchDocument.objects.create(
            spu=cls.pc_spu, market=cls.market, local_category=cls.pc_gaming, title="ssd"
        )

        cls.tmpdir = Path(tempfile.mkdtemp(prefix="cleanup_cmd_test_"))

    @staticmethod
    def _fake_rebuild(spu, *, market, locale_code=None):
        # 命令里 rebuild 在删除前执行；测试里用同序的轻量替身验证引用被搬走
        ProductSearchDocument.objects.update_or_create(
            spu=spu,
            market=market,
            defaults={"local_category": spu.local_category},
        )

    def test_apply_moves_deletes_renames_and_is_idempotent(self):
        rollback_path = self.tmpdir / "rollback.sql"
        out = StringIO()
        with patch(
            "catalog.search_services.rebuild_search_document",
            side_effect=self._fake_rebuild,
        ):
            call_command(
                "apply_category_cleanup_20261202",
                "--apply",
                "--rollback-file",
                str(rollback_path),
                stdout=out,
            )

        # 移动结果（local_category + merchant_category 同步改）
        self.pet_spu.refresh_from_db()
        self.desk_spu.refresh_from_db()
        self.stay_spu.refresh_from_db()
        self.pc_spu.refresh_from_db()
        self.assertEqual(self.pet_spu.local_category_id, self.pet_root.pk)
        self.assertEqual(self.pet_spu.merchant_category, "PET")
        self.assertEqual(self.desk_spu.local_category_id, self.furniture.pk)
        self.assertEqual(self.desk_spu.merchant_category, "HOME")
        self.assertEqual(self.stay_spu.local_category_id, self.laptops.pk)
        self.assertEqual(self.stay_spu.merchant_category, "")
        self.assertEqual(self.pc_spu.local_category_id, self.memory.pk)
        self.assertEqual(self.pc_spu.merchant_category, "COMPUTER")

        # 搜索文档随移动重建（fake_rebuild 同步搬引用）→ pc-gaming 无文档残留
        self.pc_doc.refresh_from_db()
        self.assertEqual(self.pc_doc.local_category_id, self.memory.pk)

        # 删除结果：pet-health / pc-gaming 没了；laptops 不在删除清单里保留
        self.assertFalse(LocalCategory.objects.filter(slug="pet-health").exists())
        self.assertFalse(LocalCategory.objects.filter(slug="pc-gaming").exists())
        self.assertTrue(LocalCategory.objects.filter(slug="laptops").exists())
        self.assertFalse(
            CategoryMapping.objects.filter(local_category_id=self.pc_gaming.pk).exists()
        )
        # pc-gaming 引用的 product_category 行只清映射、不删节点
        self.node_pc.refresh_from_db()
        self.assertIsNone(self.node_pc.local_category_id)
        self.assertTrue(ProductCategory.objects.filter(source_id="5287").exists())
        # 源节点 167：商品重挂父节点、节点删除
        self.node_167_spu.refresh_from_db()
        self.assertEqual(self.node_167_spu.product_category_id, self.node_parent.pk)
        self.assertFalse(ProductCategory.objects.filter(source_id="167").exists())

        # 一级名统一：旧名 → 新名
        self.pet_root.refresh_from_db()
        self.assertEqual(self.pet_root.name_zh, "宠物")

        # 回滚 SQL：移动/清映射/被删行 INSERT/改名 还原都在
        sql = rollback_path.read_text(encoding="utf-8")
        self.assertIn(f"UPDATE spu SET local_category_id={self.pet_health.pk}", sql)
        self.assertIn(f"UPDATE spu SET product_category_id={self.node_167.pk}", sql)
        self.assertIn(
            f"UPDATE product_category SET local_category_id={self.pc_gaming.pk} WHERE id={self.node_pc.pk}",
            sql,
        )
        self.assertIn("INSERT INTO local_category (id, public_id", sql)
        self.assertIn("INSERT INTO category_mapping (id, local_category_id", sql)
        self.assertIn("INSERT INTO product_category (id, catalog_id", sql)
        self.assertIn(
            f"UPDATE local_category SET name_zh='宠物用品' WHERE id={self.pet_root.pk}",
            sql,
        )

        # 幂等：apply 后再跑一次计划应为 0 变更、被删类目报告 already_absent
        report_path = self.tmpdir / "second_run.json"
        call_command(
            "apply_category_cleanup_20261202",
            "--dry-run",
            "--report",
            str(report_path),
            stdout=StringIO(),
        )
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["totals"]["spu_moves_planned"], 0)
        self.assertEqual(report["totals"]["rule_hits"], 0)
        self.assertEqual(report["totals"]["local_categories_to_delete"], 0)
        self.assertEqual(report["totals"]["product_categories_to_delete"], 0)
        self.assertEqual(report["totals"]["root_renames"], 0)
        by_slug = {e["slug"]: e for e in report["deletions"]["local_categories"]}
        self.assertEqual(by_slug["pet-health"]["reason"], "already_absent")
        self.assertEqual(by_slug["pc-gaming"]["reason"], "already_absent")
        renames = {e["slug"]: e for e in report["root_renames"]}
        self.assertEqual(renames["pet-supplies"]["action"], "skip")
        self.assertEqual(renames["pet-supplies"]["reason"], "already_new_name")

    def test_residual_references_block_deletion(self):
        """删除目标仍有规则不命中的商品 → 跳过删除并列出残留（产线安全网）。"""

        rollback_path = self.tmpdir / "rollback_residual.sql"
        # pc-gaming 里放一个规则不命中、也无标题的商品 → 移动 0、删除被跳过
        stubborn = Spu.objects.create(local_category=self.pc_gaming)
        out = StringIO()
        with patch(
            "catalog.search_services.rebuild_search_document",
            side_effect=self._fake_rebuild,
        ):
            call_command(
                "apply_category_cleanup_20261202",
                "--apply",
                "--rollback-file",
                str(rollback_path),
                stdout=out,
            )

        stubborn.refresh_from_db()
        self.assertEqual(stubborn.local_category_id, self.pc_gaming.pk)
        self.assertTrue(LocalCategory.objects.filter(slug="pc-gaming").exists())
        self.assertTrue(ProductCategory.objects.filter(source_id="5287").exists())
        # 报告里 action 被改为 skipped_at_execute，并列出残留 SPU
        report_path = self.tmpdir / "residual_report.json"
        call_command(
            "apply_category_cleanup_20261202",
            "--dry-run",
            "--report",
            str(report_path),
            stdout=StringIO(),
        )
        report = json.loads(report_path.read_text(encoding="utf-8"))
        pc_entry = next(
            e for e in report["deletions"]["local_categories"] if e["slug"] == "pc-gaming"
        )
        self.assertEqual(pc_entry["action"], "skip")
        self.assertEqual(pc_entry["reason"], "residual_references")
        self.assertGreaterEqual(pc_entry["refs_now"]["spu"], 1)
        sample_ids = [s["spu_id"] for s in pc_entry["residual_spu_sample"]]
        self.assertIn(stubborn.pk, sample_ids)
        # 残留商品仍应显示在残留明细里（不强制删）
        self.assertEqual(pc_entry["blocked_refs"]["spu"], 1)


class ResidualRound2Tests(TestCase):
    """第二轮（方案 D，--residual-map）：映射搬迁 / 目标缺失跳过 / 删除安全网 / 幂等。"""

    @classmethod
    def setUpTestData(cls):
        def mk_category(slug, name_zh, parent=None, depth=0):
            path = f"/{parent.pk}/{slug}/" if parent else f"/{slug}/"
            return LocalCategory.objects.create(
                slug=slug,
                name=slug,
                name_zh=name_zh,
                name_en=slug,
                parent=parent,
                depth=depth,
                path=path,
            )

        def mk_spu(category, title, merchant_category=""):
            spu = Spu.objects.create(local_category=category, merchant_category=merchant_category)
            if title is not None:
                SpuTranslation.objects.create(spu=spu, locale="zh-CN", title=title)
            return spu

        # 目标根域（name_zh 用新名，避免触发一级改名逻辑）
        cls.home_living = mk_category("home-living", "家居生活")
        cls.beauty_root = mk_category("beauty-personal-care", "美妆")
        cls.fragrance = mk_category("fragrance", "香水", cls.beauty_root, 1)
        cls.games_root = mk_category("games-accessories", "游戏与配件")
        cls.pc_gaming = mk_category("pc-gaming", "电脑游戏", cls.games_root, 1)
        cls.memory = mk_category("gaming-memory-storage", "游戏内存与存储", cls.games_root, 1)
        # 不在 ROOT_MERCHANT_CATEGORY 里的根（unknown_root 用）
        cls.laptops_root = mk_category("laptops", "笔记本电脑")

        # 标题避开第一阶段全部关键词 → 纯第二轮映射搬迁对象
        cls.spu_a = mk_spu(cls.pc_gaming, "电竞椅 人体工学", "GAMES")
        cls.spu_b = mk_spu(cls.pc_gaming, "USB 集线器 4 口", "GAMES")
        # 标题命中第一阶段 pc-gaming-storage 规则 → 应被规则优先认领
        cls.spu_rule = mk_spu(cls.pc_gaming, "Samsung 980 PRO SSD", "GAMES")

        catalog, _ = SourceCatalog.objects.get_or_create(
            source_system="joybuy_uk", defaults={"display_name": "Joybuy UK"}
        )
        cls.sc_gaming = SourceCategory.objects.create(
            catalog=catalog,
            source_id="l2:3501",
            name_zh="电脑游戏",
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
        )
        cls.mapping = CategoryMapping.objects.create(
            local_category=cls.pc_gaming, source_category=cls.sc_gaming, is_primary=True
        )
        cls.node_pc = ProductCategory.objects.create(
            catalog=catalog, source_id="5287", name="PC Gaming", depth=1, path="/10/5287/"
        )
        cls.node_pc.local_category = cls.pc_gaming
        cls.node_pc.save(update_fields=["local_category"])

        currency = Currency.objects.create(code="TS2", name="Test2", symbol="T")
        cls.market = Market.objects.create(
            code="TS2",
            name="Test Market 2",
            default_locale="zh-CN",
            time_zone="UTC",
            default_currency=currency,
        )
        cls.doc_a = ProductSearchDocument.objects.create(
            spu=cls.spu_a, market=cls.market, local_category=cls.pc_gaming, title="chair"
        )

        cls.tmpdir = Path(tempfile.mkdtemp(prefix="cleanup_round2_test_"))

    @staticmethod
    def _map_item(spu_or_pid, target_slug):
        public_id = (
            str(spu_or_pid.public_id) if hasattr(spu_or_pid, "public_id") else spu_or_pid
        )
        return {
            "public_id": public_id,
            "prod_spu_id": 0,
            "status": "ACTIVE",
            "dev_local_category": (
                {"slug": target_slug, "pk": None, "name_zh": target_slug} if target_slug else None
            ),
        }

    def _write_map(self, name, details):
        path = self.tmpdir / name
        path.write_text(json.dumps({"details": details}, ensure_ascii=False), encoding="utf-8")
        return str(path)

    @staticmethod
    def _fake_rebuild(spu, *, market, locale_code=None):
        ProductSearchDocument.objects.update_or_create(
            spu=spu,
            market=market,
            defaults={"local_category": spu.local_category},
        )

    def _run(self, map_path, *, mode, report="", rollback=""):
        args = ["apply_category_cleanup_20261202", f"--{mode}", "--residual-map", map_path]
        if report:
            args += ["--report", report]
        if rollback:
            args += ["--rollback-file", rollback]
        out = StringIO()
        with patch(
            "catalog.search_services.rebuild_search_document",
            side_effect=self._fake_rebuild,
        ):
            call_command(*args, stdout=out)
        return out

    def test_map_moves_clear_pc_refs_then_delete_and_idempotent(self):
        map_path = self._write_map(
            "map_ok.json",
            {
                "pc-gaming": [
                    self._map_item(self.spu_a, "home-living"),
                    self._map_item(self.spu_b, "fragrance"),
                    # 规则优先：Samsung 命中 pc-gaming-storage，映射条目应跳过
                    self._map_item(self.spu_rule, "gaming-memory-storage"),
                ]
            },
        )
        rollback_path = self.tmpdir / "rollback_round2.sql"
        self._run(map_path, mode="apply", rollback=str(rollback_path))

        # 搬迁：local_category + merchant_category 按目标根域重算
        self.spu_a.refresh_from_db()
        self.spu_b.refresh_from_db()
        self.spu_rule.refresh_from_db()
        self.assertEqual(self.spu_a.local_category_id, self.home_living.pk)
        self.assertEqual(self.spu_a.merchant_category, "HOME")  # home-living 根
        self.assertEqual(self.spu_b.local_category_id, self.fragrance.pk)
        self.assertEqual(self.spu_b.merchant_category, "BEAUTY")  # beauty 根域
        # 规则命中的商品按第一阶段规则走（COMPUTER），映射条目让位
        self.assertEqual(self.spu_rule.local_category_id, self.memory.pk)
        self.assertEqual(self.spu_rule.merchant_category, "COMPUTER")

        # 搜索文档随搬迁重建 → 不再指向 pc-gaming
        self.doc_a.refresh_from_db()
        self.assertEqual(self.doc_a.local_category_id, self.home_living.pk)

        # pc-gaming 搬空 → 删除；5287 节点只清指向不删；mapping 行删除
        self.assertFalse(LocalCategory.objects.filter(slug="pc-gaming").exists())
        self.node_pc.refresh_from_db()
        self.assertIsNone(self.node_pc.local_category_id)
        self.assertTrue(ProductCategory.objects.filter(source_id="5287").exists())
        self.assertFalse(
            CategoryMapping.objects.filter(local_category_id=self.pc_gaming.pk).exists()
        )

        # 回滚 SQL 覆盖：搬迁 / 清 product_category 指向 / 被删行重灌
        sql = rollback_path.read_text(encoding="utf-8")
        self.assertIn(f"UPDATE spu SET local_category_id={self.pc_gaming.pk}", sql)
        self.assertIn(
            f"UPDATE product_category SET local_category_id={self.pc_gaming.pk} WHERE id={self.node_pc.pk}",
            sql,
        )
        self.assertIn("INSERT INTO local_category (id, public_id", sql)
        self.assertIn("INSERT INTO category_mapping (id, local_category_id", sql)

        # 幂等：带着同一份映射重跑 dry-run → 0 变更，全部条目 source_absent
        report_path = self.tmpdir / "second_round2.json"
        self._run(map_path, mode="dry-run", report=str(report_path))
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["totals"]["residual_moves_planned"], 0)
        self.assertEqual(report["totals"]["rule_hits"], 0)
        self.assertEqual(report["totals"]["local_categories_to_delete"], 0)
        residual = report["residual_moves"]
        self.assertEqual(residual["by_status"].get("source_absent"), 3)
        self.assertEqual(residual["by_status"].get("planned", 0), 0)
        by_slug = {e["slug"]: e for e in report["deletions"]["local_categories"]}
        self.assertEqual(by_slug["pc-gaming"]["reason"], "already_absent")

    def test_unresolved_target_skips_item_and_blocks_deletion(self):
        map_path = self._write_map(
            "map_missing_target.json",
            {
                "pc-gaming": [
                    self._map_item(self.spu_a, "no-such-slug"),
                    self._map_item(self.spu_b, "home-living"),
                ]
            },
        )
        self._run(map_path, mode="apply")

        # 目标解析不到 → spu_a 不动（不猜），spu_b 正常搬
        self.spu_a.refresh_from_db()
        self.spu_b.refresh_from_db()
        self.assertEqual(self.spu_a.local_category_id, self.pc_gaming.pk)
        self.assertEqual(self.spu_b.local_category_id, self.home_living.pk)
        # pc-gaming 还有 1 个残留 → 安全网跳过删除
        self.assertTrue(LocalCategory.objects.filter(slug="pc-gaming").exists())

    def test_skip_statuses_unknown_root_not_in_scope_and_missing_spu(self):
        stray = Spu.objects.create(local_category=self.laptops_root)  # 源不在 6 类目
        map_path = self._write_map(
            "map_skips.json",
            {
                "pc-gaming": [
                    self._map_item(self.spu_a, "laptops"),  # 根域 laptops 不在映射表
                    self._map_item("12345678123456781234567812345678", "home-living"),
                ],
                "laptops": [self._map_item(stray, "home-living")],
            },
        )
        report_path = self.tmpdir / "skips.json"
        self._run(map_path, mode="dry-run", report=str(report_path))
        report = json.loads(report_path.read_text(encoding="utf-8"))
        residual = report["residual_moves"]
        self.assertEqual(residual["by_status"].get("planned", 0), 0)
        self.assertEqual(residual["by_status"].get("unknown_root"), 1)
        self.assertEqual(residual["by_status"].get("spu_not_found"), 1)
        self.assertEqual(residual["by_status"].get("source_not_in_scope"), 1)
        statuses = {(e["public_id"], e["status"]) for e in residual["skips"]}
        self.assertIn((str(self.spu_a.public_id), "unknown_root"), statuses)
        self.assertIn(("12345678123456781234567812345678", "spu_not_found"), statuses)
        # 商品都没动
        self.spu_a.refresh_from_db()
        stray.refresh_from_db()
        self.assertEqual(self.spu_a.local_category_id, self.pc_gaming.pk)
        self.assertEqual(stray.local_category_id, self.laptops_root.pk)
        # pc-gaming 无映射命中 → 无搬迁 → 删除被安全网拦下（dry-run 报 skip）
        by_slug = {e["slug"]: e for e in report["deletions"]["local_categories"]}
        self.assertEqual(by_slug["pc-gaming"]["action"], "skip")
        self.assertEqual(by_slug["pc-gaming"]["reason"], "residual_references")


class FullAlignPhase3Tests(TestCase):
    """第三阶段（方案一，--full-map）：全量对齐 / 目标缺失跳过 / HIDDEN 同步 / 幂等。"""

    @classmethod
    def setUpTestData(cls):
        def mk_category(slug, name_zh, parent=None, depth=0, status=LocalCategory.Status.ACTIVE):
            path = f"/{parent.pk}/{slug}/" if parent else f"/{slug}/"
            return LocalCategory.objects.create(
                slug=slug,
                name=slug,
                name_zh=name_zh,
                name_en=slug,
                parent=parent,
                depth=depth,
                path=path,
                status=status,
            )

        cls.home_living = mk_category("home-living", "家居生活")
        cls.electronics = mk_category("electronics", "电子产品")
        cls.elec_acc = mk_category("electronics-accessories", "电子配件", cls.electronics, 1)
        cls.mobile = mk_category("mobile-phones", "手机", cls.electronics, 1)
        cls.wine = mk_category("wine", "葡萄酒", cls.home_living, 1, LocalCategory.Status.ACTIVE)
        cls.already_hidden = mk_category(
            "tins-cans", "罐头", cls.home_living, 1, LocalCategory.Status.HIDDEN
        )
        cls.reverse_hidden = mk_category(
            "legacy-hidden", "旧隐藏", cls.home_living, 1, LocalCategory.Status.HIDDEN
        )

        cls.spu_move = Spu.objects.create(local_category=cls.mobile, merchant_category="ELECTRONICS")
        cls.spu_null = Spu.objects.create(local_category=None, merchant_category="")
        cls.spu_skip = Spu.objects.create(local_category=cls.mobile, merchant_category="ELECTRONICS")

        currency = Currency.objects.create(code="TST", name="Test", symbol="T")
        cls.market = Market.objects.create(
            code="TST",
            name="Test Market",
            default_locale="zh-CN",
            time_zone="UTC",
            default_currency=currency,
        )
        cls.doc_move = ProductSearchDocument.objects.create(
            spu=cls.spu_move, market=cls.market, local_category=cls.mobile, title="phone mount"
        )
        cls.tmpdir = Path(tempfile.mkdtemp(prefix="full_align_test_"))

    @staticmethod
    def _fake_rebuild(spu, *, market, locale_code=None):
        ProductSearchDocument.objects.update_or_create(
            spu=spu,
            market=market,
            defaults={"local_category": spu.local_category},
        )

    def _run(self, map_path: Path, mode: str = "dry-run", rollback: str = "", report: str = ""):
        args = ["apply_category_cleanup_20261202", f"--{mode}", "--full-map", str(map_path)]
        if rollback:
            args += ["--rollback-file", rollback]
        if report:
            args += ["--report", report]
        with patch(
            "catalog.search_services.rebuild_search_document",
            side_effect=self._fake_rebuild,
        ):
            call_command(*args, stdout=StringIO())

    def test_full_align_move_hidden_sync_rollback_and_idempotent(self):
        map_path = self.tmpdir / "full_map.json"
        map_path.write_text(
            json.dumps(
                {
                    "moves": {
                        str(self.spu_move.public_id).replace("-", ""): "electronics-accessories",
                        str(self.spu_null.public_id).replace("-", ""): "home-living",
                        str(self.spu_skip.public_id).replace("-", ""): "nonexistent-slug",
                    },
                    "dev_category_status": {
                        "wine": "HIDDEN",
                        "tins-cans": "HIDDEN",
                        "legacy-hidden": "ACTIVE",  # 反向：只报告不改
                    },
                }
            ),
            encoding="utf-8",
        )
        rollback_path = self.tmpdir / "rollback_full.sql"
        report_path = self.tmpdir / "apply_full.json"

        self._run(map_path, mode="apply", rollback=str(rollback_path), report=str(report_path))

        # 搬迁成功 + merchant_category 重算 + 搜索文档重建
        self.spu_move.refresh_from_db()
        self.spu_null.refresh_from_db()
        self.spu_skip.refresh_from_db()
        self.doc_move.refresh_from_db()
        self.assertEqual(self.spu_move.local_category_id, self.elec_acc.pk)
        self.assertEqual(self.spu_move.merchant_category, "ELECTRONICS")
        self.assertEqual(self.doc_move.local_category_id, self.elec_acc.pk)
        self.assertEqual(self.spu_null.local_category_id, self.home_living.pk)
        self.assertEqual(self.spu_null.merchant_category, "HOME")
        # 目标缺失跳过
        self.assertEqual(self.spu_skip.local_category_id, self.mobile.pk)

        # HIDDEN 同步：wine 变 HIDDEN；reverse_hidden 保持 HIDDEN 不改；不删任何类目
        self.wine.refresh_from_db()
        self.reverse_hidden.refresh_from_db()
        self.assertEqual(self.wine.status, LocalCategory.Status.HIDDEN)
        self.assertEqual(self.reverse_hidden.status, LocalCategory.Status.HIDDEN)
        self.assertTrue(LocalCategory.objects.filter(slug="wine").exists())

        # 回滚 SQL：含 SPU 旧值（含 NULL）+ HIDDEN 类目旧状态
        sql = rollback_path.read_text(encoding="utf-8")
        self.assertIn(f"UPDATE spu SET local_category_id={self.mobile.pk}", sql)
        self.assertIn(f"UPDATE spu SET local_category_id=NULL, merchant_category='' WHERE id={self.spu_null.pk};", sql)
        self.assertIn(f"UPDATE local_category SET status='ACTIVE' WHERE id={self.wine.pk};", sql)

        # 报告核对
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["totals"]["spu_moves_planned"], 2)
        self.assertEqual(report["totals"]["skipped"], 1)
        self.assertEqual(report["totals"]["categories_to_hide"], 1)
        self.assertEqual(report["totals"]["reverse_status_diff"], 1)
        self.assertEqual(report["result"]["moved"], 2)
        self.assertEqual(report["result"]["hidden_count"], 1)

        # 幂等复跑：第二次 dry-run 0 变更
        report2_path = self.tmpdir / "dryrun2.json"
        self._run(map_path, mode="dry-run", report=str(report2_path))
        report2 = json.loads(report2_path.read_text(encoding="utf-8"))
        self.assertEqual(report2["totals"]["spu_moves_planned"], 0)
        self.assertEqual(report2["totals"]["already_aligned"], 2)
        self.assertEqual(report2["totals"]["categories_to_hide"], 0)

