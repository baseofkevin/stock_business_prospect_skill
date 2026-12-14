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
import sys
import urllib.parse
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import prospect_db as P  # noqa: E402
import net_fetch as N  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_CFG = os.path.join(ROOT, "data", "sources.toml")
PDF_DIR = os.path.join(ROOT, "data", "pdf")

TIMEOUT = 30


# ---------------------------------------------------------------- http

def http_get(url, timeout=TIMEOUT, referer=None, cookie=None, source=None):
    headers = {
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        **({"Referer": referer} if referer else {}),
        **({"Cookie": cookie} if cookie else {}),
    }
    return N.fetch(url, headers=headers, timeout=timeout,
                   source=source or "").body


def http_post(url, data, timeout=TIMEOUT, source=None):
    body = urllib.parse.urlencode(data).encode()
    headers = {
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
    }
    return N.fetch(url, method="POST", data=body, headers=headers,
                   timeout=timeout, source=source or "").body


def jget(url, timeout=TIMEOUT, source=None):
    return json.loads(http_get(url, timeout, source=source).decode("utf-8", "ignore"))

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
    js = jget(f"{EM_ANN}?{q}", source="东财公告")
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
                                  {"keyWord": code, "maxNum": 10},
                                  source="巨潮").decode("utf-8", "ignore"))
        for it in js if isinstance(js, list) else []:
            if it.get("code") == code and it.get("orgId"):
                return it["orgId"], it.get("zwjc") or ""
    except Exception:  # noqa: BLE001
        pass
    return None, None


def _cninfo_items(js, code, name, since, limit, dtype, source, tag=""):
    """把巨潮 hisAnnouncement/query 的返回统一成入库条目。

    纯函数，便于离线测试：标题里的 <em> 高亮、毫秒时间戳、缺 PDF 的条目
    都在这里处理，网络层只负责把 JSON 拿回来。
    """
    out = []
    for it in js.get("announcements") or []:
        ts = it.get("announcementTime")
        day = datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d") if ts else None
        if since and day and day < since:
            continue
        adj = it.get("adjunctUrl") or ""
        title = re.sub(r"<[^>]+>", "", it.get("announcementTitle") or "")
        if not adj:
            continue
        # 巨潮部分标题不带公司名（"2026年半年度报告"），补上，否则多标的混看时无法辨认
        disp = title if (name and name in title) else f"{name}：{title}" if name else title
        kind = dtype or _em_doc_type([title])
        out.append({
            "title": disp or adj,
            "date": day,
            "url": f"http://www.cninfo.com.cn/new/disclosure/detail?stockCode={code}&announcementId={it.get('announcementId')}",
            "pdf": f"http://static.cninfo.com.cn/{adj}",
            "type": kind,
            "source": source,
            "level": "A",
            "tag": tag,
        })
        if len(out) >= limit:
            break
    return out


def _cninfo_query(code, since, limit, tab, searchkey="", category=""):
    """巨潮 hisAnnouncement/query 的通用调用；失败返回空表（上层静默跳过）。"""
    org, name = cninfo_org(code)
    if not org:
        return [], None
    column = "sse" if code[0] in "69" else "szse"
    data = {
        "pageNum": 1, "pageSize": min(limit, 100), "column": column,
        "tabName": tab, "stock": f"{code},{org}", "seDate": "",
        "searchkey": searchkey, "secid": "", "plate": "", "category": category,
        "trade": "", "isHLtitle": "true",
    }
    if since:
        data["seDate"] = f"{since}~{date.today().isoformat()}"
    js = json.loads(http_post(CNINFO_QUERY, data, source="巨潮").decode("utf-8", "ignore"))
    return js, name


def fetch_cninfo(code, since, limit, category=None):
    """巨潮公告（定期报告用 category 过滤）。需先解析 orgId，失败则跳过。"""
    js, name = _cninfo_query(code, since, limit, "fulltext", category=category or "")
    if not name:
        return []
    return _cninfo_items(js, code, name, since, limit, None, "巨潮")


