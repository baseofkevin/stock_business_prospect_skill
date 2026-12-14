# -*- coding: utf-8 -*-
"""报告模板的结构自检：防止章节顺序与编号再次漂移。

模板是报告写作的唯一骨架；这里只守结构，不评价内容。
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "assets" / "report_template.md"

EXPECTED = [
    "一、生意地图",
    "二、护城河实证",
    "三、前景路径（链条逐跳）",
    "四、财务验证",
    "五、必要条件清单（核心）",
    "六、产业资本与政策浪潮",
    "七、隐含预期反推",
    "八、基率对照",
    "九、反方（steelman）",
    "十、本判断的失效前提",
    "十一、证据台账",
    "十二、跟踪方案",
    "十三、判断汇总",
    "十四、价格位置观察",
    "十五、估值对照",
    "十六、与上一版的差异",
    "附：资料来源",
]


def headings():
    text = TEMPLATE.read_text(encoding="utf-8")
    return [m.group(1).strip() for m in re.finditer(r"(?m)^## (.+)$", text)]


class TestReportTemplateStructure(unittest.TestCase):
    def test_section_order_and_titles(self):
        actual = headings()
        self.assertEqual(len(actual), len(EXPECTED), actual)
        for got, want in zip(actual, EXPECTED):
            self.assertTrue(got.startswith(want), f"{got!r} 应以 {want!r} 开头")

    def test_capital_policy_before_valuation(self):
        hs = headings()
        cap = next(i for i, h in enumerate(hs) if h.startswith("六、产业资本"))
        implied = next(i for i, h in enumerate(hs) if h.startswith("七、隐含预期"))
        self.assertLess(cap, implied)

    def test_summary_before_price_and_version_last(self):
        hs = headings()
        summary = next(i for i, h in enumerate(hs) if h.startswith("十三、判断汇总"))
        price = next(i for i, h in enumerate(hs) if h.startswith("十四、价格位置"))
        diff = next(i for i, h in enumerate(hs) if h.startswith("十六、与上一版"))
        self.assertLess(summary, price)
        self.assertLess(price, diff)
        self.assertEqual(diff, len(hs) - 2)  # 后面只剩「附：资料来源」

    def test_main_and_related_expectations_and_capital_subsections(self):
        text = TEMPLATE.read_text(encoding="utf-8")
        for needle in ("预期 1（主预期）", "预期 2（关联预期）", "### 6.3 政策与产业浪潮",
                       "### 6.4 四行判读", "### 14.1 四因子价格位置",
                       "### 15.1 机构目标价与现金扣除", "### 15.2 现金底线"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
