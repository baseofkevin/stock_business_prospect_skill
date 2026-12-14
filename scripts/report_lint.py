#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""report_lint.py — 报告自检：把「证据纪律」变成可执行的检查。

渲染器只负责好看，不负责有没有偷懒。这个脚本检查的是那些
「读起来没毛病、实际上把缺口糊过去了」的地方：

  E1 结论段缺失 / 档位非法 / 瓶颈条件为空
  E2 反证清单不足 3 条
  E3 正文引用的 doc id 在库里不存在（结论无法追溯）
  E4 判 Ⅱ（条件基本齐备）但库里仍有未满足/无法判断的条件
  W6 数字找不到单位（裸数字）

  W1 没写报告日期 / 数据截止
  W2 库里有条件缺口，报告里却没有一处【缺口】
  W3 跟踪指标少于 5 条
  W4 必要条件没进库（report-diff 无法追踪条件迁移）
  W5 判 Ⅲ 但库内条件全部满足（可能条件没登记全）
  W7 没有基率对照，也没有写「未取得失败者基率」
  W8 写了情景/概率，但没有标「未校准主观概率」
  W9 判 Ⅱ/Ⅲ 却没写「本判断的失效前提」——说得出在什么条件下认错，判断才可检验
  W10 产业资本动作缺主体/金额或股数/日期（资本三要素）
  W11 把「拟/计划/上限」写成已实施（计划≠实施、回购≠增持）
  W12 判 Ⅱ 但资本台账出现背离（减持/终止/放弃/净流出）
  W13 库里有资本动作，报告却没有「产业资本」节
  W14 写了五年规划/产业浪潮/未来爆发，却没有落到公司收入/订单/产能或暴露度

用法：
    python3 web/manage.py lint --code 300470      # 直接检查报告库里的最新版（正式流程）
    python3 scripts/report_lint.py --md /tmp/draft.md
    python3 scripts/report_lint.py --dir /tmp/drafts
    python3 scripts/report_lint.py --md x.md --json
    python3 scripts/report_lint.py --md x.md --strict   # 警告也算失败

退出码：有 error（或 --strict 下有 warning）时返回 1。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
try:
    import prospect_db as P
except Exception:  # noqa: BLE001  单独拷走脚本时仍可跑纯文本规则
    P = None

VERDICT_CHARS = "ⅠⅡⅢⅣ"
UNIT_HINTS = (
    "%", "％", "元", "万", "亿", "吨", "公斤", "千克", "克", "股", "家", "个", "人",
    "台", "套", "辆", "条", "项", "次", "页", "版", "号", "类", "级", "档", "期",
    "年", "月", "日", "天", "周", "季", "倍", "平", "立方", "亩", "公顷", "度",
    "GW", "GWh", "MW", "MWh", "kW", "kWh", "GWp", "万吨", "亿元", "万元", "美元",
    "bp", "pct", "ppm", "PPI", "CPI", "PE", "PB", "ROE", "毛利", "净利", "收入",
)
YEAR_RE = re.compile(r"(?:19|20)\d{2}")
DATE_RE = re.compile(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}")
NUM_RE = re.compile(r"(?<![\w#.\-])(\d+(?:\.\d+)?)(?![\w])")
DOC_REF_RE = re.compile(r"(?:doc|Doc|DOC|IR|ir|资料|证据|公告|记录表)\s*#(\d{1,7})")


# ---------------------------------------------------------------- helpers

def strip_code(md: str) -> str:
    """去掉代码块与行内代码，避免把示例数字当成正文。"""
    md = re.sub(r"```.*?```", "", md, flags=re.S)
    return re.sub(r"`[^`\n]*`", "", md)


def find_section(lines, keyword):
    """只匹配二级标题（##），不把 ### 子标题当成章节起点。"""
    for i, line in enumerate(lines):
        if re.match(r"^##(?!#)\s", line.lstrip()) and keyword in line:
            return i
    return -1


def count_items(lines, start, maxn=40):
    """数一个章节下的清单项：优先数 bullet，否则数表格数据行。"""
    bullets = rows = 0
    for line in lines[start + 1:start + maxn]:
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            break
        if re.match(r"^[-*+]\s+\S", s):
            bullets += 1
        elif s.startswith("|"):
            if re.match(r"^\|[\s:\-|]+\|$", s):
                continue
            rows += 1
    return bullets if bullets else max(0, rows - 1)


def has_unit_after(line: str, end: int) -> bool:
    tail = line[end:end + 8]
    return any(u in tail for u in UNIT_HINTS)