def fetch_cninfo_research(code, since, limit):
    """巨潮「调研纪要 / 投资者关系活动记录表」（tabName=relation）。

    深市公司披露在巨潮；沪市公司多数不在此列（返回 0 条是正常的，不是失败）。
    这是管理层最新口径的 A 级原文，比研报转述更硬。
    """
    js, name = _cninfo_query(code, since, limit, "relation")
    if not name:
        return []
    return _cninfo_items(js, code, name, since, limit, "research", "巨潮·调研纪要")


def fetch_cninfo_inquiry(code, since, limit):
    """巨潮「问询函 / 监管函 / 关注函」及其回复（全文检索关键词）。

    交易所的问询原文不一定在巨潮，但公司的回复、律师/会计师专项意见会公告，
    都是 A 级。三个关键词分开查再合并，用公告 id 去重。
    """
    org, name = cninfo_org(code)
    if not org:
        return []
    merged, seen = [], set()
    for kw in ("问询函", "监管函", "关注函"):
        js, _ = _cninfo_query(code, since, max(limit, 10), "fulltext", searchkey=kw)
        for it in _cninfo_items(js, code, name, since, max(limit, 10),
                                "announcement", "巨潮·问询函", tag=kw):
            if it["url"] in seen:
                continue
            seen.add(it["url"])
            merged.append(it)
    merged.sort(key=lambda x: x.get("date") or "", reverse=True)
    return merged[:limit]


CAPITAL_KEYWORDS = (
    "增持", "减持", "回购", "权益变动", "要约", "协议转让",
    "向特定对象发行", "员工持股", "股权激励", "质押", "解除质押",
    "对外投资", "产业基金", "收购",
)


def fetch_cninfo_capital(code, since, limit):
    """巨潮资本动作候选：增持/减持/回购/定增/权益变动/质押/激励/并购。

    只负责把「可能含资本动作」的公告原文捞回来，**不做结构化**——主体、
    金额、价格、约束、状态必须回原文核对后用 capital-add 录入。关键词多，
    每个只取少量再用 URL 去重；漏掉的用 discover 补。
    """
    org, name = cninfo_org(code)
    if not org:
        return []
    merged, seen = [], set()
    per_kw = max(6, min(limit, 12))
    for kw in CAPITAL_KEYWORDS:
        js, _ = _cninfo_query(code, since, per_kw, "fulltext", searchkey=kw)
        for it in _cninfo_items(js, code, name, since, per_kw,
                                "announcement", "巨潮·资本动作", tag=kw):
            if it["url"] in seen:
                continue
            seen.add(it["url"])
            merged.append(it)
    merged.sort(key=lambda x: x.get("date") or "", reverse=True)
    return merged[:limit]


# ---------------------------------------------------------------- 适配器：价格

def fetch_sina_futures(sym, divisor=1.0):
    """新浪期货/现货行情。sym 如 SA0（纯碱主连）、V0（PVC 主连）。"""
    s = sym if sym.startswith(("nf_", "hq_")) else f"nf_{sym}"
    txt = http_get(f"https://hq.sinajs.cn/list={s}",
                   referer="https://finance.sina.com.cn",
                   source="新浪行情").decode("gbk", "ignore")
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
              f"&fields=f43,f57,f58,f86", source="东财行情")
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
    "cninfo_research": fetch_cninfo_research,
    "cninfo_inquiry": fetch_cninfo_inquiry,
    "cninfo_capital": fetch_cninfo_capital,
}

# ---------------------------------------------------------------- 适配器：财务

# 东财 F10 的报表接口没有公开契约，但实测免费、无需 token。三个坑：
#   1) 必须带公司类型 companyType（通用=4，银行=3，保险=2，证券=1），否则返回空；
#   2) 必须先取报告期列表，再把 dates 传给三表接口；
#   3) 年报要 reportDateType=1 + reportType=1，否则拿到的是累计季报。
EM_F10 = "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/"
FIN_SOURCE = "东财F10"


