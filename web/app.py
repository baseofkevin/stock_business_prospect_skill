#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""股票商业前景报告库 —— 本地 Flask 面板。

报告正文保存在 `web/data/reports.db`，页面现场渲染；不再输出单份 html/md。
启动：

    python3 web/app.py                 # http://127.0.0.1:5050
    python3 web/app.py --port 5050 --debug

页面：报告库 / 阅读 / Markdown 源 / 版本 / 两版 diff / 新建与编辑（实时预览 + 自检）。
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from flask import (Flask, Response, abort, flash, jsonify, redirect,
                   render_template, request, url_for)

WEB_DIR = Path(__file__).resolve().parent
ROOT = WEB_DIR.parent
SCRIPTS = ROOT / "scripts"
for p in (str(ROOT), str(SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from web import store  # noqa: E402
import report_html as R  # noqa: E402

VERDICT_CHOICES = store.VERDICT_ORDER


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=False)
    app.config.update(
        SECRET_KEY=os.environ.get("STOCK_PROSPECT_SECRET", "stock-prospect-local"),
        DATABASE=str(store.DEFAULT_DB),
        PROSPECT_DB=str(store.DEFAULT_PROSPECT_DB),
        ARCHIVE=True,
        MAX_CONTENT_LENGTH=4 * 1024 * 1024,
    )
    if config:
        app.config.update(config)

    store.ensure_db(app.config["DATABASE"])
    app.jinja_env.globals.update(
        VERDICT_ORDER=store.VERDICT_ORDER,
        VERDICT_LABEL=store.VERDICT_LABEL,
        VERDICT_CLASS=store.VERDICT_CLASS,
    )
    app.jinja_env.filters["fromjson"] = lambda s: json.loads(s) if s else {}

    # ---------------------------------------------------------------- helpers
    @contextmanager
    def db():
        conn = store.connect(app.config["DATABASE"])
        try:
            yield conn
        finally:
            conn.close()

    def render_report(row, version, lint_override=None):
        parts = R.render_parts(version["markdown"], version["verdict_override"] or None,
                               stamp=str(version["created_at"])[:16])
        if lint_override is not None:
            lint = lint_override
        else:
            try:
                lint = json.loads(version["lint_json"] or "{}")
            except ValueError:
                lint = {}
        return render_template(
            "report.html", report=row, version=version, parts=parts,
            lint=lint, page_title=parts["page_title"])

    # ---------------------------------------------------------------- 页面
    @app.get("/")
    def index():
        q = (request.args.get("q") or "").strip()
        verdict = (request.args.get("verdict") or "").strip()
        with db() as conn:
            reports = store.list_reports(conn, q, verdict)
            st = store.stats(conn)
        return render_template("index.html", reports=reports, stats=st,
                               q=q, verdict=verdict)

    @app.get("/report/<int:rid>")
    def show_report(rid: int):
        with db() as conn:
            row = store.get_report(conn, rid)
            if not row:
                abort(404)
            version = store.get_version(conn, rid)
            if not version:
                abort(404)
        return render_report(row, version)

    @app.get("/report/<int:rid>/version/<int:version_no>")
    def show_version(rid: int, version_no: int):
        with db() as conn:
            row = store.get_report(conn, rid)
            if not row:
                abort(404)
            version = store.get_version(conn, rid, version_no)
            if not version:
                abort(404)
        return render_report(row, version)

    @app.get("/report/<int:rid>/raw")
    def raw_report(rid: int):
        with db() as conn:
            row = store.get_report(conn, rid)
            if not row:
                abort(404)
            version = store.get_version(conn, rid)
        return render_template("raw.html", report=row, version=version,
                               page_title=f"{row['name']} · Markdown 源")

    @app.get("/report/<int:rid>/versions")
    def report_versions(rid: int):
        with db() as conn:
            row = store.get_report(conn, rid)
            if not row:
                abort(404)
            versions = store.list_versions(conn, rid)
        return render_template("versions.html", report=row, versions=versions,
                               page_title=f"{row['name']} · 版本")

    @app.get("/report/<int:rid>/diff")
    def report_diff(rid: int):
        with db() as conn:
            row = store.get_report(conn, rid)
            if not row:
                abort(404)
            versions = store.list_versions(conn, rid)
            if len(versions) < 2:
                return render_template("diff.html", report=row, versions=versions,
                                       rows=[], a=None, b=None,
                                       page_title=f"{row['name']} · 版本差异")
            a = request.args.get("a", type=int) or versions[1]["version"]
            b = request.args.get("b", type=int) or versions[0]["version"]
            va, vb = store.get_version(conn, rid, a), store.get_version(conn, rid, b)
            if not va or not vb:
                abort(404)
        rows = _diff_rows(va["markdown"], vb["markdown"], a, b)
        changed = _meta_diff(va, vb)
        return render_template("diff.html", report=row, versions=versions,
                               rows=rows, a=a, b=b, va=va, vb=vb, changed=changed,
                               page_title=f"{row['name']} · v{a} → v{b}")

    # ---------------------------------------------------------------- 新建 / 编辑
    @app.route("/new", methods=["GET", "POST"])
    def new_report():
        if request.method == "POST":
            md = request.form.get("markdown") or ""
            changed_why = (request.form.get("changed_why") or "").strip()
            if not md.strip():
                flash("正文为空：报告需要 Markdown 正文", "error")
                return render_template("editor.html", markdown=md, report=None,
                                       changed_why=changed_why, code="",
                                       verdict_override="",
                                       page_title="新建报告")
            if not changed_why:
                flash("请写「本次改动原因」——它是多版趋势归因的唯一凭据", "error")
                return render_template("editor.html", markdown=md, report=None,
                                       changed_why=changed_why,
                                       code=request.form.get("code") or "",
                                       verdict_override=request.form.get("verdict_override") or "",
                                       page_title="新建报告")
            with db() as conn:
                try:
                    res = store.save_report(
                        conn, md,
                        changed_why=changed_why,
                        verdict_override=request.form.get("verdict_override") or None,
                        code=(request.form.get("code") or "").strip() or None,
                        archive=app.config["ARCHIVE"],
                        prospect_db=app.config["PROSPECT_DB"])
                except ValueError as exc:
                    flash(str(exc), "error")
                    return render_template("editor.html", markdown=md, report=None,
                                           changed_why=changed_why,
                                           code=request.form.get("code") or "",
                                           verdict_override=request.form.get("verdict_override") or "",
                                           page_title="新建报告")
            flash(f"已入库：{res['name']}（{res['code']}）第 {res['version']} 版"
                  f"｜结论 {res['meta']['verdict'] or '未写'}｜自检 {res['lint']['errors']} error"
                  f" / {res['lint']['warnings']} warn", "ok")
            if res["lint"]["errors"]:
                flash("报告有自检 error（结论段 / 反证 / 引用可追溯等），"
                      "交付前必须逐条处理。", "warn")
            return redirect(url_for("show_report", rid=res["id"]))
        return render_template("editor.html", markdown=_template_text(), report=None,
                               changed_why="首版", code="", verdict_override="",
                               page_title="新建报告")

    @app.route("/report/<int:rid>/edit", methods=["GET", "POST"])
    def edit_report(rid: int):
        with db() as conn:
            row = store.get_report(conn, rid)
            if not row:
                abort(404)
            version = store.get_version(conn, rid)
        if request.method == "POST":
            md = request.form.get("markdown") or ""
            changed_why = (request.form.get("changed_why") or "").strip()
            if not md.strip() or not changed_why:
                flash("正文和「本次改动原因」都不能为空", "error")
                return render_template("editor.html", markdown=md, report=row,
                                       changed_why=changed_why,
                                       code=request.form.get("code") or "",
                                       verdict_override=request.form.get("verdict_override") or "",
                                       page_title=f"编辑 · {row['name']}")
            with db() as conn:
                try:
                    res = store.save_report(
                        conn, md, changed_why=changed_why,
                        verdict_override=request.form.get("verdict_override") or None,
                        code=(request.form.get("code") or "").strip() or row["code"],
                        archive=app.config["ARCHIVE"],
                        prospect_db=app.config["PROSPECT_DB"])
                except ValueError as exc:
                    flash(str(exc), "error")
                    return render_template("editor.html", markdown=md, report=row,
                                           changed_why=changed_why, code=row["code"],
                                           verdict_override="",
                                           page_title=f"编辑 · {row['name']}")
            flash(f"已保存第 {res['version']} 版", "ok")
            return redirect(url_for("show_report", rid=res["id"]))
        return render_template("editor.html", markdown=version["markdown"], report=row,
                               changed_why="", code=row["code"], verdict_override="",
                               page_title=f"编辑 · {row['name']}")

    @app.post("/report/<int:rid>/delete")
    def delete_report(rid: int):
        with db() as conn:
            row = store.get_report(conn, rid)
            if not row:
                abort(404)
            store.delete_report(conn, rid)
        flash(f"已删除 {row['name']}（{row['code']}）及其全部版本", "ok")
        return redirect(url_for("index"))

    # ---------------------------------------------------------------- API
    @app.post("/api/preview")
    def api_preview():
        data = request.get_json(silent=True) or {}
        md = (data.get("markdown") or "")[:2_000_000]
        if not md.strip():
            return jsonify({"html": "", "info": {}, "lint": {"errors": 0,
                                                             "warnings": 0,
                                                             "problems": []}})
        override = (data.get("verdict_override") or "").strip() or None
        doc, info = R.render(md, override, stamp=datetime.now().strftime("%Y-%m-%d %H:%M"))
        lint = store.lint_markdown(md, info.get("code"), app.config["PROSPECT_DB"])
        return jsonify({"html": doc, "info": info, "lint": lint})

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True, "db": app.config["DATABASE"]})

    # ---------------------------------------------------------------- 静态资源
    @app.get("/assets/report.css")
    def report_css():
        """报告样式只在 scripts/report_html.py 维护一次，网页直接复用。"""
        return Response(R.CSS, mimetype="text/css",
                        headers={"Cache-Control": "no-cache"})

    @app.get("/assets/report.js")
    def report_js():
        return Response(R.JS, mimetype="application/javascript",
                        headers={"Cache-Control": "no-cache"})

    # ---------------------------------------------------------------- 错误页
    @app.errorhandler(404)
    def not_found(_e):
        return render_template("404.html", page_title="找不到页面"), 404

    @app.errorhandler(413)
    def too_large(_e):
        return render_template("404.html", page_title="内容过大",
                               message="提交内容超过 4MB，检查是否贴错了文件。"), 413

    return app


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------
def _template_text() -> str:
    path = ROOT / "assets" / "report_template.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return "# 公司（000000）商业前景：证据与必然性\n\n> 报告日期：\u3000数据截止：\n\n"


