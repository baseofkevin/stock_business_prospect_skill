#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""报告库命令行：入库、批量迁移、自检、启动面板。

    python3 web/manage.py init
    python3 web/manage.py import-md report/src          # 迁移旧写作源（幂等）
    python3 web/manage.py add --md /tmp/x.md --changed-why "首版"
    cat draft.md | python3 web/manage.py add --changed-why "2026年报后改写"
    python3 web/manage.py list
    python3 web/manage.py lint --code 600328
    python3 web/manage.py serve --port 5050

`--db` / `--prospect-db` 会覆盖默认的 `web/data/reports.db` 与 `data/prospect.db`。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent
ROOT = WEB_DIR.parent
for p in (str(ROOT), str(WEB_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from web import store  # noqa: E402


def _common() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--db", help="报告库路径（默认 web/data/reports.db）")
    ap.add_argument("--prospect-db", help="结构化资料库（默认 data/prospect.db）")
    return ap


def _open(args):
    conn = store.connect(args.db)
    store.init_db(conn)
    return conn


def _read_md(src: str) -> str:
    if src in ("-", ""):
        return sys.stdin.read()
    return Path(src).read_text(encoding="utf-8")


def _iter_md(paths: list[str]):
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            for f in sorted(p.glob("*.md")):
                yield f
        elif p.is_file():
            yield p
        else:
            print(f"跳过：找不到 {raw}", file=sys.stderr)


def cmd_init(args):
    path = store.ensure_db(args.db or store.DEFAULT_DB)
    print(f"✅ 报告库已就绪：{path}")


def cmd_add(args):
    md = _read_md(args.md)
    conn = _open(args)
    try:
        res = store.save_report(
            conn, md, changed_why=args.changed_why, verdict_override=args.verdict,
            code=args.code, name=args.name, archive=not args.no_archive,
            prospect_db=args.prospect_db)
    except ValueError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    meta, lint = res["meta"], res["lint"]
    print(f"✅ {meta['name']}（{res['code']}）第 {res['version']} 版已入库")
    print(f"   结论 {meta['verdict'] or '未写'}｜{len(md)} 字｜"
          f"自检 {lint['errors']} error / {lint['warnings']} warn"
          f"{'（已结构化归档）' if res['archived'] else ''}")
    print(f"   查看：http://127.0.0.1:5050/report/{res['id']}")
    return 0


def cmd_import(args):
    conn = _open(args)
    ok = skipped = failed = 0
    try:
        for f in _iter_md(args.paths):
            md = f.read_text(encoding="utf-8")
            meta = store.parse_meta(md)
            code = meta["code"]
            if not code:
                print(f"❌ {f.name}：H1 里识别不到代码，跳过")
                failed += 1
                continue
            if not args.force and store.get_report_by_code(conn, code):
                print(f"·  {f.name}：{code} 已在库中，跳过（--force 追加为新版本）")
                skipped += 1
                continue
            try:
                res = store.save_report(
                    conn, md,
                    changed_why=args.changed_why or f"迁移导入：{f.name}",
                    archive=False, prospect_db=args.prospect_db)
            except ValueError as exc:
                print(f"❌ {f.name}：{exc}")
                failed += 1
                continue
            print(f"✅ {f.name} → #{res['id']} {res['name']}（{res['code']}）"
                  f"结论 {res['meta']['verdict'] or '-'}")
            ok += 1
    finally:
        conn.close()
    print(f"\n导入 {ok} 篇｜跳过 {skipped} 篇｜失败 {failed} 篇")
    return 0 if failed == 0 else 1


def cmd_list(args):
    conn = _open(args)
    try:
        rows = store.list_reports(conn, args.q or "", args.verdict or "")
    finally:
        conn.close()
    if not rows:
        print("报告库还是空的：python3 web/manage.py add --md <文件>")
        return 0
    print(f"{'ID':>4}  {'代码':<8}{'公司':<12}{'结论':<4}{'版本':>4}  {'报告日期':<12}{'更新时间'}")
    for r in rows:
        print(f"{r['id']:>4}  {r['code']:<8}{(r['name'] or '')[:10]:<10}"
              f"{(r['verdict'] or '-'):<4}{r['version_count']:>4}  "
              f"{(r['report_date'] or '-'):<12}{r['updated_at']}")
    return 0


def cmd_lint(args):
    md = code = None
    if args.md:
        md = _read_md(args.md)
        code = store.parse_meta(md)["code"]
    elif args.code:
        conn = _open(args)
        try:
            row = store.get_report_by_code(conn, args.code)
            if not row:
                print(f"❌ 报告库里没有 {args.code}", file=sys.stderr)
                return 1
            version = store.get_version(conn, row["id"], args.version)
            if not version:
                print(f"❌ {args.code} 没有第 {args.version} 版", file=sys.stderr)
                return 1
            md, code = version["markdown"], row["code"]
        finally:
            conn.close()
    else:
        print("需要 --md 或 --code", file=sys.stderr)
        return 2

    lint = store.lint_markdown(md, code, args.prospect_db)
    print(f"{'✅' if not lint['errors'] else '❌'} {code or '未识别'}｜"
          f"{lint['errors']} error / {lint['warnings']} warn"
          f"{'' if lint.get('db') else '（库未连接，仅文本规则）'}")
    for p in lint["problems"]:
        mark = "❌" if p.get("level") == "error" else "⚠️ "
        print(f"   {mark} {p.get('code', '')} {p.get('msg', '')}")
    return 0 if not lint["errors"] else 1


def cmd_delete(args):
    conn = _open(args)
    try:
        row = (store.get_report(conn, args.id) if args.id
               else store.get_report_by_code(conn, args.code or ""))
        if not row:
            print("❌ 报告不存在", file=sys.stderr)
            return 1
        if not args.yes:
            print(f"将删除 {row['name']}（{row['code']}）及全部版本；确认请加 --yes")
            return 1
        store.delete_report(conn, row["id"])
    finally:
        conn.close()
    print(f"✅ 已删除 {row['name']}（{row['code']}）")
    return 0


def cmd_serve(args):
    from web import app as webapp
    argv = ["--host", args.host, "--port", str(args.port)]
    if args.db:
        argv += ["--db", args.db]
    if args.prospect_db:
        argv += ["--prospect-db", args.prospect_db]
    if args.no_archive:
        argv.append("--no-archive")
    if args.debug:
        argv.append("--debug")
    return webapp.main(argv)


def main() -> int:
    common = _common()
    ap = argparse.ArgumentParser(description="股票商业前景报告库")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", parents=[common], help="建库")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("add", parents=[common], help="把一篇 Markdown 正文存进报告库（同一代码追加版本）")
    p.add_argument("--md", default="-", help="Markdown 文件，默认从 stdin 读")
    p.add_argument("--code", help="股票代码（H1 能识别时可省）")
    p.add_argument("--name", help="公司简称（H1 能识别时可省）")
    p.add_argument("--changed-why", help="本次重跑/改稿原因（默认「首版」）")
    p.add_argument("--verdict", choices=store.VERDICT_ORDER,
                   help="正文没有结论段时手动指定档位")
    p.add_argument("--no-archive", action="store_true",
                   help="不向 data/prospect.db 登记结构化快照")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("import-md", parents=[common], help="批量迁移旧的 report/src/*.md（按代码幂等）")
    p.add_argument("paths", nargs="+", help="文件或目录")
    p.add_argument("--changed-why", help="统一写的迁移原因")
    p.add_argument("--force", action="store_true", help="已存在的代码也追加为新版本")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("list", parents=[common], help="列出报告库")
    p.add_argument("--q", help="按公司 / 代码 / 结论搜索")
    p.add_argument("--verdict", choices=store.VERDICT_ORDER)
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("lint", parents=[common], help="对库内最新版或指定 Markdown 跑自检")
    p.add_argument("--code")
    p.add_argument("--version", type=int, help="默认最新版")
    p.add_argument("--md")
    p.set_defaults(func=cmd_lint)

    p = sub.add_parser("delete", parents=[common], help="删除一份报告及全部版本")
    p.add_argument("--id", type=int)
    p.add_argument("--code")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser("serve", parents=[common], help="启动本地面板")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=5050)
    p.add_argument("--debug", action="store_true")
    p.add_argument("--no-archive", action="store_true")
    p.set_defaults(func=cmd_serve)

    args = ap.parse_args()
    return args.func(args) or 0


if __name__ == "__main__":
    raise SystemExit(main())
