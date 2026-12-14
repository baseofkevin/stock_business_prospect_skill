#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""报告库：正文、元信息、版本、自检结果都存在一个 SQLite 库里。

设计取舍：
- **报告不再落成 html/md 文件**。正文（Markdown）存在 `report_version.markdown`，
  网页面板每次请求现场渲染；同一份正文渲染出的字节是稳定的（定稿时间用入库时间）。
- **一份报告按代码唯一，按版本追加**。同一只股票再判断一次 = 新版本，
  旧版本只读保留，可逐行 diff——判断的价值在两版之间，不在单份报告里。
- **可选的旧归档联动**：`data/prospect.db` 存在时，保存会顺手调
  `prospect_db.py save-report` 存一份结构化快照（论点/条件/链条/指标），
  让 `report-diff` / `report-trend` 继续可用；失败不影响报告入库。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent
ROOT = WEB_DIR.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import report_html as R  # noqa: E402
import report_lint as L  # noqa: E402

DEFAULT_DB = Path(os.environ.get("STOCK_PROSPECT_WEB_DB",
                                 WEB_DIR / "data" / "reports.db"))
DEFAULT_PROSPECT_DB = Path(os.environ.get("STOCK_PROSPECT_DB",
                                          ROOT / "data" / "prospect.db"))

