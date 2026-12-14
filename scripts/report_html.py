#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""报告渲染器：Markdown → 语义排版。

正式出口是 Flask 报告库（`web/app.py`）：正文存在 `web/data/reports.db`，
页面用 `render_parts()` 现场拼装，不生成独立 HTML 文件。本模块同时保留
`render()` 与命令行导出，用于临时离线查看/打印，不进入报告交付流程：

    python3 scripts/report_html.py --md /tmp/draft.md --out /tmp/draft.html

设计取舍：
- 报告正文用 Markdown 写——模型写得准、diff 得动、改起来便宜；
- 样式只在 CSS 常量里实现一次，面板与离线导出共用；
- 单文件导出自包含（无 CDN、无外链字体），断网也能看。

识别的约定（都在 assets/report_template.md 里）：
- 第一个 H1 形如 `# 顺灏股份（002565）商业前景：证据与必然性`
- 紧跟 H1 的引用块若含「报告日期」，渲染成顶部元信息条
- 正文段里出现 `结论：Ⅲ 条件不齐　瓶颈条件：…` 的段落被抽出来做成结论卡片
- 表格里的 等级列（A/B/C/D/E）、状态列（已满足/未满足…）、档位列（Ⅰ/Ⅱ/Ⅲ/Ⅳ）自动上色
"""
from __future__ import annotations

import argparse
import html
import os
import re
import sys
from datetime import datetime
from urllib.parse import urlparse

VERDICT = {
    "Ⅰ": ("已发生", 1),
    "Ⅱ": ("条件基本齐备", 2),
    "Ⅲ": ("条件不齐", 3),
    "Ⅳ": ("逻辑不可能", 4),
}
VERDICT_CHARS = "ⅠⅡⅢⅣ"
GRADE_CHARS = "ABCDE"
STATUS_WORDS = ("已满足", "部分满足", "未满足", "无法判断", "部分", "不适用", "已发生", "待验证")


# --------------------------------------------------------------------------
# 行内标记
# --------------------------------------------------------------------------
def safe_url(url: str) -> str:
    """Markdown 链接只允许 http/https，并做属性转义。

    inline() 已经对整段文本做过一次 HTML 转义，这里先反转义再重新转义，
    避免把 & 变成 &amp;amp;。
    """
    u = html.unescape(url or "").strip()
    try:
        scheme = urlparse(u).scheme.lower()
    except Exception:
        scheme = ""
    if scheme not in ("http", "https"):
        return "#"
    return html.escape(u, quote=True)


def inline(text: str) -> str:
    """转义 + 最小 Markdown 行内语法。

    顺序很重要：着色（档位 / 缺口）必须在 **加粗**、`代码` 之前做，
    否则这些字符会被收进占位符，之后再也匹配不到——表现出来就是
    「**Ⅲ 条件不齐**」里的 Ⅲ 不上色。
    """
    t = html.escape(text, quote=False)
    stash: list[str] = []

    def keep(s: str) -> str:
        stash.append(s)
        return f"\x00{len(stash) - 1}\x00"

    # ① 先在纯文本上着色
    t = re.sub(rf"([{VERDICT_CHARS}])",
               lambda m: f'<span class="v v{VERDICT[m.group(1)][1]}">{m.group(1)}</span>', t)
    t = t.replace("【缺口】", '<span class="gap">【缺口】</span>')

    # ② 再处理行内语法（着色后的 span 会被当作加粗内容的一部分一起收进占位符）
    t = re.sub(r"`([^`]+)`", lambda m: keep(f"<code>{m.group(1)}</code>"), t)
    t = re.sub(r"\*\*(.+?)\*\*", lambda m: keep(f"<strong>{m.group(1)}</strong>"), t)
    t = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)",
               lambda m: keep(f'<a href="{safe_url(m.group(2))}" '
                              f'rel="noopener noreferrer">{m.group(1)}</a>'), t)
    t = re.sub(r"(?<![\*w])\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", t)

    guard = 0
    while "\x00" in t and guard < 50:
        t = re.sub(r"\x00(\d+)\x00", lambda m: stash[int(m.group(1))], t)
        guard += 1
    return t


def grade_pill(raw: str) -> str | None:
    """整格就是一个等级（A / A/B / C（媒体引述））时返回药丸，否则 None。"""
    s = raw.strip().strip("*").strip()
    if not re.fullmatch(rf"[{GRADE_CHARS}](?:\s*[/、,，]\s*[{GRADE_CHARS}])*(?:\s*[（(].*[）)])?", s):
        return None
    if len(s) > 24:  # 「A 股市场…」这类误判
        return None
    head = s.split("（")[0].split("(")[0]
    letters = re.findall(rf"[{GRADE_CHARS}]", head)
    tail = s[len(head):]
    out = " ".join(f'<span class="g g{c}">{c}</span>' for c in letters)
    return out + (f'<span class="g-tail">{inline(tail)}</span>' if tail.strip() else "")


def status_pill(raw: str) -> str | None:
    s = raw.strip().strip("*").strip()
    key = s
    if key in ("已满足", "部分满足", "部分", "未满足", "无法判断", "不适用"):
        cls = {"已满足": "s-ok", "部分满足": "s-part", "部分": "s-part",
               "未满足": "s-no", "无法判断": "s-null", "不适用": "s-null"}[key]
        return f'<span class="st {cls}">{key}</span>'
    return None


def verdict_only(raw: str) -> bool:
    s = raw.strip().strip("*").strip()
    return bool(re.fullmatch(rf"[{VERDICT_CHARS}](?:\s*→\s*[{VERDICT_CHARS}])?(?:\s*[（(].*[）)])?", s))


# --------------------------------------------------------------------------
# 块解析
# --------------------------------------------------------------------------
def parse_blocks(lines: list[str]) -> list[dict]:
    blocks: list[dict] = []
    i, n = 0, len(lines)
    while i < n:
        raw = lines[i]
        s = raw.strip()
        if not s:
            i += 1
            continue

        if re.match(r"^```", s):
            lang = s[3:].strip()
            i += 1
            buf = []
            while i < n and not re.match(r"^```", lines[i].strip()):
                buf.append(lines[i])
                i += 1
            i += 1
            blocks.append({"t": "code", "text": "\n".join(buf), "lang": lang})
            continue

        m = re.match(r"^(#{1,6})\s+(.*)$", s)
        if m:
            blocks.append({"t": "h", "level": len(m.group(1)), "text": m.group(2).strip()})
            i += 1
            continue

        if re.match(r"^(-{3,}|\*{3,}|_{3,})$", s):
            blocks.append({"t": "hr"})
            i += 1
            continue

        if s.startswith(">"):
            buf = []
            while i < n and lines[i].strip().startswith(">"):
                buf.append(re.sub(r"^\s*>\s?", "", lines[i]).rstrip())
                i += 1
            blocks.append({"t": "quote", "lines": buf})
            continue

        if s.startswith("|"):
            rows = []
            while i < n and lines[i].strip().startswith("|"):
                rows.append(lines[i].strip())
                i += 1
            blocks.append({"t": "table", "rows": rows})
            continue

        if re.match(r"^([-*+]|\d+[.)])\s+", s):
            ordered = bool(re.match(r"^\d+[.)]\s+", s))
            items = []
            cur: list[str] = []
            while i < n:
                line = lines[i]
                if not line.strip():
                    # 空行后若还是列表项/续行则继续
                    j = i + 1
                    while j < n and not lines[j].strip():
                        j += 1
                    if j < n and (re.match(r"^\s*([-*+]|\d+[.)])\s+", lines[j])
                                  or lines[j].startswith((" ", "\t"))):
                        i = j
                        continue
                    break
                m2 = re.match(r"^\s*([-*+]|\d+[.)])\s+(.*)$", line)
                if m2:
                    if cur:
                        items.append(cur)
                    cur = [m2.group(2).strip()]
                    ordered = ordered or bool(re.match(r"^\s*\d+[.)]", line))
                    i += 1
                elif line.startswith((" ", "\t")) and cur:
                    cur.append(line.strip())
                    i += 1
                else:
                    break
            if cur:
                items.append(cur)
            blocks.append({"t": "list", "ordered": ordered,
                           "items": [inline(it[0]) + "".join(
                               f'<span class="li-sub">{inline(x)}</span>' for x in it[1:])
                               for it in items]})
            continue

        buf = []
        while i < n:
            line = lines[i]
            if not line.strip():
                break
            if re.match(r"^(#{1,6})\s+", line.strip()) or line.strip().startswith(("|", ">", "```")):
                break
            if re.match(r"^(-{3,}|\*{3,}|_{3,})$", line.strip()):
                break
            if re.match(r"^([-*+]|\d+[.)])\s+", line.strip()):
                break
            buf.append(line.strip())
            i += 1
        if buf:
            blocks.append({"t": "p", "text": " ".join(buf)})
    return blocks


# --------------------------------------------------------------------------
# 表格
# --------------------------------------------------------------------------
def render_table(rows: list[str]) -> str:
    cells = []
    for r in rows:
        line = r.strip()
        if line.startswith("|"):
            line = line[1:]
        if line.endswith("|"):
            line = line[:-1]
        cells.append([c.strip() for c in line.split("|")])

    if len(cells) >= 2 and all(re.fullmatch(r":?-{2,}:?", c.replace(" ", "")) for c in cells[1]):
        header, body = cells[0], cells[2:]
        aligns = []
        for c in cells[1]:
            c = c.strip()
            aligns.append("center" if c.startswith(":") and c.endswith(":") else
                          "right" if c.endswith(":") else "left")
    else:
        header, body = cells[0], cells[1:]
        aligns = ["left"] * len(header)

    # 列语义
    hdr = [re.sub(r"\*", "", h) for h in header]
    grade_col = {i for i, h in enumerate(hdr) if "等级" in h}
    status_col = {i for i, h in enumerate(hdr) if "状态" in h}
    verdict_col = {i for i, h in enumerate(hdr) if "档位" in h}
    if not verdict_col:
        for i in range(len(header)):
            vals = [r[i] for r in body if i < len(r) and r[i].strip()]
            if vals and sum(1 for v in vals if verdict_only(v)) >= len(vals) * 0.6:
                verdict_col.add(i)
    num_col = set()
    for i in range(len(header)):
        vals = [re.sub(r"\*|,|%|％|—|–|~|≈|\+|-| ", "", row[i]) for row in body
                if i < len(row) and row[i].strip()]
        if vals and len(vals) >= max(2, len(body) * 0.6) and \
                sum(1 for v in vals if re.fullmatch(r"\d+(\.\d+)?", v)) >= len(vals) * 0.6:
            num_col.add(i)

    def cell(row, i):
        raw = row[i] if i < len(row) else ""
        if i in grade_col:
            pill = grade_pill(raw)
            if pill:
                return pill
        if i in status_col:
            pill = status_pill(raw)
            if pill:
                return pill
        return inline(raw)

    def dlen(s: str) -> int:
        return len(re.sub(r"[*`\[\]（）()、，。：:；;\s]", "", s))

    short = []
    wide = []
    for i in range(len(header)):
        vals = [row[i] for row in body if i < len(row)]
        m = max([dlen(header[i])] + [dlen(v) for v in vals])
        short.append(m <= 12)
        wide.append(m)

    out = ['<div class="tw">', "<table>", "<thead><tr>"]
    for i, h in enumerate(header):
        cls = []
        if i in num_col:
            cls.append("num")
        if i in grade_col or i in status_col or i in verdict_col:
            cls.append("tight")
        out.append(f'<th class="{" ".join(cls)}">{inline(h)}</th>')
    out.append("</tr></thead><tbody>")
    for row in body:
        if not any(c.strip() for c in row):
            continue
        out.append("<tr>")
        for i in range(len(header)):
            cls = []
            if i in num_col:
                cls.append("num")
            if i in status_col:
                cls.append("c-status")
            if i in grade_col:
                cls.append("c-grade")
            if i in verdict_col:
                cls.append("c-verdict")
            if short[i]:
                cls.append("nw")
            if i not in grade_col and i not in status_col and i not in verdict_col and not num_col:
                if wide[i] >= 30:
                    cls.append("wide")
                elif wide[i] >= 20:
                    cls.append("mid")
                elif i == 0 and wide[i] >= 8:
                    cls.append("first")
            out.append(f'<td class="{" ".join(cls)}">{cell(row, i)}</td>')
        out.append("</tr>")
    out.append("</tbody></table></div>")
    width = 96 * len(header) + 40
    return "".join(out).replace('<div class="tw">',
                                f'<div class="tw"><div class="tscroll" style="min-width:{max(520, width)}px">'
                                ).replace("</table></div>", "</table></div></div>")


# --------------------------------------------------------------------------
# 元信息
# --------------------------------------------------------------------------
TITLE_RE = re.compile(r"^(.+?)[（(]([0-9A-Za-z.\-]{3,12})[）)](.*)$")


def parse_meta_quote(lines: list[str]) -> tuple[list[tuple[str, str]], list[str]]:
    chips, notes = [], []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        for part in re.split(r"[　]", ln):
            part = part.strip()
            if not part:
                continue
            m = re.match(r"^([^：:]{2,12})[：:]\s*(.+)$", part)
            if m and not part.startswith("**"):
                chips.append((m.group(1).strip(), m.group(2).strip()))
            else:
                notes.append(part)
    return chips, notes


def extract_verdict(blocks: list[dict]) -> dict | None:
    for b in blocks:
        if b["t"] != "p":
            continue
        plain = re.sub(r"\*", "", b["text"])
        m = re.search(rf"结论\s*[:：]\s*([{VERDICT_CHARS}])\s*([^　\n]{{1,60}}?)(?=　|瓶颈|\s*$)", plain)
        if not m:
            continue
        bk = re.search(r"瓶颈条件\s*[:：]\s*(.+)$", plain)
        text = m.group(2).strip().strip("（(")
        return {"level": m.group(1), "text": text,
                "bottleneck": bk.group(1).strip() if bk else "", "block": b}
    return None


# --------------------------------------------------------------------------
# 渲染
# --------------------------------------------------------------------------
def render_parts(md: str, verdict_override: str | None = None,
                 stamp: str | None = None) -> dict:
    """把 Markdown 解析成页面片段（Flask 面板与单文件 HTML 共用）。

    返回的每个片段都已经是可直接插入页面的 HTML 字符串；`chip_list` /
    `verdict` / `info` 是结构化元信息，供报告库入库与列表展示使用。
    """
    md = re.sub(r"<!--.*?-->", "", md, flags=re.S)  # 编辑批注不进正文
    lines = md.splitlines()
    # 标题
    title_raw, rest_raw = "", ""
    for idx, ln in enumerate(lines):
        m = re.match(r"^#\s+(.*)$", ln.strip())
        if m:
            title_raw = m.group(1).strip()
            rest_raw = ""
            mm = TITLE_RE.match(title_raw)
            if mm:
                name, code, rest = mm.group(1), mm.group(2), mm.group(3).strip(" ：:")
            else:
                name, code, rest = title_raw, "", ""
            lines = lines[:idx] + lines[idx + 1:]
            break
    else:
        name, code, rest = "商业前景", "", ""

    blocks = parse_blocks(lines)

    # 元信息引用块（含「报告日期」）
    chips, notes = [], []
    if blocks and blocks[0]["t"] == "quote" and any("报告日期" in x for x in blocks[0]["lines"]):
        chips, notes = parse_meta_quote(blocks[0]["lines"])
        blocks = blocks[1:]

    vd = extract_verdict(blocks)
    if verdict_override and not vd:
        vd = {"level": verdict_override, "text": VERDICT.get(verdict_override, ("", 0))[0],
              "bottleneck": "", "block": None}
    if vd and vd.get("block") in blocks:
        blocks.remove(vd["block"])

    # 章节编号 + 目录
    sec_no = 0
    toc: list[tuple[int, str, str]] = []
    body: list[str] = []
    open_section = False

    def close_section():
        nonlocal open_section
        if open_section:
            body.append("</section>")
            open_section = False

    stat = {"tables": 0, "h2": 0, "quotes": 0}
    for b in blocks:
        if b["t"] == "h":
            lv = b["level"]
            if lv <= 2:
                close_section()
                sec_no += 1
                sid = f"sec-{sec_no}"
                toc.append((2, sid, re.sub(r"\*", "", b["text"])))
                body.append(f'<section class="card" id="{sid}">')
                body.append(f'<h2><span class="h2-t">{inline(b["text"])}</span></h2>')
                open_section = True
                stat["h2"] += 1
            else:
                sid = f"sec-{sec_no}-{len(toc)}"
                toc.append((3, sid, re.sub(r"\*", "", b["text"])))
                body.append(f'<h3 id="{sid}">{inline(b["text"])}</h3>')
            continue

        if b["t"] == "hr":
            continue

        if b["t"] == "p":
            body.append(f'<p>{inline(b["text"])}</p>')
            continue

        if b["t"] == "code":
            body.append(f'<pre class="calc"><code>{html.escape(b["text"])}</code></pre>')
            continue

        if b["t"] == "list":
            tag = "ol" if b["ordered"] else "ul"
            body.append(f"<{tag}>" + "".join(f"<li>{x}</li>" for x in b["items"]) + f"</{tag}>")
            continue

        if b["t"] == "table":
            body.append(render_table(b["rows"]))
            stat["tables"] += 1
            continue

        if b["t"] == "quote":
            text_all = " ".join(b["lines"])
            looks_quote = bool(re.match(r"^\s*[①-⑩]?\s*[「\"“]", text_all)) or "「" in text_all[:40]
            cls = "quote-card" if looks_quote else "note"
            if looks_quote:
                stat["quotes"] += 1
            inner = []
            for ln in b["lines"]:
                if not ln.strip():
                    continue
                inner.append(f"<p>{inline(ln.strip())}</p>")
            body.append(f'<blockquote class="{cls}">' + "".join(inner) + "</blockquote>")
            continue

    close_section()

    # 目录
    toc_html = ['<nav class="toc"><div class="toc-h">目录</div><ol>']
    for lv, sid, txt in toc:
        if lv == 2:
            toc_html.append(f'<li class="t2"><a href="#{sid}">{html.escape(txt)}</a></li>')
        else:
            esc = html.escape(txt)
            toc_html.append(f'<li class="t3"><a href="#{sid}" title="{esc}">{esc}</a></li>')
    toc_html.append("</ol></nav>")

    # 结论卡
    vcard = ""
    if vd:
        lv = vd["level"]
        num = VERDICT.get(lv, ("", 3))[1]
        vcard = f"""