def bare_numbers(md: str):
    """找「指标 + 数值」但没有单位的写法。

    只查正文里 `X 为/是/达到/:/= 123` 这种句式，避免把年份、代码、
    序号、区间、表格里的数字全算成问题——规则太宽会让人直接无视它。
    """
    out = []
    in_code = False
    label_re = re.compile(
        r"([\u4e00-\u9fa5A-Za-z/]{2,14})\s*(?:为|是|达到|约为|约|等于|＝|=|：|:)\s*"
        r"(\d[\d,]*(?:\.\d+)?)")
    for ln in md.splitlines():
        s = ln.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code or s.startswith("|") or s.startswith("#") or not s:
            continue
        scan = DOC_REF_RE.sub("", s)
        scan = DATE_RE.sub("", scan)
        for m in label_re.finditer(scan):
            val = m.group(2).replace(",", "")
            end = m.end()
            if YEAR_RE.fullmatch(val):
                continue
            if has_unit_after(scan, end):
                continue
            # 「X 为 3–5」这种区间交给正文自己解释
            if scan[end:end + 1] in ("–", "-", "~", "至", "—"):
                continue
            out.append((val, m.group(1) + "…" + s[max(0, m.start() - 8):m.start() + 24]))
    return out


# ---------------------------------------------------------------- rules