VERDICT_ORDER = ["Ⅰ", "Ⅱ", "Ⅲ", "Ⅳ"]
VERDICT_LABEL = {"Ⅰ": "已发生", "Ⅱ": "条件基本齐备", "Ⅲ": "条件不齐", "Ⅳ": "逻辑不可能"}
VERDICT_CLASS = {"Ⅰ": "v1", "Ⅱ": "v2", "Ⅲ": "v3", "Ⅳ": "v4"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS report (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL UNIQUE,
    name            TEXT NOT NULL,
    title           TEXT,
    verdict         TEXT,
    conclusion      TEXT,
    bottleneck      TEXT,
    report_date     TEXT,
    data_cutoff     TEXT,
    current_version INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS report_version (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id       INTEGER NOT NULL REFERENCES report(id) ON DELETE CASCADE,
    version         INTEGER NOT NULL,
    markdown        TEXT NOT NULL,
    verdict         TEXT,
    verdict_override TEXT,
    conclusion      TEXT,
    bottleneck      TEXT,
    report_date     TEXT,
    data_cutoff     TEXT,
    changed_why     TEXT,
    note            TEXT,
    lint_json       TEXT,
    created_at      TEXT NOT NULL,
    UNIQUE(report_id, version)
);

CREATE INDEX IF NOT EXISTS idx_version_report ON report_version(report_id, version DESC);
CREATE INDEX IF NOT EXISTS idx_report_updated ON report(updated_at DESC);
"""


# --------------------------------------------------------------------------
# 连接 / 建表
# --------------------------------------------------------------------------
def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def connect(db_path=None) -> sqlite3.Connection:
    path = Path(db_path or DEFAULT_DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def ensure_db(db_path=None) -> Path:
    path = Path(db_path or DEFAULT_DB)
    conn = connect(path)
    try:
        init_db(conn)
    finally:
        conn.close()
    return path


# --------------------------------------------------------------------------
# 解析
# --------------------------------------------------------------------------
def _clean_chip(key: str, value: str) -> str:
    """去掉引用块里遗留的 Markdown 粗体标记。"""
    return re.sub(r"\*+", "", (value or "").strip()).strip()


def parse_meta(markdown: str, verdict_override: str | None = None) -> dict:
    """用渲染器的同一套解析取元信息，保证列表和正文说的是同一件事。"""
    parts = R.render_parts(markdown, verdict_override)
    vd = parts.get("verdict") or {}
    report_date, data_cutoff = "", ""
    for k, v in parts.get("chip_list", []):
        if "报告日期" in k and not report_date:
            m = re.search(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", v)
            report_date = m.group(0) if m else _clean_chip(k, v)
        elif "数据截止" in k and not data_cutoff:
            data_cutoff = _clean_chip(k, v)
    return {
        "name": (parts.get("name") or "").strip(),
        "code": (parts.get("code") or "").strip(),
        "rest": (parts.get("rest") or "").strip(),
        "page_title": parts.get("page_title") or "",
        "report_date": report_date,
        "data_cutoff": data_cutoff,
        "verdict": vd.get("level") or "",
        "conclusion": (vd.get("text") or "").strip(),
        "bottleneck": (vd.get("bottleneck") or "").strip(),
    }


def lint_markdown(markdown: str, code: str | None,
                  prospect_db=None) -> dict:
    """跑 report_lint 的纯文本规则；库不可用时只报文本级问题。"""
    db_path = Path(prospect_db or DEFAULT_PROSPECT_DB)
    try:
        if not db_path.exists():
            raise FileNotFoundError(str(db_path))
        ctx = L.connect_db(str(db_path), code) if code else None
        problems, info = L.lint_text(markdown, ctx)
        return {
            "errors": info["errors"],
            "warnings": info["warnings"],
            "problems": problems,
            "db": bool(ctx),
        }
    except BaseException as exc:  # noqa: BLE001  库坏了不能挡住保存
        try:
            problems, info = L.lint_text(markdown, None)
            return {
                "errors": info["errors"],
                "warnings": info["warnings"],
                "problems": problems,
                "db": False,
                "db_error": f"{type(exc).__name__}: {exc}",
            }
        except Exception as exc2:  # noqa: BLE001
            return {"errors": 0, "warnings": 0, "problems": [],
                    "db": False, "db_error": str(exc2)}


# --------------------------------------------------------------------------
# 写入
# --------------------------------------------------------------------------
def save_report(conn: sqlite3.Connection, markdown: str, *,
                changed_why: str | None = None,
                note: str | None = None,
                verdict_override: str | None = None,
                code: str | None = None,
                name: str | None = None,
                archive: bool = False,
                prospect_db=None) -> dict:
    """保存一份报告。同一代码追加版本，返回 {id, version, meta, lint}。

    `changed_why` 是趋势归因的唯一凭据：第一次入库可写「首版」，
    之后每次改稿都必须写清「这次为什么重跑」。
    """
    markdown = (markdown or "").replace("\r\n", "\n")
    if not markdown.strip():
        raise ValueError("报告正文为空")
    if len(markdown) > 2_000_000:
        raise ValueError("报告正文超过 2MB，检查是否贴错了文件")

    meta = parse_meta(markdown, verdict_override)
    code = (code or meta["code"] or "").strip()
    name = (name or meta["name"] or "").strip()
    if not code:
        raise ValueError("识别不到股票代码：请在 H1 写成「# 公司名（600000）商业前景：…」"
                         "或显式指定代码")
    if not name:
        raise ValueError("识别不到公司名，请指定")

    lint = lint_markdown(markdown, code, prospect_db)
    stamp = now()
    changed_why = (changed_why or "").strip() or "首版"
    verdict = meta["verdict"] or (verdict_override or "") or ""

    row = conn.execute("SELECT id, current_version FROM report WHERE code=?",
                       (code,)).fetchone()
    if row:
        rid = row["id"]
        version = (row["current_version"] or 0) + 1
        conn.execute(
            "UPDATE report SET name=?, title=?, verdict=?, conclusion=?, bottleneck=?,"
            " report_date=?, data_cutoff=?, current_version=?, updated_at=? WHERE id=?",
            (name, meta["page_title"], verdict, meta["conclusion"], meta["bottleneck"],
             meta["report_date"], meta["data_cutoff"], version, stamp, rid))
    else:
        rid = conn.execute(
            "INSERT INTO report (code, name, title, verdict, conclusion, bottleneck,"
            " report_date, data_cutoff, current_version, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (code, name, meta["page_title"], verdict, meta["conclusion"],
             meta["bottleneck"], meta["report_date"], meta["data_cutoff"],
             1, stamp, stamp)).lastrowid
        version = 1

    conn.execute(
        "INSERT INTO report_version (report_id, version, markdown, verdict,"
        " verdict_override, conclusion, bottleneck, report_date, data_cutoff,"
        " changed_why, note, lint_json, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (rid, version, markdown, verdict, verdict_override or "",
         meta["conclusion"], meta["bottleneck"], meta["report_date"],
         meta["data_cutoff"], changed_why, note or "",
         json.dumps(lint, ensure_ascii=False), stamp))
    conn.commit()

    archived = False
    if archive:
        archived = archive_prospect(prospect_db, code, verdict,
                                    meta["conclusion"], changed_why, markdown)
    return {"id": rid, "version": version, "code": code, "name": name,
            "meta": meta, "lint": lint, "archived": archived}


def archive_prospect(prospect_db, code: str, verdict: str,
                     conclusion: str, changed_why: str,
                     markdown: str = "") -> bool:
    """把这一版登记进 data/prospect.db 的 report 表并做结构化快照。

    这是「判断怎么一步步移动」的数据源。失败只记日志，绝不影响报告入库。
    """
    path = Path(prospect_db or DEFAULT_PROSPECT_DB)
    if not path.exists():
        return False
    try:
        import argparse
        import contextlib
        import io

        import prospect_db as P

        ns = argparse.Namespace(
            db=str(path), code=code, path=f"web:{code}",
            file_hash=hashlib.sha1(markdown.encode("utf-8")).hexdigest()[:16],
            verdict=verdict or None, conclusion=conclusion or None,
            changed_why=changed_why, no_snapshot=False,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            P.cmd_save_report(ns)
        return True
    except BaseException as exc:  # noqa: BLE001  SystemExit 也要吞掉
        print(f"[web] 结构化归档跳过：{type(exc).__name__}: {exc}", file=sys.stderr)
        return False


# --------------------------------------------------------------------------
# 读取
# --------------------------------------------------------------------------
def _like(q: str) -> str:
    return f"%{q.replace('%', '').replace('_', '')}%"


def list_reports(conn: sqlite3.Connection, q: str = "",
                 verdict: str = "") -> list[sqlite3.Row]:
    sql = ("SELECT r.*, (SELECT COUNT(*) FROM report_version v"
           " WHERE v.report_id=r.id) AS version_count FROM report r WHERE 1=1")
    args: list[str] = []
    if q:
        sql += " AND (r.name LIKE ? OR r.code LIKE ? OR r.conclusion LIKE ?)"
        args += [_like(q)] * 3
    if verdict:
        sql += " AND r.verdict=?"
        args.append(verdict)
    sql += " ORDER BY r.updated_at DESC, r.id DESC"
    return conn.execute(sql, args).fetchall()


def stats(conn: sqlite3.Connection) -> dict:
    rows = conn.execute("SELECT verdict, COUNT(*) c FROM report GROUP BY verdict").fetchall()
    by = {r["verdict"] or "-": r["c"] for r in rows}
    total = sum(by.values())
    last = conn.execute("SELECT MAX(updated_at) m FROM report").fetchone()["m"]
    return {"total": total, "by_verdict": by, "updated_at": last or "-"}


def get_report(conn: sqlite3.Connection, rid: int):
    return conn.execute("SELECT * FROM report WHERE id=?", (rid,)).fetchone()


def get_report_by_code(conn: sqlite3.Connection, code: str):
    return conn.execute("SELECT * FROM report WHERE code=?", (code,)).fetchone()


def get_version(conn: sqlite3.Connection, rid: int, version: int | None = None):
    if version is None:
        return conn.execute(
            "SELECT * FROM report_version WHERE report_id=?"
            " ORDER BY version DESC LIMIT 1", (rid,)).fetchone()
    return conn.execute(
        "SELECT * FROM report_version WHERE report_id=? AND version=?",
        (rid, version)).fetchone()


def list_versions(conn: sqlite3.Connection, rid: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM report_version WHERE report_id=? ORDER BY version DESC",
        (rid,)).fetchall()


def delete_report(conn: sqlite3.Connection, rid: int) -> bool:
    cur = conn.execute("DELETE FROM report WHERE id=?", (rid,))
    conn.commit()
    return cur.rowcount > 0


def as_dict(row) -> dict:
    return dict(row) if row is not None else {}
