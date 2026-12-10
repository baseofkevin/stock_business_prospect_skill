# -*- coding: utf-8 -*-
"""零依赖冒烟测试：数据库、批量入库、报告渲染、采集解析。

运行：
    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import collect as C  # noqa: E402
import prospect_db as P  # noqa: E402
import report_html as R  # noqa: E402
import report_lint as L  # noqa: E402
import net_fetch as NF  # noqa: E402


class DbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "prospect.db")
        self.conn = P.connect(self.db)
        P.init_db(self.conn, quiet=True)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()


class TestIngestDir(DbCase):
    def test_ingest_dir_works_and_deduplicates(self):
        src = Path(self.tmp.name) / "资料"
        src.mkdir()
        (src / "a.md").write_text(
            "# 测试资料\n\n2026 年纯碱价格约 1200 元/吨，产能 100 万吨。\n",
            encoding="utf-8",
        )
        ns = argparse.Namespace(
            db=self.db, code="600328", dir=str(src), type="auto",
            level=None, recursive=False,
        )
        P.cmd_ingest_dir(ns)
        n = self.conn.execute(
            "SELECT COUNT(*) c FROM document WHERE code='600328'").fetchone()["c"]
        self.assertEqual(n, 1)

        # 再跑一次不能重复入库
        P.cmd_ingest_dir(ns)
        n2 = self.conn.execute(
            "SELECT COUNT(*) c FROM document WHERE code='600328'").fetchone()["c"]
        self.assertEqual(n2, 1)


class TestExportImport(DbCase):
    def test_export_restores_chain_and_snapshot(self):
        self.conn.execute(
            "INSERT INTO company(code,name,updated_at) VALUES('600328','中盐化工',?)",
            (P.now(),),
        )
        self.conn.execute(
            "INSERT INTO chain(code,key,name,premise,target_metric,target_date,status,"
            "confidence,created_at,updated_at) VALUES('600328','c1','链一','原话',"
            "'price','2027-12-31','观察中',50,?,?)", (P.now(), P.now()),
        )
        self.conn.execute(
            "INSERT INTO chain_node(chain_id,seq,name,kind,value,unit,source,level) "
            "SELECT id,1,'需求','demand',10,'万吨','测试','B' FROM chain WHERE key='c1'"
        )
        self.conn.commit()

        out = os.path.join(self.tmp.name, "dump.json")
        P.cmd_export(argparse.Namespace(db=self.db, code="600328", out=out))
        self.assertTrue(os.path.exists(out))

        db2 = os.path.join(self.tmp.name, "restored.db")
        P.cmd_import(argparse.Namespace(db=db2, input=out))
        conn2 = P.connect(db2)
        P.init_db(conn2, quiet=True)
        self.assertEqual(
            conn2.execute("SELECT COUNT(*) c FROM chain_node").fetchone()["c"], 1)
        conn2.close()


class TestReportHtml(unittest.TestCase):
    def test_semantic_rendering_and_url_safety(self):
        md = """# 测试公司（600000）商业前景：证据与必然性

> 报告日期：2026-12-02　数据截止：2026Q3

**结论**：Ⅲ 条件不齐　**瓶颈条件**：需求未验证

| 条件 | 状态 | 等级 |
|---|---|---|
| 需求 | 未满足 | C |

