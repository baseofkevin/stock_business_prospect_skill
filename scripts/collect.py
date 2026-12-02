#!/usr/bin/env python3
"""按需采集：公告 / 定期报告 / 价格 → 同一个 SQLite 库。

设计原则（避免把技能焊死在某几家公司的情形上）：
  1. 公司配置全部可选。只给一个代码也能跑——公告按代码就能定位，不需要任何配置。
  2. 配置里有什么就多拉什么，缺哪项跳过哪项，不报错、不中断。
  3. 新增数据源 = 在 sources.toml 里加一段（kind 选一个已有适配器），不改这里的代码。
  4. 没有配置的新公司，默认走「公告 + 定期报告」两条通用线，这两条对任何 A 股都成立。

用法：
  python3 collect.py --code 600328                    # 按配置的默认窗口拉一遍
  python3 collect.py --code 600328 --days 30           # 只看最近 30 天
  python3 collect.py --code 600328 --since 2026-01-01  # 指定起点
  python3 collect.py --code 600328 --dry-run           # 只列会拉什么，不下载
  python3 collect.py --code 600328 --only ann,price    # 只拉公告 / 只拉价格
  python3 collect.py --list                            # 看配置里有哪些公司
"""

import argparse
import json
import os
import re
import ssl
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import prospect_db as P  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_CFG = os.path.join(ROOT, "data", "sources.toml")
PDF_DIR = os.path.join(ROOT, "data", "pdf")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
TIMEOUT = 30
SSL_INSECURE = False  # 仅 --insecure 显式开启；默认验证 TLS 证书


# ---------------------------------------------------------------- http

def _ctx():
    c = ssl.create_default_context()
    if SSL_INSECURE:
        c.check_hostname = False
        c.verify_mode = ssl.CERT_NONE
    return c


def http_get(url, timeout=TIMEOUT, referer=None, cookie=None):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        **({"Referer": referer} if referer else {}),
        **({"Cookie": cookie} if cookie else {}),
    })
    with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as r:
        return r.read()


def http_post(url, data, timeout=TIMEOUT):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, headers={
        "User-Agent": UA,
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
    })
    with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as r:
        return r.read()


def jget(url, timeout=TIMEOUT):
    return json.loads(http_get(url, timeout).decode("utf-8", "ignore"))


# ---------------------------------------------------------------- config

def _empty_cfg():
    return {"defaults": {"days": 180, "max": 40, "sources": ["em_ann"]},
            "company": {}}


def load_config(path):
    """读 TOML 配置。文件不存在 = 空配置，一切照常（只给代码也能跑）。"""
    cfg = _empty_cfg()
    if not path or not os.path.exists(path):
        return cfg, False
    try:
        import tomllib
    except ImportError:
        print("⚠️  Python < 3.11，无法解析 TOML，本次按空配置跑（公告线仍可用）")
        return cfg, False
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    d = raw.get("defaults", {}) or {}
    for k in ("days", "max", "sources"):
        if k in d:
            cfg["defaults"][k] = d[k]
    cfg["company"] = raw.get("company", {}) or {}
    return cfg, True


def company_cfg(cfg, code):
    """取公司配置；没有就返回空壳——所有字段都按需读取、缺省不报错。"""
    c = cfg["company"].get(code) or {}
    c.setdefault("sources", cfg["defaults"]["sources"])
    c.setdefault("price", [])
    c.setdefault("keywords", [])
    c.setdefault("aliases", [])
    return c


# ---------------------------------------------------------------- 适配器：公告

EM_ANN = "https://np-anotice-stock.eastmoney.com/api/security/ann"

_TYPE_BY_COL = [
    ("年度报告", "annual_report"),
    ("半年度报告", "quarterly"),
    ("季度报告", "quarterly"),
    ("业绩预告", "announcement"),
    ("业绩快报", "announcement"),
]


def _em_doc_type(cols):
    joined = " ".join(cols)
    for kw, t in _TYPE_BY_COL:
        if kw in joined:
            return t
    return "announcement"


def fetch_em_ann(code, since, limit):
    """东财公告列表：任何 A 股都有，不需要配置。返回待入库条目。"""
    q = urllib.parse.urlencode({
        "sr": -1, "page_size": min(limit, 100), "page_index": 1,
        "ann_type": "A", "client_source": "web", "stock_list": code,
    })
    js = jget(f"{EM_ANN}?{q}")
    lst = (js.get("data") or {}).get("list") or []
    out = []
    for it in lst:
        art = it.get("art_code") or ""
        if not art:
            continue
        day = (it.get("notice_date") or it.get("display_time") or "")[:10]
        if since and day and day < since:
            continue
        cols = [c.get("column_name") or "" for c in (it.get("columns") or [])]
        c0 = (it.get("codes") or [{}])
        short = (c0[0] or {}).get("short_name") if c0 else None
        out.append({
            "title": it.get("title") or art,
            "date": day or None,
            "url": f"https://data.eastmoney.com/notices/detail/{code}/{art}.html",
            "pdf": f"https://pdf.dfcfw.com/pdf/H2_{art}_1.pdf",
            "type": _em_doc_type(cols),
            "source": "东财公告",
            "level": "A",
            "tag": cols[0] if cols else "",
            "short_name": short,
        })
    return out