def lint_text(md: str, db_ctx=None):
    """返回 (problems, info)。db_ctx = (conn, code) 或 None。"""
    problems = []

    def add(level, code, msg):
        problems.append({"level": level, "code": code, "msg": msg})

    lines = md.splitlines()
    plain = strip_code(md)
    # 兼容 **结论**：Ⅲ 与 **结论：Ⅲ 条件不齐** 两种写法
    plain = re.sub(r"[*_]", "", plain)

    # E1 结论段 / 档位 / 瓶颈
    m = re.search(r"结论\s*[:：]\s*([ⅠⅡⅢⅣ])", plain)
    verdict = None
    if not m:
        add("error", "E1", "找不到结论段。必须是「**结论**：Ⅲ 条件不齐」这种写法，"
                           "否则渲染器抓不到、report-diff 也没法比")
    else:
        verdict = m.group(1)
        if verdict not in VERDICT_CHARS:
            add("error", "E1", f"结论档位「{verdict}」不合法，只能是 Ⅰ/Ⅱ/Ⅲ/Ⅳ")
        b = re.search(r"瓶颈条件\s*[:：]\s*([^\n]+)", plain)
        if not b or not b.group(1).strip() or b.group(1).strip().startswith("<"):
            add("error", "E1", "结论段缺瓶颈条件：必须点名是哪一条挡路，"
                               "不能只写档位")

    # E2 反证清单
    idx = next((i for i, l in enumerate(lines) if "反证清单" in l), -1)
    if idx < 0:
        add("error", "E2", "找不到反证清单。列不出反证的预期不可检验，不能作判断依据")
    else:
        n = count_items(lines, idx, maxn=30)
        if n < 3:
            add("error", "E2", f"反证清单只有 {n} 条，至少 3 条且每条要能被数据证伪")

    # W1 元信息
    head = "\n".join(lines[:12])
    if "报告日期" not in head:
        add("warn", "W1", "开头缺「报告日期」，封面信息条会空着")
    if "数据截止" not in head:
        add("warn", "W1", "开头缺「数据截止」，读者无法判断这是哪一期的事实")

    # W3 跟踪指标
    ti = next((i for i, l in enumerate(lines)
               if l.lstrip().startswith("##") and "跟踪" in l), -1)
    if ti < 0:
        add("warn", "W3", "找不到「跟踪方案」章节，反证没有落地成可监控指标")
    else:
        n = count_items(lines, ti, maxn=60)
        if n < 5:
            add("warn", "W3", f"跟踪指标只有 {n} 条，建议 5–8 条（价格/量/供给/财务各一）")

    # E3 引用可追溯（需要库）
    if db_ctx:
        conn, code = db_ctx
        ids = sorted({int(x) for x in DOC_REF_RE.findall(plain)})
        if ids:
            ph = ",".join("?" for _ in ids)
            found = {r["id"] for r in conn.execute(
                f"SELECT id FROM document WHERE id IN ({ph})", ids)}
            missing = [i for i in ids if i not in found]
            if missing:
                add("error", "E3", "正文引用了库里不存在的资料："
                                   + "、".join(f"#{i}" for i in missing))

        # W4 / W2 / E4 / W5 条件一致性
        conds = P._condition_rows(conn, code)
        openn = [c for c in conds
                 if c["status"] in ("未满足", "无法判断") or P._condition_overdue(c)]
        gaps = plain.count("【缺口】")
        if not conds:
            add("warn", "W4", "库里还没有这个标的的必要条件，report-diff 无法追踪"
                              "「上次缺的那条补上了吗」。先 cond-add 再归档")
        else:
            if openn and gaps == 0:
                add("warn", "W2", f"库里有 {len(openn)} 条挡路条件，报告里却一个"
                                  f"【缺口】都没有——缺口是不是被写成『暂无数据』了？")
            if verdict == "Ⅱ" and openn:
                add("error", "E4", f"结论判 Ⅱ（条件基本齐备），但库里仍有 "
                                   f"{len(openn)} 条未满足/无法判断的条件")
            if verdict == "Ⅲ" and not openn:
                add("warn", "W5", "结论判 Ⅲ，但库内条件全部满足；可能还有条件没登记")

    # W6 裸数字
    bad = bare_numbers(md)
    if bad:
        ex = "；".join(f"{v}（{s}）" for v, s in bad[:4])
        add("warn", "W6", f"{len(bad)} 处数字缺少单位或口径，例：{ex}")

    # W8 情景概率标注
    if "情景" in md:
        if "未校准主观概率" not in md:
            add("warn", "W8", "写了「情景」但没有标「未校准主观概率」；"
                              "主观概率不能被读成精算结果")
        elif not re.search(r"\d+\s*%", md):
            add("warn", "W8", "情景没有概率数字；要么给概率并标未校准，要么不写概率")

    # W9 失效前提（自己在什么条件下认错）
    if verdict in ("Ⅱ", "Ⅲ"):
        sec_i = next((i for i, l in enumerate(lines)
                      if l.lstrip().startswith("##")
                      and ("失效前提" in l or "方法局限" in l)), -1)
        body_ok = False
        for l in lines[sec_i + 1: sec_i + 14] if sec_i >= 0 else []:
            if l.lstrip().startswith("##"):
                break
            s = l.strip(" \t-*·0123456789.、（)()")
            if s and s not in ("暂无", "无", "待补充", "待定", "不适用", "N/A"):
                body_ok = True
                break
        has_phrase = any(k in plain for k in
                         ("失效前提", "最没把握", "我会推翻", "什么情况下我会推翻"))
        placeholder = re.search(
            r"(失效前提|最没把握)[^\n]{0,12}[：:]?\s*(暂无|无|待补充|待定|不适用|N/A)", plain)
        if (not (body_ok or has_phrase)) or placeholder:
            add("warn", "W9", "结论判 Ⅱ/Ⅲ，但没有可用的「本判断的失效前提」："
                              "说出档位依赖的假设、自己最没把握的那条、什么条件下会推翻它；"
                              "写成「暂无」不算写了（模板第十节）")

    # W7 基率对照
    bi = next((i for i, l in enumerate(lines)
               if l.lstrip().startswith("##") and "基率" in l), -1)
    if bi < 0:
        if "未取得失败者基率" not in md:
            add("warn", "W7", "缺少「基率对照」：写参照类样本数/成功率，"
                              "或明确写「未取得失败者基率」；否则「这次不一样」没有成本")
    else:
        body = "\n".join(lines[bi:bi + 30])
        if "未取得失败者基率" not in body and not re.search(
                r"\d+\s*(?:个)?\s*样本|\d+(?:\.\d+)?\s*%|成功率", body):
            add("warn", "W7", "「基率对照」章节没有样本数/成功率，"
                              "也没有写「未取得失败者基率」")

    # W10/W11/W14 产业资本与赛道的文本纪律（不需要库）
    ci = find_section(lines, "产业资本")
    cap_body = ""
    if ci >= 0:
        body = []
        for line in lines[ci + 1:]:
            if re.match(r"^##(?!#)\s", line.lstrip()):
                break
            body.append(line)
        cap_body = "\n".join(body)
        rows = [x for x in body if x.strip().startswith("|")
                and not re.match(r"^\|[\s:\-|]+\|$", x.strip())]
        data_rows = [x for x in rows
                     if not any(k in x for k in ("日期", "主体", "方式"))]
        empty = [x for x in data_rows if x.strip("| \t") and not re.search(r"\d", x)]
        if empty:
            add("warn", "W10", f"产业资本表有 {len(empty)} 行没有数字：资本动作至少要有"
                               f"金额/股数、比例或日期，否则无法判断强度")
        if not re.search(r"\d{4}[-/]\d{1,2}", cap_body):
            add("warn", "W10", "产业资本节没有任何日期：无法判断这是哪一期的事实")
        if not re.search(r"(亿|万|%|股|元)", cap_body):
            add("warn", "W10", "产业资本节没有任何金额/股数/比例：等于只写了故事")

    if cap_body and re.search(r"十五五|五年规划|产业浪潮|未来产业|未来爆发", cap_body):
        if not re.search(r"暴露|收入占比|毛利占比|营收占比|订单|中标|产能", cap_body):
            add("warn", "W14", "产业资本节写了五年规划/产业浪潮/未来爆发，但没有公司"
                               "收入/毛利/订单/产能或暴露度——政策标签不等于公司受益")

    for m in re.finditer(r"拟(?:增持|减持|回购|定增|向特定对象发行)[^。；\n]{0,60}", md):
        seg = m.group(0)
        if re.search(r"已(?:增持|减持|回购|完成|实施)", seg):
            add("warn", "W11", f"「计划」与「已实施」写在同一句：{seg[:46]}…"
                               "——计划只证明意图，等完成公告再写已发生")
    if re.search(r"回购[^。\n]{0,24}(?:上限|不超过)\s*\d", md) \
            and "实施率" not in md and "已回购" not in md:
        add("warn", "W11", "回购只写了上限/不超过，没有实施率或已回购金额——"
                           "上限是意愿，不是实际")

    # W12/W13 需要库：资本台账与档位/章节的一致性
    if db_ctx:
        conn, code = db_ctx
        caps = [dict(r) for r in conn.execute(
            "SELECT * FROM capital_action WHERE code=? ORDER BY id", (code,)).fetchall()]
        if caps:
            if ci < 0:
                add("warn", "W13", f"库里有 {len(caps)} 条资本动作，报告却没有"
                                   f"「产业资本」节——行为证据没进正文")
            cutoff = (date.today() - timedelta(days=365)).isoformat()
            win = [c for c in caps if (c.get("end_date") or c.get("start_date") or "") >= cutoff]
            if verdict == "Ⅱ":
                if any(c["action"] in ("终止", "放弃", "下调") for c in win):
                    add("warn", "W12", "结论判 Ⅱ，但资本台账出现终止/放弃/下调；"
                                       "资本背离可以降档，不能只用基本面升级")
                net_pct = sum(P._capital_signed_pct(c) for c in win)
                if net_pct <= -1:
                    add("warn", "W12", f"结论判 Ⅱ，但 12 个月资本净流出 {abs(net_pct):.1f}% "
                                       f"流通市值；先解释这个背离，再谈条件齐备")
                if re.search(r"(因|由于|基于)[^。\n]{0,24}(增持|回购|定增|战投|举牌)"
                             r"[^。\n]{0,24}(上调|升至|改判)[^。\n]{0,8}Ⅱ", plain):
                    add("warn", "W12", "疑似用资本动作单独把档位升到 Ⅱ；"
                                       "资本证据只能证伪，不能单独证实")

    info = {"verdict": verdict, "errors": sum(1 for p in problems if p["level"] == "error"),
            "warnings": sum(1 for p in problems if p["level"] == "warn")}
    return problems, info