<div class="wrap"><div class="verdict v{num}">
  <div class="vb"><span class="vb-char">{lv}</span><span class="vb-cap">结论档位</span></div>
  <div class="vt">
    <div class="vt-line"><strong>{html.escape(vd['text'] or VERDICT.get(lv, ('', 0))[0])}</strong></div>
    {f'<div class="vt-bn"><span class="lab">瓶颈条件</span>{inline(vd["bottleneck"])}</div>' if vd.get('bottleneck') else ''}
  </div>
</div></div>"""

    chips_html = "".join(
        f'<div class="chip"><span class="k">{html.escape(k)}</span><span class="v">{inline(v)}</span></div>'
        for k, v in chips)
    notes_html = "".join(f'<div class="hnote">{inline(x)}</div>' for x in notes)

    # 用入库时间（或源文件 mtime），而不是渲染时刻：同样的正文必须渲染出同样的字节，
    # 否则每次刷新都会变，版本对比与「正文未改动」的检测都会失效。
    generated = stamp or datetime.now().strftime("%Y-%m-%d %H:%M")
    page_title = f"{name}{f'（{code}）' if code else ''} · 商业前景与必然性检验"

    hero = f"""<header class="hero">
  <div class="wrap hero-in">
    <div class="eyebrow">商业前景 · 必然性检验</div>
    <h1>{html.escape(name)}{f'<span class="code">{html.escape(code)}</span>' if code else ''}</h1>
    <div class="sub">{html.escape(rest) or '证据与必然性'}</div>
    <div class="chips">{chips_html}</div>
    {notes_html}
  </div>