CNINFO_RESOLVE = "http://www.cninfo.com.cn/new/information/topSearch/query"
CNINFO_QUERY = "http://www.cninfo.com.cn/new/hisAnnouncement/query"


def cninfo_org(code):
    """代码 → (orgId, 简称)。失败返回 (None, None)，上层静默跳过。"""
    try:
        js = json.loads(http_post(CNINFO_RESOLVE,
                                  {"keyWord": code, "maxNum": 10}).decode("utf-8", "ignore"))
        for it in js if isinstance(js, list) else []:
            if it.get("code") == code and it.get("orgId"):
                return it["orgId"], it.get("zwjc") or ""
    except Exception:  # noqa: BLE001
        pass
    return None, None


def fetch_cninfo(code, since, limit, category=None):
    """巨潮公告（定期报告用 category 过滤）。需先解析 orgId，失败则跳过。"""
    org, name = cninfo_org(code)
    if not org:
        return []
    column = "sse" if code[0] in "69" else "szse"
    data = {
        "pageNum": 1, "pageSize": min(limit, 100), "column": column,
        "tabName": "fulltext", "stock": f"{code},{org}", "seDate": "",
        "searchkey": "", "secid": "", "plate": "", "category": category or "",
        "trade": "", "isHLtitle": "true",
    }
    if since:
        data["seDate"] = f"{since}~{date.today().isoformat()}"
    js = json.loads(http_post(CNINFO_QUERY, data).decode("utf-8", "ignore"))
    out = []
    for it in js.get("announcements") or []:
        ts = it.get("announcementTime")
        day = datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d") if ts else None
        adj = it.get("adjunctUrl") or ""
        title = re.sub(r"<[^>]+>", "", it.get("announcementTitle") or "")
        if not adj:
            continue
        # 巨潮的 category 过滤不稳定，类型改按标题判，比按接口参数可靠
        dtype = _em_doc_type([title])
        # 巨潮部分标题不带公司名（"2026年半年度报告"），补上，否则多标的混看时无法辨认
        disp = title if (name and name in title) else f"{name}：{title}" if name else title
        out.append({
            "title": disp or adj,
            "date": day,
            "url": f"http://www.cninfo.com.cn/new/disclosure/detail?stockCode={code}&announcementId={it.get('announcementId')}",
            "pdf": f"http://static.cninfo.com.cn/{adj}",
            "type": dtype,
            "source": "巨潮",
            "level": "A",
            "tag": "",
        })
    return out


# ---------------------------------------------------------------- 适配器：价格

def fetch_sina_futures(sym, divisor=1.0):
    """新浪期货/现货行情。sym 如 SA0（纯碱主连）、V0（PVC 主连）。"""
    s = sym if sym.startswith(("nf_", "hq_")) else f"nf_{sym}"
    txt = http_get(f"https://hq.sinajs.cn/list={s}",
                   referer="https://finance.sina.com.cn").decode("gbk", "ignore")
    m = re.search(r'="([^"]*)"', txt)
    if not m:
        raise ValueError("新浪返回为空")
    f = m.group(1).split(",")
    if len(f) < 18 or not f[8]:
        raise ValueError(f"字段异常：{m.group(1)[:60]}")
    val = float(f[8]) / divisor
    day = f[17] if re.match(r"\d{4}-\d{2}-\d{2}", f[17] or "") else date.today().isoformat()
    return val, day, "新浪财经"


def fetch_em_quote(secid, divisor=1.0):
    js = jget(f"https://push2.eastmoney.com/api/qt/stock/get?secid={secid}"
              f"&fields=f43,f57,f58,f86")
    d = js.get("data") or {}
    if d.get("f43") in (None, "-"):
        raise ValueError(f"东财无行情：{secid}")
    return float(d["f43"]) / divisor, date.today().isoformat(), "东财行情"


def fetch_page_regex(url, pattern, divisor=1.0):
    """通用兜底：任何服务端渲染的页面 + 一个正则，抓组 1 当数值。"""
    title, text, _ = P.fetch_url(url)
    m = re.search(pattern, text)
    if not m:
        raise ValueError(f"页面里没匹配到 {pattern}")
    g = next((x for x in m.groups() if x is not None), m.group(0))
    return float(str(g).replace(",", "")) / divisor, date.today().isoformat(), P._domain(url)