def _diff_rows(old: str, new: str, a: int, b: int) -> list[dict]:
    lines = list(difflib.unified_diff(
        old.splitlines(), new.splitlines(),
        fromfile=f"v{a}", tofile=f"v{b}", lineterm="", n=3))
    rows = []
    for ln in lines:
        if ln.startswith(("+++", "---")):
            cls = "head"
        elif ln.startswith("@@"):
            cls = "hunk"
        elif ln.startswith("+"):
            cls = "add"
        elif ln.startswith("-"):
            cls = "del"
        else:
            cls = "ctx"
        rows.append({"cls": cls, "text": ln})
    return rows


def _meta_diff(va, vb) -> list[tuple[str, str, str]]:
    fields = [("结论档位", "verdict"), ("一句话结论", "conclusion"),
              ("瓶颈条件", "bottleneck"), ("报告日期", "report_date"),
              ("数据截止", "data_cutoff"), ("本次改动原因", "changed_why")]
    out = []
    for label, key in fields:
        old = str(va[key] or "—")
        new = str(vb[key] or "—")
        if old != new:
            out.append((label, old, new))
    return out


# --------------------------------------------------------------------------
# 启动
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="股票商业前景报告库（Flask）")
    ap.add_argument("--host", default=os.environ.get("STOCK_PROSPECT_WEB_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("STOCK_PROSPECT_WEB_PORT", "5050")))
    ap.add_argument("--db", default=os.environ.get("STOCK_PROSPECT_WEB_DB"))
    ap.add_argument("--prospect-db", default=os.environ.get("STOCK_PROSPECT_DB"))
    ap.add_argument("--no-archive", action="store_true", help="不向 data/prospect.db 登记结构化快照")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args(argv)

    cfg = {"ARCHIVE": not args.no_archive}
    if args.db:
        cfg["DATABASE"] = args.db
    if args.prospect_db:
        cfg["PROSPECT_DB"] = args.prospect_db
    app = create_app(cfg)

    shown_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    print(f"报告库：{Path(app.config['DATABASE']).resolve()}")
    print(f"结构库：{Path(app.config['PROSPECT_DB']).resolve()}"
          f"　{'启用' if app.config['ARCHIVE'] else '停用'}结构化归档")
    print(f"打开：http://{shown_host}:{args.port}/")
    app.run(host=args.host, port=args.port, debug=args.debug)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
