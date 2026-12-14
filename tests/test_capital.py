# -*- coding: utf-8 -*-
"""产业资本台账：入库/去重/汇总/状态/快照/lint 的函数级测试（不联网）。"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import collect as C  # noqa: E402
import prospect_db as P  # noqa: E402
import report_lint as L  # noqa: E402


def _ns(**kw):
    base = dict(
        db=None, code="002565", scope="stock", industry=None, actor="测试主体",
        actor_type=None, wallet=None, action="增持", direction=None, instrument=None,
        shares=None, amount=None, price=None, price_kind=None, mkt_price=None,
        discount_pct=None, pct_float=None, pct_total=None, status="完成",
        progress_pct=None, plan_ref=None, lockup_months=None,
        start="2026-01-01", end=None, counterparty=None, related_party=False,
        fund_source=None, terms=None, reason=None, control_step=0,
        endogenous=False, doc_id=None, source="测试", level="A", note=None,
    )
    base.update(kw)
    return argparse.Namespace(**base)


class CapitalCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "prospect.db")
        self.conn = P.connect(self.db)
        P.init_db(self.conn, quiet=True)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def add(self, **kw):
        self.conn.commit()
        kw.setdefault("db", self.db)
        with redirect_stdout(io.StringIO()):
            P.cmd_capital_add(_ns(**kw))

    def rows(self, code="002565"):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM capital_action WHERE code=? ORDER BY id", (code,))]

    def summary(self, code="002565"):
        self.conn.commit()
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_capital_summary(argparse.Namespace(db=self.db, code=code, json=True))
        return json.loads(buf.getvalue())


class TestCapitalAdd(CapitalCase):
    def test_infers_wallet_direction_and_amount(self):
        self.add(actor="张三", actor_type="控股股东", action="减持",
                 shares=100, price=10, pct_float=1.0)
        r = self.rows()[0]
        self.assertEqual(r["wallet"], "insider")
        self.assertEqual(r["direction"], "out")
        self.assertAlmostEqual(r["amount"], 0.1)   # 100 万股 × 10 元 = 1000 万 = 0.1 亿

    def test_industrial_and_company_wallets(self):
        self.add(actor="某集团", actor_type="产业集团", action="定增认购", amount=3)
        self.add(actor="公司", actor_type="公司自身", action="回购", amount=1)
        self.assertEqual([r["wallet"] for r in self.rows()], ["industrial", "company"])

    def test_same_action_dedupes_and_updates(self):
        self.add(actor="张三", actor_type="控股股东", action="增持",
                 amount=1, start="2026-02-01")
        self.add(actor="张三", actor_type="控股股东", action="增持",
                 amount=2, start="2026-02-01", status="完成")
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["amount"], 2.0)


class TestCapitalSummary(CapitalCase):
    def test_endorsement_needs_two_wallets_and_price(self):
        self.conn.execute(
            "INSERT INTO metric(code,metric_key,period,value,unit,source,evidence_level,created_at) "
            "VALUES('002565','close','2026-12-12',10.5,'元','测试','A',?)", (P.now(),))
        self.add(actor="公司", actor_type="公司自身", action="回购", amount=2,
                 pct_float=0.6, mkt_price=10.0)
        self.add(actor="某集团", actor_type="产业集团", action="增持", amount=5,
                 pct_float=0.8, mkt_price=10.0)
        data = self.summary()
        self.assertEqual(data["state"], "背书")
        self.assertAlmostEqual(data["net_12m"]["industrial"]["amt"], 5.0)

    def test_termination_is_divergence(self):
        self.add(actor="某集团", actor_type="产业集团", action="增持", amount=5,
                 pct_float=1.2, status="完成")
        self.add(actor="某集团", actor_type="产业集团", action="终止", amount=5,
                 status="终止", start="2026-06-01")
        self.assertEqual(self.summary()["state"], "背离")

    def test_reduction_is_divergence(self):
        self.add(actor="张三", actor_type="控股股东", action="减持", amount=2,
                 pct_float=1.5)
        data = self.summary()
        self.assertEqual(data["state"], "背离")
        self.assertLess(data["net_12m"]["insider"]["amt"], 0)

    def test_plan_implementation_ratio(self):
        self.add(actor="某集团", actor_type="产业集团", action="定增认购", amount=3,
                 pct_float=2, status="计划", plan_ref="2026-088")
        self.add(actor="某集团", actor_type="产业集团", action="定增认购", amount=1.5,
                 status="完成", plan_ref="2026-088", start="2026-07-01")
        plans = self.summary()["plans"]
        self.assertEqual(len(plans), 1)
        self.assertAlmostEqual(plans[0]["ratio_pct"], 50.0)

    def test_stale_plan_detected(self):
        self.add(actor="某集团", actor_type="产业集团", action="回购", amount=1,
                 status="计划", start="2024-01-01")
        self.assertEqual(len(self.summary()["stale_plans"]), 1)


class TestCapitalSnapshot(CapitalCase):
    def test_snapshot_includes_capital(self):
        self.add(actor="张三", actor_type="控股股东", action="减持", amount=2,
                 pct_float=1.5)
        cur = self.conn.execute(
            "INSERT INTO report(code,path,verdict,generated_at) VALUES('002565','x',?,?)",
            ("Ⅲ", P.now()))
        n = P.capture_snapshot(self.conn, cur.lastrowid, "002565")
        self.assertGreaterEqual(n, 1)
        got = self.conn.execute(
            "SELECT COUNT(*) c FROM report_snapshot WHERE report_id=? AND kind='capital'",
            (cur.lastrowid,)).fetchone()["c"]
        self.assertEqual(got, 1)


class TestCapitalLint(CapitalCase):
    def test_missing_capital_section_warns_w13(self):
        self.add(actor="张三", actor_type="控股股东", action="减持", amount=2,
                 pct_float=1.5)
        md = ("# 测试（002565）商业前景：证据与必然性\n\n"
              "> 报告日期：2026-12-14\n\n"
              "**结论**：Ⅲ 条件不齐　**瓶颈条件**：无\n")
        probs, _ = L.lint_text(md, (self.conn, "002565"))
        self.assertIn("W13", [p["code"] for p in probs])

    def test_plan_written_as_done_warns_w11(self):
        md = ("# 测试（002565）商业前景：证据与必然性\n\n"
              "> 报告日期：2026-12-14\n\n"
              "**结论**：Ⅲ 条件不齐　**瓶颈条件**：无\n\n"
              "## 十三、产业资本\n\n"
              "拟增持 2% 已增持完成 1%。\n")
        probs, _ = L.lint_text(md, None)
        self.assertIn("W11", [p["code"] for p in probs])

    def test_policy_mention_without_company_exposure_warns_w14(self):
        md = ("# 测试（002565）商业前景：证据与必然性\n\n"
              "> 报告日期：2026-12-14\n\n"
              "**结论**：Ⅲ 条件不齐　**瓶颈条件**：无\n\n"
              "## 十三、产业资本\n\n"
              "公司属于十五五规划重点产业，未来爆发可期。\n")
        probs, _ = L.lint_text(md, None)
        self.assertIn("W14", [p["code"] for p in probs])

    def test_policy_with_exposure_does_not_warn_w14(self):
        md = ("# 测试（002565）商业前景：证据与必然性\n\n"
              "> 报告日期：2026-12-14\n\n"
              "**结论**：Ⅲ 条件不齐　**瓶颈条件**：无\n\n"
              "## 十三、产业资本\n\n"
              "公司属于十五五规划重点产业，但相关收入占比仅 2%，无订单，属概念暴露。\n")
        probs, _ = L.lint_text(md, None)
        self.assertNotIn("W14", [p["code"] for p in probs])

    def test_capital_section_without_digits_warns_w10(self):
        md = ("# 测试（002565）商业前景：证据与必然性\n\n"
              "> 报告日期：2026-12-14\n\n"
              "**结论**：Ⅲ 条件不齐　**瓶颈条件**：无\n\n"
              "## 十三、产业资本\n\n"
              "| 日期 | 主体 | 动作 |\n|---|---|---|\n| 无 | 某主体 | 增持 |\n")
        probs, _ = L.lint_text(md, None)
        self.assertIn("W10", [p["code"] for p in probs])


class TestCapitalIndustry(CapitalCase):
    def test_peer_group_is_used(self):
        self.conn.execute(
            "INSERT INTO company(code,name,industry,peer_group,updated_at) "
            "VALUES('600328','中盐化工','纯碱','600409,000707',?)", (P.now(),))
        self.add(code="600409", actor="某同行", wallet="industrial", action="新建",
                 amount=8, status="计划", scope="industry", industry="纯碱")
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_capital_industry(argparse.Namespace(
                db=self.db, code="600328", industry=None, limit=20, json=False))
        out = buf.getvalue()
        self.assertIn("某同行", out)
        self.assertIn("加供给", out)


class TestCapitalCollector(unittest.TestCase):
    def test_keyword_query_dedupes_by_url(self):
        def fake_query(code, since, limit, tab, searchkey="", category=""):
            return {"announcements": [{
                "announcementTime": 1764547200000,
                "adjunctUrl": "finalpage/2026-12-01/123.PDF",
                "announcementTitle": f"{searchkey}公告",
                "announcementId": "123",
            }]}, "顺灏股份"

        with unittest.mock.patch.object(C, "cninfo_org", return_value=("org", "顺灏股份")), \
                unittest.mock.patch.object(C, "_cninfo_query", side_effect=fake_query):
            items = C.fetch_cninfo_capital("002565", "2025-01-01", 30)
        self.assertEqual(len(items), 1)          # 同一 PDF 只留一条
        self.assertEqual(items[0]["level"], "A")
        self.assertEqual(items[0]["source"], "巨潮·资本动作")
        self.assertIn(items[0]["tag"], C.CAPITAL_KEYWORDS)


if __name__ == "__main__":
    unittest.main()
