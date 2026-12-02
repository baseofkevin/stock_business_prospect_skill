# -*- coding: utf-8 -*-
"""零依赖冒烟测试：数据库、批量入库、报告渲染、采集解析。

运行：
    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import collect as C  # noqa: E402
import prospect_db as P  # noqa: E402
import report_html as R  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