</header>"""

    info = {"name": name, "code": code, "verdict": vd["level"] if vd else "-",
            "sections": stat["h2"], "tables": stat["tables"]}
    return {
        "name": name, "code": code, "rest": rest, "page_title": page_title,
        "chips": chips_html, "notes": notes_html,
        "chip_list": chips, "note_list": notes,
        "hero": hero, "verdict_card": vcard, "toc": "".join(toc_html),
        "body": "".join(body), "generated": generated,
        "verdict": vd, "info": info,
    }


def render(md: str, verdict_override: str | None = None,
           stamp: str | None = None) -> tuple[str, dict]:
    """渲染成自包含的单文件 HTML（离线看 / 打印 / 存档用）。"""
    p = render_parts(md, verdict_override, stamp)
    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(p['page_title'])}</title>
<style>{CSS}</style>
</head>
<body>
<div id="prog"></div>
{p['hero']}
{p['verdict_card']}
<div class="wrap layout">
  {p['toc']}
  <main class="doc">
    {p['body']}
    <footer class="foot">
      <div class="legend">
        <span><b class="v v1">Ⅰ</b>已发生</span>
        <span><b class="v v2">Ⅱ</b>条件基本齐备</span>
        <span><b class="v v3">Ⅲ</b>条件不齐</span>
        <span><b class="v v4">Ⅳ</b>逻辑不可能</span>
      </div>
      <div class="gen">只判条件，不打分 · 定稿 {p['generated']} · stock-business-prospect</div>
    </footer>
  </main>
</div>
<script>{JS}</script>
</body>
</html>
"""
    return doc, p["info"]


