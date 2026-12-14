#!/usr/bin/env python3
"""多渠道发现：搜索 / 公众号 / RSS / 直给链接 → 同一个库。

为什么不是"接三个源"：任何单一入口都有盲区。公告只写公司愿意写的，
研报只写卖方想推的，搜索只给你排过序的。所以这里做成**可插拔的渠道层**，
能用的自动用上，被封的自动跳过并告诉你缺什么（通常是一段 cookie）。

渠道分三类：
  1. 搜索引擎：必应 / 360 / 百度 / 搜狗（国内四个，两个基本免 cookie）
  2. 公众号：搜狗微信搜索（需 cookie）、RSS、以及用户直接转来的链接
  3. 直接入口：--url 收单个链接，--feed 拉 RSS

大模型的角色：**它给检索词，不给证据**。用 --query / --query-file 把它生成的
检索意图灌进来，抓回来的东西仍按域名和正文定级；模型直接说的结论一律 E 级，
不进事实层（见 references/06-evidence-standards.md）。

用法：
  python3 discover.py --engine-check                     # 先看哪个引擎现在通
  python3 discover.py --code 600328 --dry-run            # 看会搜什么、命中多少
  python3 discover.py --code 600328                      # 按意图模板全网搜
  python3 discover.py --code 600328 --query "天然碱 环评 批复"
  python3 discover.py --code 600328 --query-file /tmp/q.txt
  python3 discover.py --code 000629 --engine bing,so --per 6 --max 15
  python3 discover.py --code 000629 --url "https://mp.weixin.qq.com/s/xxx"
  python3 discover.py --code 000629 --feed "https://example.com/feed.xml"
"""

import argparse
import html
import os
import re
import sys
import time
import urllib.parse
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import prospect_db as P  # noqa: E402
import collect as C
import net_fetch as N  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_CFG = os.path.join(ROOT, "data", "sources.toml")


# ---------------------------------------------------------------- 解析工具

def _clean(s):
    s = re.sub(r"<[^>]{1,40}>", "", s or "")
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def _abs(u, base):
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("/"):
        return base + u
    return u


def _hits(pattern, h, flags=re.S):
    return re.findall(pattern, h, flags)


# ---------------------------------------------------------------- 引擎适配器
# 每个 parse(h, base) 返回 [{title,url,snippet}]。结构变了就只改这一个函数。

def parse_bing(h, base):
    out = []
    for blk in re.findall(r'<li class="b_algo".*?(?=<li class="b_algo"|</ol>)', h, re.S):
        m = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not m:
            continue
        sn = re.search(r'<p[^>]*>(.*?)</p>', blk, re.S)
        out.append({"title": _clean(m.group(2)), "url": _abs(m.group(1), base),
                    "snippet": _clean(sn.group(1)) if sn else ""})
    return out


def parse_so(h, base):
    out = []
    for m in re.finditer(r'<h3[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', h, re.S):
        blk_start = m.end()
        nxt = h.find("<h3", blk_start)
        blk = h[blk_start:nxt if nxt > 0 else blk_start + 1200]
        sn = re.search(r'class="res-desc"[^>]*>(.*?)</p>', blk, re.S) or \
            re.search(r'<p[^>]*>(.*?)</p>', blk, re.S)
        out.append({"title": _clean(m.group(2)), "url": _abs(m.group(1), base),
                    "snippet": _clean(sn.group(1)) if sn else ""})
    return out


