# -*- coding: utf-8 -*-
"""路由用例的自检：用例文件本身要合法，且不能与 SKILL.md 的边界声明脱钩。

这组测试守的是「技能会不会被正确调用」，与 test_smoke.py 守的
「函数算得对不对」是两件事。跑法一样：

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import routing_check as RC  # noqa: E402


class TestRoutingFile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path = ROOT / "tests" / "skill-routing.json"
        cls.data = json.loads(cls.path.read_text(encoding="utf-8"))
        cls.desc = RC.read_skill_description(str(ROOT / "SKILL.md"))

    def test_file_is_valid(self):
        problems, info = RC.check(self.data, self.desc)
        errors = [p for p in problems if p["level"] == "error"]
        self.assertEqual(errors, [], f"路由用例有 error：{errors}")
        self.assertTrue(info["ok"])

    def test_case_count_is_enough(self):
        _, info = RC.check(self.data, self.desc)
        self.assertGreaterEqual(info["counts"]["should_trigger"], RC.MIN_COUNTS["should_trigger"])
        self.assertGreaterEqual(info["counts"]["should_not_trigger"],
                                RC.MIN_COUNTS["should_not_trigger"])
        self.assertGreaterEqual(info["total"], RC.MIN_TOTAL)

    def test_every_declared_exclusion_has_a_decoy(self):
        """SKILL.md 说「不用于 X、Y、Z」，就必须各有一条用例把 X/Y/Z 挡回去。"""
        exclusions = RC.parse_exclusions(self.desc)
        self.assertTrue(exclusions, "description 里没找到「不用于…」的边界声明")
        covers = []
        for c in self.data["cases"]:
            if c["type"] == "should_not_trigger":
                covers += c.get("covers") or []
        for ex in exclusions:
            self.assertTrue(any(ex in c or c in ex for c in covers),
                            f"边界声明「{ex}」没有用例守着")

    def test_parse_exclusions_tolerates_wording(self):
        cases = [
            ("…不用于纯技术面选股、短线择时，也不做评分评级。", 3),
            ("…不用于 A 类、B 类。", 2),
            ("没有这句话", 0),
        ]
        for text, n in cases:
            self.assertEqual(len(RC.parse_exclusions(text)), n, text)


class TestScoring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads((ROOT / "tests" / "skill-routing.json").read_text(encoding="utf-8"))
        cls.skill = cls.data["skill"]

    def _answers(self):
        return {c["id"]: c["expected"] for c in self.data["cases"]}

    def test_all_correct_passes(self):
        problems, info = RC.check(self.data, None, self._answers())
        self.assertEqual(info["errors"], 0, problems)
        self.assertEqual(info["score"]["pass_rate"], 1.0)

    def test_decoy_failure_is_an_error_even_if_rate_is_high(self):
        """诱饵被自己抢走 = 越界，不能靠其他用例的高分补回来。"""
        ans = self._answers()
        decoy = next(c for c in self.data["cases"] if c["type"] == "should_not_trigger")
        ans[decoy["id"]] = self.skill
        problems, info = RC.check(self.data, None, ans)
        self.assertGreater(info["errors"], 0)
        self.assertIn(decoy["id"], info["score"]["decoy_failed"])

    def test_missed_trigger_counts_against_rate(self):
        ans = self._answers()
        pos = next(c for c in self.data["cases"] if c["type"] == "should_trigger")
        ans[pos["id"]] = "none"
        _, info = RC.check(self.data, None, ans)
        self.assertLess(info["score"]["pass_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