CSS = r"""
*,*::before,*::after{box-sizing:border-box}
:root{
  --bg:#f5f3ee; --paper:#fff; --ink:#151a21; --ink2:#333c49; --ink3:#6b7480;
  --line:#e5e1d7; --line2:#efebe2;
  --navy:#12263f; --copper:#9a6a2f; --copper-l:#c9a06a;
  --v1:#0f6b4f; --v1bg:#e7f3ec; --v1ln:#bfdccd;
  --v2:#1b5e8c; --v2bg:#e8f1f8; --v2ln:#c3d9ea;
  --v3:#96580a; --v3bg:#fbf1df; --v3ln:#ecd5ac;
  --v4:#a32121; --v4bg:#faebeb; --v4ln:#eec4c4;
  --sans:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif;
  --serif:"Songti SC","Noto Serif CJK SC","Source Han Serif SC","STSong",Georgia,"Times New Roman",serif;
  --mono:"SF Mono",ui-monospace,Menlo,Consolas,"Liberation Mono",monospace;
}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink2);font:15px/1.85 var(--sans);
  -webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
#prog{position:fixed;top:0;left:0;height:2px;width:0;background:linear-gradient(90deg,var(--copper),var(--copper-l));z-index:99}
.wrap{max-width:1180px;margin:0 auto;padding:0 28px}
::selection{background:#f3e2c6;color:#111}

/* ---------- hero ---------- */
.hero{position:relative;background:linear-gradient(158deg,#0d1a28 0%,#14263a 52%,#1a2e45 100%);
  color:#fff;padding:52px 0 76px;overflow:hidden}
.hero::before{content:"";position:absolute;inset:0;opacity:.20;
  background-image:repeating-linear-gradient(115deg,rgba(255,255,255,.09) 0 1px,transparent 1px 46px),
                   repeating-linear-gradient(25deg,rgba(255,255,255,.05) 0 1px,transparent 1px 46px)}
.hero::after{content:"";position:absolute;right:-120px;top:-160px;width:520px;height:520px;border-radius:50%;
  background:radial-gradient(circle,rgba(201,160,106,.22),rgba(201,160,106,0) 66%)}
.hero-in{position:relative;z-index:1}
.eyebrow{font-size:12px;letter-spacing:.28em;color:var(--copper-l);text-transform:uppercase;margin-bottom:16px}
.hero h1{margin:0;font:600 40px/1.25 var(--serif);letter-spacing:.5px;color:#fff;display:flex;align-items:baseline;gap:14px;flex-wrap:wrap}
.hero h1 .code{font:500 15px/1 var(--mono);letter-spacing:.14em;color:#9fb1c6;
  border:1px solid rgba(255,255,255,.22);border-radius:3px;padding:7px 9px 6px;position:relative;top:-6px}
.sub{margin-top:10px;font-size:16px;color:#b9c6d6;font-family:var(--serif);letter-spacing:.02em}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin-top:26px}
.chip{display:flex;align-items:baseline;gap:8px;padding:6px 12px;border-radius:3px;
  background:rgba(255,255,255,.055);border:1px solid rgba(255,255,255,.11)}
.chip .k{font-size:11px;letter-spacing:.12em;color:#8b9cb0;white-space:nowrap}
.chip .v{font-size:13px;color:#e7eef6}
.chip .v strong{color:#fff}
.hnote{margin-top:14px;font-size:13px;color:#b3c1d2;border-left:2px solid rgba(201,160,106,.6);padding-left:12px}
.hnote strong{color:#fff;font-weight:600}

/* ---------- verdict card ---------- */
.verdict{position:relative;margin-top:-44px;background:var(--paper);border:1px solid var(--line);
  border-radius:5px;box-shadow:0 14px 34px -18px rgba(15,25,40,.35),0 1px 0 rgba(255,255,255,.6) inset;
  display:flex;gap:22px;padding:22px 26px;align-items:flex-start}
.verdict::before{content:"";position:absolute;left:0;top:0;bottom:0;width:4px;border-radius:5px 0 0 5px}
.verdict.v1::before{background:var(--v1)} .verdict.v2::before{background:var(--v2)}
.verdict.v3::before{background:var(--v3)} .verdict.v4::before{background:var(--v4)}
.vb{display:flex;flex-direction:column;align-items:center;gap:5px;min-width:76px}
.vb-char{width:60px;height:60px;display:flex;align-items:center;justify-content:center;border-radius:6px;
  font:600 30px/1 var(--serif)}
.v1 .vb-char{background:var(--v1bg);color:var(--v1);border:1px solid var(--v1ln)}
.v2 .vb-char{background:var(--v2bg);color:var(--v2);border:1px solid var(--v2ln)}
.v3 .vb-char{background:var(--v3bg);color:var(--v3);border:1px solid var(--v3ln)}
.v4 .vb-char{background:var(--v4bg);color:var(--v4);border:1px solid var(--v4ln)}
.vb-cap{font-size:10px;letter-spacing:.16em;color:var(--ink3)}
.vt{flex:1;min-width:0;padding-top:2px}
.vt-line{font:600 19px/1.5 var(--serif);color:var(--ink)}
.vt-line strong{font-weight:600}
.vt-bn{margin-top:8px;font-size:13.5px;line-height:1.75;color:#4b5462}
.vt-bn .lab{display:inline-block;font-size:10px;letter-spacing:.14em;color:#fff;background:var(--navy);
  border-radius:2px;padding:2px 6px;margin-right:8px;vertical-align:1px}

/* ---------- layout ---------- */
.layout{display:grid;grid-template-columns:214px minmax(0,1fr);gap:44px;padding:44px 28px 60px;align-items:start}
.toc{position:sticky;top:26px;font-size:13px;max-height:calc(100vh - 52px);overflow:auto}
.toc-h{font-size:10px;letter-spacing:.22em;color:var(--ink3);padding-bottom:10px;border-bottom:1px solid var(--line);margin-bottom:10px}
.toc ol{list-style:none;margin:0;padding:0}
.toc li{margin:0}
.toc a{display:block;padding:5px 0 5px 11px;color:#5a6472;text-decoration:none;border-left:2px solid transparent;
  line-height:1.5;transition:.15s}
.toc a:hover{color:var(--navy)}
.toc .t3 a{padding-left:24px;font-size:12.5px;color:#7b8593;display:-webkit-box;
  -webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.toc a.on{color:var(--navy);border-left-color:var(--copper);background:linear-gradient(90deg,rgba(154,106,47,.08),transparent 70%);font-weight:600}

/* ---------- cards ---------- */
.doc{min-width:0}
.card{background:var(--paper);border:1px solid var(--line);border-radius:5px;padding:26px 30px 28px;
  margin-bottom:20px;box-shadow:0 1px 2px rgba(20,26,38,.035)}
h2{margin:0 0 18px;font:600 20px/1.5 var(--serif);color:var(--navy);letter-spacing:.02em;
  display:flex;align-items:center;gap:10px;padding-bottom:13px;border-bottom:1px solid var(--line2)}
h2::before{content:"";width:4px;height:17px;background:var(--copper);border-radius:1px;flex:none}
h3{margin:26px 0 12px;font:600 15.5px/1.6 var(--sans);color:#1d2b3d;letter-spacing:.04em}
h3::before{content:"";display:inline-block;width:6px;height:6px;background:var(--copper);border-radius:50%;
  margin-right:9px;vertical-align:2px;opacity:.85}
h3:first-child{margin-top:0}
p{margin:0 0 13px}
p:last-child{margin-bottom:0}
strong{color:#101720;font-weight:600}
em{font-style:normal;color:#5c6472;background:linear-gradient(transparent 62%,rgba(201,160,106,.28) 62%)}
a{color:var(--v2);text-decoration:none;border-bottom:1px dotted rgba(27,94,140,.45)}
a:hover{border-bottom-style:solid}
code{font:13px/1.6 var(--mono);background:#f4f1ea;border:1px solid var(--line2);border-radius:3px;padding:1px 5px;color:#7a4d1d}
ul,ol{margin:0 0 14px;padding-left:1.35em}
li{margin:.34em 0}
li::marker{color:var(--copper)}
.li-sub{display:block;padding-left:1.1em;color:#414b59;font-size:14.2px}

/* 引用：原话 / 提示 */
blockquote{margin:16px 0;padding:0}
.quote-card{background:#f6f8fb;border-left:3px solid var(--navy);border-radius:0 4px 4px 0;padding:14px 18px 6px;position:relative}
.quote-card p{font-family:var(--serif);font-size:15px;color:#26303d;line-height:1.8;margin-bottom:9px;padding-left:10px}
.note{background:#fbf8f1;border-left:3px solid var(--copper-l);border-radius:0 4px 4px 0;padding:12px 18px 2px}
.note p{font-size:13.5px;color:#655c4d;line-height:1.8;margin-bottom:10px}

/* 计算块 */
pre.calc{background:#f7f6f1;border:1px solid var(--line);border-left:3px solid #b9c3cf;border-radius:0 4px 4px 0;
  padding:15px 18px;margin:16px 0;overflow-x:auto;font:12.8px/1.85 var(--mono);color:#2f3845;white-space:pre-wrap;word-break:break-word}
pre.calc code{background:none;border:0;padding:0;color:inherit;font:inherit}

/* 表格 */
.tw{margin:16px 0 18px;border:1px solid var(--line);border-radius:4px;background:#fff;overflow:hidden}
.tscroll{overflow-x:auto;min-width:0}
table{border-collapse:collapse;width:100%;font-size:13.4px;line-height:1.65}
thead th{background:#f7f5f0;color:#3a4552;font-weight:600;font-size:12.2px;letter-spacing:.04em;
  text-align:left;padding:11px 12px;border-bottom:1px solid #ddd7ca;white-space:nowrap}
tbody td{padding:10px 12px;border-bottom:1px solid var(--line2);vertical-align:top;color:#2f3743}
tbody tr:last-child td{border-bottom:0}
tbody tr:nth-child(even){background:#fcfbf8}
tbody tr:hover{background:#f8f5ee}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
td.c-status,th.tight{white-space:nowrap}
td.nw,th.nw{white-space:nowrap}
td.c-grade{width:1%;white-space:nowrap;text-align:center}
td.c-status{width:1%}
td.c-verdict{width:1%;white-space:nowrap}
td.wide{min-width:288px}
td.mid{min-width:190px}
td.first{min-width:132px}
table strong{color:#0d141d}

/* 等级 / 状态 / 档位 */
.g{display:inline-block;min-width:19px;text-align:center;font:600 11px/17px var(--mono);
  border-radius:2px;border:1px solid;margin-right:3px;padding:0 3px}
.gA{color:#0f6b4f;background:#e7f4ec;border-color:#c2ddcd}
.gB{color:#1b5e8c;background:#e9f1f8;border-color:#c6daeb}
.gC{color:#8a5a12;background:#fbf2e2;border-color:#ecd9b6}
.gD{color:#6b6f78;background:#f2f2f0;border-color:#dcdcd8}
.gE{color:#a32121;background:#fbecec;border-color:#eec9c9}
.g-tail{font-size:12px;color:var(--ink3)}
.st{display:inline-block;font-size:12px;font-weight:600;padding:1px 8px;border-radius:10px;white-space:nowrap}
.s-ok{color:#0f6b4f;background:#e7f4ec}
.s-part{color:#8a5a12;background:#fbf2e2}
.s-no{color:#a32121;background:#fbecec}
.s-null{color:#5d6673;background:#f0f0ee}
.v{font-family:var(--serif);font-weight:600;border-radius:2px;padding:0 2px;margin:0 1px}
.v.v1{color:var(--v1);background:var(--v1bg)}
.v.v2{color:var(--v2);background:var(--v2bg)}
.v.v3{color:var(--v3);background:var(--v3bg)}
.v.v4{color:var(--v4);background:var(--v4bg)}
.arrow{color:var(--ink3);margin:0 2px}
.gap{color:#a32121;font-weight:600;background:#fbeeee;border-radius:2px;padding:0 3px}

/* 页脚 */
.foot{margin-top:6px;padding:20px 4px 6px;border-top:1px solid var(--line);display:flex;justify-content:space-between;
  align-items:center;gap:14px;flex-wrap:wrap;font-size:12px;color:#8c949f;line-height:1.8}
.legend{display:flex;gap:16px;flex-wrap:wrap}
.legend span{display:inline-flex;align-items:center;gap:5px}
.legend b{font:600 12px/1.5 var(--serif);border-radius:2px;padding:0 3px}
.foot .gen{color:#a3a9b2;font-family:var(--mono);font-size:11.5px}

@media (max-width:1000px){
  .layout{grid-template-columns:1fr;gap:26px;padding:26px 20px 44px}
  .toc{position:static;max-height:none;border:1px solid var(--line);border-radius:5px;background:#fff;padding:14px 16px}
  .toc .t3{display:none}
  .toc ol{display:grid;grid-template-columns:1fr 1fr;gap:1px 14px}
  .toc a{border-left:0;padding:4px 0;font-size:12.5px}
  .toc a.on{background:none;border-left:0;color:var(--copper)}
  .wrap{padding:0 20px}
  .hero{padding:38px 0 66px}
  .hero h1{font-size:29px}
  .verdict{flex-direction:column;gap:14px;padding:20px}
  .vb{flex-direction:row;align-items:center;gap:10px}
  .vb-char{width:44px;height:44px;font-size:23px;border-radius:5px}
  .card{padding:20px 18px 22px}
  h2{font-size:18px}
}
@media print{
  body{background:#fff;font-size:10.5pt}
  #prog,.toc{display:none}
  .layout{display:block;padding:0}
  .hero{padding:24px 0 30px;-webkit-print-color-adjust:exact;print-color-adjust:exact}
  .card{box-shadow:none;page-break-inside:avoid;border-color:#ccc}
  .tw,table,pre.calc{page-break-inside:avoid}
  thead{display:table-header-group}
}
"""