PRICE_KINDS = {
    "sina_futures": lambda e: fetch_sina_futures(e["symbol"], float(e.get("divisor", 1))),
    "em_quote": lambda e: fetch_em_quote(e["secid"], float(e.get("divisor", 1))),
    "page_regex": lambda e: fetch_page_regex(e["url"], e["regex"], float(e.get("divisor", 1))),
}

DOC_ADAPTERS = {
    "em_ann": fetch_em_ann,
    "cninfo_ann": lambda code, since, limit: fetch_cninfo(code, since, limit),
    "cninfo_rep": lambda code, since, limit: fetch_cninfo(code, since, limit,
                                                          category="category_ndbg_szsh;category_bndbg_szsh;category_yjdbg_szsh;category_sjdbg_szsh;"),
}


# ---------------------------------------------------------------- 入库

def _ns(**kw):
    base = dict(db=P.DEFAULT_DB, source=None, url=None, title=None, path=None,
                text=None, origin=None, type=None, channel=None, level=None,
                date=None, tags=None, code=None, summary=None, quiet=True,
                no_fetch=True)
    base.update(kw)
    return argparse.Namespace(**base)


def _seen(conn, url):
    return conn.execute("SELECT 1 FROM document WHERE url=? LIMIT 1", (url,)).fetchone() is not None


def _save_pdf(code, item):
    d = os.path.join(PDF_DIR, code)
    os.makedirs(d, exist_ok=True)
    name = re.sub(r"[^\w.\-]", "_", os.path.basename(urllib.parse.urlparse(item["pdf"]).path)) \
        or "doc.pdf"
    path = os.path.join(d, name)
    if os.path.exists(path) and os.path.getsize(path) > 2000:
        return path
    blob = http_get(item["pdf"], timeout=60)
    if len(blob) < 2000 or not blob.startswith(b"%PDF"):
        raise ValueError("不是有效 PDF")
    with open(path, "wb") as f:
        f.write(blob)
    return path


def ingest_doc(conn, db, code, item, dry=False, seen_titles=None):
    if _seen(conn, item["url"]):
        return "skip"
    # 东财和巨潮会报同一份文件。同一轮里按标题去重，避免同一份 PDF 下载两遍。
    key = re.sub(r"\s+", "", re.sub(r"^[^:：]{2,8}[:：]", "", item.get("title") or ""))[:40]
    if seen_titles is not None:
        if key and key in seen_titles:
            return "skip"
        seen_titles.add(key)
    if dry:
        return "plan"
    path = None
    if item.get("pdf"):
        try:
            path = _save_pdf(code, item)
        except Exception as e:  # noqa: BLE001
            return f"fail:{type(e).__name__}"
    ns = _ns(db=db, code=code, url=item["url"], path=path, title=item.get("title"),
             type=item.get("type"), level=item.get("level"), source=item.get("source"),
             date=item.get("date"), tags=item.get("tag") or None)
    before = conn.execute("SELECT COUNT(*) FROM document").fetchone()[0]
    P.cmd_ingest(ns)
    after = conn.execute("SELECT COUNT(*) FROM document").fetchone()[0]
    return "new" if after > before else "dup"