def f10_json(path, **params):
    url = f"{EM_F10}{path}?{urllib.parse.urlencode(params)}"
    raw = http_get(url, referer="https://emweb.securities.eastmoney.com/",
                   source="东财F10")
    if raw[:2] == b"\x1f\x8b":
        import gzip
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8-sig", "ignore"))


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _secu(code):
    if code[0] in "69":
        return f"SH{code}"
    if code[0] in "48":
        return f"BJ{code}"
    return f"SZ{code}"


def _fin_metrics(lr, bs, cf):
    """一张利润表 + 资产负债表 + 现金流量表 → 指标字典（纯函数，便于离线测试）。"""
    rev = _f(lr.get("OPERATE_INCOME"))
    if rev is None:
        rev = _f(lr.get("TOTAL_OPERATE_INCOME"))
    cost = _f(lr.get("OPERATE_COST"))
    np_ = _f(lr.get("PARENT_NETPROFIT"))
    ocf = _f(cf.get("NETCASH_OPERATE")) if cf else None
    capex = _f(cf.get("CONSTRUCT_LONG_ASSET")) if cf else None
    m = {}

    def put(k, v, unit="元"):
        if v is not None:
            m[k] = (v, unit)

    put("revenue", rev)
    put("operating_cost", cost)
    if rev is not None and cost is not None:
        gp = rev - cost
        put("gross_profit", gp)
        if rev:
            put("gross_margin", gp / rev * 100, "%")
    put("net_profit", np_)
    if rev and np_ is not None:
        put("net_margin", np_ / rev * 100, "%")
    put("deduct_net_profit", _f(lr.get("DEDUCT_PARENT_NETPROFIT")))
    put("ocf", ocf)
    put("capex", capex)
    if ocf is not None and capex is not None:
        put("fcf", ocf - capex)
    if bs:
        put("receivables", _f(bs.get("ACCOUNTS_RECE")))
        put("inventory", _f(bs.get("INVENTORY")))
        put("total_assets", _f(bs.get("TOTAL_ASSETS")))
        put("total_liabilities", _f(bs.get("TOTAL_LIABILITIES")))
        put("equity", _f(bs.get("TOTAL_PARENT_EQUITY")))
    if cf:
        put("depreciation", _f(cf.get("FA_IR_DEPR")) or _f(cf.get("OILGAS_BIOLOGY_DEPR")))
    return m


def fetch_em_finance(code, years=6):
    """东财 F10 年报三表 → 统一指标。

    返回 [{period, name, metrics: {key: (value, unit)}}]，最新期在前。
    只做“抄数 + 四则运算”，不做判断；判断在 prospect_db.py check-fin。
    """
    secu = _secu(code)
    meta = f10_json("lrbDateAjaxNew", companyType=4, reportDateType=1,
                    reportType=1, code=secu)
    dates = [str(x.get("REPORT_DATE") or "")[:10]
             for x in (meta.get("data") or []) if x.get("REPORT_DATE")]
    dates = [d for d in dates if d][:max(1, years)]
    if not dates:
        return []
    q = dict(companyType=4, reportDateType=1, reportType=1,
             dates=",".join(dates), code=secu)
    tabs = {}
    for tab in ("lrb", "zcfzb", "xjllb"):
        js = f10_json(f"{tab}AjaxNew", **q)
        tabs[tab] = {str(r.get("REPORT_DATE") or "")[:10]: r
                     for r in (js.get("data") or [])}
    out, name = [], ""
    for d in dates:
        lr, bs, cf = tabs["lrb"].get(d), tabs["zcfzb"].get(d), tabs["xjllb"].get(d)
        if not lr:
            continue
        name = name or lr.get("SECURITY_NAME_ABBR") or ""
        m = _fin_metrics(lr, bs, cf)
        out.append({"period": d, "name": name, "metrics": m})
    return out


# ---------------------------------------------------------------- 适配器：一致预期

# 东财 F10 盈利预测接口：免费、无 token，返回一致预期 EPS/净利/PE 与逐家机构预测。
# 没有 target_price 字段，所以只入 EPS/净利/PE；目标价需要另找源，不能编。
EM_CONSENSUS = "https://emweb.securities.eastmoney.com/PC_HSF10/ProfitForecast/PageAjax"
CONSENSUS_SOURCE = "东财一致预期"