def parse_baidu(h, base):
    out = []
    for blk in re.findall(r'<div[^>]*class="result[^"]*c-container[^"]*".*?(?=<div[^>]*class="result)', h, re.S):
        m = re.search(r'<h3[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not m:
            continue
        sn = re.search(r'class="[^"]*content-right[^"]*"[^>]*>(.*?)</div>', blk, re.S) or \
            re.search(r'class="c-abstract"[^>]*>(.*?)</div>', blk, re.S)
        out.append({"title": _clean(m.group(2)), "url": _abs(m.group(1), base),
                    "snippet": _clean(sn.group(1)) if sn else ""})
    return out


def parse_sogou(h, base):
    out = []
    for m in re.finditer(r'<h3[^>]*class="vr-title"[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', h, re.S):
        out.append({"title": _clean(m.group(2)), "url": _abs(m.group(1), base),
                    "snippet": ""})
    return out


def parse_weixin(h, base):
    """搜狗微信：链接是 /link?url=... 的相对地址，需要拼回站点。"""
    out = []
    for m in re.finditer(r'<h3>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', h, re.S):
        out.append({"title": _clean(m.group(2)),
                    "url": _abs(m.group(1).replace("&amp;", "&"), base),
                    "snippet": ""})
    return out


def parse_rss(h, base):
    """RSS / Atom：只要有 title + link 就够，正文让入库时去抓。"""
    out = []
    for m in re.finditer(r"<item[^>]*>(.*?)</item>", h, re.S):
        blk = m.group(1)
        t = re.search(r"<title[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", blk, re.S)
        l = re.search(r"<link[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>", blk, re.S)
        if t and l:
            out.append({"title": _clean(t.group(1)), "url": _clean(l.group(1)),
                        "snippet": ""})
    if not out:
        for m in re.finditer(r"<entry[^>]*>(.*?)</entry>", h, re.S):
            blk = m.group(1)
            t = re.search(r"<title[^>]*>(.*?)</title>", blk, re.S)
            l = re.search(r'<link[^>]*href="([^"]+)"', blk, re.S)
            if t and l:
                out.append({"title": _clean(t.group(1)), "url": l.group(1),
                            "snippet": ""})
    return out


def search_cninfo_ft(query, per, since_months=None):
    """巨潮全文检索：按关键词搜全市场公告。

    比搜索引擎可靠得多——它搜的是原始公告全文，返回的是 PDF 原件，
    而且能搜出**别人家**的公告：同行扩产、上游投产、客户招标，这些都不在目标公司的公告里。
    """
    import json
    start = ""
    if since_months:
        start = (date.today() - timedelta(days=int(since_months) * 30)).isoformat()
    q = urllib.parse.urlencode({
        "searchkey": query, "sdate": start, "edate": date.today().isoformat(),
        "isfulltext": "false",
        "sortName": "pubdate", "sortType": "desc", "pageNum": 1})
    raw = C.http_post(f"http://www.cninfo.com.cn/new/fulltextSearch/full?{q}", {},
                      source="巨潮全文检索")
    js = json.loads(raw.decode("utf-8", "ignore"))
    out = []
    for it in (js.get("announcements") or []):
        adj = it.get("adjunctUrl") or ""
        ts = it.get("announcementTime")
        day = datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d") if ts else None
        if start and day and day < start:
            continue
        title = _clean(it.get("announcementTitle") or "")
        m = re.match(r"^([^:：]{2,10})[:：]\s*(.+)$", title)
        if m and m.group(1) in m.group(2):
            title = m.group(2)
        sec = it.get("secName") or ""
        if not adj:
            continue
        # 巨潮是模糊匹配：搜"中盐"会连"盐酸"一起返回（泽璟制药、旺山旺水都这么进来的）。
        # 所以要求检索词确实出现在标题或公司简称里，宁少不错。
        if query not in title and query not in sec:
            continue
        disp = title if (sec and sec in title) else (f"{sec}：{title}" if sec else title)
        out.append({
            "title": disp,
            "date": day,
            "url": f"http://www.cninfo.com.cn/new/disclosure/detail?stockCode={it.get('secCode')}"
                   f"&announcementId={it.get('announcementId')}",
            "pdf": f"http://static.cninfo.com.cn/{adj}",
            "type": "annual_report" if "年度报告" in title else "announcement",
            "source": "巨潮全文检索",
            "level": "A",
            "tag": f"关联:{sec}",
        })
        if len(out) >= per:
            break
    return out


ENGINES = {
    "so": {"tpl": "https://www.so.com/s?q={q}",
           "base": "https://www.so.com", "parse": parse_so,
           "hint": "一般可用，连发易限流"},
    "bing": {"tpl": "https://cn.bing.com/search?q={q}&count={n}",
             "base": "https://cn.bing.com", "parse": parse_bing,
             "hint": "时好时坏，多词查询常降级"},
    "cninfo_ft": {"tpl": "cninfo", "base": "", "parse": None,
                  "hint": "巨潮公告全文检索，最稳（含别家公告）"},
    "baidu": {"tpl": "https://www.baidu.com/s?wd={q}&rn={n}",
              "base": "https://www.baidu.com", "parse": parse_baidu,
              "hint": "常被拦，需在配置里给 cookie"},
    "sogou": {"tpl": "https://www.sogou.com/web?query={q}",
              "base": "https://www.sogou.com", "parse": parse_sogou,
              "hint": "常被拦，需 cookie"},
    "weixin": {"tpl": "https://weixin.sogou.com/weixin?type=2&query={q}",
               "base": "https://weixin.sogou.com", "parse": parse_weixin,
               "hint": "公众号搜索，需 cookie；也可直接 --url 转文章链接"},
    "rss": {"tpl": "{q}", "base": "", "parse": parse_rss, "hint": "RSS/Atom 源"},
}


def fetch_engine(name, query, per, cookie=None, since_months=None):
    if name == "cninfo_ft":
        return search_cninfo_ft(query, per, since_months=since_months)
    cfg = ENGINES[name]
    url = cfg["tpl"].format(q=urllib.parse.quote(query), n=per)
    h = C.http_get(url, referer=cfg["base"] + "/", cookie=cookie,
                   source=f"搜索引擎:{name}").decode("utf-8", "ignore")
    hits = cfg["parse"](h, cfg["base"])[:per]
    if not hits and (len(h) < 5000 or re.search(
            r"验证码|antispider|安全验证|请输入验证|访问过于频繁|请开启JavaScript", h, re.I)):
        raise ValueError("被反爬（需配置 cookie）")
    return hits


# ---------------------------------------------------------------- 检索计划

DEFAULT_INTENTS = [
    "{name} {kw}",
    "{kw} 产能 投产 环评",
    "{kw} 招标 中标 合同",
    "{name} 调研 纪要 电话会",
    "{kw} 价格 库存 开工率",
    "{name} 风险 诉讼 处罚 监管",
    "{kw} 新增产能 退出 检修",
]


def build_queries(cfg, c, code, extra=None, cap=6):
    """检索词 = 意图模板 × (公司名/关键词)。

    注意不要做全交叉：8 个意图 × 4 个关键词 = 32 次请求，够把引擎打到限流。
    这里改成轮转——每个意图只配一个词，保证角度分散，请求数等于意图数。
    """
    if extra:
        return list(dict.fromkeys(extra))
    intents = (cfg.get("defaults", {}).get("intents") or DEFAULT_INTENTS)
    names = [c.get("name") or code] + list(c.get("aliases") or [])
    kws = list(c.get("keywords") or []) or [c.get("name") or code]
    out = []
    for i, it in enumerate(intents[:cap] if cap else intents):
        nm = names[i % len(names)]
        kw = kws[i % len(kws)]
        try:
            out.append(re.sub(r"\s+", " ", it.format(name=nm, kw=kw, code=code)).strip())
        except (KeyError, IndexError):
            out.append(it)
    return list(dict.fromkeys(out))


SIGNALS = ("万吨", "产能", "产量", "价格", "库存", "开工", "招标", "中标", "投产",
           "环评", "同比", "元/吨", "政策", "进口", "出口", "检修", "扩产", "项目")


def relevant(item, c, code):
    """相关性两道闸：先认公司身份，再认行业信号。

    只按关键词放行的后果很具体：搜"PVC 产能"会灌进一堆百科词条和科普文，
    它们有"PVC"但没有公司、没有数字、也不是这件事。所以纯关键词命中时，
    还要求正文里出现行业信号词且带数字，否则一律丢。
    """
    hay = (item.get("title") or "") + " " + (item.get("snippet") or "")
    ids = [c.get("name") or "", code] + list(c.get("aliases") or [])
    if any(i and i in hay for i in ids):
        return True
    kws = list(c.get("keywords") or [])
    if not any(k and k in hay for k in kws):
        return False
    return any(s in hay for s in SIGNALS) and re.search(r"\d", hay) is not None


BLACK = ("baidu.com/link", "so.com/link", "sogou.com/link", "zhidao.baidu.com",
         "wenku.baidu.com", "v.qq.com", "ixigua.com", "douyin.com")


def resolve(u):
    """把引擎的跳转链接还原成真实地址，方便去重和复核。失败就原样返回。"""
    if not any(b in u for b in ("/link?", "so.com/link", "sogou.com/link")):
        return u
    try:
        r = N.fetch(u, timeout=12, source="搜索引擎跳转", headers={
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": "https://www.so.com/"})
        final, body = r.final_url or u, r.body[:6000].decode("utf-8", "ignore")
        if final != u and "/link?" not in final:
            return final
        # 有些跳转页不走 302，而是 JS / meta 跳
        m = re.search(r"""(?:location\.(?:href|replace)\s*\(\s*['"]|URL\s*=\s*['"])"""
                      r"""(https?://[^'"]+)""", body)
        if m:
            return m.group(1)
        m = re.search(r'http-equiv="refresh"[^>]*?url=([^"\'>\s]+)', body, re.I)
        if m:
            return m.group(1)
    except Exception:  # noqa: BLE001
        pass
    return u


# ---------------------------------------------------------------- main

def ingest_url(conn, db, code, item, dry=False, level=None):
    if conn.execute("SELECT 1 FROM document WHERE url=? LIMIT 1", (item["url"],)).fetchone():
        return "skip"
    if dry:
        return "plan"
    ns = C._ns(db=db, code=code, url=item["url"], title=item.get("title"),
               level=level or item.get("level"), source=item.get("source"),
               date=item.get("date"), no_fetch=False)
    before = conn.execute("SELECT COUNT(*) FROM document").fetchone()[0]
    P.cmd_ingest(ns)
    after = conn.execute("SELECT COUNT(*) FROM document").fetchone()[0]
    return "new" if after > before else "dup"


def write_candidates(code, cands):
    """链接还原不出来的，落成一份候选清单——给人挑，不往库里灌抓不准的东西。"""
    d = os.path.join(ROOT, "data", "candidates")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, f"候选-{code}-{date.today()}.md")
    with open(p, "w", encoding="utf-8") as f:
        f.write(f"# {code} 候选链接 {date.today()}\n\n")
        f.write("搜索命中但跳转链接还原不出真实地址。挑出想要的，用\n"
                "`prospect_db.py ingest --code " + code + " --url <地址>` 逐条收。\n\n")
        f.write("| # | 引擎 | 标题 | 链接 |\n|---|---|---|---|\n")
        for i, x in enumerate(cands, 1):
            t = (x.get("title") or "").replace("|", "／")
            f.write(f"| {i} | {x.get('engine', '')} | {t[:60]} | {x.get('url', '')} |\n")
        f.write(f"\n共 {len(cands)} 条。\n")
    return p


def main():
    ap = argparse.ArgumentParser(description="多渠道发现：搜索/公众号/RSS/链接 → 本地库")
    ap.add_argument("--code")
    ap.add_argument("--db", default=P.DEFAULT_DB)
    ap.add_argument("--config", default=DEFAULT_CFG)
    ap.add_argument("--engine", default="so,bing", help="逗号分隔；默认 so,bing（实测最稳的两个）")
    ap.add_argument("--query", action="append", help="自己给检索词，可重复（大模型生成的词从这里进）")
    ap.add_argument("--query-file", help="一行一个检索词")
    ap.add_argument("--per", type=int, default=5, help="每个查询取前几条")
    ap.add_argument("--max", type=int, default=12, help="本次最多入库几条")
    ap.add_argument("--maxq", type=int, default=6, help="最多用几个检索词（防限流，默认 6）")
    ap.add_argument("--sleep", type=float, default=2.0, help="每次请求间隔秒数，默认 2")
    ap.add_argument("--since-months", type=int, default=18, help="只收这个月数内的（初筛用）")
    ap.add_argument("--url", action="append", help="直接收链接（公众号/新闻/任何页面）")
    ap.add_argument("--feed", action="append", help="RSS/Atom 源，可重复")
    ap.add_argument("--level", help="强制证据等级；不填按渠道自动判")
    ap.add_argument("--cookie", help="临时给一个 Cookie（等价于配置里的 defaults.cookies.<引擎>）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--engine-check", action="store_true", help="只测引擎连通性")
    ap.add_argument("--insecure", action="store_true",
                    help="关闭 TLS 证书校验（仅用于本地排障，不建议长期使用）")
    args = ap.parse_args()
    N.configure(insecure=args.insecure)

    cfg, _ = C.load_config(args.config)

    if args.engine_check:
        live = []
        print(f"🔌 引擎连通性（{date.today()}）\n")
        for name, e in ENGINES.items():
            if name == "rss":
                continue
            ck = (cfg.get("defaults", {}).get("cookies") or {}).get(name)
            try:
                got = fetch_engine(name, "钒钛股份", 3, ck, since_months=18)
                if got:
                    live.append(name)
                    print(f"  ✅ {name:<8} {len(got):>2} 条　{e['hint']}")
                else:
                    print(f"  ⚠️  {name:<8}  0 条　{e['hint']}")
            except Exception as ex:  # noqa: BLE001
                print(f"  ⛔ {name:<8} {type(ex).__name__}: {str(ex)[:34]}　{e['hint']}")
        print(f"\n可用：{','.join(live) or '无'}")
        print("被封的给 cookie 即可：浏览器登录该站 → 开发者工具 → 复制 Cookie → "
              "写进 sources.toml 的 [defaults.cookies]（按引擎名）。")
        print("没有引擎可用也不影响主流程：公告/财报/行情走 collect.py，"
              "公众号文章直接 --url 转进来。")
        return

    if not args.code:
        ap.error("需要 --code，或用 --engine-check / --url（--url 也要 --code 归到自己名下）")

    conn = P.connect(args.db)
    P.init_db(conn, quiet=True)
    N.configure(conn=conn, insecure=args.insecure)
    c = C.company_cfg(cfg, args.code)
    cookies = (cfg.get("defaults", {}) or {}).get("cookies") or {}

    print(f"🔎 发现　{args.code} {c.get('name', '')}"
          f"{'　[试运行]' if args.dry_run else ''}")
    stat = {"new": 0, "skip": 0, "dup": 0, "plan": 0, "fail": 0}

    # ① 直接给的链接：最可靠，先收
    for u in (args.url or []):
        item = {"title": None, "url": u, "source": "手投链接"}
        r = ingest_url(conn, args.db, args.code, item, args.dry_run, args.level)
        k = "fail" if r.startswith("fail") else r
        stat[k] = stat.get(k, 0) + 1
        print(f"   {'·' if k == 'plan' else '✅' if k == 'new' else '⏭'} {u[:80]}")

    # ② RSS
    for f in (args.feed or []):
        try:
            h = C.http_get(f, source="RSS").decode("utf-8", "ignore")
            items = parse_rss(h, f)
        except Exception as ex:  # noqa: BLE001
            print(f"   ⚠️  feed 失败 {f[:50]}：{type(ex).__name__}")
            continue
        print(f"   feed {f[:50]}：{len(items)} 条")
        for it in items[:args.per]:
            r = ingest_url(conn, args.db, args.code, {**it, "source": "RSS"},
                           args.dry_run, args.level)
            k = "fail" if r.startswith("fail") else r
            stat[k] = stat.get(k, 0) + 1
            if k in ("new", "plan"):
                print(f"     {'·' if k == 'plan' else '✅'} {it['title'][:50]}")

    # ③ 搜索
    extra = list(args.query or [])
    if args.query_file and os.path.exists(args.query_file):
        with open(args.query_file, encoding="utf-8") as fh:
            extra += [ln.strip() for ln in fh if ln.strip() and not ln.startswith("#")]
    queries = build_queries(cfg, c, args.code, extra, cap=args.maxq)
    engines = [e.strip() for e in args.engine.split(",") if e.strip()]

    # ③a 巨潮全文检索：它按"词"搜，不吃长句，所以单独用短词逐条搜。
    # 这一条最有价值的是能搜出**别家**公告——同行扩产、上游投产、客户招标。
    if "cninfo_ft" in engines and stat["new"] < args.max and args.code:
        engines = [e for e in engines if e != "cninfo_ft"]
        words = [c.get("name") or args.code] + list(c.get("aliases") or []) + \
                list(c.get("keywords") or [])
        # 显式 --query / --query-file 也要能用于巨潮；巨潮按短词搜，不按长句搜。
        explicit = list(args.query or [])
        if args.query_file and os.path.exists(args.query_file):
            with open(args.query_file, encoding="utf-8") as fh:
                explicit += [ln.strip() for ln in fh
                             if ln.strip() and not ln.startswith("#")]
        for q in explicit:
            words += [w for w in re.split(r"[\s,，、;；/]+", q) if 2 <= len(w) <= 16]
        words = list(dict.fromkeys([w for w in words if w]))[:args.maxq]
        print(f"   巨潮全文检索：{'、'.join(words)}")
        seen_pdf = set()
        for w in words:
            if stat["new"] >= args.max:
                break
            if args.sleep:
                time.sleep(args.sleep)
            try:
                hits = search_cninfo_ft(w, args.per, since_months=args.since_months)
            except Exception as ex:  # noqa: BLE001
                print(f"   ⛔ cninfo_ft 「{w}」{type(ex).__name__}: {str(ex)[:30]}")
                continue
            if args.dry_run:
                print(f"   cninfo_ft 「{w}」命中 {len(hits)}")
            for it in hits:
                if stat["new"] >= args.max:
                    break
                r = C.ingest_doc(conn, args.db, args.code, it, args.dry_run,
                                 seen_titles=seen_pdf)
                k = "fail" if r.startswith("fail") else r
                stat[k] = stat.get(k, 0) + 1
                if k in ("new", "plan"):
                    print(f"     {'·' if k == 'plan' else '✅'} [巨潮] {it['title'][:46]}")

    if queries and stat["new"] < args.max:
        print(f"   检索词 {len(queries)} 个 × 引擎 {','.join(engines)}")
        seen, dead, fails, cands = set(), set(), {}, []
        for q in queries:
            if stat["new"] >= args.max or len(dead) >= len(engines):
                break
            for eng in engines:
                if eng in dead or stat["new"] >= args.max:
                    continue
                if eng not in ENGINES:
                    print(f"   ⚠️  未知引擎 {eng}（可用：{', '.join(ENGINES)}）")
                    dead.add(eng)
                    continue
                if args.sleep:
                    time.sleep(args.sleep)
                try:
                    hits = fetch_engine(eng, q, args.per, cookies.get(eng) or args.cookie,
                                        since_months=args.since_months)
                    fails[eng] = 0
                except Exception as ex:  # noqa: BLE001
                    fails[eng] = fails.get(eng, 0) + 1
                    print(f"   ⛔ {eng} 「{q[:18]}」{type(ex).__name__}: {str(ex)[:26]}")
                    if fails[eng] >= 2:
                        dead.add(eng)
                        print(f"   ⛔ {eng} 连续失败，本次停用（多是被限流：等 10 分钟，"
                              f"或按提示加 cookie）")
                    continue
                if args.dry_run:
                    print(f"   {eng} 「{q[:22]}」命中 {len(hits)}")
                seen_pdf = set()
                for it in hits:
                    if stat["new"] >= args.max:
                        break
                    # 巨潮全文检索给的是 PDF 原件，直接走采集器的入库路径；
                    # 这类是"别家公告"，不做公司名相关性过滤（价值恰恰在于它不是本公司说的）
                    if eng == "cninfo_ft":
                        if it["url"] in seen:
                            continue
                        seen.add(it["url"])
                        r = C.ingest_doc(conn, args.db, args.code, it, args.dry_run,
                                         seen_titles=seen_pdf)
                        k = "fail" if r.startswith("fail") else r
                        stat[k] = stat.get(k, 0) + 1
                        if k in ("new", "plan"):
                            print(f"     {'·' if k == 'plan' else '✅'} [{eng}]"
                                  f" {it['title'][:46]}")
                        continue
                    if not relevant(it, c, args.code):
                        continue
                    real = resolve(it["url"])
                    if "/link?" in real:      # 还原不出来的，只进候选，不灌垃圾进库
                        cands.append({**it, "engine": eng})
                        continue
                    if real in seen:
                        continue
                    seen.add(real)
                    it["url"] = real
                    it["source"] = f"搜索:{eng}"
                    r = ingest_url(conn, args.db, args.code, it, args.dry_run, args.level)
                    k = "fail" if r.startswith("fail") else r
                    stat[k] = stat.get(k, 0) + 1
                    if k in ("new", "plan"):
                        print(f"     {'·' if k == 'plan' else '✅'} [{eng}] {it['title'][:46]}")
        if cands:
            path = write_candidates(args.code, cands)
            print(f"   📋 {len(cands)} 条链接还原不出真实地址，已列成候选清单：{path}")

    print(f"\n本次：入库 {stat['new']}｜已存过 {stat['skip']}｜正文重复 {stat['dup']}"
          f"｜失败 {stat['fail']}")
    if stat["new"]:
        print("下一步：reclassify --summary 重算摘要与渠道，再 pack 抽素材")


if __name__ == "__main__":
    main()
