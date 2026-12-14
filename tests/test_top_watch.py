# -*- coding: utf-8 -*-
"""四因子价格位置观察 + 两条估值的函数级测试（不联网）。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import prospect_db as P  # noqa: E402
import top_watch as T  # noqa: E402


class TestKlineParsers(unittest.TestCase):
    def test_tencent_rows_use_raw_prices_and_shares(self):
        rows = [
            ["2026-01-02", "10.00", "11.00", "12.00", "9.00", "1000"],
            ["2026-01-05", "11.00", "10.50", "11.50", "10.00", "800"],
        ]
        nodes = T.parse_tencent_rows(rows, end="2026-01-05")
        self.assertEqual([n["date"] for n in nodes],
                         ["2026-01-02", "2026-01-05"])
        self.assertAlmostEqual(nodes[0]["last"], 11.0)
        self.assertAlmostEqual(nodes[0]["high"], 12.0)
        self.assertAlmostEqual(nodes[0]["volume"], 100000.0)
        self.assertAlmostEqual(nodes[0]["amount"], 11.0 * 100000.0)

    def test_eastmoney_rows_keep_direct_turnover(self):
        rows = ["2026-01-02,10,11,12,9,1000,11000000,8.0,10.0,1.0,2.5"]
        nodes = T.parse_em_kline_rows(rows, end="2026-01-02")
        self.assertEqual(len(nodes), 1)
        self.assertAlmostEqual(nodes[0]["last"], 11.0)
        self.assertAlmostEqual(nodes[0]["volume"], 100000.0)
        self.assertAlmostEqual(nodes[0]["exchange"], 2.5)


class TestCashValuation(unittest.TestCase):
    def test_ex_cash_and_anchors(self):
        annual = [{"period": "2025-12-31", "pub": "2026-03-31",
                   "cash": 100e8, "net_profit": 10e8}]
        cv = T.cash_valuation(annual, {"total_cap_yi": 300.0, "price": 10.0}, close=10.0)
        self.assertTrue(cv["applicable"])
        self.assertAlmostEqual(cv["market_cap_yi"], 300.0)
        self.assertAlmostEqual(cv["cash_yi"], 100.0)
        self.assertAlmostEqual(cv["ex_cash_cap_yi"], 200.0)
        self.assertAlmostEqual(cv["ex_cash_pe"], 20.0)
        a3 = next(a for a in cv["anchors"] if a["years"] == 3)
        self.assertAlmostEqual(a3["value_yi"], 130.0)
        self.assertAlmostEqual(a3["per_share"], 130e8 / 30e8)
        self.assertAlmostEqual(a3["cap_times"], 300.0 / 130.0)
        self.assertAlmostEqual(a3["margin_pct"], (130.0 - 300.0) / 130.0 * 100.0)

    def test_financial_stock_is_not_applicable(self):
        annual = [{"period": "2025-12-31", "cash": 100e8, "net_profit": 10e8}]
        cv = T.cash_valuation(annual, {"total_cap_yi": 300.0}, close=10.0,
                              name="工商银行")
        self.assertFalse(cv["applicable"])
        self.assertIn("金融股", cv["reason"])

    def test_insurance_it_is_not_financial_stock(self):
        """保险 IT 是软件服务，不能因为行业名里有“保险”就按金融股处理。"""
        annual = [{"period": "2025-12-31", "cash": 100e8, "net_profit": 10e8}]
        cv = T.cash_valuation(annual, {"total_cap_yi": 300.0, "price": 10.0}, close=10.0,
                              industry="保险IT", name="中科软")
        self.assertTrue(cv["applicable"])
        self.assertAlmostEqual(cv["ex_cash_cap_yi"], 200.0)

    def test_missing_profit_leaves_gap(self):
        annual = [{"period": "2025-12-31", "cash": 100e8, "net_profit": None}]
        cv = T.cash_valuation(annual, {"total_cap_yi": 300.0}, close=10.0)
        self.assertFalse(cv["applicable"])
        self.assertIn("净利润", cv["reason"])


class TestSummaryAndEarnings(unittest.TestCase):
    def test_summary_counts_are_unweighted(self):
        views = [
            {"title": "动量", "top_signal": "warn"},
            {"title": "换手", "top_signal": "neutral"},
            {"title": "业绩", "top_signal": "positive", "counted": False},
            {"title": "量价", "top_signal": "insufficient"},
        ]
        s = T.summarize(views)
        self.assertEqual(s["warn_count"], 1)
        self.assertEqual(s["positive"], 0)
        self.assertEqual(s["insufficient"], 1)
        self.assertEqual(s["judged"], 2)
        self.assertIn("可判断 2 项", s["text"])
        self.assertIn("另有 1 项数据不足", s["text"])

    def test_zone_gate_does_not_force_top_answer(self):
        views = [
            {"title": "动量", "top_signal": "positive"},
            {"title": "换手", "top_signal": "positive"},
            {"title": "业绩", "top_signal": "neutral", "counted": False},
            {"title": "量价", "top_signal": "neutral"},
        ]
        s = T.summarize(views, zone="past_top")
        self.assertEqual(s["zone"], "past_top")
        self.assertIn("不在主顶部区域", s["text"])
        self.assertNotIn("顶部区域证据", s["text"])
        self.assertEqual(T.zone_of("历史顶已过，当前反弹接近局部高点"), "past_top")
        self.assertEqual(T.zone_of("接近250日高点"), "top")
        self.assertEqual(T.zone_of("未处于明显高位"), "not_high")

    def test_low_base_earnings_is_not_positive(self):
        fm = {
            "latest_end": "2026-09-30", "latest_pub": "2026-10-30",
            "prev_end": "2026-06-30", "profit": 1e8, "profit_q": 1e8,
            "prev_profit_q": 0.9e8, "prev2_profit_q": 0.8e8,
            "latest_yoy": 0.038, "prev_yoy": -0.069, "accel": 1.548,
            "qoq": 0.155, "qoq_prev": -0.366, "qoq_accel": 1.423,
            "latest_revenue": 10e8, "latest_revenue_yoy": 0.03,
        }
        ej = T.earnings_judgement(fm)
        qj = T.qoq_judgement(fm)
        r = {"finance": fm, "earnings": {
            "direction": ej["direction"], "qoq_direction": qj["direction"],
        }}
        v = T.earnings_view(r)
        self.assertEqual(v["state"], "低基数修复")
        self.assertEqual(v["top_signal"], "neutral")
        self.assertFalse(v["counted"])

    def test_high_volume_decline_is_warn(self):
        km = {
            "bars": 100, "pvol_ratio5": 2.0, "ret5": -0.05,
            "pos60": -0.01, "pos250": -0.02,
            "range5_high": 11.0, "range5_low": 10.0,
            "pav5": 2e6, "pav20": 1e6,
        }
        v = T.volume_view({"kline": km})
        self.assertEqual(v["state"], "高位放量下跌")
        self.assertEqual(v["top_signal"], "warn")
        self.assertAlmostEqual(T.volume_view({"kline": km})["metrics"][0][1], "2.00")


class TestConclusions(unittest.TestCase):
    def test_exactly_two_conclusions(self):
        r = {
            "summary": {"text": "可判断 3 项中 1 项警示（动量）；顶部区域特征不完整",
                        "warn_count": 1, "judged": 3},
            "zone": "top", "phase": "接近250日高点", "pos250": -0.01,
            "valuations": {
                "target": {"available": True, "target_price": 12.0,
                           "low": 11.0, "high": 13.0, "n": 5,
                           "asof": "2026-12-01", "upside": 0.1},
                "cash": {"applicable": True, "ex_cash_cap_yi": 200.0,
                         "ex_cash_pe": 20.0,
                         "anchors": [{"years": 3, "value_yi": 130.0,
                                      "cap_times": 2.3, "margin_pct": -130.0}]},
            },
        }
        cons = T.draft_conclusions(r)
        self.assertEqual(len(cons), 2)
        self.assertEqual([c["title"] for c in cons], ["价格位置", "估值对照"])
        self.assertIn("不能确认见顶", cons[0]["text"])
        self.assertIn("反向", cons[1]["text"])
        for c in cons:
            self.assertNotIn("买入", c["text"])
            self.assertNotIn("卖出", c["text"])

    def test_markdown_puts_price_and_valuation_in_two_sections(self):
        r = {
            "date": "2026-12-14", "close": 10.0, "price_basis": "qfq",
            "pos250": 0.01, "high250_date": "2026-12-01",
            "days_since_high": 1, "phase": "接近 250 日高点",
            "views": [], "zone": "top",
            "summary": {"text": "可判断 3 项中 1 项警示", "warn_count": 1,
                        "judged": 3, "caveat": "只作状态描述"},
            "valuations": {
                "target": {"available": False, "reason": "无目标价"},
                "cash": {"applicable": False, "reason": "不适用"},
            },
            "warnings": [],
        }
        r["conclusions"] = T.draft_conclusions(r)
        md = T.render_markdown(r)
        self.assertIn("## 十四、价格位置观察（四因子，仅状态）", md)
        self.assertIn("## 十五、估值对照：机构目标价与现金底线（仅状态）", md)
        self.assertLess(md.index("## 十四、价格位置观察"),
                        md.index("## 十五、估值对照"))
        self.assertIn("### 结论一：价格位置", md)
        self.assertIn("### 结论二：估值对照", md)

    def test_non_top_conclusion_says_not_top(self):
        r = {
            "summary": {"text": "历史顶已过", "warn_count": 0, "judged": 3},
            "zone": "past_top", "phase": "历史顶已过，当前处于回撤/震荡",
            "pos250": -0.5,
            "valuations": {"target": {"available": False, "reason": "无目标价"},
                           "cash": {"applicable": False, "reason": "金融股不适用"}},
        }
        cons = T.draft_conclusions(r)
        self.assertEqual(len(cons), 2)
        self.assertIn("不在主顶部区域", cons[0]["text"])
        self.assertIn("两条估值均不可用", cons[1]["text"])


class TestSaveResult(unittest.TestCase):
    def test_save_and_read_top_watch(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "prospect.db")
        views = [
            {"key": "momentum", "title": "动量", "state": "高位",
             "top_signal": "warn", "headline": "h", "metrics": []},
            {"key": "turnover", "title": "换手", "state": "中性",
             "top_signal": "neutral", "headline": "h", "metrics": []},
            {"key": "earnings", "title": "业绩", "state": "加速",
             "top_signal": "neutral", "counted": False, "headline": "h", "metrics": []},
            {"key": "volume", "title": "量价", "state": "未触发",
             "top_signal": "neutral", "headline": "h", "metrics": []},
        ]
        r = {
            "code": "600519", "name": "测试", "date": "2026-12-11",
            "requested_end": "2026-12-11", "close": 10.0, "raw_close": 9.8,
            "price_basis": "qfq",
            "high250": 12.0, "high250_date": "2026-01-01",
            "days_since_high": 10, "pos250": -0.1667, "pos_basis": "high",
            "phase": "高位", "views": views, "summary": T.summarize(views),
            "valuations": {
                "target": {"available": True, "target_price": 12.0,
                           "upside": 0.2, "asof": "2026-12-01"},
                "cash": {"applicable": True, "cash_yi": 100.0,
                         "ex_cash_pe": 20.0,
                         "anchors": [{"years": 3, "value_yi": 130.0,
                                      "margin_pct": -130.0,
                                      "cap_times": 2.3}]},
            },
            "warnings": [], "gaps": [], "kline": {}, "finance": {},
        }
        T.save_result(r, db)
        conn = P.connect(db)
        try:
            row = conn.execute("SELECT * FROM top_watch").fetchone()
        finally:
            conn.close()
        self.assertEqual(row["code"], "600519")
        self.assertAlmostEqual(row["raw_close"], 9.8)
        self.assertEqual(row["price_basis"], "qfq")
        self.assertAlmostEqual(row["target_price"], 12.0)
        self.assertAlmostEqual(row["cash_anchor_3y"], 130.0)
        self.assertAlmostEqual(row["cap_times_3y"], 2.3)
        self.assertEqual(row["warn_count"], 1)


if __name__ == "__main__":
    unittest.main()