def consensus_json(code):
    url = f"{EM_CONSENSUS}?{urllib.parse.urlencode({'code': _secu(code)})}"
    raw = http_get(url, referer="https://emweb.securities.eastmoney.com/",
                   source="东财一致预期")
    if raw[:2] == b"\x1f\x8b":
        import gzip
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8-sig", "ignore"))


def _consensus_rows(js):
    """纯函数：盈利预测 JSON → 预测年度的 EPS/净利/PE。"""
    chart = js.get("yctj_chart") or []
    asof = ""
    for r in (js.get("jgyc") or []):
        d = str(r.get("PUBLISH_DATE") or "")[:10]
        if d > asof:
            asof = d
    out = []
    for r in chart:
        if str(r.get("YEAR_MARK") or "") != "E":
            continue
        year = r.get("YEAR")
        try:
            year = int(year)
        except (TypeError, ValueError):
            continue
        m = {}
        eps = _f(r.get("EPS"))
        if eps is not None:
            m["consensus_eps"] = (eps, "元/股")
        np_ = _f(r.get("PARENT_NETPROFIT"))
        if np_ is not None:
            m["consensus_net_profit"] = (np_ / 1e8, "亿元")
        pe = _f(r.get("PE"))
        if pe is not None:
            m["consensus_pe"] = (pe, "倍")
        if m:
            out.append({"period": f"{year}-12-31", "year": year,
                        "name": r.get("SECURITY_NAME_ABBR") or "",
                        "asof": asof, "metrics": m})
    out.sort(key=lambda x: x["year"])
    return out


def fetch_em_consensus(code, years=4):
    rows = _consensus_rows(consensus_json(code))
    return rows[:max(1, years)]


EM_REPORT_LIST = "https://reportapi.eastmoney.com/report/list"


def _target_from_reports(js):
    """从研报列表里取有目标价的样本，返回均值。没有就返回 None——不猜。"""
    vals = []
    latest = ""
    for r in (js.get("data") or []):
        hi = _f(r.get("indvAimPriceT"))
        lo = _f(r.get("indvAimPriceL"))
        v = None
        if hi and lo:
            v = (hi + lo) / 2
        elif hi:
            v = hi
        elif lo:
            v = lo
        if v is None or v <= 0:
            continue
        d = str(r.get("publishDate") or "")[:10]
        vals.append((d, v, r.get("orgSName") or r.get("orgName") or ""))
        if d > latest:
            latest = d
    if not vals:
        return None
    return {"period": latest or date.today().isoformat(),
            "value": sum(v for _, v, _ in vals) / len(vals),
            "n": len(vals), "asof": latest,
            "orgs": [o for _, _, o in vals][:8]}


def fetch_em_target(code, days=365):
    end = date.today()
    begin = end - timedelta(days=days)
    q = dict(industryCode="*", pageSize=50, industry="*", rating="",
             ratingChange="", beginTime=begin.isoformat(), endTime=end.isoformat(),
             pageNo=1, fields="", qType=0, orgCode="", code=code, rcode="",
             p=1, pageNum=1)
    url = f"{EM_REPORT_LIST}?{urllib.parse.urlencode(q)}"
    raw = http_get(url, referer="https://data.eastmoney.com/report/",
                   source="东财研报")
    if raw[:2] == b"\x1f\x8b":
        import gzip
        raw = gzip.decompress(raw)
    return _target_from_reports(json.loads(raw.decode("utf-8-sig", "ignore")))


def store_consensus_target(conn, code, t, force=False):
    old = conn.execute(
        "SELECT source,evidence_level FROM metric WHERE code=? AND metric_key=? AND period=?",
        (code, "consensus_target_price", t["period"])).fetchone()
    skip = bool(old and not force and (
        old["evidence_level"] in ("A", "B")
        or (old["source"] or "") not in ("", CONSENSUS_SOURCE)))
    note = (f"近一年 {t['n']} 家研报目标价均值"
            + (f"（截至 {t['asof']}）" if t.get("asof") else "")
            + "；C 级，样本少且目标期不同，只作参考")
    P.record_metric(conn, code, "consensus_target_price", t["period"], t["value"],
                    unit="元", source=CONSENSUS_SOURCE, level="C", note=note,
                    basis="近一年研报目标价", overwrite=not skip)
    conn.commit()
    return "skip" if skip else ("updated" if old else "new")