[危险链接](javascript:alert(1)) [正常链接](https://example.com/a?x=1&y=2)
"""
        doc, info = R.render(md)
        self.assertEqual(info["code"], "600000")
        self.assertEqual(info["verdict"], "Ⅲ")
        self.assertIn("verdict", doc)
        self.assertIn("s-no", doc)
        self.assertIn("g gC", doc)
        self.assertIn('href="#"', doc)
        self.assertIn("https://example.com/a?x=1&amp;y=2", doc)


class TestCollectParsers(unittest.TestCase):
    def test_em_ann_parser(self):
        fake = {"data": {"list": [{
            "art_code": "AN123", "title": "某公司2026年年度报告",
            "notice_date": "2026-11-01", "columns": [{"column_name": "年度报告"}],
            "codes": [{"short_name": "中盐化工"}],
        }]}}
        with patch.object(C, "jget", return_value=fake):
            rows = C.fetch_em_ann("600328", "2026-01-01", 10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["type"], "annual_report")
        self.assertEqual(rows[0]["level"], "A")
        self.assertIn("pdf.dfcfw.com", rows[0]["pdf"])



class TestConditions(DbCase):
    def _ns(self, **kw):
        base = dict(db=self.db, code="300470", exp="inc", seq=None,
                    statement="2027 年前增量收入占比达到 30%", category="商业",
                    status="未满足", evidence=None, level=None,
                    controllable=True, due="2027-04-30", note=None, force=False)
        base.update(kw)
        return argparse.Namespace(**base)

    def _doc(self, level="A"):
        self.conn.execute(
            "INSERT INTO document(code,doc_type,title,evidence_level,created_at) "
            "VALUES('300470','annual_report','2026半年报',?,?)",
            (level, P.now()))
        self.conn.commit()
        return self.conn.execute("SELECT MAX(id) m FROM document").fetchone()["m"]

    def test_add_set_and_history(self):
        did = self._doc("A")
        P.cmd_cond_add(self._ns(evidence=str(did)))
        c = self.conn.execute("SELECT * FROM condition").fetchone()
        self.assertEqual(c["status"], "未满足")
        self.assertEqual(c["level"], "A")
        self.assertEqual(c["evidence_ids"], str(did))

        P.cmd_cond_set(argparse.Namespace(
            db=self.db, id=c["id"], status="部分满足", evidence=str(did),
            level=None, due=None, note="半年报首次单列"))
        c2 = self.conn.execute("SELECT * FROM condition").fetchone()
        self.assertEqual(c2["status"], "部分满足")
        h = self.conn.execute("SELECT * FROM condition_check").fetchone()
        self.assertEqual((h["from_status"], h["to_status"]), ("未满足", "部分满足"))

    def test_delete_removes_history(self):
        did = self._doc("A")
        P.cmd_cond_add(self._ns(evidence=str(did)))
        P.cmd_cond_set(argparse.Namespace(
            db=self.db, id=1, status="已满足", evidence=None, level=None,
            due=None, note="ok"))
        P.cmd_cond_del(argparse.Namespace(db=self.db, id=1))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) c FROM condition").fetchone()["c"], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) c FROM condition_check").fetchone()["c"], 0)

    def test_untestable_is_rejected(self):
        import contextlib
        import io
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                P.cmd_cond_add(self._ns(statement="技术领先"))

    def test_weakest_level_wins(self):
        d1 = self._doc("A")
        d2 = self._doc("C")
        P.cmd_cond_add(self._ns(evidence=f"{d1},{d2}"))
        self.assertEqual(
            self.conn.execute("SELECT level FROM condition").fetchone()["level"], "C")


class TestFalsifiers(DbCase):
    def test_add_and_trigger(self):
        P.cmd_falsifier_add(argparse.Namespace(
            db=self.db, code="300470", exp="inc",
            statement="2027Q1 增量收入占比低于 15%",
            metric_key="segment_revenue_increment", op="低于",
            threshold=15.0, unit="%", due="2027-04-30"))
        f = self.conn.execute("SELECT * FROM falsifier").fetchone()
        self.assertEqual(f["triggered"], 0)
        P.cmd_falsifier_check(argparse.Namespace(
            db=self.db, id=f["id"], on=True, verdict=None, evidence=None))
        f2 = self.conn.execute("SELECT * FROM falsifier").fetchone()
        self.assertEqual(f2["triggered"], 1)
        self.assertEqual(f2["verdict"], "已触发")


class TestSnapshotConditions(DbCase):
    def test_condition_snapshot_diff_and_trend(self):
        import contextlib
        import io
        self.conn.execute(
            "INSERT INTO company(code,name,updated_at) VALUES('300470','中密控股',?)",
            (P.now(),))
        self.conn.execute(
            "INSERT INTO document(code,doc_type,title,evidence_level,created_at) "
            "VALUES('300470','annual_report','2026半年报','A',?)", (P.now(),))
        self.conn.commit()
        P.cmd_cond_add(argparse.Namespace(
            db=self.db, code="300470", exp="inc", seq=None,
            statement="2027 年前增量收入占比达到 30%", category="商业",
            status="未满足", evidence="1", level=None, controllable=True,
            due="2027-04-30", note=None, force=False))
        P.cmd_save_report(argparse.Namespace(
            db=self.db, code="300470", path=None, verdict="Ⅲ",
            conclusion="首版", changed_why="首版", no_snapshot=False))
        P.cmd_cond_set(argparse.Namespace(
            db=self.db, id=1, status="已满足", evidence="1", level=None,
            due=None, note="Q3 单列"))
        P.cmd_save_report(argparse.Namespace(
            db=self.db, code="300470", path=None, verdict="Ⅱ",
            conclusion="条件齐备", changed_why="Q3 单列", no_snapshot=False))

        n = self.conn.execute(
            "SELECT COUNT(*) c FROM report_snapshot WHERE kind='condition'").fetchone()["c"]
        self.assertEqual(n, 2)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            P.cmd_report_diff(argparse.Namespace(
                db=self.db, code="300470", from_id=None, to_id=None,
                threshold=5, limit=20))
            P.cmd_report_trend(argparse.Namespace(
                db=self.db, code="300470", limit=20))
        out = buf.getvalue()
        self.assertIn("必要条件迁移", out)
        self.assertIn("未满足 → 已满足", out)
        self.assertIn("必要条件轨迹", out)


class TestReportLint(unittest.TestCase):
    GOOD = """# 测试公司（600000）商业前景：证据与必然性

> 报告日期：2026-12-07　数据截止：2026Q3

**结论**：Ⅲ 条件不齐（缺第 2 条）　**瓶颈条件**：需求未验证

## 五、必要条件清单

| # | 条件 | 状态 | 等级 |
|---|---|---|---|
| 1 | 需求达到 10 万吨 | 已满足 | A |
| 2 | 产能投产 | 未满足 | C |

**反证清单**：
- 若价格跌破 7 万元/吨，则不成立
- 若季度收入连续两季下降 10%，则不成立
- 若客户认证未通过，则不成立

## 九、跟踪方案

| 指标 | 阈值 |
|---|---|
| 价格 | 低于 7 万元/吨 |
| 开工率 | 低于 70% |
| 库存天数 | 高于 30 天 |
| 出口量 | 同比下降 20% |
| 毛利率 | 低于 20% |
"""

    def test_good_report_passes(self):
        problems, info = L.lint_text(self.GOOD)
        self.assertEqual(info["errors"], 0, problems)

    def test_w9_missing_failure_premise(self):
        """判 Ⅲ 却没写失效前提 → W9；写了实质内容 → 不报；写「暂无」→ 仍报。"""
        problems, _ = L.lint_text(self.GOOD)
        self.assertIn("W9", {p["code"] for p in problems})

        with_premise = self.GOOD + """
## 十、本判断的失效前提

1. 档位依赖「2027 年产能投产」这一条，目前只有 C 级证据。
2. 我最没把握的是客户认证周期，公告里从未披露。
3. 若连续两季收入下滑 10%，本判断改判 Ⅳ。
"""
        problems, _ = L.lint_text(with_premise)
        self.assertNotIn("W9", {p["code"] for p in problems})

        placeholder = self.GOOD + "\n## 十、本判断的失效前提\n\n暂无\n"
        problems, _ = L.lint_text(placeholder)
        self.assertIn("W9", {p["code"] for p in problems})

    def test_missing_conclusion_and_thin_falsifiers(self):
        import report_lint as L
        bad = "# 测试（600000）\n\n只写了观点，没有结论段。\n\n**反证清单**：\n- 一条\n"
        problems, info = L.lint_text(bad)
        codes = {p["code"] for p in problems}
        self.assertIn("E1", codes)
        self.assertIn("E2", codes)
        self.assertGreaterEqual(info["errors"], 2)

class TestCninfoParsers(unittest.TestCase):
    def test_items_strip_tags_and_keep_a_level(self):
        js = {"announcements": [{
            "announcementTitle": "<em>调研</em>纪要：2026年11月16日",
            "announcementTime": 1794822134000,
            "adjunctUrl": "finalpage/2026-11-16/1.PDF",
            "announcementId": "123",
        }]}
        rows = C._cninfo_items(js, "300470", "中密控股", "2026-01-01", 10,
                               "research", "巨潮·调研纪要")
        self.assertEqual(len(rows), 1)
        self.assertNotIn("<em>", rows[0]["title"])
        self.assertEqual(rows[0]["date"], "2026-11-16")
        self.assertEqual(rows[0]["type"], "research")
        self.assertEqual(rows[0]["level"], "A")
        self.assertIn("static.cninfo.com.cn", rows[0]["pdf"])

    def test_items_drop_old_and_limited(self):
        js = {"announcements": [
            {"announcementTitle": "旧", "announcementTime": 1577836800000,
             "adjunctUrl": "a.PDF", "announcementId": "1"},
            {"announcementTitle": "新", "announcementTime": 1794822134000,
             "adjunctUrl": "b.PDF", "announcementId": "2"},
        ]}
        rows = C._cninfo_items(js, "300470", "中密控股", "2026-01-01", 10,
                               "announcement", "巨潮")
        self.assertEqual([r["title"] for r in rows], ["中密控股：新"])


class TestVerify(DbCase):
    def _run(self, code="000001", md=None):
        ns = argparse.Namespace(db=self.db, code=code, md=md,
                                conflict=10.0, hard=50.0, limit=50)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_verify(ns)
        return buf.getvalue()

    def test_conflict_and_unit_conflict(self):
        P.record_metric(self.conn, "000001", "price", "2026-11", 100.0,
                        unit="元/吨", source="A", level="B", basis="含税")
        P.record_metric(self.conn, "000001", "price", "2026-11", 200.0,
                        unit="元/吨", source="B", level="B", basis="含税")
        P.record_metric(self.conn, "000001", "output", "2026-11", 10.0,
                        unit="万吨", source="A", level="B")
        P.record_metric(self.conn, "000001", "output", "2026-11", 100.0,
                        unit="吨", source="B", level="B")
        self.conn.commit()
        out = self._run()
        self.assertIn("冲突 1", out)
        self.assertIn("66.7%", out)
        self.assertIn("单位冲突 1", out)
        self.assertIn("先统一单位", out)

    def test_similar_documents(self):
        for src in ("巨潮", "东财公告"):
            self.conn.execute(
                "INSERT INTO document(code,doc_type,title,source,evidence_level,created_at) "
                "VALUES('000001','annual_report','某公司2025年年度报告',?, 'A', ?)",
                (src, P.now()))
        self.conn.commit()
        out = self._run()
        self.assertIn("疑似同一事实多报", out)
        self.assertIn("相似度 1.00", out)

    def test_citation_missing_and_e_level(self):
        self.conn.execute(
            "INSERT INTO document(code,doc_type,title,source,evidence_level,created_at) "
            "VALUES('000001','note','E级传闻','网络','E',?)", (P.now(),))
        self.conn.commit()
        did = self.conn.execute("SELECT MAX(id) m FROM document").fetchone()["m"]
        path = Path(self.tmp.name) / "r.md"
        path.write_text(f"结论引用 doc #{did}，另引 doc #99999。", encoding="utf-8")
        out = self._run(md=[str(path)])
        self.assertIn("E 级，不能进结论", out)
        self.assertIn("引用的资料不存在", out)
        self.assertIn("问题 2 条", out)

    def test_backfill_old_metric_into_obs(self):
        self.conn.execute(
            "INSERT INTO metric(code,metric_key,period,value,unit,source,evidence_level,created_at) "
            "VALUES('000001','price','2026-11',100.0,'元/吨','老库','B',?)", (P.now(),))
        self.conn.execute("DELETE FROM metric_obs")
        self.conn.execute("PRAGMA user_version=0")
        self.conn.commit()
        P.init_db(self.conn, quiet=True)
        n = self.conn.execute("SELECT COUNT(*) c FROM metric_obs").fetchone()["c"]
        self.assertEqual(n, 1)


class TestBaseRate(DbCase):
    def _add(self, **kw):
        ns = argparse.Namespace(
            db=self.db, code=kw.get("code"), scope=kw.get("scope", "纯碱扩产"),
            statement=kw.get("statement", "同类项目 3 年内达产比例"),
            sample_n=kw.get("sample_n", 24), rate=kw.get("rate", 41.7),
            period=kw.get("period", "2010-2025"), source=kw.get("source", "协会"),
            level=kw.get("level", "B"), doc=kw.get("doc"), note=kw.get("note"))
        P.cmd_base_rate_add(ns)

    def test_add_and_list(self):
        self._add(code="600328")
        rows = self.conn.execute("SELECT * FROM base_rate").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sample_n"], 24)
        self.assertAlmostEqual(rows[0]["rate"], 41.7)

    def test_rejects_bad_sample_and_rate(self):
        with self.assertRaises(SystemExit):
            self._add(sample_n=0)
        with self.assertRaises(SystemExit):
            self._add(rate=101)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) c FROM base_rate").fetchone()["c"], 0)

    def test_list_includes_industry_wide(self):
        self._add(code=None)
        self._add(code="600328")
        ns = argparse.Namespace(db=self.db, code="600328", scope=None, limit=50)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_base_rate_list(ns)
        out = buf.getvalue()
        self.assertIn("基率 2 条", out)
        self.assertIn("全行业", out)


class TestBaseRateLint(unittest.TestCase):
    def test_missing_base_rate_warns(self):
        problems, _ = L.lint_text(TestReportLint.GOOD)
        self.assertIn("W7", {p["code"] for p in problems})

    def test_numeric_base_rate_passes(self):
        md = TestReportLint.GOOD + """
## 七、基率对照

| 参照类 | 样本数 | 成功率 |
|---|---|---|
| 纯碱扩产 3 年达产 | 24 | 41.7% |
"""
        problems, _ = L.lint_text(md)
        self.assertNotIn("W7", {p["code"] for p in problems})

    def test_explicit_no_base_rate_passes(self):
        md = TestReportLint.GOOD + "\n未取得失败者基率：行业无公开统计。\n"
        problems, _ = L.lint_text(md)
        self.assertNotIn("W7", {p["code"] for p in problems})


class TestImplied(DbCase):
    def _run(self, **kw):
        ns = argparse.Namespace(
            db=self.db, code=kw.get("code", "000001"),
            mcap=kw.get("mcap"), price=kw.get("price"), shares=kw.get("shares"),
            net_profit=kw.get("net_profit"), years=kw.get("years", 3),
            pe_cycle=kw.get("pe_cycle", 10), pe_neutral=kw.get("pe_neutral", 20),
            pe_growth=kw.get("pe_growth", 40),
            unit_profit=kw.get("unit_profit"), unit_profit_unit=kw.get("unit_profit_unit", "亿元/万吨"),
            consumption=kw.get("consumption"), industry_demand=kw.get("industry_demand"),
            demand_basis=kw.get("demand_basis", "raw"))
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_implied(ns)
        return buf.getvalue()

    def test_manual_scenarios_and_story_premium(self):
        out = self._run(mcap=100, net_profit=2, unit_profit=0.5,
                        consumption=2, industry_demand=100)
        self.assertIn("10.00", out)          # 周期 PE 10 → 隐含净利 10
        self.assertIn("2.50", out)           # 成长 PE 40 → 隐含净利 2.5
        self.assertIn("故事溢价 = 市值 − 周期锚：80.00", out)
        self.assertIn("占行业需求（%）", out)
        self.assertIn("40.0", out)           # 周期原料需求 40 / 行业 100
        self.assertIn("是正常化的 1.2 倍", out)

    def test_db_mcap_and_annual_average(self):
        self.conn.execute(
            "INSERT INTO metric(code,metric_key,period,value,unit,source,evidence_level,created_at) "
            "VALUES('000001','mcap','2026-12-02',50,'亿元','行情','B',?)", (P.now(),))
        for y, v in ((2023, 1.0), (2024, 2.0), (2025, 3.0)):
            self.conn.execute(
                "INSERT INTO metric(code,metric_key,period,value,unit,source,evidence_level,created_at) "
                "VALUES('000001','net_profit',?,?,'亿元','年报','A',?)",
                (str(y), v, P.now()))
        self.conn.commit()
        out = self._run()
        self.assertIn("市值：50.00 亿元", out)
        self.assertIn("正常化净利：2.00 亿元", out)
        self.assertIn("2023–2025 年均", out)

    def test_price_shares_and_yuan_per_ton(self):
        out = self._run(price=10, shares=10, net_profit=2, unit_profit=500,
                        unit_profit_unit="元/吨")
        self.assertIn("10 元 × 10 亿股", out)
        self.assertIn("= 0.05 亿元/万吨", out)
        self.assertIn("100.00", out)         # 成长 PE 40 → 2.5 亿 / 0.05 = 50；周期 10 → 10/0.05=200

    def test_missing_inputs_error(self):
        with self.assertRaises(SystemExit):
            self._run()

    def test_negative_profit_warns(self):
        out = self._run(mcap=100, net_profit=-1)
        self.assertIn("PE 锚与故事溢价不具意义", out)


class TestScenario(DbCase):
    def _add(self, **kw):
        ns = argparse.Namespace(
            db=self.db, code=kw.get("code", "300470"), kind=kw.get("kind", "中性"),
            trigger=kw.get("trigger", "价格企稳，收入个位数增长"),
            profit=kw.get("profit", 4.0), pe=kw.get("pe", 18.0),
            prob=kw.get("prob", 50.0), doc=kw.get("doc"), note=kw.get("note"))
        P.cmd_scenario_add(ns)

    def test_add_and_list_range(self):
        self._add(kind="悲观", profit=2, pe=10, prob=25)
        self._add(kind="中性", profit=4, pe=18, prob=50)
        self._add(kind="乐观", profit=6, pe=30, prob=25)
        ns = argparse.Namespace(db=self.db, code="300470")
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_scenario_list(ns)
        out = buf.getvalue()
        self.assertIn("区间：20–180 亿元", out)
        self.assertIn("概率合计：100%", out)
        self.assertIn("未校准主观概率", out)

    def test_upsert_same_kind(self):
        self._add(prob=40)
        self._add(profit=5, prob=60)
        rows = self.conn.execute("SELECT * FROM scenario WHERE code='300470'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["profit"], 5)
        self.assertEqual(rows[0]["probability"], 60)

    def test_probability_sum_warning(self):
        self._add(kind="悲观", prob=50)
        self._add(kind="乐观", prob=30)
        ns = argparse.Namespace(db=self.db, code="300470")
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_scenario_list(ns)
        self.assertIn("不等于 100%", buf.getvalue())

    def test_rejects_bad_probability(self):
        with self.assertRaises(SystemExit):
            self._add(prob=120)


class TestScenarioLint(unittest.TestCase):
    def test_scenario_without_label_warns(self):
        md = TestReportLint.GOOD + "\n## 情景与概率\n\n悲观 30%。\n"
        problems, _ = L.lint_text(md)
        self.assertIn("W8", {p["code"] for p in problems})

    def test_scenario_with_label_passes(self):
        md = TestReportLint.GOOD + "\n## 情景与概率\n\n悲观 30%（未校准主观概率）。\n"
        problems, _ = L.lint_text(md)
        self.assertNotIn("W8", {p["code"] for p in problems})


class TestConsensus(unittest.TestCase):
    JS = {
        "yctj_chart": [
            {"YEAR": 2025, "YEAR_MARK": "A", "EPS": 1.5,
             "PARENT_NETPROFIT": 1.5e8, "PE": 20, "SECURITY_NAME_ABBR": "测试"},
            {"YEAR": 2026, "YEAR_MARK": "E", "EPS": 2.0,
             "PARENT_NETPROFIT": 2.0e8, "PE": 15, "SECURITY_NAME_ABBR": "测试"},
            {"YEAR": 2027, "YEAR_MARK": "E", "EPS": 2.5,
             "PARENT_NETPROFIT": 2.5e8, "PE": 12, "SECURITY_NAME_ABBR": "测试"},
        ],
        "jgyc": [{"PUBLISH_DATE": "2026-11-30 00:00:00"},
                 {"PUBLISH_DATE": "2026-12-07 00:00:00"}],
    }

    def test_parser_only_forecast_years(self):
        rows = C._consensus_rows(self.JS)
        self.assertEqual([r["period"] for r in rows], ["2026-12-31", "2027-12-31"])
        self.assertEqual(rows[0]["asof"], "2026-12-07")
        self.assertAlmostEqual(rows[0]["metrics"]["consensus_net_profit"][0], 2.0)
        self.assertAlmostEqual(rows[0]["metrics"]["consensus_eps"][0], 2.0)

    def test_target_price_average_and_sparse(self):
        js = {"data": [
            {"publishDate": "2026-05-01", "indvAimPriceT": 12,
             "indvAimPriceL": 10, "orgSName": "A"},
            {"publishDate": "2026-04-01", "indvAimPriceT": None,
             "indvAimPriceL": None, "orgSName": "B"},
        ]}
        t = C._target_from_reports(js)
        self.assertAlmostEqual(t["value"], 11.0)
        self.assertEqual(t["n"], 1)
        self.assertEqual(t["period"], "2026-05-01")
        self.assertIsNone(C._target_from_reports({"data": []}))

    def test_store_is_c_level_and_protects_a(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = P.connect(os.path.join(tmp.name, "c.db"))
        P.init_db(conn, quiet=True)
        P.record_metric(conn, "000001", "consensus_net_profit", "2026-12-31",
                        9.9, unit="亿元", source="手工", level="A")
        conn.commit()
        rows = C._consensus_rows(self.JS)
        st = C.store_consensus(conn, "000001", rows)
        main = conn.execute(
            "SELECT value,evidence_level,source FROM metric "
            "WHERE code='000001' AND metric_key='consensus_net_profit' "
            "AND period='2026-12-31'").fetchone()
        self.assertAlmostEqual(main["value"], 9.9)
        self.assertEqual(main["evidence_level"], "A")
        self.assertEqual(st["skip"], 1)   # 2026 年那条被保护
        self.assertGreaterEqual(st["new"], 1)


class TestImpliedConsensus(DbCase):
    def test_shows_consensus_line(self):
        self.conn.execute(
            "INSERT INTO metric(code,metric_key,period,value,unit,source,evidence_level,created_at) "
            "VALUES('000001','consensus_net_profit','2026-12-31',8.5,'亿元','东财一致预期','C',?)",
            (P.now(),))
        self.conn.commit()
        ns = argparse.Namespace(
            db=self.db, code="000001", mcap=100, price=None, shares=None,
            net_profit=2, years=3, pe_cycle=10, pe_neutral=20, pe_growth=40,
            unit_profit=None, unit_profit_unit="亿元/万吨", consumption=None,
            industry_demand=None, demand_basis="raw", no_consensus=False)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_implied(ns)
        out = buf.getvalue()
        self.assertIn("一致预期净利（C）", out)
        self.assertIn("8.50 亿", out)


class _FakeHeaders(dict):
    def get_content_charset(self):
        return "utf-8"


class _FakeResponse:
    def __init__(self, body=b"ok", status=200, headers=None, url="https://example.com/x"):
        self.body = body
        self.status = status
        self.headers = _FakeHeaders(headers or {})
        self._url = url

    def read(self):
        return self.body

    def geturl(self):
        return self._url

    def close(self):
        pass


class TestNetFetch(unittest.TestCase):
    def _fetcher(self, outcomes, **kw):
        self.calls = 0
        self.sleeps = []

        def opener(req, timeout=None, context=None):
            self.calls += 1
            out = outcomes.pop(0)
            if isinstance(out, BaseException):
                raise out
            return out

        return NF.Fetcher(opener=opener, sleep=self.sleeps.append,
                          min_interval=0, retries=kw.pop("retries", 2),
                          health=kw.pop("health", False), **kw)

    def test_retries_429_then_succeeds(self):
        req = urllib.error.HTTPError("https://example.com/x", 429,
                                     "Too Many Requests", _FakeHeaders(), None)
        f = self._fetcher([req, _FakeResponse(b"ok")], retries=1)
        r = f.fetch("https://example.com/x")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.attempts, 2)
        self.assertEqual(self.calls, 2)
        self.assertTrue(self.sleeps)

    def test_404_is_permanent(self):
        req = urllib.error.HTTPError("https://example.com/x", 404,
                                     "Not Found", _FakeHeaders(), None)
        f = self._fetcher([req, _FakeResponse(b"should not use")])
        with self.assertRaises(NF.FetchError) as cm:
            f.fetch("https://example.com/x")
        self.assertFalse(cm.exception.transient)
        self.assertEqual(self.calls, 1)

    def test_gzip_decoded(self):
        raw = gzip.compress("中文".encode("utf-8"))
        f = self._fetcher([_FakeResponse(raw, headers={"Content-Encoding": "gzip"})],
                          retries=0)
        r = f.fetch("https://example.com/x")
        self.assertEqual(r.body.decode("utf-8"), "中文")

    def test_health_records_success_and_failure(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = P.connect(os.path.join(tmp.name, "h.db"))
        P.init_db(conn, quiet=True)
        req = urllib.error.HTTPError("https://example.com/x", 500,
                                     "Server Error", _FakeHeaders(), None)
        f = self._fetcher([req], retries=0, health=True)
        f.conn = conn
        with self.assertRaises(NF.FetchError):
            f.fetch("https://example.com/x", source="测试源")
        row = conn.execute("SELECT * FROM source_health WHERE source='测试源'").fetchone()
        self.assertEqual(row["ok"], 0)
        self.assertEqual(row["total_fail"], 1)
        self.assertEqual(row["consecutive_fail"], 1)

        f_bad = self._fetcher([req], retries=0, health=True)
        f_bad.conn = conn
        with self.assertRaises(NF.FetchError):
            f_bad.fetch("https://example.com/x", source="测试源")
        row = conn.execute("SELECT * FROM source_health WHERE source='测试源'").fetchone()
        self.assertEqual(row["total_fail"], 2)
        self.assertEqual(row["consecutive_fail"], 2)

        f2 = self._fetcher([_FakeResponse(b"ok")], retries=0, health=True)
        f2.conn = conn
        f2.fetch("https://example.com/x", source="测试源")
        row = conn.execute("SELECT * FROM source_health WHERE source='测试源'").fetchone()
        self.assertEqual(row["ok"], 1)
        self.assertEqual(row["consecutive_fail"], 0)
        self.assertEqual(row["total_ok"], 1)
        self.assertGreaterEqual(row["avg_ms"], 0)


class TestSourceHealth(DbCase):
    def test_cli_shows_ok_and_failed(self):
        self.conn.execute(
            "INSERT INTO source_health(source,host,ok,attempts,total_ok,total_fail,"
            "consecutive_fail,last_ok_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("东财F10", "emweb.securities.eastmoney.com", 1, 1, 5, 0, 0,
             P.now(), P.now()))
        self.conn.execute(
            "INSERT INTO source_health(source,host,ok,attempts,total_ok,total_fail,"
            "consecutive_fail,last_error,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("巨潮", "www.cninfo.com.cn", 0, 3, 0, 3, 3,
             "HTTP 503 Service Unavailable", P.now()))
        self.conn.commit()
        ns = argparse.Namespace(db=self.db, json=False, stale_hours=24)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_source_health(ns)
        out = buf.getvalue()
        self.assertIn("✅ 正常", out)
        self.assertIn("⛔ 连续失败", out)
        self.assertIn("HTTP 503", out)


class TestIndex(DbCase):
    def _seed(self):
        c = self.conn
        c.execute("INSERT INTO company(code,name,updated_at) VALUES('600328','中盐化工',?)",
                  (P.now(),))
        c.execute("INSERT INTO report(code,path,verdict,conclusion,generated_at) "
                  "VALUES('600328','/tmp/r.md','Ⅲ','测试结论',?)", ("2026-05-01 10:00:00",))
        c.execute("INSERT INTO condition(code,exp_key,seq,statement,status,due_date,"
                  "created_at,updated_at) VALUES('600328','t',1,'条件一','未满足',"
                  "'2026-06-01',?,?)", (P.now(), P.now()))
        c.execute("INSERT INTO condition(code,exp_key,seq,statement,status,"
                  "created_at,updated_at) VALUES('600328','t',2,'条件二','已满足',?,?)",
                  (P.now(), P.now()))
        c.execute("INSERT INTO tracking(code,metric_key,threshold,breached,created_at) "
                  "VALUES('600328','price','<100',1,?)", (P.now(),))
        c.execute("INSERT INTO falsifier(code,exp_key,statement,due_date,triggered,created_at) "
                  "VALUES('600328','t','反证一','2026-06-01',0,?)", (P.now(),))
        c.execute("INSERT INTO document(code,title,evidence_level,created_at) "
                  "VALUES('600328','公告','A',?)", (P.now(),))
        c.execute("INSERT INTO metric(code,metric_key,period,value,unit,source,"
                  "evidence_level,created_at) VALUES('600328','price','2026-05-01',"
                  "90,'元','手工','A',?)", (P.now(),))
        c.commit()

    def test_json_has_global_view(self):
        self._seed()
        ns = argparse.Namespace(db=self.db, code=None, stale_days=90, json=True)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_index(ns)
        d = json.loads(buf.getvalue())
        self.assertEqual(d["summary"]["companies"], 1)
        self.assertEqual(d["summary"]["no_report"], 0)
        self.assertEqual(d["summary"]["unmet_total"], 1)
        self.assertEqual(d["summary"]["breached_companies"], 1)
        item = d["companies"][0]
        self.assertEqual(item["report"]["verdict"], "Ⅲ")
        self.assertEqual(item["conditions"]["total"], 2)
        self.assertEqual(item["conditions"]["unmet"], 1)
        self.assertTrue(any(f.startswith("report_stale:") for f in item["flags"]))

    def test_human_table_and_code_filter(self):
        self._seed()
        ns = argparse.Namespace(db=self.db, code="600328", stale_days=90, json=False)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_index(ns)
        out = buf.getvalue()
        self.assertIn("600328", out)
        self.assertIn("未满足/条件", out)
        self.assertIn("report_stale:", out)


class TestPendingJson(DbCase):
    def _seed(self):
        c = self.conn
        c.execute("INSERT INTO event(code,event_date,event_type,title,verified,created_at) "
                  "VALUES('600328','2026-01-01','narrative','事件一',0,?)", (P.now(),))
        c.execute("INSERT INTO thesis(code,thesis_key,statement,status,confidence,created_at,"
                  "updated_at) VALUES('600328','t1','论题一','unverified',50,?,?)",
                  (P.now(), P.now()))
        c.execute("INSERT INTO tracking(code,metric_key,threshold,breached,created_at) "
                  "VALUES('600328','price','<100',1,?)", (P.now(),))
        c.execute("INSERT INTO condition(code,exp_key,seq,statement,status,due_date,"
                  "created_at,updated_at) VALUES('600328','t',1,'条件一','未满足',"
                  "'2026-01-01',?,?)", (P.now(), P.now()))
        c.execute("INSERT INTO falsifier(code,exp_key,statement,due_date,triggered,created_at) "
                  "VALUES('600328','t','反证一','2026-01-01',0,?)", (P.now(),))
        for src, val in (("源A", 10.0), ("源B", 100.0)):
            c.execute("INSERT INTO metric_obs(code,metric_key,period,value,unit,source,"
                      "evidence_level,basis,created_at) VALUES('600328','price','2026-01-01',"
                      "?, '元', ?, 'B', '', ?)", (val, src, P.now()))
        c.commit()

    def test_pending_json_has_all_sections(self):
        self._seed()
        ns = argparse.Namespace(db=self.db, json=True)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_pending(ns)
        d = json.loads(buf.getvalue())
        self.assertEqual(d["summary"]["events"], 1)
        self.assertEqual(d["summary"]["theses"], 1)
        self.assertEqual(d["summary"]["tracking_breached"], 1)
        self.assertEqual(d["summary"]["conditions_blocking"], 1)
        self.assertEqual(d["summary"]["falsifiers_due"], 1)
        self.assertEqual(d["summary"]["metric_conflicts"], 1)
        self.assertEqual(d["metric_conflicts"][0]["status"], "conflict")
        self.assertEqual(len(d["metric_conflicts"][0]["observations"]), 2)


class TestReportsJson(DbCase):
    def test_reports_json(self):
        self.conn.execute(
            "INSERT INTO report(code,path,verdict,conclusion,generated_at) "
            "VALUES('600328','/tmp/r.md','Ⅱ','结论',?)", (P.now(),))
        self.conn.commit()
        ns = argparse.Namespace(db=self.db, code="600328", limit=20, json=True)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_reports(ns)
        d = json.loads(buf.getvalue())
        self.assertEqual(d[0]["code"], "600328")
        self.assertEqual(d[0]["verdict"], "Ⅱ")


class TestReadOnlyJson(DbCase):
    def _seed(self):
        c = self.conn
        c.execute("INSERT INTO company(code,name,main_business,updated_at) "
                  "VALUES('600328','中盐化工','纯碱',?)", (P.now(),))
        c.execute("INSERT INTO document(code,title,content,tags,evidence_level,"
                  "channel,created_at) VALUES('600328','纯碱公告','纯碱扩产','纯碱,产能',"
                  "'A','公告',?)", (P.now(),))
        c.execute("INSERT INTO thesis(code,thesis_key,statement,status,confidence,"
                  "created_at,updated_at) VALUES('600328','t1','纯碱景气持续',"
                  "'unverified',50,?,?)", (P.now(), P.now()))
        c.execute("INSERT INTO condition(code,exp_key,seq,statement,status,due_date,"
                  "created_at,updated_at) VALUES('600328','t',1,'条件一','未满足',"
                  "'2026-01-01',?,?)", (P.now(), P.now()))
        c.execute("INSERT INTO scenario(code,kind,trigger,profit,pe,value,probability,"
                  "created_at) VALUES('600328','中性','价格持平',10,15,150,100,?)",
                  (P.now(),))
        c.commit()

    def _run(self, func, **kw):
        ns = argparse.Namespace(db=self.db, **kw)
        buf = io.StringIO()
        with redirect_stdout(buf):
            func(ns)
        return buf.getvalue()

    def test_parser_accepts_json_for_query_commands(self):
        p = P.build_parser()
        for cmd in ("profile", "browse", "docs", "tags", "search", "series",
                    "metrics", "events", "theses", "thesis-detail", "tracking",
                    "cond-list", "cond-gap", "falsifier-list", "base-rate-list",
                    "scenario-list", "chain-list", "chain-show",
                    "chain-timeline", "stats", "report-show"):
            if cmd in ("profile", "search", "series", "theses", "thesis-detail",
                       "metrics", "events", "tracking", "cond-list", "cond-gap",
                       "falsifier-list", "base-rate-list", "scenario-list",
                       "report-show"):
                base = [cmd, "--json", "--code", "600328"]
                if cmd == "search":
                    base += ["query"]
                if cmd == "series":
                    base = [cmd, "--code", "600328", "--key", "price", "--json"]
                if cmd in ("thesis-detail", "report-show"):
                    base = [cmd, "--id", "1", "--json"]
            else:
                base = [cmd, "--json"]
            try:
                p.parse_args(base)
            except SystemExit:
                self.fail(f"{cmd} 不接受 --json: {base}")

    def test_profile_json(self):
        self._seed()
        d = json.loads(self._run(P.cmd_profile, code="600328", json=True))
        self.assertEqual(d["code"], "600328")
        self.assertEqual(d["main_business"], "纯碱")

    def test_theses_and_search_json(self):
        self._seed()
        d = json.loads(self._run(P.cmd_theses, code="600328", json=True))
        self.assertEqual(d[0]["statement"], "纯碱景气持续")
        d = json.loads(self._run(P.cmd_search, query="纯碱", code="600328",
                                 limit=10, debug=False, json=True))
        self.assertEqual(d["query"], "纯碱")
        self.assertGreaterEqual(d["count"], 1)

    def test_browse_and_cond_gap_json(self):
        self._seed()
        d = json.loads(self._run(P.cmd_browse, code="600328", recent=3, json=True))
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["channels"][0]["channel"], "公告")
        d = json.loads(self._run(P.cmd_cond_gap, code="600328", exp=None, json=True))
        self.assertEqual(d["gaps"], 1)
        self.assertTrue(d["conditions"][0]["reasons"])

    def test_gap_json(self):
        self._seed()
        d = json.loads(self._run(P.cmd_gap, code=None, json=True))
        self.assertEqual(d["companies"][0]["code"], "600328")
        self.assertEqual(d["companies"][0]["documents_total"], 1)
        self.assertIsInstance(d["companies"][0]["fixes"], list)

    def test_report_show_json(self):
        self._seed()
        rid = self.conn.execute(
            "INSERT INTO report(code,path,verdict,conclusion,generated_at) "
            "VALUES('600328','/tmp/r.md','Ⅲ','结论',?)", (P.now(),)).lastrowid
        self.conn.commit()
        d = json.loads(self._run(P.cmd_report_show, id=rid, json=True))
        self.assertEqual(d["report"]["verdict"], "Ⅲ")
        self.assertEqual(d["snapshots"], [])

    def test_scenario_json(self):
        self._seed()
        d = json.loads(self._run(P.cmd_scenario_list, code="600328", json=True))
        self.assertEqual(d["probability_total"], 100)
        self.assertEqual(d["range"]["low"], 150)


if __name__ == "__main__":
    unittest.main()

class TestFinance(DbCase):
    def _metric(self, key, period, value, unit="元", level="B", source="东财F10"):
        self.conn.execute(
            "INSERT INTO metric(code,metric_key,period,value,unit,source,evidence_level,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("000001", key, period, value, unit, source, level, P.now()))
        self.conn.commit()

    def test_fin_metrics_mapping(self):
        lr = {"OPERATE_INCOME": 1000.0, "OPERATE_COST": 600.0,
              "PARENT_NETPROFIT": 100.0, "DEDUCT_PARENT_NETPROFIT": 90.0}
        bs = {"ACCOUNTS_RECE": 200.0, "INVENTORY": 150.0, "TOTAL_ASSETS": 2000.0,
              "TOTAL_LIABILITIES": 800.0, "TOTAL_PARENT_EQUITY": 1200.0}
        cf = {"NETCASH_OPERATE": 120.0, "CONSTRUCT_LONG_ASSET": 50.0, "FA_IR_DEPR": 30.0}
        m = C._fin_metrics(lr, bs, cf)
        self.assertEqual(m["gross_profit"][0], 400.0)
        self.assertAlmostEqual(m["gross_margin"][0], 40.0)
        self.assertEqual(m["fcf"][0], 70.0)
        self.assertEqual(m["receivables"][0], 200.0)
        self.assertEqual(m["depreciation"][0], 30.0)

    def test_fin_metrics_falls_back_to_total_income(self):
        m = C._fin_metrics({"OPERATE_INCOME": None, "TOTAL_OPERATE_INCOME": 50.0,
                            "OPERATE_COST": 30.0}, None, None)
        self.assertEqual(m["revenue"][0], 50.0)
        self.assertEqual(m["gross_profit"][0], 20.0)

    def test_check_fin_flags_and_gaps(self):
        for i, y in enumerate(("2023", "2024", "2025")):
            rev = (100.0, 110.0, 121.0)[i] * 1e8
            cost = (70.0, 78.0, 89.0)[i] * 1e8
            gp = rev - cost
            self._metric("revenue", f"{y}-12-31", rev)
            self._metric("operating_cost", f"{y}-12-31", cost)
            self._metric("gross_profit", f"{y}-12-31", gp)
            self._metric("gross_margin", f"{y}-12-31", gp / rev * 100, "%")
            self._metric("net_profit", f"{y}-12-31", (10.0, 11.0, 10.0)[i] * 1e8)
            self._metric("ocf", f"{y}-12-31", (8.0, 9.0, 5.0)[i] * 1e8)
            self._metric("capex", f"{y}-12-31", (5.0, 6.0, 7.0)[i] * 1e8)
            self._metric("fcf", f"{y}-12-31", (3.0, 3.0, -2.0)[i] * 1e8)
            self._metric("receivables", f"{y}-12-31", (20.0, 25.0, 40.0)[i] * 1e8)
            self._metric("inventory", f"{y}-12-31", (15.0, 18.0, 21.0)[i] * 1e8)
            self._metric("depreciation", f"{y}-12-31", (4.0, 4.5, 5.0)[i] * 1e8, level="A")
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_check_fin(argparse.Namespace(db=self.db, code="000001", years=5))
        out = buf.getvalue()
        for sec in ("①", "②", "③", "④", "⑤"):
            self.assertIn(sec, out)
        self.assertIn("增收不增利", out)
        self.assertIn("应收增速快于收入", out)
        self.assertIn("资本开支超过经营现金流", out)
        self.assertIn("量价拆分：【缺口】", out)
        self.assertIn("需要人工补的", out)

    def test_accepts_year_only_period(self):
        self._metric("revenue", "2024", 90.0e8)
        self._metric("revenue", "2025", 100.0e8)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_check_fin(argparse.Namespace(db=self.db, code="000001", years=5))
        out = buf.getvalue()
        self.assertIn("2025 营业收入 100.00 亿", out)
        self.assertIn("同比 +11.11%", out)

    def test_store_finance_does_not_overwrite_a_level(self):
        self._metric("revenue", "2025-12-31", 999.0, level="A", source="手工")
        rows = [{"period": "2025-12-31", "name": "测试",
                 "metrics": {"revenue": (100.0, "元")}}]
        st = C.store_finance(self.conn, "000001", rows)
        self.assertEqual(st["skip"], 1)
        v = self.conn.execute(
            "SELECT value FROM metric WHERE code='000001' AND metric_key='revenue'"
        ).fetchone()["value"]
        self.assertEqual(v, 999.0)


class TestVerify(DbCase):
    def _run(self, code="000001", md=None):
        ns = argparse.Namespace(db=self.db, code=code, md=md,
                                conflict=10.0, hard=50.0, limit=50)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_verify(ns)
        return buf.getvalue()

    def test_conflict_and_unit_conflict(self):
        P.record_metric(self.conn, "000001", "price", "2026-11", 100.0,
                        unit="元/吨", source="A", level="B", basis="含税")
        P.record_metric(self.conn, "000001", "price", "2026-11", 200.0,
                        unit="元/吨", source="B", level="B", basis="含税")
        P.record_metric(self.conn, "000001", "output", "2026-11", 10.0,
                        unit="万吨", source="A", level="B")
        P.record_metric(self.conn, "000001", "output", "2026-11", 100.0,
                        unit="吨", source="B", level="B")
        self.conn.commit()
        out = self._run()
        self.assertIn("冲突 1", out)
        self.assertIn("66.7%", out)
        self.assertIn("单位冲突 1", out)
        self.assertIn("先统一单位", out)

    def test_similar_documents(self):
        for src in ("巨潮", "东财公告"):
            self.conn.execute(
                "INSERT INTO document(code,doc_type,title,source,evidence_level,created_at) "
                "VALUES('000001','annual_report','某公司2025年年度报告',?, 'A', ?)",
                (src, P.now()))
        self.conn.commit()
        out = self._run()
        self.assertIn("疑似同一事实多报", out)
        self.assertIn("相似度 1.00", out)

    def test_citation_missing_and_e_level(self):
        self.conn.execute(
            "INSERT INTO document(code,doc_type,title,source,evidence_level,created_at) "
            "VALUES('000001','note','E级传闻','网络','E',?)", (P.now(),))
        self.conn.commit()
        did = self.conn.execute("SELECT MAX(id) m FROM document").fetchone()["m"]
        path = Path(self.tmp.name) / "r.md"
        path.write_text(f"结论引用 doc #{did}，另引 doc #99999。", encoding="utf-8")
        out = self._run(md=[str(path)])
        self.assertIn("E 级，不能进结论", out)
        self.assertIn("引用的资料不存在", out)
        self.assertIn("问题 2 条", out)

    def test_backfill_old_metric_into_obs(self):
        self.conn.execute(
            "INSERT INTO metric(code,metric_key,period,value,unit,source,evidence_level,created_at) "
            "VALUES('000001','price','2026-11',100.0,'元/吨','老库','B',?)", (P.now(),))
        self.conn.execute("DELETE FROM metric_obs")
        self.conn.execute("PRAGMA user_version=0")
        self.conn.commit()
        P.init_db(self.conn, quiet=True)
        n = self.conn.execute("SELECT COUNT(*) c FROM metric_obs").fetchone()["c"]
        self.assertEqual(n, 1)


class TestBaseRate(DbCase):
    def _add(self, **kw):
        ns = argparse.Namespace(
            db=self.db, code=kw.get("code"), scope=kw.get("scope", "纯碱扩产"),
            statement=kw.get("statement", "同类项目 3 年内达产比例"),
            sample_n=kw.get("sample_n", 24), rate=kw.get("rate", 41.7),
            period=kw.get("period", "2010-2025"), source=kw.get("source", "协会"),
            level=kw.get("level", "B"), doc=kw.get("doc"), note=kw.get("note"))
        P.cmd_base_rate_add(ns)

    def test_add_and_list(self):
        self._add(code="600328")
        rows = self.conn.execute("SELECT * FROM base_rate").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sample_n"], 24)
        self.assertAlmostEqual(rows[0]["rate"], 41.7)

    def test_rejects_bad_sample_and_rate(self):
        with self.assertRaises(SystemExit):
            self._add(sample_n=0)
        with self.assertRaises(SystemExit):
            self._add(rate=101)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) c FROM base_rate").fetchone()["c"], 0)

    def test_list_includes_industry_wide(self):
        self._add(code=None)
        self._add(code="600328")
        ns = argparse.Namespace(db=self.db, code="600328", scope=None, limit=50)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_base_rate_list(ns)
        out = buf.getvalue()
        self.assertIn("基率 2 条", out)
        self.assertIn("全行业", out)


class TestBaseRateLint(unittest.TestCase):
    def test_missing_base_rate_warns(self):
        problems, _ = L.lint_text(TestReportLint.GOOD)
        self.assertIn("W7", {p["code"] for p in problems})

    def test_numeric_base_rate_passes(self):
        md = TestReportLint.GOOD + """
## 七、基率对照

| 参照类 | 样本数 | 成功率 |
|---|---|---|
| 纯碱扩产 3 年达产 | 24 | 41.7% |
"""
        problems, _ = L.lint_text(md)
        self.assertNotIn("W7", {p["code"] for p in problems})

    def test_explicit_no_base_rate_passes(self):
        md = TestReportLint.GOOD + "\n未取得失败者基率：行业无公开统计。\n"
        problems, _ = L.lint_text(md)
        self.assertNotIn("W7", {p["code"] for p in problems})


class TestImplied(DbCase):
    def _run(self, **kw):
        ns = argparse.Namespace(
            db=self.db, code=kw.get("code", "000001"),
            mcap=kw.get("mcap"), price=kw.get("price"), shares=kw.get("shares"),
            net_profit=kw.get("net_profit"), years=kw.get("years", 3),
            pe_cycle=kw.get("pe_cycle", 10), pe_neutral=kw.get("pe_neutral", 20),
            pe_growth=kw.get("pe_growth", 40),
            unit_profit=kw.get("unit_profit"), unit_profit_unit=kw.get("unit_profit_unit", "亿元/万吨"),
            consumption=kw.get("consumption"), industry_demand=kw.get("industry_demand"),
            demand_basis=kw.get("demand_basis", "raw"))
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_implied(ns)
        return buf.getvalue()

    def test_manual_scenarios_and_story_premium(self):
        out = self._run(mcap=100, net_profit=2, unit_profit=0.5,
                        consumption=2, industry_demand=100)
        self.assertIn("10.00", out)          # 周期 PE 10 → 隐含净利 10
        self.assertIn("2.50", out)           # 成长 PE 40 → 隐含净利 2.5
        self.assertIn("故事溢价 = 市值 − 周期锚：80.00", out)
        self.assertIn("占行业需求（%）", out)
        self.assertIn("40.0", out)           # 周期原料需求 40 / 行业 100
        self.assertIn("是正常化的 1.2 倍", out)

    def test_db_mcap_and_annual_average(self):
        self.conn.execute(
            "INSERT INTO metric(code,metric_key,period,value,unit,source,evidence_level,created_at) "
            "VALUES('000001','mcap','2026-12-02',50,'亿元','行情','B',?)", (P.now(),))
        for y, v in ((2023, 1.0), (2024, 2.0), (2025, 3.0)):
            self.conn.execute(
                "INSERT INTO metric(code,metric_key,period,value,unit,source,evidence_level,created_at) "
                "VALUES('000001','net_profit',?,?,'亿元','年报','A',?)",
                (str(y), v, P.now()))
        self.conn.commit()
        out = self._run()
        self.assertIn("市值：50.00 亿元", out)
        self.assertIn("正常化净利：2.00 亿元", out)
        self.assertIn("2023–2025 年均", out)

    def test_price_shares_and_yuan_per_ton(self):
        out = self._run(price=10, shares=10, net_profit=2, unit_profit=500,
                        unit_profit_unit="元/吨")
        self.assertIn("10 元 × 10 亿股", out)
        self.assertIn("= 0.05 亿元/万吨", out)
        self.assertIn("100.00", out)         # 成长 PE 40 → 2.5 亿 / 0.05 = 50；周期 10 → 10/0.05=200

    def test_missing_inputs_error(self):
        with self.assertRaises(SystemExit):
            self._run()

    def test_negative_profit_warns(self):
        out = self._run(mcap=100, net_profit=-1)
        self.assertIn("PE 锚与故事溢价不具意义", out)


class TestScenario(DbCase):
    def _add(self, **kw):
        ns = argparse.Namespace(
            db=self.db, code=kw.get("code", "300470"), kind=kw.get("kind", "中性"),
            trigger=kw.get("trigger", "价格企稳，收入个位数增长"),
            profit=kw.get("profit", 4.0), pe=kw.get("pe", 18.0),
            prob=kw.get("prob", 50.0), doc=kw.get("doc"), note=kw.get("note"))
        P.cmd_scenario_add(ns)

    def test_add_and_list_range(self):
        self._add(kind="悲观", profit=2, pe=10, prob=25)
        self._add(kind="中性", profit=4, pe=18, prob=50)
        self._add(kind="乐观", profit=6, pe=30, prob=25)
        ns = argparse.Namespace(db=self.db, code="300470")
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_scenario_list(ns)
        out = buf.getvalue()
        self.assertIn("区间：20–180 亿元", out)
        self.assertIn("概率合计：100%", out)
        self.assertIn("未校准主观概率", out)

    def test_upsert_same_kind(self):
        self._add(prob=40)
        self._add(profit=5, prob=60)
        rows = self.conn.execute("SELECT * FROM scenario WHERE code='300470'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["profit"], 5)
        self.assertEqual(rows[0]["probability"], 60)

    def test_probability_sum_warning(self):
        self._add(kind="悲观", prob=50)
        self._add(kind="乐观", prob=30)
        ns = argparse.Namespace(db=self.db, code="300470")
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_scenario_list(ns)
        self.assertIn("不等于 100%", buf.getvalue())

    def test_rejects_bad_probability(self):
        with self.assertRaises(SystemExit):
            self._add(prob=120)


class TestScenarioLint(unittest.TestCase):
    def test_scenario_without_label_warns(self):
        md = TestReportLint.GOOD + "\n## 情景与概率\n\n悲观 30%。\n"
        problems, _ = L.lint_text(md)
        self.assertIn("W8", {p["code"] for p in problems})

    def test_scenario_with_label_passes(self):
        md = TestReportLint.GOOD + "\n## 情景与概率\n\n悲观 30%（未校准主观概率）。\n"
        problems, _ = L.lint_text(md)
        self.assertNotIn("W8", {p["code"] for p in problems})


class TestConsensus(unittest.TestCase):
    JS = {
        "yctj_chart": [
            {"YEAR": 2025, "YEAR_MARK": "A", "EPS": 1.5,
             "PARENT_NETPROFIT": 1.5e8, "PE": 20, "SECURITY_NAME_ABBR": "测试"},
            {"YEAR": 2026, "YEAR_MARK": "E", "EPS": 2.0,
             "PARENT_NETPROFIT": 2.0e8, "PE": 15, "SECURITY_NAME_ABBR": "测试"},
            {"YEAR": 2027, "YEAR_MARK": "E", "EPS": 2.5,
             "PARENT_NETPROFIT": 2.5e8, "PE": 12, "SECURITY_NAME_ABBR": "测试"},
        ],
        "jgyc": [{"PUBLISH_DATE": "2026-11-30 00:00:00"},
                 {"PUBLISH_DATE": "2026-12-07 00:00:00"}],
    }

    def test_parser_only_forecast_years(self):
        rows = C._consensus_rows(self.JS)
        self.assertEqual([r["period"] for r in rows], ["2026-12-31", "2027-12-31"])
        self.assertEqual(rows[0]["asof"], "2026-12-07")
        self.assertAlmostEqual(rows[0]["metrics"]["consensus_net_profit"][0], 2.0)
        self.assertAlmostEqual(rows[0]["metrics"]["consensus_eps"][0], 2.0)

    def test_target_price_average_and_sparse(self):
        js = {"data": [
            {"publishDate": "2026-05-01", "indvAimPriceT": 12,
             "indvAimPriceL": 10, "orgSName": "A"},
            {"publishDate": "2026-04-01", "indvAimPriceT": None,
             "indvAimPriceL": None, "orgSName": "B"},
        ]}
        t = C._target_from_reports(js)
        self.assertAlmostEqual(t["value"], 11.0)
        self.assertEqual(t["n"], 1)
        self.assertEqual(t["period"], "2026-05-01")
        self.assertIsNone(C._target_from_reports({"data": []}))

    def test_store_is_c_level_and_protects_a(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = P.connect(os.path.join(tmp.name, "c.db"))
        P.init_db(conn, quiet=True)
        P.record_metric(conn, "000001", "consensus_net_profit", "2026-12-31",
                        9.9, unit="亿元", source="手工", level="A")
        conn.commit()
        rows = C._consensus_rows(self.JS)
        st = C.store_consensus(conn, "000001", rows)
        main = conn.execute(
            "SELECT value,evidence_level,source FROM metric "
            "WHERE code='000001' AND metric_key='consensus_net_profit' "
            "AND period='2026-12-31'").fetchone()
        self.assertAlmostEqual(main["value"], 9.9)
        self.assertEqual(main["evidence_level"], "A")
        self.assertEqual(st["skip"], 1)   # 2026 年那条被保护
        self.assertGreaterEqual(st["new"], 1)


class TestImpliedConsensus(DbCase):
    def test_shows_consensus_line(self):
        self.conn.execute(
            "INSERT INTO metric(code,metric_key,period,value,unit,source,evidence_level,created_at) "
            "VALUES('000001','consensus_net_profit','2026-12-31',8.5,'亿元','东财一致预期','C',?)",
            (P.now(),))
        self.conn.commit()
        ns = argparse.Namespace(
            db=self.db, code="000001", mcap=100, price=None, shares=None,
            net_profit=2, years=3, pe_cycle=10, pe_neutral=20, pe_growth=40,
            unit_profit=None, unit_profit_unit="亿元/万吨", consumption=None,
            industry_demand=None, demand_basis="raw", no_consensus=False)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_implied(ns)
        out = buf.getvalue()
        self.assertIn("一致预期净利（C）", out)
        self.assertIn("8.50 亿", out)


class _FakeHeaders(dict):
    def get_content_charset(self):
        return "utf-8"


class _FakeResponse:
    def __init__(self, body=b"ok", status=200, headers=None, url="https://example.com/x"):
        self.body = body
        self.status = status
        self.headers = _FakeHeaders(headers or {})
        self._url = url

    def read(self):
        return self.body

    def geturl(self):
        return self._url

    def close(self):
        pass


class TestNetFetch(unittest.TestCase):
    def _fetcher(self, outcomes, **kw):
        self.calls = 0
        self.sleeps = []

        def opener(req, timeout=None, context=None):
            self.calls += 1
            out = outcomes.pop(0)
            if isinstance(out, BaseException):
                raise out
            return out

        return NF.Fetcher(opener=opener, sleep=self.sleeps.append,
                          min_interval=0, retries=kw.pop("retries", 2),
                          health=kw.pop("health", False), **kw)

    def test_retries_429_then_succeeds(self):
        req = urllib.error.HTTPError("https://example.com/x", 429,
                                     "Too Many Requests", _FakeHeaders(), None)
        f = self._fetcher([req, _FakeResponse(b"ok")], retries=1)
        r = f.fetch("https://example.com/x")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.attempts, 2)
        self.assertEqual(self.calls, 2)
        self.assertTrue(self.sleeps)

    def test_404_is_permanent(self):
        req = urllib.error.HTTPError("https://example.com/x", 404,
                                     "Not Found", _FakeHeaders(), None)
        f = self._fetcher([req, _FakeResponse(b"should not use")])
        with self.assertRaises(NF.FetchError) as cm:
            f.fetch("https://example.com/x")
        self.assertFalse(cm.exception.transient)
        self.assertEqual(self.calls, 1)

    def test_gzip_decoded(self):
        raw = gzip.compress("中文".encode("utf-8"))
        f = self._fetcher([_FakeResponse(raw, headers={"Content-Encoding": "gzip"})],
                          retries=0)
        r = f.fetch("https://example.com/x")
        self.assertEqual(r.body.decode("utf-8"), "中文")

    def test_health_records_success_and_failure(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = P.connect(os.path.join(tmp.name, "h.db"))
        P.init_db(conn, quiet=True)
        req = urllib.error.HTTPError("https://example.com/x", 500,
                                     "Server Error", _FakeHeaders(), None)
        f = self._fetcher([req], retries=0, health=True)
        f.conn = conn
        with self.assertRaises(NF.FetchError):
            f.fetch("https://example.com/x", source="测试源")
        row = conn.execute("SELECT * FROM source_health WHERE source='测试源'").fetchone()
        self.assertEqual(row["ok"], 0)
        self.assertEqual(row["total_fail"], 1)
        self.assertEqual(row["consecutive_fail"], 1)

        f_bad = self._fetcher([req], retries=0, health=True)
        f_bad.conn = conn
        with self.assertRaises(NF.FetchError):
            f_bad.fetch("https://example.com/x", source="测试源")
        row = conn.execute("SELECT * FROM source_health WHERE source='测试源'").fetchone()
        self.assertEqual(row["total_fail"], 2)
        self.assertEqual(row["consecutive_fail"], 2)

        f2 = self._fetcher([_FakeResponse(b"ok")], retries=0, health=True)
        f2.conn = conn
        f2.fetch("https://example.com/x", source="测试源")
        row = conn.execute("SELECT * FROM source_health WHERE source='测试源'").fetchone()
        self.assertEqual(row["ok"], 1)
        self.assertEqual(row["consecutive_fail"], 0)
        self.assertEqual(row["total_ok"], 1)
        self.assertGreaterEqual(row["avg_ms"], 0)


class TestSourceHealth(DbCase):
    def test_cli_shows_ok_and_failed(self):
        self.conn.execute(
            "INSERT INTO source_health(source,host,ok,attempts,total_ok,total_fail,"
            "consecutive_fail,last_ok_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("东财F10", "emweb.securities.eastmoney.com", 1, 1, 5, 0, 0,
             P.now(), P.now()))
        self.conn.execute(
            "INSERT INTO source_health(source,host,ok,attempts,total_ok,total_fail,"
            "consecutive_fail,last_error,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("巨潮", "www.cninfo.com.cn", 0, 3, 0, 3, 3,
             "HTTP 503 Service Unavailable", P.now()))
        self.conn.commit()
        ns = argparse.Namespace(db=self.db, json=False, stale_hours=24)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_source_health(ns)
        out = buf.getvalue()
        self.assertIn("✅ 正常", out)
        self.assertIn("⛔ 连续失败", out)
        self.assertIn("HTTP 503", out)


class TestIndex(DbCase):
    def _seed(self):
        c = self.conn
        c.execute("INSERT INTO company(code,name,updated_at) VALUES('600328','中盐化工',?)",
                  (P.now(),))
        c.execute("INSERT INTO report(code,path,verdict,conclusion,generated_at) "
                  "VALUES('600328','/tmp/r.md','Ⅲ','测试结论',?)", ("2026-05-01 10:00:00",))
        c.execute("INSERT INTO condition(code,exp_key,seq,statement,status,due_date,"
                  "created_at,updated_at) VALUES('600328','t',1,'条件一','未满足',"
                  "'2026-06-01',?,?)", (P.now(), P.now()))
        c.execute("INSERT INTO condition(code,exp_key,seq,statement,status,"
                  "created_at,updated_at) VALUES('600328','t',2,'条件二','已满足',?,?)",
                  (P.now(), P.now()))
        c.execute("INSERT INTO tracking(code,metric_key,threshold,breached,created_at) "
                  "VALUES('600328','price','<100',1,?)", (P.now(),))
        c.execute("INSERT INTO falsifier(code,exp_key,statement,due_date,triggered,created_at) "
                  "VALUES('600328','t','反证一','2026-06-01',0,?)", (P.now(),))
        c.execute("INSERT INTO document(code,title,evidence_level,created_at) "
                  "VALUES('600328','公告','A',?)", (P.now(),))
        c.execute("INSERT INTO metric(code,metric_key,period,value,unit,source,"
                  "evidence_level,created_at) VALUES('600328','price','2026-05-01',"
                  "90,'元','手工','A',?)", (P.now(),))
        c.commit()

    def test_json_has_global_view(self):
        self._seed()
        ns = argparse.Namespace(db=self.db, code=None, stale_days=90, json=True)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_index(ns)
        d = json.loads(buf.getvalue())
        self.assertEqual(d["summary"]["companies"], 1)
        self.assertEqual(d["summary"]["no_report"], 0)
        self.assertEqual(d["summary"]["unmet_total"], 1)
        self.assertEqual(d["summary"]["breached_companies"], 1)
        item = d["companies"][0]
        self.assertEqual(item["report"]["verdict"], "Ⅲ")
        self.assertEqual(item["conditions"]["total"], 2)
        self.assertEqual(item["conditions"]["unmet"], 1)
        self.assertTrue(any(f.startswith("report_stale:") for f in item["flags"]))

    def test_human_table_and_code_filter(self):
        self._seed()
        ns = argparse.Namespace(db=self.db, code="600328", stale_days=90, json=False)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_index(ns)
        out = buf.getvalue()
        self.assertIn("600328", out)
        self.assertIn("未满足/条件", out)
        self.assertIn("report_stale:", out)


class TestPendingJson(DbCase):
    def _seed(self):
        c = self.conn
        c.execute("INSERT INTO event(code,event_date,event_type,title,verified,created_at) "
                  "VALUES('600328','2026-01-01','narrative','事件一',0,?)", (P.now(),))
        c.execute("INSERT INTO thesis(code,thesis_key,statement,status,confidence,created_at,"
                  "updated_at) VALUES('600328','t1','论题一','unverified',50,?,?)",
                  (P.now(), P.now()))
        c.execute("INSERT INTO tracking(code,metric_key,threshold,breached,created_at) "
                  "VALUES('600328','price','<100',1,?)", (P.now(),))
        c.execute("INSERT INTO condition(code,exp_key,seq,statement,status,due_date,"
                  "created_at,updated_at) VALUES('600328','t',1,'条件一','未满足',"
                  "'2026-01-01',?,?)", (P.now(), P.now()))
        c.execute("INSERT INTO falsifier(code,exp_key,statement,due_date,triggered,created_at) "
                  "VALUES('600328','t','反证一','2026-01-01',0,?)", (P.now(),))
        for src, val in (("源A", 10.0), ("源B", 100.0)):
            c.execute("INSERT INTO metric_obs(code,metric_key,period,value,unit,source,"
                      "evidence_level,basis,created_at) VALUES('600328','price','2026-01-01',"
                      "?, '元', ?, 'B', '', ?)", (val, src, P.now()))
        c.commit()

    def test_pending_json_has_all_sections(self):
        self._seed()
        ns = argparse.Namespace(db=self.db, json=True)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_pending(ns)
        d = json.loads(buf.getvalue())
        self.assertEqual(d["summary"]["events"], 1)
        self.assertEqual(d["summary"]["theses"], 1)
        self.assertEqual(d["summary"]["tracking_breached"], 1)
        self.assertEqual(d["summary"]["conditions_blocking"], 1)
        self.assertEqual(d["summary"]["falsifiers_due"], 1)
        self.assertEqual(d["summary"]["metric_conflicts"], 1)
        self.assertEqual(d["metric_conflicts"][0]["status"], "conflict")
        self.assertEqual(len(d["metric_conflicts"][0]["observations"]), 2)


class TestReportsJson(DbCase):
    def test_reports_json(self):
        self.conn.execute(
            "INSERT INTO report(code,path,verdict,conclusion,generated_at) "
            "VALUES('600328','/tmp/r.md','Ⅱ','结论',?)", (P.now(),))
        self.conn.commit()
        ns = argparse.Namespace(db=self.db, code="600328", limit=20, json=True)
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_reports(ns)
        d = json.loads(buf.getvalue())
        self.assertEqual(d[0]["code"], "600328")
        self.assertEqual(d[0]["verdict"], "Ⅱ")


class TestReadOnlyJson(DbCase):
    def _seed(self):
        c = self.conn
        c.execute("INSERT INTO company(code,name,main_business,updated_at) "
                  "VALUES('600328','中盐化工','纯碱',?)", (P.now(),))
        c.execute("INSERT INTO document(code,title,content,tags,evidence_level,"
                  "channel,created_at) VALUES('600328','纯碱公告','纯碱扩产','纯碱,产能',"
                  "'A','公告',?)", (P.now(),))
        c.execute("INSERT INTO thesis(code,thesis_key,statement,status,confidence,"
                  "created_at,updated_at) VALUES('600328','t1','纯碱景气持续',"
                  "'unverified',50,?,?)", (P.now(), P.now()))
        c.execute("INSERT INTO condition(code,exp_key,seq,statement,status,due_date,"
                  "created_at,updated_at) VALUES('600328','t',1,'条件一','未满足',"
                  "'2026-01-01',?,?)", (P.now(), P.now()))
        c.execute("INSERT INTO scenario(code,kind,trigger,profit,pe,value,probability,"
                  "created_at) VALUES('600328','中性','价格持平',10,15,150,100,?)",
                  (P.now(),))
        c.commit()

    def _run(self, func, **kw):
        ns = argparse.Namespace(db=self.db, **kw)
        buf = io.StringIO()
        with redirect_stdout(buf):
            func(ns)
        return buf.getvalue()

    def test_parser_accepts_json_for_query_commands(self):
        p = P.build_parser()
        for cmd in ("profile", "browse", "docs", "tags", "search", "series",
                    "metrics", "events", "theses", "thesis-detail", "tracking",
                    "cond-list", "cond-gap", "falsifier-list", "base-rate-list",
                    "scenario-list", "chain-list", "chain-show",
                    "chain-timeline", "stats", "report-show"):
            if cmd in ("profile", "search", "series", "theses", "thesis-detail",
                       "metrics", "events", "tracking", "cond-list", "cond-gap",
                       "falsifier-list", "base-rate-list", "scenario-list",
                       "report-show"):
                base = [cmd, "--json", "--code", "600328"]
                if cmd == "search":
                    base += ["query"]
                if cmd == "series":
                    base = [cmd, "--code", "600328", "--key", "price", "--json"]
                if cmd in ("thesis-detail", "report-show"):
                    base = [cmd, "--id", "1", "--json"]
            else:
                base = [cmd, "--json"]
            try:
                p.parse_args(base)
            except SystemExit:
                self.fail(f"{cmd} 不接受 --json: {base}")

    def test_profile_json(self):
        self._seed()
        d = json.loads(self._run(P.cmd_profile, code="600328", json=True))
        self.assertEqual(d["code"], "600328")
        self.assertEqual(d["main_business"], "纯碱")

    def test_theses_and_search_json(self):
        self._seed()
        d = json.loads(self._run(P.cmd_theses, code="600328", json=True))
        self.assertEqual(d[0]["statement"], "纯碱景气持续")
        d = json.loads(self._run(P.cmd_search, query="纯碱", code="600328",
                                 limit=10, debug=False, json=True))
        self.assertEqual(d["query"], "纯碱")
        self.assertGreaterEqual(d["count"], 1)

    def test_browse_and_cond_gap_json(self):
        self._seed()
        d = json.loads(self._run(P.cmd_browse, code="600328", recent=3, json=True))
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["channels"][0]["channel"], "公告")
        d = json.loads(self._run(P.cmd_cond_gap, code="600328", exp=None, json=True))
        self.assertEqual(d["gaps"], 1)
        self.assertTrue(d["conditions"][0]["reasons"])

    def test_gap_json(self):
        self._seed()
        d = json.loads(self._run(P.cmd_gap, code=None, json=True))
        self.assertEqual(d["companies"][0]["code"], "600328")
        self.assertEqual(d["companies"][0]["documents_total"], 1)
        self.assertIsInstance(d["companies"][0]["fixes"], list)

    def test_report_show_json(self):
        self._seed()
        rid = self.conn.execute(
            "INSERT INTO report(code,path,verdict,conclusion,generated_at) "
            "VALUES('600328','/tmp/r.md','Ⅲ','结论',?)", (P.now(),)).lastrowid
        self.conn.commit()
        d = json.loads(self._run(P.cmd_report_show, id=rid, json=True))
        self.assertEqual(d["report"]["verdict"], "Ⅲ")
        self.assertEqual(d["snapshots"], [])

    def test_scenario_json(self):
        self._seed()
        d = json.loads(self._run(P.cmd_scenario_list, code="600328", json=True))
        self.assertEqual(d["probability_total"], 100)
        self.assertEqual(d["range"]["low"], 150)



class TestSignalScan(DbCase):
    """关键词扫描：只出线索、不落库；正面命中与对冲信号必须成对出现。"""

    def _seed(self):
        docs = [
            ("2026-08-24", "quarterly", "2026 半年报", "A",
             "纯碱产品供不应求，下游排队提货，产能满载运行，行业景气度上行。"
             "公司新品放量，产品价格中枢持续上涨。但同期纯碱价格下跌 12%，"
             "库存积压明显。"),
            ("2026-09-10", "announcement", "扩产公告", "A",
             "公司拟投资建设 500 万吨天然碱项目，预计 2028 年达产，不改变当期业绩。"),
        ]
        for i, (d, dt, title, lv, body) in enumerate(docs, 1):
            self.conn.execute(
                """INSERT INTO document(code,doc_type,title,source,url,pub_date,
                     evidence_level,channel,summary,content,content_hash,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("600328", dt, title, "测试", f"u{i}", d, lv,
                 "财报" if dt != "announcement" else "公告", body[:30], body,
                 f"h{i}", P.now()))
        self.conn.commit()

    def _ns(self, **kw):
        base = dict(db=self.db, code="600328", doc=None, type=None, since=None,
                    days=None, limit=120, all=False, min_hits=3, verbose=False,
                    json=False)
        base.update(kw)
        return argparse.Namespace(**base)

    def test_strong_hit_with_hedge(self):
        self._seed()
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_signal_scan(self._ns())
        out = buf.getvalue()
        self.assertIn("集中出现", out)
        self.assertIn("供不应求", out)
        self.assertIn("对冲", out)
        self.assertIn("C 级线索", out)

    def test_weak_doc_is_filtered_by_min_hits(self):
        self._seed()
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_signal_scan(self._ns())
        self.assertNotIn("扩产公告", buf.getvalue())

    def test_json_summary_counts(self):
        self._seed()
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_signal_scan(self._ns(json=True, min_hits=1))
        d = json.loads(buf.getvalue())
        self.assertEqual(d["summary"]["scanned"], 2)
        self.assertEqual(d["summary"]["strong"], 1)
        self.assertEqual(d["summary"]["hedged"], 1)
        self.assertEqual(d["summary"]["none"], 1)

    def test_cost_side_price_hike_is_not_a_signal(self):
        """「大宗原料价格持续上涨」是成本端利空，不能算景气命中。"""
        self.conn.execute(
            """INSERT INTO document(code,doc_type,title,source,url,pub_date,
                 evidence_level,channel,summary,content,content_hash,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("600328", "annual_report", "年报成本段", "测试", "u9", "2026-04-01",
             "A", "财报", "成本", "面对大宗原料价格持续上涨、成本高企的局面，公司毛利率承压。",
             "h9", P.now()))
        self.conn.commit()
        buf = io.StringIO()
        with redirect_stdout(buf):
            P.cmd_signal_scan(self._ns(json=True, min_hits=1))
        d = json.loads(buf.getvalue())
        row = next(r for r in d["results"] if r["title"] == "年报成本段")
        self.assertEqual(row["groups_hit"], 0)
        self.assertEqual(d["summary"]["suspicious"], 1)

    def test_scan_writes_nothing(self):
        """扫描是只读的：不该新增 document / metric / condition 任何一行。"""
        self._seed()
        before = {t: self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("document", "metric", "condition", "thesis")}
        with redirect_stdout(io.StringIO()):
            P.cmd_signal_scan(self._ns(min_hits=1))
        after = {t: self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                 for t in ("document", "metric", "condition", "thesis")}
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