JS = r"""
(function(){
  var prog=document.getElementById('prog');
  function onScroll(){
    var h=document.documentElement,max=h.scrollHeight-h.clientHeight;
    prog.style.width=(max>0?(h.scrollTop/max*100):0)+'%';
  }
  document.addEventListener('scroll',onScroll,{passive:true});onScroll();

  var links=[].slice.call(document.querySelectorAll('.toc a'));
  var map={};
  links.forEach(function(a){map[a.getAttribute('href').slice(1)]=a;});
  var obs=new IntersectionObserver(function(es){
    es.forEach(function(e){
      if(e.isIntersecting){
        links.forEach(function(a){a.classList.remove('on');});
        var a=map[e.target.id];
        if(a){a.classList.add('on');}
      }
    });
  },{rootMargin:'-8% 0px -72% 0px',threshold:0});
  document.querySelectorAll('.card[id],h3[id]').forEach(function(el){obs.observe(el);});
})();
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="把商业前景报告 Markdown 渲染成排版好的单文件 HTML")
    ap.add_argument("--md", help="Markdown 源文件")
    ap.add_argument("--dir", help="批量：渲染目录下所有 .md")
    ap.add_argument("--out", help="输出 HTML 路径（仅临时离线查看；正式报告请存入 web 报告库）")
    ap.add_argument("--verdict", choices=list(VERDICT_CHARS), help="源文件里没有结论段时手动指定档位")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if not args.md and not args.dir:
        ap.error("需要 --md 或 --dir")

    targets: list[str] = []
    if args.md:
        targets.append(args.md)
    if args.dir:
        for fn in sorted(os.listdir(args.dir)):
            if fn.lower().endswith(".md"):
                targets.append(os.path.join(args.dir, fn))

    ok = 0
    for src in targets:
        if not os.path.exists(src):
            print(f"❌ 找不到 {src}", file=sys.stderr)
            continue
        with open(src, "r", encoding="utf-8") as f:
            md = f.read()
        stamp = datetime.fromtimestamp(os.path.getmtime(src)).strftime("%Y-%m-%d %H:%M")

        out = args.out if (args.out and len(targets) == 1) else None
        if not out:
            base = os.path.splitext(os.path.basename(src))[0]
            parent = os.path.dirname(os.path.abspath(src))
            if os.path.basename(parent) == "src":
                out = os.path.join(os.path.dirname(parent), base + ".html")
            else:
                out = os.path.join(parent, base + ".html")

        doc, info = render(md, args.verdict, stamp)
        os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            f.write(doc)
        ok += 1
        if not args.quiet:
            print(f"✅ {os.path.basename(out)}　{info['name']}"
                  f"{'（' + info['code'] + '）' if info['code'] else ''}｜结论 {info['verdict']}"
                  f"｜{info['sections']} 节 / {info['tables']} 表｜{len(doc) // 1024} KB")
            print(f"   {out}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