def store_consensus(conn, code, rows, force=False):
    """写一致预期。C 级，默认不覆盖 A/B 或手工来源；只用于反推，不进事实层。"""
    stat = {"new": 0, "updated": 0, "skip": 0}
    for row in rows:
        note = (f"东财一致预期 {row['year']}E"
                + (f"（截至 {row['asof']}）" if row.get("asof") else "")
                + "；C 级，只用于反推")
        for key, (val, unit) in row["metrics"].items():
            old = conn.execute(
                "SELECT source,evidence_level FROM metric WHERE code=? AND metric_key=? AND period=?",
                (code, key, row["period"])).fetchone()
            skip = bool(old and not force and (
                old["evidence_level"] in ("A", "B")
                or (old["source"] or "") not in ("", CONSENSUS_SOURCE)))
            P.record_metric(conn, code, key, row["period"], val, unit=unit,
                            source=CONSENSUS_SOURCE, level="C", note=note,
                            basis="近六月平均", overwrite=not skip)
            stat["skip" if skip else ("updated" if old else "new")] += 1
    conn.commit()
    return stat


def store_finance(conn, code, rows, force=False):
    """写财务指标。默认不覆盖 A 级或手工来源的值，避免自动抽取把人工核对结果冲掉。"""
    stat = {"new": 0, "updated": 0, "skip": 0}
    note = "自动抽取自东财F10年报；与年报原文核对后可升 A"
    for row in rows:
        for key, (val, unit) in row["metrics"].items():
            old = conn.execute(
                "SELECT source,evidence_level FROM metric WHERE code=? AND metric_key=? AND period=?",
                (code, key, row["period"])).fetchone()
            skip = bool(old and not force and (
                old["evidence_level"] == "A"
                or (old["source"] or "") not in ("", FIN_SOURCE)))
            # 即使不覆盖主值，也要留一条观测：交叉验证靠的就是“另一个来源怎么说”
            P.record_metric(conn, code, key, row["period"], val, unit=unit,
                            source=FIN_SOURCE, level="B", note=note,
                            basis="合并报表", overwrite=not skip)
            stat["skip" if skip else ("updated" if old else "new")] += 1
    conn.commit()
    return stat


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
    blob = http_get(item["pdf"], timeout=60, source="东财PDF")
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
    P.record_metric(conn, code, key, day, value, unit=unit, source=src,
                    level=entry.get("level", "B"), note=entry.get("name"),
                    basis=entry.get("basis", ""))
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
    ap.add_argument("--fin-years", type=int, default=6, help="财务线拉最近几个年报（默认 6）")
    ap.add_argument("--consensus-years", type=int, default=4,
                    help="一致预期拉最近几个预测年度（默认 4）")
    ap.add_argument("--force", action="store_true",
                    help="覆盖已有的 A 级/手工财务指标（默认不覆盖）")
    ap.add_argument("--only", help="ann / research / inquiry / capital / finance / "
                                   "consensus / price，逗号分隔；默认 ann,price")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--list", action="store_true", help="看配置里有哪些公司")
    ap.add_argument("--insecure", action="store_true",
                    help="关闭 TLS 证书校验（仅用于本地排障，不建议长期使用）")
    ap.add_argument("--min-interval", type=float, default=0.4,
                    help="同一 host 的最小请求间隔秒数（默认 0.4，站点有更慢的下限）")
    ap.add_argument("--retries", type=int, default=2,
                    help="瞬态失败重试次数（默认 2，即最多 3 次）")
    ap.add_argument("--timeout", type=float, default=30.0,
                    help="单次请求超时秒数（默认 30；PDF 仍用 60）")
    ap.add_argument("--no-health", action="store_true",
                    help="不写 source_health（排障时可关）")
    args = ap.parse_args()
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
    N.configure(conn=conn, min_interval=args.min_interval, retries=args.retries,
                timeout=args.timeout, insecure=args.insecure,
                health=not args.no_health)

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

        doc_sources = []
        if "ann" in only:
            doc_sources += list(c["sources"])
        if "research" in only:
            doc_sources.append("cninfo_research")
        if "inquiry" in only:
            doc_sources.append("cninfo_inquiry")
        if "capital" in only:
            doc_sources.append("cninfo_capital")
        if doc_sources:
            seen_titles = set()
            for name in dict.fromkeys(doc_sources):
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

        if "capital" in only:
            print("   💼 资本公告只到候选层：主体/金额/价格/状态回原文核对后 "
                  "prospect_db.py capital-add 结构化；别把「拟/上限」当已实施")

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

        if "finance" in only:
            try:
                rows = fetch_em_finance(code, args.fin_years)
            except Exception as e:  # noqa: BLE001
                print(f"   ⚠️  财务 拉取失败：{type(e).__name__}: {e}")
                rows = []
            if not rows:
                print("   ⚠️  财务：没有年报数据（金融行业口径不同、或新股未披露）")
            else:
                nm = rows[0].get("name")
                print(f"   源 东财F10：{len(rows)} 期年报（{rows[-1]['period']} ~ {rows[0]['period']}）")
                if nm and not c.get("name"):
                    c["name"] = nm
                    conn.execute("INSERT OR IGNORE INTO company (code,name,updated_at) "
                                 "VALUES (?,?,?)", (code, nm, P.now()))
                    conn.commit()
                    print(f"   ＋ 建档 {code} {nm}")
                if args.dry_run:
                    for r in rows:
                        print(f"     · {r['period']}  {len(r['metrics'])} 项指标")
                else:
                    st = store_finance(conn, code, rows, force=args.force)
                    print(f"     ✅ 新增 {st['new']}｜更新 {st['updated']}｜跳过 {st['skip']}"
                          "（跳过=A 级/手工值；--force 可覆盖）")

        if "consensus" in only:
            try:
                rows = fetch_em_consensus(code, args.consensus_years)
            except Exception as e:  # noqa: BLE001
                print(f"   ⚠️  一致预期 拉取失败：{type(e).__name__}: {e}")
                rows = []
            if not rows:
                print("   ⚠️  一致预期：没有预测年度数据（次新股/覆盖少）")
            else:
                nm = rows[0].get("name")
                print(f"   源 东财一致预期：{len(rows)} 个年度"
                      f"（{rows[0]['period'][:4]}E ~ {rows[-1]['period'][:4]}E）"
                      + (f"｜截至 {rows[0]['asof']}" if rows[0].get("asof") else ""))
                if nm and not c.get("name"):
                    c["name"] = nm
                    conn.execute("INSERT OR IGNORE INTO company (code,name,updated_at) "
                                 "VALUES (?,?,?)", (code, nm, P.now()))
                    conn.commit()
                    print(f"   ＋ 建档 {code} {nm}")
                if args.dry_run:
                    for r in rows:
                        print(f"     · {r['period'][:4]}E  {len(r['metrics'])} 项指标")
                else:
                    st = store_consensus(conn, code, rows, force=args.force)
                    print(f"     ✅ 新增 {st['new']}｜更新 {st['updated']}｜跳过 {st['skip']}"
                          "（C 级；只用于反推，不进事实层）")

            try:
                target = fetch_em_target(code)
            except Exception as e:  # noqa: BLE001
                print(f"   ⚠️  目标价 拉取失败：{type(e).__name__}: {e}")
                target = None
            if target:
                print(f"   目标价：{target['value']:g} 元"
                      f"（近一年 {target['n']} 家研报均值，截至 {target['asof']}）")
                if not args.dry_run:
                    st = store_consensus_target(conn, code, target, force=args.force)
                    print(f"     ✅ 目标价 {st}（C 级；样本少、目标期不同，只作参考）")
            else:
                print("   目标价：近一年研报没有给出（不猜，target_price 留空）")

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
