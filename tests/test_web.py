# -*- coding: utf-8 -*-
"""Web 报告库测试：入库、阅读、版本、diff、自检、预览。

运行：
    python3 -m unittest tests.test_web -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "web")):
    if p not in sys.path:
        sys.path.insert(0, p)

from web.app import create_app  # noqa: E402
from web import store  # noqa: E402

MD = """# 测试公司（600000）商业前景：证据与必然性

> 报告日期：2026-12-02　数据截止：2026Q3

**结论**：Ⅲ 条件不齐　**瓶颈条件**：需求未验证

| 条件 | 状态 | 等级 |
|---|---|---|
| 需求 | 未满足 | C |

[危险链接](javascript:alert(1)) [正常链接](https://example.com/a?x=1&y=2)
"""


class WebCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "reports.db")
        self.app = create_app({
            "DATABASE": self.db_path,
            "ARCHIVE": False,
            "TESTING": True,
            "SECRET_KEY": "test",
            "PROSPECT_DB": os.path.join(self.tmp.name, "no-prospect.db"),
        })
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def _save(self, md=MD, changed_why="首版", follow=True):
        return self.client.post("/new", data={
            "markdown": md, "changed_why": changed_why,
            "code": "", "verdict_override": "",
        }, follow_redirects=follow)

    # ---------------------------------------------------------------- 基础
    def test_empty_index_and_css(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("报告库还是空的", r.get_data(as_text=True))
        r = self.client.get("/assets/report.css")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/css", r.content_type)
        self.assertIn(b"verdict", r.data)
        self.assertEqual(self.client.get("/healthz").get_json()["ok"], True)

    def test_404(self):
        r = self.client.get("/report/999")
        self.assertEqual(r.status_code, 404)
        self.assertIn("404", r.get_data(as_text=True))

    # ---------------------------------------------------------------- 入库 / 阅读
    def test_save_and_read_report(self):
        r = self._save()
        page = r.get_data(as_text=True)
        self.assertIn("测试公司", page)
        self.assertIn("s-no", page)       # 状态药丸
        self.assertIn("g gC", page)       # 等级药丸
        self.assertIn('href="#"', page)   # javascript: 链接被拦
        self.assertIn("https://example.com/a?x=1&amp;y=2", page)
        self.assertIn("需求未验证", page)

        with closing(store.connect(self.db_path)) as conn:
            row = store.get_report_by_code(conn, "600000")
            self.assertEqual(row["name"], "测试公司")
            self.assertEqual(row["verdict"], "Ⅲ")
            self.assertEqual(row["report_date"], "2026-12-02")
            self.assertEqual(row["current_version"], 1)

        idx = self.client.get("/").get_data(as_text=True)
        self.assertIn("测试公司", idx)
        self.assertIn("600000", idx)

    def test_changed_why_required(self):
        r = self._save(changed_why="", follow=True)
        self.assertIn("本次改动原因", r.get_data(as_text=True))
        with closing(store.connect(self.db_path)) as conn:
            self.assertIsNone(store.get_report_by_code(conn, "600000"))

    def test_code_required_when_h1_has_no_code(self):
        md = "# 没有代码的公司\n\n**结论**：Ⅲ 条件不齐\n"
        r = self._save(md=md, follow=True)
        self.assertIn("识别不到股票代码", r.get_data(as_text=True))

    # ---------------------------------------------------------------- 版本 / diff
    def test_versions_and_diff(self):
        self._save()
        md2 = MD.replace("需求未验证", "需求已在 2026Q4 验证").replace(
            "**结论**：Ⅲ 条件不齐", "**结论**：Ⅱ 条件基本齐备")
        self._save(md=md2, changed_why="Q4 数据补齐")
        with closing(store.connect(self.db_path)) as conn:
            row = store.get_report_by_code(conn, "600000")
            self.assertEqual(row["current_version"], 2)
            versions = store.list_versions(conn, row["id"])
            self.assertEqual([v["version"] for v in versions], [2, 1])

        r = self.client.get("/report/1/versions")
        self.assertIn("Q4 数据补齐", r.get_data(as_text=True))
        r = self.client.get("/report/1/diff")
        page = r.get_data(as_text=True)
        self.assertIn("dl add", page)
        self.assertIn("dl del", page)
        self.assertIn("结论档位", page)

        # 旧版仍可读
        r = self.client.get("/report/1/version/1")
        self.assertEqual(r.status_code, 200)
        self.assertIn("需求未验证", r.get_data(as_text=True))

    def test_raw_and_delete(self):
        self._save()
        r = self.client.get("/report/1/raw")
        self.assertIn("**结论**", r.get_data(as_text=True))
        r = self.client.post("/report/1/delete", follow_redirects=True)
        self.assertIn("已删除", r.get_data(as_text=True))
        with closing(store.connect(self.db_path)) as conn:
            self.assertIsNone(store.get_report(conn, 1))
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) c FROM report_version").fetchone()["c"], 0)

    def test_xss_in_heading_escaped(self):
        md = '# <script>alert(1)</script>（600001）商业前景\n\n**结论**：Ⅲ 条件不齐\n'
        self._save(md=md)
        page = self.client.get("/report/1").get_data(as_text=True)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)

    # ---------------------------------------------------------------- API 预览
    def test_preview_api(self):
        r = self.client.post("/api/preview", json={
            "markdown": MD, "verdict_override": ""})
        data = r.get_json()
        self.assertEqual(data["info"]["code"], "600000")
        self.assertEqual(data["info"]["verdict"], "Ⅲ")
        self.assertIn("s-no", data["html"])
        self.assertIn('href="#"', data["html"])
        self.assertIn("errors", data["lint"])
        # 空正文
        r = self.client.post("/api/preview", json={"markdown": ""})
        self.assertEqual(r.get_json()["html"], "")

    def test_verdict_override(self):
        md = "# 无结论公司（600002）商业前景\n\n正文。\n"
        self._save(md=md)
        r = self.client.post("/api/preview", json={
            "markdown": md, "verdict_override": "Ⅱ"})
        self.assertEqual(r.get_json()["info"]["verdict"], "Ⅱ")


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "reports.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_parse_meta_and_stats(self):
        with closing(store.connect(self.db_path)) as conn:
            store.init_db(conn)
            res = store.save_report(conn, MD, changed_why="首版")
            self.assertEqual(res["id"], 1)
            self.assertEqual(res["meta"]["data_cutoff"], "2026Q3")
            st = store.stats(conn)
            self.assertEqual(st["total"], 1)
            self.assertEqual(st["by_verdict"]["Ⅲ"], 1)

    def test_empty_markdown_rejected(self):
        with closing(store.connect(self.db_path)) as conn:
            store.init_db(conn)
            with self.assertRaises(ValueError):
                store.save_report(conn, "   ")


if __name__ == "__main__":
    unittest.main()
