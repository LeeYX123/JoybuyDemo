"""S11 搜索归一化的纯函数单测（不建库、不请求接口）。"""

from django.test import SimpleTestCase

from merchant_ops.search_utils import normalise_search_text


class NormaliseSearchTextTests(SimpleTestCase):
    def test_removes_spaces_hyphens_and_underscores(self):
        for raw in ("iPhone18", "iPhone 18", "iphone  18", "iPhone-18", "iPhone_18", " iPhone18 "):
            self.assertEqual(normalise_search_text(raw), "iphone18")

    def test_collapses_fullwidth_and_non_breaking_spaces(self):
        self.assertEqual(normalise_search_text("iPhone\u300018"), "iphone18")
        self.assertEqual(normalise_search_text("iPhone\u00a018"), "iphone18")

    def test_keeps_other_scripts(self):
        self.assertEqual(normalise_search_text("降噪 耳机"), "降噪耳机")
        self.assertEqual(normalise_search_text(""), "")
        self.assertEqual(normalise_search_text(None), "")