def connect_db(db_path, code):
    if not P or not os.path.exists(db_path):
        return None
    try:
        conn = P.connect(db_path)
        P.init_db(conn, quiet=True)
        return (conn, code)
    except SystemExit:
        return None


def infer_code(md: str, path: str):
    m = re.search(r"[（(](\d{6})[）)]", md)
    if m:
        return m.group(1)
    m = re.match(r"(\d{6})", os.path.basename(path))
    return m.group(1) if m else None


def lint_file(path, db_path, strict=False):
    with open(path, encoding="utf-8") as f:
        md = f.read()
    code = infer_code(md, path)
    db_ctx = connect_db(db_path, code) if code else None
    problems, info = lint_text(md, db_ctx)
    if strict:
        info["errors"] += info["warnings"]
    info.update({"file": path, "code": code, "problems": problems,
                 "ok": info["errors"] == 0})
    return info


# ---------------------------------------------------------------- cli

def main() -> int:
    ap = argparse.ArgumentParser(description="报告自检：证据纪律的可执行版本")
    ap.add_argument("--md", help="单篇 Markdown 写作源")
    ap.add_argument("--dir", help="批量检查目录下的 *.md")
    ap.add_argument("--db", default=P.DEFAULT_DB if P else "data/prospect.db")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--strict", action="store_true", help="警告也算失败")
    args = ap.parse_args()

    if not args.md and not args.dir:
        ap.error("需要 --md 或 --dir")
    files = [args.md] if args.md else sorted(glob.glob(os.path.join(args.dir, "*.md")))
    if not files:
        print("没有找到可检查的 Markdown")
        return 1

    results = [lint_file(f, args.db, args.strict) for f in files]
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0 if all(r["ok"] for r in results) else 1

    bad = 0
    for r in results:
        icon = "✅" if r["ok"] else "❌"
        print(f"{icon} {os.path.basename(r['file'])}｜{r['code'] or '未识别代码'}"
              f"｜结论 {r['verdict'] or '-'}｜{r['errors']} error / {r['warnings']} warn")
        for p in r["problems"]:
            mark = "❌" if p["level"] == "error" else "⚠️ "
            print(f"   {mark} {p['code']} {p['msg']}")
        if not r["ok"]:
            bad += 1
    print(f"\n合计 {len(results)} 篇｜失败 {bad} 篇"
          f"{'（--strict）' if args.strict else ''}")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