def put_price(conn, code, entry, value, day, src):
    key = entry.get("key") or "price"
    unit = entry.get("unit") or ""
    conn.execute(
        """INSERT INTO metric (code,metric_key,period,value,unit,source,evidence_level,note,created_at)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(code,metric_key,period) DO UPDATE SET
             value=excluded.value, unit=excluded.unit, source=excluded.source,
             evidence_level=excluded.evidence_level, note=excluded.note,
             created_at=excluded.created_at""",
        (code, key, day, value, unit, src, entry.get("level", "B"),
         entry.get("name"), P.now()),
    )
    rows = conn.execute("SELECT value,period FROM metric WHERE code=? AND metric_key=?",
                        (code, key)).fetchall()
    if rows:
        latest = max(rows, key=lambda r: P.period_sort_key(r["period"]))
        conn.execute("UPDATE tracking SET last_value=?,last_date=? WHERE code=? AND metric_key=?",
                     (latest["value"], latest["period"], code, key))
    conn.commit()


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="按需采集：公告/定期报告/价格 → 本地库")
    ap.add_argument("--code", action="append", help="标的代码，可重复")
    ap.add_argument("--db", default=P.DEFAULT_DB)
    ap.add_argument("--config", default=DEFAULT_CFG)
    ap.add_argument("--since", help="起点 YYYY-MM-DD")
    ap.add_argument("--days", type=int, help="窗口天数（默认取配置，再缺省 180）")
    ap.add_argument("--max", type=int, help="每类最多拉几条")
    ap.add_argument("--only", help="ann / price，逗号分隔；默认全拉")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--list", action="store_true", help="看配置里有哪些公司")
    ap.add_argument("--insecure", action="store_true",
                    help="关闭 TLS 证书校验（仅用于本地排障，不建议长期使用）")
    args = ap.parse_args()
    global SSL_INSECURE
    SSL_INSECURE = args.insecure

    cfg, ok = load_config(args.config)
    if args.list:
        if not cfg["company"]:
            print("配置里还没有公司。只给代码也能跑：--code 600328")
            return
        print(f"配置：{args.config}\n")
        for code, c in sorted(cfg["company"].items()):
            pr = ", ".join(p.get("key", "?") for p in (c.get("price") or []))
            print(f"  {code}  {c.get('name', '-')}  源:{','.join(c.get('sources') or [])}"
                  f"  价格:{pr or '无'}")
        return

    if not args.code:
        ap.error("需要 --code（可重复），或用 --list 看配置")

    conn = P.connect(args.db)
    P.init_db(conn, quiet=True)

    only = set((args.only or "ann,price").replace(" ", "").split(","))
    since = args.since
    if not since:
        days = args.days or cfg["defaults"]["days"]
        since = (date.today() - timedelta(days=int(days))).isoformat()
    limit = args.max or cfg["defaults"]["max"]

    print(f"📥 采集　起点 {since}　上限 {limit} 条/类"
          f"{'　[试运行]' if args.dry_run else ''}")
    if not ok:
        print(f"   配置缺失（{args.config}）：只走通用公告线，价格跳过")

    total = {"new": 0, "skip": 0, "dup": 0, "fail": 0, "plan": 0}
    for code in args.code:
        c = company_cfg(cfg, code)
        print(f"\n── {code} {c.get('name', '')} ──")

        if "ann" in only:
            seen_titles = set()
            for name in c["sources"]:
                fn = DOC_ADAPTERS.get(name)
                if not fn:
                    print(f"   ⚠️  未知源 {name}（可选：{', '.join(DOC_ADAPTERS)}），跳过")
                    continue
                try:
                    items = fn(code, since, limit)
                except Exception as e:  # noqa: BLE001
                    print(f"   ⚠️  {name} 拉取失败：{type(e).__name__}: {e}")
                    continue
                print(f"   源 {name}：命中 {len(items)} 条")
                # 顺手补公司名：公告接口自带简称，新公司不用手工建档
                if items and not c.get("name"):
                    nm = next((x.get("short_name") for x in items if x.get("short_name")), None)
                    if nm:
                        c["name"] = nm
                        conn.execute("INSERT OR IGNORE INTO company (code,name,updated_at) "
                                     "VALUES (?,?,?)", (code, nm, P.now()))
                        conn.commit()
                        print(f"   ＋ 建档 {code} {nm}")
                for it in items:
                    r = ingest_doc(conn, args.db, code, it, dry=args.dry_run,
                                   seen_titles=seen_titles)
                    k = "fail" if r.startswith("fail") else r
                    total[k] = total.get(k, 0) + 1
                    if k in ("new", "plan"):
                        print(f"     {'·' if k == 'plan' else '✅'} [{it.get('level')}]"
                              f" {it.get('date') or '—'} {str(it.get('title'))[:52]}")
                    elif k == "fail":
                        print(f"     ⚠️  {str(it.get('title'))[:40]}｜{r}")

        if "price" in only:
            for e in c["price"]:
                kind = e.get("kind")
                fn = PRICE_KINDS.get(kind)
                if not fn:
                    print(f"   ⚠️  未知价格源 {kind}（可选：{', '.join(PRICE_KINDS)}），跳过")
                    continue
                try:
                    val, day, src = fn(e)
                except Exception as ex:  # noqa: BLE001
                    print(f"   ⚠️  价格 {e.get('key')} 失败：{type(ex).__name__}: {ex}")
                    continue
                print(f"   💰 {e.get('key')} = {val:g} {e.get('unit', '')}（{day}｜{src}）")
                if not args.dry_run:
                    put_price(conn, code, e, val, day, src)

    print(f"\n本次：新增 {total.get('new', 0)}｜已存过 {total.get('skip', 0)}"
          f"｜正文重复 {total.get('dup', 0)}｜失败 {total.get('fail', 0)}")
    if total.get("plan"):
        print(f"（试运行：{total['plan']} 条待拉）")
    elif total.get("fail"):
        print("失败的多是 PDF 非标准文件。可照 URL 手工补："
              "prospect_db.py ingest --code <代码> --url <地址>")
    if total.get("new") and not args.dry_run:
        print("下一步：python3 prospect_db.py gap --code <代码>　看这批新资料指向哪一条")


if __name__ == "__main__":
    main()
