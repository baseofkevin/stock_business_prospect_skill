#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""四因子价格位置观察：判断股价是否已经进入顶部区域。

这不是原 `stock_judge_top` 的照搬，而是把它的**判定规则**重写进本技能：

  动量   20 日涨幅（速度）× 距 250 日高点（位置）两个维度
  换手   20 日均换手在自身 250 日里的分位 + 1 月/1 年换手比
  业绩   单季归母净利的同比加速度 + 环比加速度 + 单季营收
  量价   5 日/20 日量比 × 距 250 日高点 × 5 日振幅/涨跌

四张卡片**分开展示，但彼此相关**（动量/量价共用位置，换手/量价共用成交量），
不合并总分、不设权重。业绩只作基本面背景，不进入顶部计数。最后只对动量/换手/量价
数一数有几项处于“警示”状态，给一句状态描述——计数是索引，不是分数，更不是买卖信号。
先判位置前提：不在顶部区域时四因子只作背景。

数据层（2026-12-13 起，技能内直连东财，不依赖 stock_data_fetch / 共享库）：

  - 日 K：位置/动量/量价用**前复权 qfq**（腾讯 qfqday；东财可用时 fqt=1），
    另取不复权 raw 收盘做展示和估值；除权除息不会再把 250 日高点虚高。
  - 换手率：东财日 K 直接带 f61；腾讯日 K 无历史换手率，用当期流通股本近似。
  - 单季财务：东财 F10 三表接口 `reportType=2`（单季度），只取利润表。
    同比/环比由单季值自己算，不再依赖上游 `_Q` 字段的拼装，口径可复核。
  - 披露日过滤：用 `NOTICE_DATE`（公告日）≤ 基准日，避免未来函数。

用法：
    python3 scripts/top_watch.py --code 600328
    python3 scripts/top_watch.py --code 600328 --date 2026-12-11 --json
    python3 scripts/top_watch.py --code 600328 --md /tmp/top.md
    python3 scripts/top_watch.py --code 600328 --no-save
    python3 scripts/top_watch.py --list
    python3 scripts/top_watch.py --show 3
    python3 scripts/top_watch.py --code 600328 --history
    python3 scripts/top_watch.py --code 600328 --diff

退出码：0 成功（财务缺失只记缺口，仍算成功）；1 取数/参数失败。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import statistics as st
import sys
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import net_fetch as N  # noqa: E402
import prospect_db as P  # noqa: E402

# ---- 取数参数 -------------------------------------------------------------
KLINE_BARS = 750          # 指标最长窗口 250 日；给停牌/长假留余量
KLINE_MIN_BARS = 30       # 少于 30 根不计算（与原模块一致）
FIN_QUARTERS = 40         # 40 个季度 ≈ 10 年；够算同比/环比与历史
FIN_DATES_PER_REQUEST = 5  # 东财三表接口一次最多认 5 个报告期
TURNOVER_SANE_MAX = 100.0  # 单日换手率超过 100% 视为脏值

EM_KLINE = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
EM_F10 = "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis"
EM_TARGET = "https://reportapi.eastmoney.com/report/list"
EM_REFERER = "https://emweb.securities.eastmoney.com/"
QUOTE_REFERER = "https://quote.eastmoney.com/"
TENCENT_KLINE = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
TENCENT_QUOTE = "https://qt.gtimg.cn/q="
TENCENT_REFERER = "https://gu.qq.com/"

# 现金底线：N 年档是情景假设，不是目标价（与 stock_valuation_screen 同值）
CASH_ANCHOR_YEARS = (3, 5, 10, 15, 20)
CASH_FALLBACK_YEARS = 3
FINANCIAL_KEYWORDS = ("银行", "保险", "证券")

# ---- 判定阈值（与 stock_judge_top 同值；改这里要同步 references/14） -----
MOMENTUM_HOT = 0.20       # 20 日涨幅 ≥20% → 过热
MOMENTUM_WARM = 0.10      # ≥10% → 偏热
POS_HIGH = -0.05          # 距高点 ≥-5% → 高位
POS_MID = -0.20           # ≥-20% → 中位
TURNOVER_HIGH_PCT = 75.0  # 换手分位 ≥75 且 1月/1年 ≥1.2 → 偏高
TURNOVER_RATIO = 1.2
TURNOVER_MID_PCT = 50.0
VOL_RATIO_HOT = 1.5       # 5日/20日量比 ≥1.5 → 放量
VOL_RANGE5_NARROW = 0.03  # 5 日振幅 ≤3% → 窄幅
VOL_RANGE5_WIDE = 0.06    # 5 日振幅 ≥6% → 宽幅（高位放量宽幅也是派发形态）
VOL_RET5_UP = 0.02        # 5 日涨幅 ≥2% → 继续上涨
ACCEL_STRONG, ACCEL_WEAK = 0.50, 0.10
OUTLIER = 5.0


# ==========================================================================
# 小工具
# ==========================================================================
def fnum(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def pdate(v):
    return str(v)[:10] if v else None


def fmt_pct(x, signed=True):
    if x is None:
        return "—"
    return f"{x * 100:+.2f}%" if signed else f"{x * 100:.2f}%"


def fmt_pct_point(x):
    return f"{x:+.1f}%" if x is not None else "—"


def fmt_pct_frac(x, limit=1000.0):
    if x is None:
        return "—"
    y = x * 100
    if abs(y) > limit:
        return "极端值（基数异常）"
    return f"{y:+.1f}%"


def _fmt_px(v):
    return f"{v:.2f}" if v is not None else "—"


def _fmt_yi(v):
    if v is None:
        return "—"
    return f"{v / 1e8:,.2f} 亿元"


def _fmt_vol(v):
    if v is None:
        return "—"
    return f"{v:,.0f}"


def _short(text, limit=80):
    head = str(text or "").strip().split("\n")[0]
    for sep in ("。", "；", "（", ";"):
        if sep in head:
            head = head.split(sep)[0]
    return head[:limit] + ("…" if len(head) > limit else "")


# ==========================================================================
# 代码 / 数据源
# ==========================================================================
PREFIXES = ("sh", "sz", "bj")


def normalize_code(raw):
    """兼容 sh600519 / 600519 / 600519.SH / 920xxx 等写法。"""
    code = (raw or "").strip().lower().replace(" ", "")
    if not code:
        raise ValueError("股票代码不能为空（示例：sh600519 / 600519 / 600519.SH）")

    if "." in code:
        left, right = code.split(".", 1)
        if right in PREFIXES:
            code = left if left.startswith(PREFIXES) else right + left
        else:
            code = left

    if code.startswith(PREFIXES):
        digits = code[2:]
        if not (len(digits) == 6 and digits.isdigit()):
            raise ValueError(f"无法识别的股票代码：{raw}（示例：sh600519 / 600519 / 600519.SH）")
        exchange = code[:2]
    elif len(code) == 6 and code.isdigit():
        digits = code
        if digits.startswith("920"):
            exchange = "bj"
        elif digits.startswith(("5", "6", "9")):
            exchange = "sh"
        elif digits.startswith(("0", "1", "2", "3")):
            exchange = "sz"
        elif digits.startswith(("4", "8")):
            exchange = "bj"
        else:
            raise ValueError(f"无法判断交易所：{raw}（示例：sh600519 / 600519 / 600519.SH）")
    else:
        raise ValueError(f"无法识别的股票代码：{raw}（A 股为 6 位数字，示例：600519）")

    market = 1 if exchange == "sh" else 0
    return {"code": digits, "exchange": exchange, "secid": f"{market}.{digits}",
            "f10": exchange.upper() + digits, "display": exchange + digits}


def _json(url, referer, source, timeout=30, retries=None):
    kw = {"timeout": timeout, "source": source}
    if retries is not None:
        kw["retries"] = retries
    r = N.fetch(url, headers={"Referer": referer,
                              "Accept": "application/json, text/plain, */*"}, **kw)
    raw = r.body
    if raw[:2] == b"\x1f\x8b":
        import gzip
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8-sig", "ignore"))


def _em_kline_url(info, end, fqt="0"):
    q = {
        "secid": info["secid"],
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "klt": "101", "fqt": fqt, "beg": "0",
        "end": (end or "2050-01-01").replace("-", ""),
        "lmt": str(KLINE_BARS),
    }
    return EM_KLINE + "?" + urllib.parse.urlencode(q)


def parse_em_kline_rows(lines, end=None):
    """东财 klines 字符串 → 指标层 node。

    字段顺序：日期, 开盘, 收盘, 最高, 最低, 成交量(手), 成交额, 振幅, 涨跌幅, 涨跌额, 换手率。
    价格按请求的 fqt 口径（0=不复权，1=前复权），最高价用 high；
    换手率直接用上游给的值；成交量换成股。
    """
    out = []
    for line in lines or []:
        parts = str(line).split(",")
        if len(parts) < 11:
            continue
        date = parts[0]
        if end and date > end:
            continue
        vals = [fnum(x) for x in parts[1:]]
        if vals[2] is None or vals[1] is None:  # 收盘/最高缺失，跳过
            continue
        close, high, low = vals[1], vals[2], vals[3]
        volume, amount = vals[4], vals[5]
        if volume is not None:
            volume *= 100  # 手 → 股，和腾讯/K线展示口径一致
        exch = vals[9]
        if exch is not None and (exch <= 0 or exch > TURNOVER_SANE_MAX):
            exch = None
        if amount is None or amount <= 0:
            amount = (close * volume) if (close is not None and volume is not None) else None
        out.append({
            "date": date, "open": vals[0], "last": close, "high": high, "low": low,
            "volume": volume, "amount": amount,
            "exchange": round(exch, 4) if exch is not None else None,
        })
    out.sort(key=lambda x: x["date"])
    return out


def parse_tencent_rows(rows, end=None):
    """腾讯 day 数组 → node。字段：日期, 开, 收, 高, 低, 成交量(手)。"""
    out = []
    for item in rows or []:
        if not isinstance(item, (list, tuple)) or len(item) < 6:
            continue
        date = str(item[0])
        if end and date > end:
            continue
        vals = [fnum(x) for x in item[1:6]]
        o, close, high, low, vol_lots = vals
        if close is None or high is None:
            continue
        volume = vol_lots * 100 if vol_lots is not None else None
        amount = (close * volume) if (close is not None and volume is not None) else None
        out.append({
            "date": date, "open": o, "last": close, "high": high, "low": low,
            "volume": volume, "amount": amount, "exchange": None,
        })
    out.sort(key=lambda x: x["date"])
    return out


def fetch_tencent_quote(info):
    """腾讯实时快照：名称、现价、换手率、流通市值、总市值（亿元）。

    行情用腾讯是因为东财 push2his 在本机经常被 WAF 直接掐 TLS 连接；
    财务与机构目标价仍走东财 F10 / reportapi。两者都直连，不依赖共享库。
    """
    url = TENCENT_QUOTE + info["display"]
    try:
        r = N.fetch(url, headers={"Referer": TENCENT_REFERER}, timeout=15,
                    source="腾讯行情")
        text = r.body.decode("gbk", "ignore")
    except Exception:  # noqa: BLE001
        return {}
    if "=" not in text:
        return {}
    payload = text.split("=", 1)[1].strip().strip(';"')
    parts = payload.split("~")
    if len(parts) < 46:
        return {}
    return {
        "name": parts[1] or "",
        "price": fnum(parts[3]),
        "turnover_pct": fnum(parts[38]),
        "float_cap_yi": fnum(parts[44]),
        "total_cap_yi": fnum(parts[45]),
        "total_shares": ((fnum(parts[45]) or 0) * 1e8 / fnum(parts[3])
                         if fnum(parts[45]) and fnum(parts[3]) else None),
    }


def _apply_tencent_turnover(nodes, quote):
    """用腾讯快照的换手率反推流通股本，再折算历史换手率（近似）。

    腾讯日 K 不带历史换手率。流通股本只有一个“当期”值，历史某日的真实
    流通股本不在免费接口里；这与原模块「成交额 ÷ 当期流通市值」是同一个
    近似，但反推用当日成交量/换手率，比用市值除价格更贴近真实流通盘。
    取不到时 exchange 留 None，指标层自动退回成交额分位。
    """
    if not nodes:
        return None
    float_shares = None
    tp = quote.get("turnover_pct")
    last_vol = nodes[-1].get("volume")
    if quote.get("float_cap_yi") and quote.get("price"):
        float_shares = quote["float_cap_yi"] * 1e8 / quote["price"]
    elif tp and tp > 0 and last_vol:
        float_shares = last_vol / (tp / 100.0)
    if not float_shares or float_shares <= 0:
        return None
    for n in nodes:
        vol = n.get("volume")
        if not vol:
            continue
        exch = vol / float_shares * 100.0
        n["exchange"] = round(exch, 4) if 0 < exch <= TURNOVER_SANE_MAX else None
    return float_shares


def _fetch_tencent_series(info, end, fq):
    """腾讯日 K 单序列。fq=True 取前复权 qfqday，否则取不复权 day。"""
    symbol = info["display"]
    param = f"{symbol},day,,,{KLINE_BARS}," + ("qfq" if fq else "")
    url = TENCENT_KLINE + "?" + urllib.parse.urlencode({"param": param})
    js = _json(url, TENCENT_REFERER, "腾讯行情", timeout=20)
    block = (js.get("data") or {}).get(symbol) or {}
    key = "qfqday" if fq else "day"
    nodes = parse_tencent_rows(block.get(key) or [], end=end)
    qt = (block.get("qt") or {}).get(symbol) or []
    return block, nodes, (qt[1] if len(qt) > 1 and qt[1] else "")


def fetch_kline(info, end=None, source="auto"):
    """返回 (name, nodes, meta)。

    位置/动量/量价用**前复权 qfq**：除权除息会让 raw 的 250 日高点虚高，
    高股息股会被系统性判成“离高点更远”。展示层另给 raw_close。
    东财 push2his 经常被 WAF 掐连接，腾讯作稳定回退；东财可用时换手率更准。
    """
    errors = []
    quote = fetch_tencent_quote(info)
    name = quote.get("name") or ""

    if source in ("auto", "eastmoney"):
        try:
            js = _json(_em_kline_url(info, end, "1"), QUOTE_REFERER, "东财行情",
                       timeout=10, retries=0)
            data = js.get("data") or {}
            nodes = parse_em_kline_rows(data.get("klines") or [], end=end)
            if nodes:
                return (data.get("name") or name, nodes,
                        {"source": "eastmoney", "quote": quote,
                         "amount_est": False, "turnover_est": False,
                         "price_basis": "qfq", "raw_close": None})
            errors.append("东财日K为空")
        except Exception as e:  # noqa: BLE001
            errors.append(f"东财日K：{_short(e)}")

    if source in ("auto", "tencent"):
        try:
            qblock, qnodes, qname = _fetch_tencent_series(info, end, True)
        except Exception as e:  # noqa: BLE001
            errors.append(f"腾讯前复权日K：{_short(e)}")
            qblock, qnodes, qname = {}, [], name

        if qnodes:
            raw_nodes = []
            try:
                _, raw_nodes, _ = _fetch_tencent_series(info, end, False)
            except Exception as e:  # noqa: BLE001
                errors.append(f"腾讯不复权日K：{_short(e)}")
            _apply_tencent_turnover(qnodes, quote)
            return (qname or name, qnodes,
                    {"source": "tencent", "quote": quote,
                     "amount_est": True, "turnover_est": True,
                     "price_basis": "qfq",
                     "raw_close": raw_nodes[-1].get("last") if raw_nodes else None})

        # 前复权失败时退回不复权，但明确标注口径，避免假装是 qfq。
        try:
            rblock, rnodes, rname = _fetch_tencent_series(info, end, False)
            if rnodes:
                _apply_tencent_turnover(rnodes, quote)
                return (rname or name, rnodes,
                        {"source": "tencent", "quote": quote,
                         "amount_est": True, "turnover_est": True,
                         "price_basis": "raw",
                         "raw_close": rnodes[-1].get("last")})
            errors.append("腾讯不复权日K为空")
        except Exception as e:  # noqa: BLE001
            errors.append(f"腾讯不复权日K：{_short(e)}")

    raise RuntimeError("；".join(errors) or "没有可用的日K数据")


def fetch_quarters(info, end):
    """东财 F10 单季利润表 → 行列表（按报告期升序，披露日 ≤ end）。"""
    meta_url = EM_F10 + "/lrbDateAjaxNew?" + urllib.parse.urlencode({
        "companyType": 4, "reportDateType": 2, "reportType": 1,
        "code": info["f10"],
    })
    meta = _json(meta_url, EM_REFERER, "东财F10")
    dates = []
    for row in meta.get("data") or []:
        d = pdate(row.get("REPORT_DATE"))
        if d and d <= end:
            dates.append(d)
    dates = sorted(set(dates))[-(FIN_QUARTERS + 4):]
    if not dates:
        return []

    rows = {}
    for i in range(0, len(dates), FIN_DATES_PER_REQUEST):
        chunk = dates[i:i + FIN_DATES_PER_REQUEST]
        q = {"companyType": 4, "reportDateType": 0, "reportType": 2,
             "dates": ",".join(chunk), "code": info["f10"]}
        js = _json(EM_F10 + "/lrbAjaxNew?" + urllib.parse.urlencode(q),
                   EM_REFERER, "东财F10")
        for r in js.get("data") or []:
            period = pdate(r.get("REPORT_DATE"))
            pub = pdate(r.get("NOTICE_DATE")) or pdate(r.get("UPDATE_DATE"))
            if not period or not pub or pub > end:
                continue
            revenue = fnum(r.get("TOTAL_OPERATE_INCOME"))
            if revenue is None:
                revenue = fnum(r.get("OPERATE_INCOME"))
            row = {
                "end": period, "pub": pub,
                "revenue_q": revenue,
                "profit_q": fnum(r.get("PARENT_NETPROFIT")),
                "cost_q": fnum(r.get("OPERATE_COST")) or fnum(r.get("TOTAL_OPERATE_COST")),
                "deduct_q": fnum(r.get("DEDUCT_PARENT_NETPROFIT")),
            }
            old = rows.get(period)
            if old is None or (pub or "") > (old.get("pub") or ""):
                rows[period] = row
    return [rows[k] for k in sorted(rows)]


# ==========================================================================
# 两条估值：机构目标价 / 现金扣除与底线估值
# ==========================================================================
def fetch_target(info, end, close):
    """近一年机构研报目标价：均值、区间、样本数。

    只用研报里**明确给出**的 indvAimPriceT / indvAimPriceL；没给就留空，
    不拿预测 EPS × 拍脑袋 PE 编一个目标价。
    """
    try:
        begin = (dt.date.fromisoformat(end) - dt.timedelta(days=365)).isoformat()
    except ValueError:
        begin = end
    q = {
        "industryCode": "*", "pageSize": 100, "industry": "*",
        "rating": "", "ratingChange": "", "beginTime": begin, "endTime": end,
        "pageNo": 1, "fields": "", "qType": 0, "orgCode": "",
        "code": info["code"], "rcode": "", "p": 1, "pageNum": 1,
    }
    js = _json(EM_TARGET + "?" + urllib.parse.urlencode(q),
               "https://data.eastmoney.com/", "东财研报", timeout=25)
    rows = js.get("data") or []
    vals, orgs, asof = [], set(), ""
    for r in rows:
        hi = fnum(r.get("indvAimPriceT"))
        lo = fnum(r.get("indvAimPriceL"))
        v = (hi + lo) / 2 if (hi and lo) else (hi or lo)
        if v is not None and v > 0:
            vals.append(v)
            orgs.add(r.get("orgSName") or r.get("orgName") or "")
        d = pdate(r.get("publishDate"))
        if d and d > asof:
            asof = d
    if not vals:
        return {"available": False, "n": 0, "asof": asof,
                "reason": "近一年研报没有给出目标价（不猜，留空）"}
    avg = sum(vals) / len(vals)
    return {
        "available": True, "target_price": round(avg, 2),
        "low": round(min(vals), 2), "high": round(max(vals), 2),
        "n": len(vals), "orgs": len(orgs), "asof": asof,
        "upside": (avg / close - 1) if close else None,
        "note": "近一年研报目标价均值；样本少或分歧大时只作参照，不是目标价承诺",
    }


def fetch_annual_fin(info, end):
    """最近几期年报的货币资金 + 净利润（用于现金底线）。"""
    meta_url = EM_F10 + "/lrbDateAjaxNew?" + urllib.parse.urlencode({
        "companyType": 4, "reportDateType": 1, "reportType": 1,
        "code": info["f10"],
    })
    meta = _json(meta_url, EM_REFERER, "东财F10")
    dates = sorted({pdate(r.get("REPORT_DATE")) for r in (meta.get("data") or [])
                    if pdate(r.get("REPORT_DATE")) and pdate(r.get("REPORT_DATE")) <= end})
    dates = dates[-4:]
    if not dates:
        return []
    q = {"companyType": 4, "reportDateType": 1, "reportType": 1,
         "dates": ",".join(dates), "code": info["f10"]}
    lr = _json(EM_F10 + "/lrbAjaxNew?" + urllib.parse.urlencode(q),
               EM_REFERER, "东财F10")
    bs = _json(EM_F10 + "/zcfzbAjaxNew?" + urllib.parse.urlencode(q),
               EM_REFERER, "东财F10")
    lr_map = {pdate(r.get("REPORT_DATE")): r for r in (lr.get("data") or [])}
    bs_map = {pdate(r.get("REPORT_DATE")): r for r in (bs.get("data") or [])}
    out = []
    for period in dates:
        a, b = lr_map.get(period), bs_map.get(period)
        if not a or not b:
            continue
        pub = pdate(a.get("NOTICE_DATE")) or pdate(b.get("NOTICE_DATE")) \
            or pdate(a.get("UPDATE_DATE")) or pdate(b.get("UPDATE_DATE"))
        if not pub or pub > end:
            continue
        np_total = fnum(a.get("NETPROFIT"))
        if np_total is None:
            np_total = fnum(a.get("PARENT_NETPROFIT"))
        out.append({
            "period": period, "pub": pub,
            "cash": fnum(b.get("MONETARYFUNDS")),
            "net_profit": np_total,
            "parent_net_profit": fnum(a.get("PARENT_NETPROFIT")),
            "revenue": fnum(a.get("TOTAL_OPERATE_INCOME")),
        })
    out.sort(key=lambda x: x["period"])
    return out


def cash_valuation(annual, quote, close, industry="", name=""):
    """现金扣除与现金底线（口径与 stock_valuation_screen 一致）。

      · 现金底仓 = 货币资金，不扣有息负债；
      · 扣现金市值 = 总市值 − 货币资金；
      · 底线价值(N) = 货币资金 + N × 最近年报净利润总额；
      · 年限 N 是情景假设，不是目标价；金融股不适用。
    """
    # 保险 IT / 金融 IT 是软件服务，不是金融机构；不能用“保险”二字误伤。
    ind = industry or ""
    is_fin_ind = (any(k in ind for k in FINANCIAL_KEYWORDS)
                  and not any(x in ind for x in ("IT", "软件", "信息技术", "科技", "服务")))
    is_fin_name = any(k in (name or "") for k in FINANCIAL_KEYWORDS)
    if is_fin_ind or is_fin_name:
        return {"applicable": False, "reason": "金融股不适用（现金与利润口径不同）",
                "anchors": []}
    latest = annual[-1] if annual else None
    if not latest:
        return {"applicable": False, "reason": "缺少年报货币资金/净利润", "anchors": []}
    cash = latest.get("cash")
    np_total = latest.get("net_profit")
    shares = (quote or {}).get("total_shares")
    if not shares and (quote or {}).get("total_cap_yi") and (quote or {}).get("price"):
        # 历史基准日也能用：总股本按当期快照，市值 = 总股本 × 基准日收盘。
        shares = quote["total_cap_yi"] * 1e8 / quote["price"]
    cap = (shares * close) if (shares and close) else None
    if cap is None and (quote or {}).get("total_cap_yi"):
        cap = quote["total_cap_yi"] * 1e8

    cash_yi = cash / 1e8 if cash is not None else None
    np_yi = np_total / 1e8 if np_total is not None else None
    cap_yi_v = cap / 1e8 if cap is not None else None
    ex_cash = (cap - cash) if (cap is not None and cash is not None) else None
    ex_cash_yi = ex_cash / 1e8 if ex_cash is not None else None
    ex_cash_pe = (ex_cash / np_total
                  if (ex_cash is not None and ex_cash > 0
                      and np_total is not None and np_total > 0) else None)
    cash_ratio = (cash / cap * 100.0) if (cash is not None and cap) else None
    earnings_yield = (np_total / cap * 100.0
                      if (np_total is not None and np_total > 0 and cap) else None)

    anchors, reason = [], ""
    if cash is None:
        reason = "缺少货币资金"
    elif np_total is None:
        reason = "缺少最近年报净利润总额"
    elif np_total <= 0:
        reason = "最近年报净利润总额非正"
    elif cap is None:
        reason = "缺少总市值（行情快照不可用）"
    else:
        for years in CASH_ANCHOR_YEARS:
            value = cash + years * np_total
            per_share = (value / shares) if (shares and shares > 0) else None
            margin = ((value - cap) / value * 100.0) if (cap and value > 0) else None
            cap_times = (cap / value) if (cap and value > 0) else None
            anchors.append({
                "years": years, "value_yi": value / 1e8,
                "per_share": per_share, "margin_pct": margin,
                "cap_times": cap_times,
            })
    return {
        "applicable": bool(anchors), "reason": reason,
        "market_cap_yi": cap_yi_v, "cash_yi": cash_yi,
        "cash_period": latest.get("period"),
        "cash_ratio_pct": cash_ratio,
        "ex_cash_cap_yi": ex_cash_yi,
        "negative_ex_cash": bool(ex_cash is not None and ex_cash < 0),
        "net_profit_yi": np_yi, "profit_period": latest.get("period"),
        "ex_cash_pe": ex_cash_pe,
        "earnings_yield_pct": earnings_yield,
        "total_shares": shares,
        "anchors": anchors,
    }


def build_valuations(info, end, close, meta, industry="", name=""):
    """两条估值一起取；任何一条失败都只记缺口，不影响四因子。"""
    out = {"target": {}, "cash": {}}
    gaps = []
    try:
        out["target"] = fetch_target(info, end, close)
        if not out["target"].get("available"):
            gaps.append({"domain": "target",
                         "why": out["target"].get("reason") or "机构目标价为空"})
    except Exception as e:  # noqa: BLE001
        out["target"] = {"available": False, "reason": f"目标价取数失败：{_short(e)}"}
        gaps.append({"domain": "target", "why": _short(e)})
    try:
        annual = fetch_annual_fin(info, end)
        out["cash"] = cash_valuation(annual, meta.get("quote") or {}, close,
                                     industry=industry, name=name)
        if not out["cash"].get("applicable"):
            gaps.append({"domain": "cash",
                         "why": out["cash"].get("reason") or "现金底线不可用"})
    except Exception as e:  # noqa: BLE001
        out["cash"] = {"applicable": False, "reason": f"现金底线取数失败：{_short(e)}",
                       "anchors": []}
        gaps.append({"domain": "cash", "why": _short(e)})
    return out, gaps


# ==========================================================================
# K 线指标
# ==========================================================================
POS_BASIS = "high"


def pct_rank(values, x, min_n=60):
    """x 在 values 中的百分位（0~100，含自身）；样本不足返回 None。"""
    if x is None:
        return None
    vals = [v for v in values if v is not None]
    if len(vals) < min_n:
        return None
    return 100.0 * sum(1 for v in vals if v <= x) / len(vals)


def roll_mean(vals, k):
    out = [None] * len(vals)
    s = 0.0
    cnt = 0
    for i, v in enumerate(vals):
        if v is not None:
            s += v
            cnt += 1
        if i >= k:
            old = vals[i - k]
            if old is not None:
                s -= old
                cnt -= 1
        if i >= k - 1 and cnt == k:
            out[i] = s / k
    return out


def kline_metrics(nodes):
    """日K → 动量/换手/量价共用的指标字典；不足 30 根返回 None。"""
    if len(nodes) < KLINE_MIN_BARS:
        return None
    cl = [fnum(x.get("last")) for x in nodes]
    hi = [fnum(x.get("high")) for x in nodes]
    lo = [fnum(x.get("low")) for x in nodes]
    if any(v is None for v in cl) or any(v is None for v in hi):
        return None
    if any(v is None for v in lo):
        lo = list(hi)
    tv = [fnum(x.get("exchange")) for x in nodes]
    pv = [fnum(x.get("volume")) for x in nodes]
    amt = [fnum(x.get("amount")) for x in nodes]
    t = len(nodes) - 1

    def ret(k):
        return cl[t] / cl[t - k] - 1 if t >= k and cl[t - k] else None

    def avg_tv(k):
        if t + 1 < k:
            return None
        vals = [v for v in tv[t - k + 1:t + 1] if v is not None]
        return sum(vals) / len(vals) if vals else None

    std20 = None
    v20 = [v for v in tv[t - 19:t + 1] if v is not None]
    if len(v20) == 20:
        std20 = st.pstdev(v20)

    av5, av20, av250 = avg_tv(5), avg_tv(20), avg_tv(250)

    def high_stats(k, require=True):
        if require and len(hi) < k:
            return None, None, None, None
        start = max(0, len(hi) - k)
        idx = max(range(start, len(hi)), key=lambda i: hi[i])
        h = hi[idx]
        return (h, nodes[idx]["date"], t - idx,
                cl[t] / h - 1 if h else None)

    high20, high20_date, days_since_high20, pos20 = high_stats(20)
    high60, high60_date, days_since_high60, pos60 = high_stats(60)
    high120, high120_date, days_since_high120, pos120 = high_stats(120)
    high250, high250_date, days_since_high, pos250 = high_stats(250, require=True)

    vol_ratio5 = (av5 / av20) if (av5 is not None and av20) else None

    def avg_pv(k):
        if t + 1 < k:
            return None
        vals = [v for v in pv[t - k + 1:t + 1] if v is not None]
        return sum(vals) / len(vals) if vals else None

    pav5, pav20 = avg_pv(5), avg_pv(20)
    pvol_ratio5 = (pav5 / pav20) if (pav5 is not None and pav20) else None

    ma20 = sum(cl[-20:]) / 20 if len(cl) >= 20 else None
    ma60 = sum(cl[-60:]) / 60 if len(cl) >= 60 else None

    avg20_hist = roll_mean(tv, 20)
    pct = {"AVG20": pct_rank(avg20_hist[-250:], av20)}
    pct_n = {"AVG20": min(len([v for v in avg20_hist if v is not None]), 250)}

    def avg_amt(k):
        if t + 1 < k:
            return None
        vals = [v for v in amt[t - k + 1:t + 1] if v is not None and v > 0]
        return sum(vals) / len(vals) if vals else None

    aav20, aav250 = avg_amt(20), avg_amt(250)
    amt20_hist = roll_mean(amt, 20)
    apct = pct_rank(amt20_hist[-250:], aav20)
    apct_n = min(len([v for v in amt20_hist if v is not None]), 250)
    a_ratio = (aav20 / aav250) if (aav20 is not None and aav250) else None

    basis = "turnover" if (av20 is not None and av250 is not None
                           and pct.get("AVG20") is not None) else "amount"

    return {
        "bars": len(nodes), "date": nodes[-1]["date"], "close": cl[t],
        "pos_basis": POS_BASIS,
        "ret5": ret(5), "ret20": ret(20), "ret60": ret(60),
        "av5": av5, "av20": av20, "av60": avg_tv(60), "av250": av250,
        "std20": std20,
        "ratio": (av20 / av250) if (av20 is not None and av250) else None,
        "high20": high20, "high20_date": high20_date,
        "days_since_high20": days_since_high20, "pos20": pos20,
        "high60": high60, "high60_date": high60_date,
        "days_since_high60": days_since_high60, "pos60": pos60,
        "high120": high120, "high120_date": high120_date,
        "days_since_high120": days_since_high120, "pos120": pos120,
        "high250": high250, "high250_date": high250_date,
        "days_since_high": days_since_high, "pos250": pos250,
        "vol_ratio5": vol_ratio5,
        "pav5": pav5, "pav20": pav20, "pvol_ratio5": pvol_ratio5,
        "pct": pct, "pct_n": pct_n,
        "turnover_basis": basis,
        "amt_av20": aav20, "amt_av250": aav250, "amt_ratio": a_ratio,
        "amt_pct": apct, "amt_pct_n": apct_n,
        "close_5_ago": cl[t - 5] if t >= 5 else None,
        "close_20_ago": cl[t - 20] if t >= 20 else None,
        "close_60_ago": cl[t - 60] if t >= 60 else None,
        "range5_high": max(hi[-5:]) if len(hi) >= 5 else None,
        "range5_low": min(lo[-5:]) if len(lo) >= 5 else None,
        "ma20": ma20, "ma60": ma60,
        "below_ma20": (cl[t] < ma20) if ma20 else None,
    }


def market_phase(km):
    """区分「历史顶已过」和「当前反弹/局部高位」，避免一句话混淆。"""
    pos250, pos60, ret20 = km.get("pos250"), km.get("pos60"), km.get("ret20")
    if pos250 is None and pos60 is None:
        return "位置数据不足，不判断"
    if pos250 is not None and pos250 <= -0.20:
        if pos60 is not None and pos60 >= -0.05:
            if ret20 is not None and ret20 > 0:
                return "历史顶已过，当前反弹接近局部高点"
            return "历史顶已过，当前在局部高位附近"
        return "历史顶已过，当前处于回撤/震荡"
    if pos250 is not None and pos250 >= -0.05:
        return "接近250日高点"
    if pos60 is not None and pos60 >= -0.03:
        return "接近60日局部高点"
    if pos250 is not None and pos250 >= -0.10:
        return "高位小幅回落"
    if pos250 is not None and pos250 >= -0.20:
        return "中高位回落"
    return "未处于明显高位"


ZONE_LABEL = {
    "top": "顶部区域",
    "local_high": "局部高位（非主顶部区域）",
    "past_top": "历史顶已过",
    "not_high": "不在顶部区域",
    "unknown": "位置数据不足",
}


def zone_of(phase):
    """把位置阶段折成“是否进入顶部区域观察”。"""
    if phase in ("高位", "接近250日高点", "高位小幅回落", "中高位回落"):
        return "top"
    if phase == "接近60日局部高点":
        return "local_high"
    if str(phase).startswith("历史顶已过"):
        return "past_top"
    if str(phase).startswith("位置数据不足"):
        return "unknown"
    return "not_high"


# ==========================================================================
# 财务指标（单季口径）
# ==========================================================================
def prev_quarter(end_date):
    y, m = int(end_date[:4]), int(end_date[5:7])
    if m == 3:
        return f"{y - 1}-12-31"
    if m == 6:
        return f"{y}-03-31"
    if m == 9:
        return f"{y}-06-30"
    if m == 12:
        return f"{y}-09-30"
    return None


def year_ago(end_date):
    y, m = int(end_date[:4]), int(end_date[5:7])
    return f"{y - 1}-{m:02d}-{end_date[8:10]}"


def relative_accel(cur, prev, min_abs_base):
    """相对加速度 = (本期增速 - 上期增速) / |上期增速|。

    用绝对值作分母，避免上期负增长时方向反转；上期增速接近 0 时不可比。
    返回 (值, 说明)；值用小数表示，0.5 = 50%。
    """
    if cur is None or prev is None:
        return None, "缺少上一期增速，无法计算相对加速度"
    if abs(prev) < min_abs_base:
        return None, "上期增速接近 0，相对加速度不可比"
    note = "上期增速为负，相对加速度只作参考" if prev < 0 else ""
    return (cur - prev) / abs(prev), note


def _growth(cur, base):
    if cur is None or base in (None, 0):
        return None
    return (cur / base - 1) * 100.0


def fin_metrics(rows, end):
    """单季利润表行 → 业绩卡片需要的字段。

    同比/环比全部由单季值自己算：本季 ÷ 上年同季 − 1、本季 ÷ 上季 − 1。
    行已按披露日过滤，不会读到基准日之后才公布的报告。
    """
    if not rows:
        return None
    by_end = {r["end"]: r for r in rows if r.get("end")}
    seq = []
    for r in rows:
        if not r.get("end"):
            continue
        base = by_end.get(year_ago(r["end"]))
        seq.append({
            **r,
            "yoy": _growth(r.get("profit_q"), (base or {}).get("profit_q")),
            "revenue_yoy": _growth(r.get("revenue_q"), (base or {}).get("revenue_q")),
        })
    if not seq:
        return None

    latest = seq[-1]
    pq = prev_quarter(latest["end"])
    prev = next((x for x in seq if x["end"] == pq), None)
    prev2 = None
    if prev:
        pq2 = prev_quarter(prev["end"])
        prev2 = next((x for x in seq if x["end"] == pq2), None) if pq2 else None

    yoy_base = by_end.get(year_ago(latest["end"]))
    prev_yoy_base = (by_end.get(year_ago(prev["end"])) if prev else None)

    accel_pp = (latest["yoy"] - prev["yoy"]) if (prev and prev.get("yoy") is not None
                                                and latest.get("yoy") is not None) else None
    accel, accel_note = relative_accel(
        latest.get("yoy"), (prev or {}).get("yoy"), 1.0)

    accel_cut = None
    if prev and latest.get("deduct_q") is not None and prev.get("deduct_q") is not None:
        cur_cut = _growth(latest["deduct_q"], (yoy_base or {}).get("deduct_q"))
        prev_cut = _growth(prev["deduct_q"], (prev_yoy_base or {}).get("deduct_q"))
        accel_cut, _ = relative_accel(cur_cut, prev_cut, 1.0)

    stale_days = None
    if latest.get("pub") and end:
        try:
            stale_days = (dt.date.fromisoformat(end)
                          - dt.date.fromisoformat(latest["pub"])).days
        except ValueError:
            pass

    qoq = qoq_prev = qoq_accel = qoq_accel_pp = None
    qoq_note = qoq_accel_note = ""
    if prev is None:
        qoq_note = "缺少上一季度数据，环比不可比"
    elif latest.get("profit_q") is None or prev.get("profit_q") is None:
        qoq_note = "单季利润缺失，环比不可比"
    elif latest["profit_q"] <= 0 or prev["profit_q"] <= 0:
        qoq_note = "本季或上季利润≤0，环比不可比"
    else:
        qoq = latest["profit_q"] / prev["profit_q"] - 1
        if prev2 and prev2.get("profit_q") is not None and prev2["profit_q"] > 0:
            qoq_prev = prev["profit_q"] / prev2["profit_q"] - 1
            qoq_accel_pp = (qoq - qoq_prev) * 100
            qoq_accel, qoq_accel_note = relative_accel(qoq, qoq_prev, 0.01)
            if qoq_accel is None:
                qoq_note = qoq_accel_note
        else:
            qoq_note = "缺少上上季度数据，无法判断环比是否加速"

    revenue_qoq = None
    if (latest.get("revenue_q") is not None and prev
            and prev.get("revenue_q") not in (None, 0)):
        revenue_qoq = latest["revenue_q"] / prev["revenue_q"] - 1

    history = []
    for i, x in enumerate(seq):
        a = None
        if i > 0 and seq[i - 1]["end"] == prev_quarter(x["end"]):
            if x.get("yoy") is not None and seq[i - 1].get("yoy") is not None:
                a = x["yoy"] - seq[i - 1]["yoy"]
        q = None
        if i > 0 and seq[i - 1]["end"] == prev_quarter(x["end"]):
            p0, p1 = seq[i - 1].get("profit_q"), x.get("profit_q")
            if p0 is not None and p1 is not None and p0 > 0 and p1 > 0:
                q = p1 / p0 - 1
        qa = None
        if q is not None and history and history[-1].get("qoq") is not None:
            qa = (q - history[-1]["qoq"]) * 100
        history.append({
            "end": x["end"], "pub": x.get("pub"), "yoy": x.get("yoy"),
            "revenue_yoy": x.get("revenue_yoy"), "accel": a,
            "qoq": q, "qoq_accel": qa,
        })

    return {
        "latest_end": latest["end"], "latest_pub": latest.get("pub"),
        "latest_yoy": latest.get("yoy"), "prev_yoy": (prev or {}).get("yoy"),
        "accel": accel, "accel_pp": accel_pp, "accel_note": accel_note,
        "accel_cut": accel_cut,
        "profit": latest.get("profit_q"),
        "profit_q": latest.get("profit_q"),
        "prev_profit_q": (prev or {}).get("profit_q"),
        "prev2_profit_q": (prev2 or {}).get("profit_q"),
        "prev_end": (prev or {}).get("end"),
        "yoy_base_end": year_ago(latest["end"]),
        "yoy_base_profit_q": (yoy_base or {}).get("profit_q"),
        "prev_yoy_base_end": year_ago(prev["end"]) if prev else None,
        "prev_yoy_base_profit_q": (prev_yoy_base or {}).get("profit_q"),
        "latest_revenue": latest.get("revenue_q"),
        "latest_revenue_yoy": latest.get("revenue_yoy"),
        "prev_revenue": (prev or {}).get("revenue_q"),
        "yoy_base_revenue": (yoy_base or {}).get("revenue_q"),
        "revenue_qoq": revenue_qoq,
        "qoq": qoq, "qoq_prev": qoq_prev,
        "qoq_accel": qoq_accel, "qoq_accel_pp": qoq_accel_pp,
        "qoq_note": qoq_note, "qoq_accel_note": qoq_accel_note,
        "stale_days": stale_days, "n_reports": len(seq),
        "history": history[-6:],
    }


def _accel_state(a):
    if a >= ACCEL_STRONG:
        return "强加速", "【强加速】", f"相对加速度 {a * 100:+.1f}%（≥+50%）"
    if a >= ACCEL_WEAK:
        return "加速", "【加速】", f"相对加速度 {a * 100:+.1f}%（≥+10%）"
    if a > -ACCEL_WEAK:
        return "基本持平", "【基本持平】", f"相对加速度 {a * 100:+.1f}%，在 ±10% 内"
    if a > -ACCEL_STRONG:
        return "减速", "【减速】", f"相对加速度 {a * 100:+.1f}%（≤−10%）"
    return "强减速", "【强减速】", f"相对加速度 {a * 100:+.1f}%（≤−50%）"


def _direction(a):
    return "加速" if a >= ACCEL_WEAK else ("减速" if a <= -ACCEL_WEAK else "持平")


def _judge_result(state, tag, note, a):
    return {"state": state, "direction": _direction(a),
            "is_accelerating": a >= ACCEL_WEAK,
            "is_decelerating": a <= -ACCEL_WEAK,
            "tag": tag, "note": note}


def _judge_unknown(state, tag, note):
    return {"state": state, "direction": "未知",
            "is_accelerating": False, "is_decelerating": False,
            "tag": tag, "note": note}


def earnings_judgement(fm):
    """同比加速度：增长率的相对变化。"""
    if not fm:
        return _judge_unknown("数据不足", "【数据不足】", "无可用财务数据")
    if fm.get("accel") is None:
        return _judge_unknown("数据不足", "【数据不足】",
                              fm.get("accel_note") or "最近两个季度增速不连续，无法计算")
    if fm.get("profit") is not None and fm["profit"] <= 0:
        return _judge_unknown("盈利为负", "【盈利为负，仅参考】",
                              "单季利润为负，增速差的参考意义弱")
    a = fm["accel"]
    state, tag, note = _accel_state(a)
    if fm.get("accel_note"):
        note += "；" + fm["accel_note"]
    if abs(a) > OUTLIER:
        note += "（基数异常，谨慎解读）"
    return _judge_result(state, tag, note, a)


def qoq_judgement(fm):
    """环比提示：单季净利环比增速的相对变化。"""
    if not fm or fm.get("qoq") is None:
        return _judge_unknown("不可比", "【不可比】",
                              (fm or {}).get("qoq_note") or "缺少环比数据")
    a = fm.get("qoq_accel")
    if a is None:
        return _judge_unknown("不可比", "【不可比】",
                              fm.get("qoq_note") or "缺少上上季度数据")
    if abs(fm["qoq"]) > OUTLIER or abs(a) > OUTLIER:
        return _judge_unknown("基数异常", "【基数异常】",
                              "环比增速极端，通常由低基数/负基数造成，不判断加速")
    state, tag, note = _accel_state(a)
    if fm.get("qoq_accel_note"):
        note += "；" + fm["qoq_accel_note"]
    return _judge_result(state, tag, note, a)


# ==========================================================================
# 四张卡片
# ==========================================================================
def _insufficient(key, title, subtitle, note, calc=None, counted=True):
    return {
        "key": key, "title": title, "subtitle": subtitle,
        "state": "数据不足", "tone": "muted", "top_signal": "insufficient",
        "counted": counted,
        "headline": "数据不足，不判断", "metrics": [], "calc": calc or [],
        "note": note, "wide": False,
    }


def momentum_view(r):
    km = r.get("kline") or {}
    bars = km.get("bars") or 0
    mom_calc = [
        ("当前收盘", _fmt_px(km.get("close"))),
        ("5日前收盘", _fmt_px(km.get("close_5_ago"))),
        ("20日前收盘", _fmt_px(km.get("close_20_ago"))),
        ("60日前收盘", _fmt_px(km.get("close_60_ago"))),
        ("60日最高价", f"{_fmt_px(km.get('high60'))}（{km.get('high60_date') or '—'}）"),
        ("5日涨幅计算", f"收盘 {_fmt_px(km.get('close'))} ÷ 5日前收盘 "
                     f"{_fmt_px(km.get('close_5_ago'))} − 1 = {fmt_pct(km.get('ret5'))}"),
        ("20日涨幅计算", f"收盘 {_fmt_px(km.get('close'))} ÷ 20日前收盘 "
                      f"{_fmt_px(km.get('close_20_ago'))} − 1 = {fmt_pct(km.get('ret20'))}"),
        ("60日涨幅计算", f"收盘 {_fmt_px(km.get('close'))} ÷ 60日前收盘 "
                      f"{_fmt_px(km.get('close_60_ago'))} − 1 = {fmt_pct(km.get('ret60'))}"),
    ]
    if bars < 60 or km.get("ret20") is None or km.get("pos60") is None:
        return _insufficient("momentum", "动量", "股价走势的延续性",
                             "K线不足 60 日或动量数据缺失，本轮不判断。", mom_calc)

    ret20, ret60, pos60 = km["ret20"], km.get("ret60"), km["pos60"]
    pos250 = km.get("pos250")

    if ret20 >= MOMENTUM_HOT:
        speed, tone_s = "过热", "warn"
    elif ret20 >= MOMENTUM_WARM:
        speed, tone_s = "偏热", "warn"
    elif ret20 >= 0:
        speed, tone_s = "走平", "info"
    else:
        speed, tone_s = "偏弱", "muted"

    if pos250 is not None:
        pos, pos_basis = pos250, "250日"
    else:
        pos, pos_basis = pos60, "60日"
    if pos >= POS_HIGH:
        where, tone_p = "高位", "warn"
    elif pos >= POS_MID:
        where, tone_p = "中位", "info"
    else:
        where, tone_p = "低位", "muted"

    state = f"{where}·{speed}"
    tone = tone_p if tone_p == "warn" else tone_s
    if where == "高位":
        top_signal = "warn"
    elif where == "低位":
        top_signal = "positive"
    else:
        top_signal = "neutral"

    if where == "高位" and speed in ("过热", "偏热"):
        headline = f"20日 {fmt_pct(ret20)}，距{pos_basis}高点 {fmt_pct(pos)}——高位加速"
    elif where != "高位" and speed in ("过热", "偏热"):
        headline = (f"距{pos_basis}高点仍有 {fmt_pct(pos)}，20日 {fmt_pct(ret20)}"
                    f"——{'低位反抽' if where == '低位' else '尚未到高位'}，不是高位过热")
    else:
        headline = f"20日 {fmt_pct(ret20)}，距{pos_basis}高点 {fmt_pct(pos)}"

    return {
        "key": "momentum", "title": "动量",
        "subtitle": f"涨幅（20日）× 位置（距{pos_basis}高点）两个维度",
        "state": state, "tone": tone, "top_signal": top_signal,
        "headline": headline,
        "metrics": [
            ("20日涨幅", fmt_pct(ret20)),
            ("5日涨幅", fmt_pct(km.get("ret5"))),
            ("60日涨幅", fmt_pct(ret60)),
            (f"距{pos_basis}高点", fmt_pct(pos)),
        ],
        "calc": mom_calc,
        "note": (
            "动量分两个维度：涨了多少（20 日涨幅）和现在在哪个位置（距 250 日高点），"
            "两者分开看才有意义——低位大反弹不是过热，高位继续加速才值得警惕。"
            "但两者都不等于见顶：高位强动量既可能延续，也可能是加速赶顶。"
        ),
        "wide": False,
    }


def _fmt_amount(yuan):
    if yuan is None:
        return "—"
    return f"{yuan / 1e8:,.2f} 亿"


def _turnover_calc_lines(km):
    basis = km.get("turnover_basis") or "turnover"
    if basis == "amount":
        aav20, aav250 = km.get("amt_av20"), km.get("amt_av250")
        ratio = km.get("amt_ratio")
        apct = km.get("amt_pct")
        n = km.get("amt_pct_n") or 0
        ratio_line = "—"
        if aav20 is not None and aav250 and ratio is not None:
            ratio_line = (f"20日均 {_fmt_amount(aav20)} ÷ 250日均 "
                          f"{_fmt_amount(aav250)} = {ratio:.2f}")
        return [
            ("口径", "成交额（无换手率，换手分位算不出来）"),
            ("20日均成交额", _fmt_amount(aav20)),
            ("250日均成交额", _fmt_amount(aav250)),
            ("1月/1年成交额比", f"{ratio:.2f}" if ratio is not None else "—"),
            ("自身分位", f"P{apct:.0f}" if apct is not None else "—"),
            ("分位样本", f"{n} 个交易日"),
            ("成交额比计算", ratio_line),
        ]
    av20, av250 = km.get("av20"), km.get("av250")
    ratio = km.get("ratio")
    pct_av20 = (km.get("pct") or {}).get("AVG20")
    n_av20 = (km.get("pct_n") or {}).get("AVG20") or 0
    ratio_line = "—"
    if av20 is not None and av250 and ratio is not None:
        ratio_line = f"20日均 {av20:.2f}% ÷ 250日均 {av250:.2f}% = {ratio:.2f}"
    return [
        ("20日均换手", f"{av20:.2f}%" if av20 is not None else "—"),
        ("250日均换手", f"{av250:.2f}%" if av250 is not None else "—"),
        ("1月/1年换手比", f"{ratio:.2f}" if ratio is not None else "—"),
        ("自身分位", f"P{pct_av20:.0f}" if pct_av20 is not None else "—"),
        ("分位样本", f"{n_av20} 个交易日"),
        ("换手比计算", ratio_line),
    ]


def _amount_view(km, turn_calc, bars):
    av20, av250 = km.get("amt_av20"), km.get("amt_av250")
    ratio = km.get("amt_ratio")
    apct = km.get("amt_pct")
    if bars < 60 or av20 is None or av250 is None or apct is None:
        return _insufficient("turnover", "交易拥挤度", "顶部区域交易通常更拥挤",
                             "换手率与成交额历史都不足 60 日，本轮不判断。", turn_calc)
    if apct >= TURNOVER_HIGH_PCT and ratio is not None and ratio >= TURNOVER_RATIO:
        state, tone, signal = "偏高", "warn", "warn"
    elif apct >= TURNOVER_MID_PCT:
        state, tone, signal = "中性", "info", "neutral"
    else:
        state, tone, signal = "偏低", "muted", "positive"
    return {
        "key": "turnover", "title": "交易拥挤度",
        "subtitle": "无换手率 → 用成交额自身的分位代替",
        "state": state, "tone": tone, "top_signal": signal,
        "headline": f"20日均成交额 {_fmt_amount(av20)}，自身 {apct:.0f} 分位",
        "metrics": [
            ("20日均成交额", _fmt_amount(av20)),
            ("自身分位", f"P{apct:.0f}"),
            ("1月/1年成交额比", f"{ratio:.2f}" if ratio is not None else "—"),
            ("250日均成交额", _fmt_amount(av250)),
        ],
        "calc": turn_calc,
        "note": (
            "换手率取不到，这一张改用成交额自身的分位：它不含股本变化，"
            "只看每天的成交金额在自身历史里算高还是低，所以绝对成交额小的票"
            "也可能命中高分位。它同样只描述交易拥挤度，不能单独当作顶部信号。"
        ),
        "wide": False,
    }


def turnover_view(r):
    km = r.get("kline") or {}
    bars = km.get("bars") or 0
    turn_calc = _turnover_calc_lines(km)

    if (km.get("turnover_basis") or "turnover") == "amount":
        return _amount_view(km, turn_calc, bars)

    av20, av250 = km.get("av20"), km.get("av250")
    ratio = km.get("ratio")
    pct_av20 = (km.get("pct") or {}).get("AVG20")
    apct = km.get("amt_pct")

    if bars < 60 or av20 is None or av250 is None or pct_av20 is None:
        return _insufficient("turnover", "换手", "顶部区域换手通常偏高",
                             "换手历史不足 60 日或换手数据缺失，本轮不判断。", turn_calc)

    if pct_av20 >= TURNOVER_HIGH_PCT and ratio is not None and ratio >= TURNOVER_RATIO:
        state, tone, signal = "偏高", "warn", "warn"
    elif pct_av20 >= TURNOVER_MID_PCT:
        state, tone, signal = "中性", "info", "neutral"
    else:
        state, tone, signal = "偏低", "muted", "positive"

    metrics = [
        ("20日均换手", f"{av20:.2f}%"),
        ("自身分位", f"P{pct_av20:.0f}"),
        ("1月/1年换手比", f"{ratio:.2f}" if ratio is not None else "—"),
        ("250日均换手", f"{av250:.2f}%"),
    ]
    note = ("换手只描述交易是否拥挤。高换手可能是顶部派发，也可能是突破放量；"
            "不能单独当作顶部信号。")
    if apct is not None:
        metrics.append(("参考·成交额分位", f"P{apct:.0f}"))
        note += ("参考的成交额分位只作对照：它含价格水平效应（涨了一倍，"
                 "同样的成交量成交额就多一倍），在「已经涨了很多」的票上会"
                 "系统性偏高，所以主判据仍用换手率。")
    return {
        "key": "turnover", "title": "换手",
        "subtitle": "顶部区域换手通常偏高",
        "state": state, "tone": tone, "top_signal": signal,
        "headline": f"20日均换手 {av20:.2f}%，自身 {pct_av20:.0f} 分位",
        "metrics": metrics,
        "calc": turn_calc,
        "note": note,
        "wide": False,
    }


def earnings_view(r):
    fm = r.get("finance")
    ej = r.get("earnings") or {}
    earn_calc = []
    earn_blocks = []
    if fm:
        latest_end = fm.get("latest_end") or "—"
        latest_pub = fm.get("latest_pub") or "披露日未知"
        prev_end = fm.get("prev_end") or "—"
        prev2_end = prev_quarter(fm["prev_end"]) if fm.get("prev_end") else "—"
        yoy_base_end = fm.get("yoy_base_end") or "—"
        prev_base_end = fm.get("prev_yoy_base_end") or "—"

        earn_blocks = [
            {
                "title": "同比", "subtitle": "单季归母净利润",
                "tone": "warn" if (fm.get("accel") is not None and fm["accel"] <= -0.10) else (
                    "good" if (fm.get("accel") is not None and fm["accel"] >= 0.10) else "info"),
                "results": [
                    ("本季同比", fmt_pct_point(fm.get("latest_yoy"))),
                    ("上季同比", fmt_pct_point(fm.get("prev_yoy"))),
                    ("同比加速度", fmt_pct_frac(fm.get("accel"))),
                ],
                "sources": [
                    (f"本季 {latest_end}", _fmt_yi(fm.get("profit_q"))),
                    (f"上年同期 {yoy_base_end}", _fmt_yi(fm.get("yoy_base_profit_q"))),
                    (f"上季 {prev_end}", _fmt_yi(fm.get("prev_profit_q"))),
                    (f"上季上年同期 {prev_base_end}", _fmt_yi(fm.get("prev_yoy_base_profit_q"))),
                ],
                "formulas": [
                    (f"本季 {_fmt_yi(fm.get('profit_q'))} ÷ 上年同期 "
                     f"{_fmt_yi(fm.get('yoy_base_profit_q'))} − 1 = "
                     f"{fmt_pct_point(fm.get('latest_yoy'))}"),
                    (f"上季 {_fmt_yi(fm.get('prev_profit_q'))} ÷ 上年同期 "
                     f"{_fmt_yi(fm.get('prev_yoy_base_profit_q'))} − 1 = "
                     f"{fmt_pct_point(fm.get('prev_yoy'))}"),
                    (f"({fmt_pct_point(fm.get('latest_yoy'))} − "
                     f"{fmt_pct_point(fm.get('prev_yoy'))}) ÷ "
                     f"|{fmt_pct_point(fm.get('prev_yoy'))}| = "
                     f"{fmt_pct_frac(fm.get('accel'))}"),
                ],
            },
            {
                "title": "环比", "subtitle": "单季归母净利润",
                "tone": "warn" if (fm.get("qoq_accel") is not None and fm["qoq_accel"] <= -0.10) else (
                    "good" if (fm.get("qoq_accel") is not None and fm["qoq_accel"] >= 0.10) else "info"),
                "results": [
                    ("本季环比", fmt_pct_frac(fm.get("qoq"))),
                    ("上季环比", fmt_pct_frac(fm.get("qoq_prev"))),
                    ("环比加速度", fmt_pct_frac(fm.get("qoq_accel"))),
                ],
                "sources": [
                    (f"本季 {latest_end}", _fmt_yi(fm.get("profit_q"))),
                    (f"上季 {prev_end}", _fmt_yi(fm.get("prev_profit_q"))),
                    (f"上上季 {prev2_end}", _fmt_yi(fm.get("prev2_profit_q"))),
                ],
                "formulas": [
                    (f"本季 {_fmt_yi(fm.get('profit_q'))} ÷ 上季 "
                     f"{_fmt_yi(fm.get('prev_profit_q'))} − 1 = "
                     f"{fmt_pct_frac(fm.get('qoq'))}"),
                    (f"上季 {_fmt_yi(fm.get('prev_profit_q'))} ÷ 上上季 "
                     f"{_fmt_yi(fm.get('prev2_profit_q'))} − 1 = "
                     f"{fmt_pct_frac(fm.get('qoq_prev'))}"),
                    (f"({fmt_pct_frac(fm.get('qoq'))} − "
                     f"{fmt_pct_frac(fm.get('qoq_prev'))}) ÷ "
                     f"|{fmt_pct_frac(fm.get('qoq_prev'))}| = "
                     f"{fmt_pct_frac(fm.get('qoq_accel'))}"),
                ],
            },
            {
                "title": "营收", "subtitle": "单季营业收入（不是累计）",
                "tone": "info",
                "results": [
                    ("本季营收", _fmt_yi(fm.get("latest_revenue"))),
                    ("营收同比", fmt_pct_point(fm.get("latest_revenue_yoy"))),
                    ("营收环比", fmt_pct_frac(fm.get("revenue_qoq"))),
                ],
                "sources": [
                    (f"本季 {latest_end}", _fmt_yi(fm.get("latest_revenue"))),
                    (f"上年同期 {yoy_base_end}", _fmt_yi(fm.get("yoy_base_revenue"))),
                    (f"上季 {prev_end}", _fmt_yi(fm.get("prev_revenue"))),
                ],
                "formulas": [
                    (f"本季 {_fmt_yi(fm.get('latest_revenue'))} ÷ 上年同期 "
                     f"{_fmt_yi(fm.get('yoy_base_revenue'))} − 1 = "
                     f"{fmt_pct_point(fm.get('latest_revenue_yoy'))}"),
                    (f"本季 {_fmt_yi(fm.get('latest_revenue'))} ÷ 上季 "
                     f"{_fmt_yi(fm.get('prev_revenue'))} − 1 = "
                     f"{fmt_pct_frac(fm.get('revenue_qoq'))}"),
                ],
            },
        ]
        earn_calc = [
            ("报告期", f"{latest_end}（{latest_pub} 披露）"),
            ("加速口径", "单季归母净利润（不是营业收入）"),
        ]

    if not fm:
        return _insufficient("earnings", "业绩", "同比 / 环比 / 营收",
                             "无可用单季财务数据，业绩背景不判断。", earn_calc,
                             counted=False)

    yoy_d = ej.get("direction") or "未知"
    qoq_d = ej.get("qoq_direction") or "未知"
    if fm.get("profit_q") is not None and fm["profit_q"] <= 0:
        state, tone, signal = "盈利为负", "muted", "neutral"
        note = "单季归母净利润为负，同比/环比加速度参考意义弱；只作背景展示。"
    elif any("加速" in str(x) for x in (yoy_d, qoq_d)):
        state, tone, signal = "加速", "good", "positive"
        note = (f"同比{yoy_d}、环比{qoq_d}。业绩加速是基本面背景，"
                "不是顶部信号，也不计入顶部判断。")
        # 低基数/负基数造成的“加速”不能当正面证据：Moutai 2026Q3 同比 +3.8%、
        # 上季 -6.9%，相对加速度 +154.8%，只是从负增长回到微增，不是业绩转强。
        if (yoy_d == "加速" and fm.get("prev_yoy") is not None
                and fm["prev_yoy"] < 0):
            if fm.get("latest_yoy") is not None and fm["latest_yoy"] > 0:
                state, tone, signal = "低基数修复", "info", "neutral"
                note = ("上期同比为负、本季转正，更多是低基数修复；"
                        "不计为正面证据，也不等于业绩见顶。")
            else:
                state, tone, signal = "降幅收窄", "info", "neutral"
                note = ("上期与本期同比都为负，只是降幅收窄；"
                        "不构成业绩加速，也不计为正面证据。")
        elif fm.get("accel") is not None and abs(fm["accel"]) > OUTLIER:
            state, tone, signal = "加速（基数异常）", "info", "neutral"
            note = ("上期基数过小，相对加速度被放大；"
                    "不计为正面证据，需结合原始利润看。")
    elif any("减速" in str(x) for x in (yoy_d, qoq_d)):
        state, tone, signal = "减速", "warn", "warn"
        note = "同比或环比在减速。它说明基本面动能走弱，不等于股价已经见顶。"
    elif fm.get("accel") is None and fm.get("qoq_accel") is None:
        state, tone, signal = "数据不足", "muted", "insufficient"
        note = "最近季度不连续或缺少基数，加速度不可用；只展示原始数据。"
    else:
        state, tone, signal = "持平", "info", "neutral"
        note = "同比/环比变化不大。业绩背景中性，不构成顶部判断。"

    detail = []
    if fm.get("accel_note"):
        detail.append(fm["accel_note"])
    if fm.get("qoq_accel_note"):
        detail.append(fm["qoq_accel_note"])
    if fm.get("accel") is not None and abs(fm["accel"]) > OUTLIER:
        detail.append("上期增速基数较小，相对加速度百分比会被放大，需结合原始利润看")
    if detail:
        note += " " + "；".join(dict.fromkeys(detail)) + "。"

    return {
        "key": "earnings", "title": "业绩",
        "subtitle": "同比 / 环比 / 营收（背景）",
        "state": state, "tone": tone,
        # 业绩只作基本面背景，不参与顶部警示计数；减速也不等于价格见顶。
        "top_signal": "insufficient" if signal == "insufficient" else "neutral",
        "counted": False,
        "headline": (
            f"最新报告期 {fm.get('latest_end') or '—'}，"
            f"单季归母净利润同比 {fmt_pct_point(fm.get('latest_yoy'))}"
        ),
        "metrics": [
            ("单季净利同比", fmt_pct_point(fm.get("latest_yoy"))),
            ("同比加速度", fmt_pct_frac(fm.get("accel"))),
            ("单季环比", fmt_pct_frac(fm.get("qoq"))),
            ("单季营收同比", fmt_pct_point(fm.get("latest_revenue_yoy"))),
        ],
        "calc": [], "blocks": earn_blocks,
        "note": note, "wide": True,
    }


def volume_view(r):
    km = r.get("kline") or {}
    bars = km.get("bars") or 0
    hi5, lo5 = km.get("range5_high"), km.get("range5_low")
    range5 = (hi5 / lo5 - 1) if (hi5 and lo5) else None
    vr, ret5, pos60 = km.get("pvol_ratio5"), km.get("ret5"), km.get("pos60")
    pos = km.get("pos250") if km.get("pos250") is not None else pos60
    pos_basis = "250日" if km.get("pos250") is not None else "60日"
    vol_calc = [
        ("5日均量（原始）", _fmt_vol(km.get("pav5"))),
        ("20日均量（原始）", _fmt_vol(km.get("pav20"))),
        ("5日/20日量比", f"{vr:.2f}" if vr is not None else "—"),
        ("量比计算", (f"5日均量 {_fmt_vol(km.get('pav5'))} ÷ 20日均量 "
                    f"{_fmt_vol(km.get('pav20'))}")),
        ("5日高低区间", f"{_fmt_px(lo5)} ~ {_fmt_px(hi5)}"),
        ("5日振幅（high/low）", fmt_pct(range5, signed=False)),
        ("5日涨跌", fmt_pct(ret5)),
        (f"距{pos_basis}高点", fmt_pct(pos)),
    ]
    if bars < 60 or vr is None or range5 is None or pos is None:
        return _insufficient("volume", "量价", "放量但价格盘整",
                             "K线不足 60 日或量价数据缺失，本轮不判断。", vol_calc)

    high = pos >= POS_HIGH
    if high and vr >= VOL_RATIO_HOT and ret5 is not None and ret5 <= -VOL_RET5_UP:
        state, tone, signal = "高位放量下跌", "warn", "warn"
        note = (f"距 {pos_basis} 高点 {fmt_pct(pos)}、量比 {vr:.2f}、5 日涨跌 "
                f"{fmt_pct(ret5)}：高位放量下跌，是派发形态之一；"
                "仍需后续跌破关键均线/低点才能确认，不能单独触发。")
    elif high and vr >= VOL_RATIO_HOT and range5 >= VOL_RANGE5_WIDE:
        state, tone, signal = "高位放量宽幅", "warn", "warn"
        note = (f"高位放量且 5 日振幅 {fmt_pct(range5, signed=False)}，"
                "多空分歧明显放大；宽幅震荡既可能是换手，也可能是派发，"
                "不能单独确认顶部。")
    elif high and vr >= VOL_RATIO_HOT and range5 <= VOL_RANGE5_NARROW:
        state, tone, signal = "放量盘整", "warn", "warn"
        note = (f"距 {pos_basis} 高点 {fmt_pct(pos)}、量比 {vr:.2f}、5 日振幅 "
                f"{fmt_pct(range5, signed=False)}：高位放量而价格窄幅盘整。"
                "历史样本显示它的增量有限，只能作为观察项，不能单独触发。")
    elif high and vr >= VOL_RATIO_HOT and ret5 >= VOL_RET5_UP:
        state, tone, signal = "放量上涨", "warn", "warn"
        note = "高位放量且价格继续上涨，更像加速赶顶，但同样不能单独确认顶部。"
    elif high and vr >= VOL_RATIO_HOT:
        state, tone, signal = "高位放量", "info", "neutral"
        note = (f"高位放量，但涨跌与振幅都未达到明确形态阈值；"
                "只记录交易放大，不作为顶部警示。")
    elif vr >= VOL_RATIO_HOT:
        state, tone, signal = "放量（非高位）", "info", "neutral"
        note = f"成交量放大，但价格不在 {pos_basis} 高位附近；不作为高位量价信号。"
    else:
        state, tone, signal = "未触发", "ok", "neutral"
        note = "没有出现明显的高位放量形态，量价项不构成观察信号。"
    return {
        "key": "volume", "title": "量价",
        "subtitle": f"高位放量：下跌 / 宽幅 / 窄幅 / 上涨（高位=距{pos_basis}高点 5% 内）",
        "state": state, "tone": tone, "top_signal": signal,
        "headline": f"量比 {vr:.2f}，5日振幅 {fmt_pct(range5, signed=False)}，"
                   f"5日涨跌 {fmt_pct(ret5)}",
        "metrics": [
            ("5日/20日量比", f"{vr:.2f}"),
            ("5日振幅", fmt_pct(range5, signed=False)),
            ("5日涨跌", fmt_pct(ret5)),
            (f"距{pos_basis}高点", fmt_pct(pos)),
        ],
        "calc": vol_calc, "note": note, "wide": False,
    }


def build_views(r):
    """四张卡分开展示（彼此相关）；这里不做加权、不汇总、不判顶。"""
    return [momentum_view(r), turnover_view(r), earnings_view(r), volume_view(r)]


def summarize(views, zone="top"):
    """非加权证据计数：只数“几项警示”，不给分数、不给买卖信号。

    只统计 counted=True 的卡；业绩卡仅作背景，退出顶部计数。
    先判 zone：不在顶部区域时，四因子只作背景，不硬答“是不是顶”。
    """
    views = list(views or [])
    countable = [v for v in views if v.get("counted", True)]
    counts = {"warn": 0, "positive": 0, "neutral": 0, "insufficient": 0}
    warn_items, positive_items, insufficient_items = [], [], []
    for v in countable:
        sig = v.get("top_signal") or "neutral"
        if sig not in counts:
            sig = "neutral"
        counts[sig] += 1
        if sig == "warn":
            warn_items.append(v.get("title") or v.get("key") or "?")
        elif sig == "positive":
            positive_items.append(v.get("title") or v.get("key") or "?")
        elif sig == "insufficient":
            insufficient_items.append(v.get("title") or v.get("key") or "?")

    n = len(countable)
    warn, ins = counts["warn"], counts["insufficient"]
    judged = n - ins
    detail = (f"（可判断 {judged} 项：警示 {warn} / 反向 {counts['positive']} / "
              f"中性 {counts['neutral']} / 数据不足 {ins}；业绩仅背景）")
    caveat = ("计数只作索引，不是概率也不是分数；四张卡不是独立证据"
              "（动量/量价共用位置，换手/量价共用成交量），"
              "不能把 3 项警示读成 3 个独立确认。")

    if zone != "top":
        if zone == "past_top":
            text = "历史顶已过，当前不在主顶部区域；四因子仅作背景，不纳入顶部计数。"
        elif zone == "local_high":
            text = "当前仅接近 60 日局部高点，不是主顶部区域；四因子仅作背景。"
        elif zone == "not_high":
            text = "当前不在顶部区域（未处于明显高位）；四因子仅作背景，不纳入顶部计数。"
        else:
            text = "位置数据不足，无法判断是否处于顶部区域；四因子仅作背景。"
        return {
            **counts, "warn_count": warn, "judged": judged,
            "warn_items": warn_items, "positive_items": positive_items,
            "insufficient_items": insufficient_items,
            "zone": zone, "text": text, "caveat": caveat,
        }

    if n == 0:
        head = "没有可判断的因子"
    elif judged == 0:
        head = "可判断因子全部数据不足，无法判断是否处于顶部区域"
    elif warn == 0:
        head = f"可判断 {judged} 项均未出现顶部警示"
        if ins:
            head += f"，另有 {ins} 项数据不足"
        head += "；顶部区域特征不完整"
    else:
        head = f"可判断 {judged} 项中 {warn} 项警示（{'、'.join(warn_items)}）"
        if ins:
            head += f"，另有 {ins} 项数据不足"
        if warn == judged:
            head += "；可判断项全部警示"
        elif warn >= max(2, judged - 1):
            head += "；多数可判断项同向"
        else:
            head += "；顶部区域特征不完整"

    return {
        **counts, "warn_count": warn, "judged": judged,
        "warn_items": warn_items, "positive_items": positive_items,
        "insufficient_items": insufficient_items,
        "zone": zone, "text": head + detail, "caveat": caveat,
    }


# ==========================================================================
# 组装 / 渲染
# ==========================================================================
def build_result(info, name, requested_end, nodes, fm, valuations=None, gaps=None, meta=None):
    km = kline_metrics(nodes)
    if km is None:
        raise RuntimeError(
            f"{info['display']} 的 K 线仅 {len(nodes)} 根，至少需要 {KLINE_MIN_BARS} 根"
            "（约 6 周）才能计算短期因子；新股/次新股暂不适用")

    ej = earnings_judgement(fm)
    qj = qoq_judgement(fm)
    price_basis = (meta or {}).get("price_basis") or "raw"
    raw_close = (meta or {}).get("raw_close")
    km["price_basis"] = price_basis
    phase = market_phase(km)
    zone = zone_of(phase)
    base = {
        "code": info["code"], "name": name or "", "date": km["date"],
        "requested_end": requested_end,
        "close": km["close"], "raw_close": raw_close or km["close"],
        "price_basis": price_basis,
        "high250": km["high250"],
        "high250_date": km["high250_date"],
        "days_since_high": km["days_since_high"], "pos250": km["pos250"],
        "pos_basis": km["pos_basis"], "phase": phase,
        "zone": zone, "zone_label": ZONE_LABEL.get(zone, ""),
        "local": {
            "pos20": km.get("pos20"), "pos60": km.get("pos60"),
            "pos120": km.get("pos120"),
            "high20_date": km.get("high20_date"),
            "high60_date": km.get("high60_date"),
            "high120_date": km.get("high120_date"),
        },
        "kline": km, "finance": fm, "valuations": valuations or {},
        "earnings": {
            "state": ej["state"], "direction": ej["direction"],
            "is_accelerating": ej["is_accelerating"],
            "is_decelerating": ej["is_decelerating"],
            "tag": ej["tag"], "note": ej["note"],
            "qoq": (fm or {}).get("qoq"), "qoq_prev": (fm or {}).get("qoq_prev"),
            "qoq_accel": (fm or {}).get("qoq_accel"),
            "qoq_state": qj["state"], "qoq_direction": qj["direction"],
            "qoq_is_accelerating": qj["is_accelerating"],
            "qoq_is_decelerating": qj["is_decelerating"],
            "qoq_tag": qj["tag"], "qoq_note": qj["note"],
        },
    }
    base["views"] = build_views(base)
    base["summary"] = summarize(base["views"], zone=base["zone"])

    warnings = []
    if km["bars"] < 250:
        warnings.append(f"K线仅 {km['bars']} 根，不足 250 日；位置类指标退回 60 日口径")
    if km.get("turnover_basis") == "amount":
        warnings.append("换手率不可用，换手卡片改用成交额自身分位（口径不同）")
    if not fm:
        warnings.append("无可用单季财务数据，业绩卡片不判断")
    elif fm.get("stale_days") and fm["stale_days"] > 200:
        warnings.append(f"最新财报已 {fm['stale_days']} 天，业绩背景偏旧")
    if km.get("below_ma20"):
        warnings.append("当前收盘已跌破 MA20（仅作事实提示）")

    vals = valuations or {}
    target = vals.get("target") or {}
    cash = vals.get("cash") or {}
    if not target.get("available"):
        warnings.append(f"机构目标价不可用：{target.get('reason') or '未取到'}")
    if not cash.get("applicable"):
        warnings.append(f"现金底线不可用：{cash.get('reason') or '未取到'}")

    base["warnings"] = warnings
    base["gaps"] = list(gaps or [])
    base["conclusions"] = draft_conclusions(base)
    return base


def draft_conclusions(r):
    """两条结论草稿：价格位置、估值对照。

    脚本只依据已算出的数字归纳，报告 AI 必须复核改写；仍然恰好两条，
    不增删、不合成评分，也不输出买卖点。
    """
    s = r.get("summary") or {}
    zone = r.get("zone")
    phase = r.get("phase") or "—"
    pos = r.get("pos250")
    warn = s.get("warn_count") or 0

    if zone == "top":
        if warn == 0:
            verdict = "价格在高位，但没有出现进一步警示，不能确认顶部，只能按高位观察。"
        elif warn == 1:
            only = (s.get("warn_items") or [""])[0]
            if only == "动量":
                verdict = ("价格在高位，动量项因“高位”本身计 1 项警示；"
                           "这是位置前提，不是额外的恶化确认，顶部特征不完整。")
            else:
                verdict = ("价格在高位且已有 1 项警示，"
                           "顶部特征不完整，不能确认见顶。")
        else:
            verdict = ("价格在高位且多数可判断项同向警示，顶部区域特征较集中；"
                       "四张卡相关，仍不能当作独立确认。")
        price_text = (f"{s.get('text')}。距 250 日高点 {fmt_pct(pos)}，"
                      f"位置阶段“{phase}”。结论：{verdict}")
    elif zone == "past_top":
        price_text = (f"距 250 日高点 {fmt_pct(pos)}，位置阶段“{phase}”。"
                      "当前不在主顶部区域，四因子只作背景。"
                      "结论：不能把当前反弹或回撤当成新一轮顶部确认。")
    elif zone == "local_high":
        price_text = (f"距 250 日高点 {fmt_pct(pos)}，位置阶段“{phase}”。"
                      "当前只是 60 日局部高点，不是主顶部区域。"
                      "结论：只能观察局部高位，不能据此判断主趋势见顶。")
    elif zone == "not_high":
        price_text = (f"距 250 日高点 {fmt_pct(pos)}，位置阶段“{phase}”。"
                      "当前未处于明显高位，四因子只作背景。"
                      "结论：不构成顶部区域判断，不能把低动量、低换手读成见顶。")
    else:
        price_text = ("位置数据不足，无法判断是否处于顶部区域。"
                      "结论：本轮不做顶部判断，先补 K 线/价格位置数据。")

    vals = r.get("valuations") or {}
    target = vals.get("target") or {}
    cash = vals.get("cash") or {}
    bits = []
    if target.get("available"):
        bits.append(
            f"机构目标价均值 {_fmt_px(target.get('target_price'))} 元"
            f"（区间 {_fmt_px(target.get('low'))}–{_fmt_px(target.get('high'))}，"
            f"{target.get('n')} 份研报，截至 {target.get('asof') or '—'}），"
            f"距现价 {fmt_pct(target.get('upside'))}；这是卖方观点，不是公司承诺。")
    else:
        bits.append(f"机构目标价不可用：{target.get('reason') or '未取到'}。")
    a3 = None
    if cash.get("applicable"):
        a3 = next((a for a in (cash.get("anchors") or [])
                   if a.get("years") == CASH_FALLBACK_YEARS), None)
        cash_bit = (f"现金扣除口径：扣现金市值 "
                    f"{(cash.get('ex_cash_cap_yi') or 0):,.2f} 亿元")
        if cash.get("ex_cash_pe") is not None:
            cash_bit += f"，扣现金 PE {cash['ex_cash_pe']:.1f}x"
        if a3:
            cash_bit += (f"；3 年现金底线 {a3.get('value_yi', 0):,.2f} 亿元")
            if a3.get("cap_times") is not None:
                cash_bit += f"，市值/底线 {a3['cap_times']:.2f}x"
            if a3.get("margin_pct") is not None:
                cash_bit += f"，安全边际 {a3['margin_pct']:+.1f}%"
        bits.append(cash_bit + "；现金底线只扣货币资金、不扣有息负债，是情景假设，不是目标价。")
    else:
        bits.append(f"现金底线不适用：{cash.get('reason') or '未取到'}。")

    if target.get("available") and a3:
        up = target.get("upside")
        cap_times = a3.get("cap_times")
        if up is not None and cap_times is not None:
            if up > 0 and cap_times > 1:
                pair = ("两套口径反向：目标价高于现价，但市值仍是 3 年现金底线的 "
                        f"{cap_times:.2f} 倍；不能合成单一的“高估/低估”结论。")
            elif up <= 0 and cap_times > 1:
                pair = ("两套口径同向偏弱：目标价已低于现价，市值也高于 3 年现金底线；"
                        "但两者都不是买卖信号。")
            elif up > 0 and cap_times <= 1:
                pair = ("两套口径同向偏强：目标价高于现价，市值低于 3 年现金底线；"
                        "但一个是卖方观点、一个是情景假设，仍不能当买入依据。")
            else:
                pair = ("目标价低于现价、市值低于 3 年现金底线，两套口径不一致；"
                        "不能合成单一结论。")
        else:
            pair = "两条估值都可用，但空间/倍数不完整，只能并列展示。"
    elif target.get("available"):
        pair = "只有机构目标价，缺现金底线，估值对照不完整。"
    elif a3:
        pair = "只有现金底线，缺机构目标价；不能把现金底线当作目标价。"
    else:
        pair = "两条估值均不可用，本节不做估值判断。"
    valuation_text = "".join(bits) + "结论：" + pair

    return [
        {"title": "价格位置", "text": price_text},
        {"title": "估值对照", "text": valuation_text},
    ]


def _md_cell(v):
    return str(v if v is not None else "—").replace("|", "／").replace("\n", " ")


def render_markdown(r):
    """输出可直接粘进报告第十四、十五节的 Markdown 片段（含边界声明）。"""
    basis = "前复权" if r.get("price_basis") == "qfq" else "不复权"
    raw = r.get("raw_close")
    raw_txt = ""
    if raw is not None and abs((raw or 0) - (r.get("close") or 0)) > 0.005:
        raw_txt = f" ｜ 不复权 **{_fmt_px(raw)}**"
    parts = [
        "## 十四、价格位置观察（四因子，仅状态）",
        "",
        f"> 基准日 **{r.get('date') or '—'}** ｜ 收盘（{basis}） "
        f"**{_fmt_px(r.get('close'))}**{raw_txt} ｜ "
        f"距 250 日高点 **{fmt_pct(r.get('pos250'))}**"
        f"（{r.get('high250_date') or '—'}，{r.get('days_since_high')} 个交易日）｜ "
        f"位置阶段：**{r.get('phase') or '—'}**",
        ">",
        "> 本节只描述价格位置与交易状态，**不构成择时或买卖信号**；"
        "四张卡分开展示，最后一行只是非加权计数，不是分数；业绩仅作背景。",
        "",
        "| 因子 | 状态 | 一句话结论 | 关键数据 |",
        "|---|---|---|---|",
    ]
    for v in r.get("views") or []:
        keys = "；".join(f"{k} {val}" for k, val in (v.get("metrics") or [])[:4]) or "—"
        parts.append(f"| {_md_cell(v.get('title'))} | {_md_cell(v.get('state'))} | "
                     f"{_md_cell(v.get('headline'))} | {_md_cell(keys)} |")
    s = r.get("summary") or {}
    parts += [
        "",
        f"**顶部区域证据计数（非加权）**：{_md_cell(s.get('text'))}",
        "",
        f"> {_md_cell(s.get('caveat'))}",
    ]

    cons = r.get("conclusions") or []
    price_concl = next((c for c in cons if (c.get("title") or "") == "价格位置"), None)
    if price_concl:
        parts += [
            "",
            f"### 结论一：{_md_cell(price_concl.get('title'))}",
            "",
            _md_cell(price_concl.get("text")),
            "",
            "> 结论一只写价格位置；估值对照见第十五节结论二。",
        ]

    vals = r.get("valuations") or {}
    target = vals.get("target") or {}
    cash = vals.get("cash") or {}
    parts += [
        "",
        "## 十五、估值对照：机构目标价与现金底线（仅状态）",
        "",
        "**两条对照，不参与四因子计数**",
        "",
        "| 口径 | 数值 | 一句话解读 |",
        "|---|---|---|",
    ]
    if target.get("available"):
        tgt = (f"{_fmt_px(target.get('target_price'))} 元"
               f"（区间 {_fmt_px(target.get('low'))}–{_fmt_px(target.get('high'))}，"
               f"{target.get('n')} 份研报，截至 {target.get('asof') or '—'}）")
        up = target.get("upside")
        read = (f"距现价 {fmt_pct(up)}" if up is not None
                else "现价缺失，空间不可算")
        parts.append(f"| 机构目标价 | {_md_cell(tgt)} | {_md_cell(read)} |")
    else:
        parts.append(f"| 机构目标价 | — | {_md_cell(target.get('reason') or '未取到')} |")
    if cash.get("applicable"):
        ex_pe = cash.get("ex_cash_pe")
        ex_txt = (f"扣现金市值 {_fmt_yi((cash.get('ex_cash_cap_yi') or 0) * 1e8)}；"
                  f"扣现金 PE {ex_pe:.1f}x" if ex_pe is not None
                  else f"扣现金市值 {_fmt_yi((cash.get('ex_cash_cap_yi') or 0) * 1e8)}；"
                       "扣现金 PE 不可算")
        if cash.get("negative_ex_cash"):
            ex_txt = "扣现金市值为负（现金 > 市值）"
        a3 = next((a for a in (cash.get("anchors") or [])
                   if a.get("years") == CASH_FALLBACK_YEARS), None)
        read = (f"货币资金 {_fmt_yi((cash.get('cash_yi') or 0) * 1e8)}"
                f"（占市值 {cash.get('cash_ratio_pct'):.1f}%）"
                if cash.get("cash_ratio_pct") is not None
                else f"货币资金 {_fmt_yi((cash.get('cash_yi') or 0) * 1e8)}")
        if a3:
            read += f"；市值/3年底线 {a3.get('cap_times'):.2f}x"
            if a3.get("margin_pct") is not None:
                read += f"（安全边际 {a3['margin_pct']:+.1f}%）"
        parts.append(f"| 现金扣除 | {_md_cell(ex_txt)} | {_md_cell(read)} |")
        anchors = cash.get("anchors") or []
        if anchors:
            parts += [
                "",
                "| 现金底线档 | 底线价值 | 每股 | 市值/底线 | 安全边际 |",
                "|---|---|---|---|---|",
            ]
            for a in anchors:
                cap_times = (f"{a['cap_times']:.2f}x"
                             if a.get("cap_times") is not None else "—")
                margin = (f"{a['margin_pct']:+.1f}%"
                          if a.get("margin_pct") is not None else "—")
                parts.append(
                    f"| {a.get('years')} 年 | "
                    f"{_fmt_yi((a.get('value_yi') or 0) * 1e8)} | "
                    f"{_fmt_px(a.get('per_share'))} | {cap_times} | {margin} |")
    else:
        parts.append(f"| 现金扣除 | — | {_md_cell(cash.get('reason') or '未取到')} |")
    parts += [
        "",
        "> 现金底线只扣货币资金、不扣有息负债；N 年档是情景假设，不是目标价。"
        "机构目标价是卖方观点，不是本公司承诺。",
    ]

    if r.get("warnings"):
        parts += ["", "数据与口径提示：", ""]
        parts += [f"- {_md_cell(w)}" for w in r["warnings"]]
    val_concl = next((c for c in cons if (c.get("title") or "") == "估值对照"), None)
    if val_concl:
        parts += [
            "",
            f"### 结论二：{_md_cell(val_concl.get('title'))}",
            "",
            _md_cell(val_concl.get("text")),
        ]
    if cons:
        parts += ["> 以上两条分别位于第十四、十五节，由报告 AI 基于本节数据复核改写；"
                  "脚本草稿只做归纳，不是买卖信号。"]
    return "\n".join(parts) + "\n"


def render_text(r):
    kline = r.get("kline") or {}
    name = f" {r['name']}" if r.get("name") else ""
    print("=" * 78)
    print(f"四因子价格位置观察  |  {r.get('code')}{name}")
    basis = "前复权" if r.get("price_basis") == "qfq" else "不复权"
    raw = r.get("raw_close")
    raw_txt = ""
    if raw is not None and abs((raw or 0) - (r.get("close") or 0)) > 0.005:
        raw_txt = f"（不复权 {_fmt_px(raw)}）"
    print(f"基准日 {r.get('date')}   K线最后交易日 {kline.get('date') or '—'}   "
          f"收盘 {_fmt_px(r.get('close'))}（{basis}）{raw_txt}")
    print(f"250日高点 {_fmt_px(r.get('high250'))}（{r.get('high250_date') or '—'}，"
          f"距今 {r.get('days_since_high') if r.get('days_since_high') is not None else '—'}"
          f" 个交易日）   距高点 {fmt_pct(r.get('pos250'))}")
    print("说明：四张卡分开展示，程序不合并总分；最后一行只是非加权计数，业绩仅作背景。")
    for v in r.get("views") or []:
        print("-" * 78)
        print(f"{v.get('title')}：{v.get('state')}  |  {v.get('headline')}")
        for b in v.get("blocks") or []:
            print(f"  [{b.get('title')}] {b.get('subtitle')}")
            for label, value in b.get("results", []):
                print(f"    结果  {label:<12}{value}")
            if b.get("formulas"):
                print("    计算：")
                for formula in b["formulas"]:
                    print(f"      {formula}")
        if v.get("metrics"):
            print("  指标：")
            for label, value in v["metrics"]:
                print(f"    {label:<14}{value}")
        print(f"  说明：{v.get('note') or ''}")
    print("-" * 78)
    s = r.get("summary") or {}
    print(f"顶部区域证据计数（非加权）：{s.get('text')}")
    print(f"  {s.get('caveat')}")
    vals = r.get("valuations") or {}
    target = vals.get("target") or {}
    cash = vals.get("cash") or {}
    print("-" * 78)
    print("估值对照（两条，不参与四因子的警示计数）")
    if target.get("available"):
        print(f"  机构目标价：{_fmt_px(target.get('target_price'))} 元"
              f"（区间 {_fmt_px(target.get('low'))}–{_fmt_px(target.get('high'))}，"
              f"{target.get('n')} 份研报，截至 {target.get('asof') or '—'}）"
              f"  距现价 {fmt_pct(target.get('upside'))}")
    else:
        print(f"  机构目标价：—（{target.get('reason') or '未取到'}）")
    if cash.get("applicable"):
        print(f"  现金扣除：扣现金市值 {_fmt_yi((cash.get('ex_cash_cap_yi') or 0) * 1e8)}"
              f"  扣现金 PE {cash.get('ex_cash_pe'):.1f}x"
              if cash.get("ex_cash_pe") is not None
              else f"  现金扣除：扣现金市值 {_fmt_yi((cash.get('ex_cash_cap_yi') or 0) * 1e8)}"
                   "  扣现金 PE —")
        if cash.get("negative_ex_cash"):
            print("    （现金 > 市值，扣现金市值为负）")
        print(f"  货币资金 {_fmt_yi((cash.get('cash_yi') or 0) * 1e8)}，"
              f"占市值 {cash.get('cash_ratio_pct'):.1f}%"
              if cash.get("cash_ratio_pct") is not None
              else f"  货币资金 {_fmt_yi((cash.get('cash_yi') or 0) * 1e8)}")
        for a in cash.get("anchors") or []:
            print(f"    {a.get('years'):>2} 年档：底线 {_fmt_yi((a.get('value_yi') or 0) * 1e8)}"
                  f"  每股 {_fmt_px(a.get('per_share'))}"
                  f"  市值/底线 {a.get('cap_times'):.2f}x"
                  f"  安全边际 {a.get('margin_pct'):+.1f}%")
    else:
        print(f"  现金扣除：—（{cash.get('reason') or '未取到'}）")
    if r.get("warnings"):
        print("数据与口径提示：")
        for w in r["warnings"]:
            print(f"  · {w}")
    cons = r.get("conclusions") or []
    if cons:
        print("-" * 78)
        print("结论（恰好两条，报告 AI 复核改写）")
        for i, c in enumerate(cons[:2], 1):
            print(f"  结论{'一二'[i - 1]}·{c.get('title')}：{c.get('text')}")
    print("=" * 78)


# ==========================================================================
# 落库 / 查询
# ==========================================================================
def _payload(r):
    km = r.get("kline") or {}
    fm = r.get("finance") or {}
    return {
        "code": r.get("code"), "name": r.get("name"), "as_of": r.get("date"),
        "requested_end": r.get("requested_end"),
        "close": r.get("close"), "raw_close": r.get("raw_close"),
        "price_basis": r.get("price_basis"),
        "high250": r.get("high250"),
        "high250_date": r.get("high250_date"),
        "days_since_high": r.get("days_since_high"), "pos250": r.get("pos250"),
        "pos_basis": r.get("pos_basis"), "phase": r.get("phase"),
        "views": r.get("views"), "summary": r.get("summary"),
        "valuations": r.get("valuations"),
        "conclusions": r.get("conclusions"),
        "warnings": r.get("warnings"), "gaps": r.get("gaps"),
        "kline": {k: km.get(k) for k in (
            "bars", "date", "close", "pos_basis", "ret5", "ret20", "ret60",
            "av20", "av250", "std20", "ratio", "pos20", "pos60", "pos120",
            "pos250", "high250", "high250_date", "days_since_high",
            "pvol_ratio5", "pct", "pct_n", "turnover_basis",
            "amt_av20", "amt_av250", "amt_ratio", "amt_pct", "ma20", "below_ma20",
        )},
        "finance": {k: fm.get(k) for k in (
            "latest_end", "latest_pub", "latest_yoy", "prev_yoy", "accel",
            "accel_pp", "profit_q", "prev_profit_q", "prev2_profit_q",
            "qoq", "qoq_prev", "qoq_accel", "latest_revenue",
            "latest_revenue_yoy", "revenue_qoq", "stale_days", "n_reports",
            "history",
        )},
    }


def save_result(r, db):
    conn = P.connect(db)
    try:
        P.init_db(conn, quiet=True)
        payload = json.dumps(_payload(r), ensure_ascii=False, default=str)
        s = r.get("summary") or {}
        view_by_key = {v.get("key"): v for v in r.get("views") or []}
        vals = {
            "code": r.get("code"), "name": r.get("name"), "as_of": r.get("date"),
            "requested_end": r.get("requested_end"), "close": r.get("close"),
            "raw_close": r.get("raw_close"), "price_basis": r.get("price_basis"),
            "high250": r.get("high250"), "high250_date": r.get("high250_date"),
            "days_since_high": r.get("days_since_high"), "pos250": r.get("pos250"),
            "pos_basis": r.get("pos_basis"), "phase": r.get("phase"),
            "warn_count": s.get("warn_count"), "summary": s.get("text"),
            "payload": payload, "created_at": P.now(),
        }
        for key in ("momentum", "turnover", "earnings", "volume"):
            v = view_by_key.get(key) or {}
            vals[f"{key}_state"] = v.get("state")
            vals[f"{key}_signal"] = v.get("top_signal")
        tv = r.get("valuations") or {}
        target = tv.get("target") or {}
        cash = tv.get("cash") or {}
        a3 = next((a for a in (cash.get("anchors") or [])
                   if a.get("years") == CASH_FALLBACK_YEARS), None)
        vals.update({
            "target_price": target.get("target_price"),
            "target_upside": target.get("upside"),
            "target_asof": target.get("asof"),
            "cash_yi": cash.get("cash_yi"),
            "ex_cash_pe": cash.get("ex_cash_pe"),
            "cash_anchor_3y": (a3 or {}).get("value_yi"),
            "cash_margin_3y": (a3 or {}).get("margin_pct"),
            "cap_times_3y": (a3 or {}).get("cap_times"),
        })
        cols = list(vals)
        sql = (f"INSERT INTO top_watch ({', '.join(cols)}) "
               f"VALUES ({', '.join('?' for _ in cols)}) "
               "ON CONFLICT(code, as_of) DO UPDATE SET "
               + ", ".join(f"{c}=excluded.{c}" for c in cols if c not in ("code", "as_of")))
        conn.execute(sql, [vals[c] for c in cols])
        conn.commit()
    finally:
        conn.close()


def load_rows(db, code=None, limit=None):
    conn = P.connect(db)
    try:
        P.init_db(conn, quiet=True)
        if code:
            sql = "SELECT * FROM top_watch WHERE code=? ORDER BY as_of DESC, id DESC"
            rows = conn.execute(sql, (code,)).fetchall()
        else:
            sql = ("SELECT * FROM top_watch WHERE id IN "
                   "(SELECT MAX(id) FROM top_watch GROUP BY code) "
                   "ORDER BY as_of DESC, code")
            rows = conn.execute(sql).fetchall()
        if limit:
            rows = rows[:limit]
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _state_line(row):
    zone = zone_of(row.get("phase"))
    if zone == "top":
        flag = f"警示 {row.get('warn_count')}/3"
    else:
        flag = f"背景·{ZONE_LABEL.get(zone, '')}"
    return (f"{row.get('as_of')}  {row.get('code')} {row.get('name') or '':<8} "
            f"收 {_fmt_px(row.get('close'))}  距250日高 {fmt_pct(row.get('pos250'))}  "
            f"[{row.get('momentum_state') or '—'} / {row.get('turnover_state') or '—'} / "
            f"{row.get('earnings_state') or '—'} / {row.get('volume_state') or '—'}]  "
            f"{flag}  {row.get('summary') or ''}")


def fetch_industry(info):
    """东财 F10 公司概况的行业，用于金融股排除（company 表没有时兜底）。"""
    base = EM_F10.rsplit("/", 1)[0]
    url = base + "/CompanySurvey/PageAjax?" + urllib.parse.urlencode(
        {"code": info["f10"]})
    try:
        js = _json(url, EM_REFERER, "东财F10", timeout=20)
        jb = (js.get("jbzl") or [{}])[0]
        return " ".join(x for x in (jb.get("EM2016"), jb.get("INDUSTRYCSRC1"))
                        if x)
    except Exception:  # noqa: BLE001
        return ""


def load_industry(db, code):
    """从 company 表读行业，用于金融股排除；读不到就返回空串。"""
    try:
        conn = P.connect(db)
        try:
            row = conn.execute("SELECT industry FROM company WHERE code=?",
                               (code,)).fetchone()
        finally:
            conn.close()
        return (row["industry"] if row and row["industry"] else "") or ""
    except Exception:  # noqa: BLE001
        return ""


def cmd_list(db, code=None, limit=None):
    rows = load_rows(db, code=code, limit=limit)
    if not rows:
        print("库里还没有 top_watch 记录。先跑：python3 scripts/top_watch.py --code <代码>")
        return 0
    for row in rows:
        print(_state_line(row))
    return 0


def cmd_show(db, row_id):
    conn = P.connect(db)
    try:
        P.init_db(conn, quiet=True)
        row = conn.execute("SELECT * FROM top_watch WHERE id=?", (row_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        print(f"没有 id={row_id} 的记录")
        return 1
    row = dict(row)
    try:
        payload = json.loads(row.get("payload") or "{}")
    except ValueError:
        payload = {}
    print(_state_line(row))
    for v in payload.get("views") or []:
        print(f"  - {v.get('title')}：{v.get('state')}｜{v.get('headline')}")
    print(f"  {((payload.get('summary') or {}).get('text')) or ''}")
    tv = payload.get("valuations") or {}
    target = tv.get("target") or {}
    cash = tv.get("cash") or {}
    if target.get("available"):
        print(f"  机构目标价：{_fmt_px(target.get('target_price'))} 元"
              f"（{target.get('n')} 份研报，截至 {target.get('asof') or '—'}）"
              f"  距现价 {fmt_pct(target.get('upside'))}")
    if cash.get("applicable"):
        a3 = next((a for a in (cash.get("anchors") or [])
                   if a.get("years") == CASH_FALLBACK_YEARS), None)
        line = (f"  现金扣除：扣现金 PE "
                f"{cash.get('ex_cash_pe'):.1f}x" if cash.get("ex_cash_pe") is not None
                else "  现金扣除：扣现金 PE —")
        if a3:
            line += (f"，3 年底线 {_fmt_yi((a3.get('value_yi') or 0) * 1e8)}"
                     f"，市值/底线 {a3.get('cap_times'):.2f}x")
        print(line)
    for c in payload.get("conclusions") or []:
        print(f"  结论·{c.get('title')}：{c.get('text')}")
    return 0


def cmd_history(db, code):
    return cmd_list(db, code=code)


def cmd_diff(db, code):
    rows = load_rows(db, code=code, limit=2)
    if len(rows) < 2:
        print(f"{code} 只有 {len(rows)} 条 top_watch 记录，至少两条才能比较。")
        return 0
    cur, prev = rows[0], rows[1]
    print(f"{code} {prev.get('as_of')} → {cur.get('as_of')}")
    for key, label in (("momentum", "动量"), ("turnover", "换手"),
                       ("earnings", "业绩"), ("volume", "量价")):
        a, b = prev.get(f"{key}_state"), cur.get(f"{key}_state")
        mark = "→" if a == b else "⇒"
        print(f"  {label}: {a or '—'} {mark} {b or '—'}")
    print(f"  警示计数：{prev.get('warn_count')}/3 → {cur.get('warn_count')}/3")
    print(f"  机构目标价：{_fmt_px(prev.get('target_price'))} → "
          f"{_fmt_px(cur.get('target_price'))}")
    print(f"  扣现金 PE：{_fmt_px(prev.get('ex_cash_pe'))} → "
          f"{_fmt_px(cur.get('ex_cash_pe'))}")
    print(f"  3 年现金底线：{_fmt_px(prev.get('cash_anchor_3y'))} 亿 → "
          f"{_fmt_px(cur.get('cash_anchor_3y'))} 亿")
    print(f"  上期：{prev.get('summary') or ''}")
    print(f"  本期：{cur.get('summary') or ''}")
    return 0


# ==========================================================================
# CLI
# ==========================================================================
def default_end():
    """默认基准日：过了 15:05 才是今天，否则上一个工作日。"""
    now = dt.datetime.now()
    d = now.date()
    if now.hour * 60 + now.minute < 15 * 60 + 5:
        d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d.isoformat()


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="四因子价格位置观察：判断股价是否已进入顶部区域（独立观察，不合并总分）")
    ap.add_argument("--code", help="股票代码：600328 / sh600328 / 600328.SH")
    ap.add_argument("--date", help="基准日 YYYY-MM-DD（默认最近交易日）")
    ap.add_argument("--db", default=P.DEFAULT_DB, help=f"数据库路径（默认 {P.DEFAULT_DB}）")
    ap.add_argument("--json", action="store_true", help="stdout 输出 JSON")
    ap.add_argument("--md", metavar="PATH", help="把报告片段写到这个 Markdown 文件")
    ap.add_argument("--no-save", action="store_true", help="只计算，不写 top_watch 表")
    ap.add_argument("--kline-source", choices=("auto", "eastmoney", "tencent"),
                    default="auto",
                    help="日K源：auto 先试东财再回退腾讯；eastmoney 要精确换手率；tencent 更稳")
    ap.add_argument("--list", action="store_true", help="列出最近一次观察（可按 --code 过滤）")
    ap.add_argument("--show", type=int, metavar="ID", help="查看某条历史记录")
    ap.add_argument("--history", action="store_true", help="列出该代码的全部历史")
    ap.add_argument("--diff", action="store_true", help="比较该代码最近两次观察")
    a = ap.parse_args(argv)

    if a.list:
        return cmd_list(a.db, code=a.code)
    if a.show is not None:
        return cmd_show(a.db, a.show)
    if a.diff:
        if not a.code:
            print("--diff 需要 --code")
            return 1
        try:
            info = normalize_code(a.code)
        except ValueError as e:
            print(f"参数错误：{e}")
            return 1
        return cmd_diff(a.db, info["code"])
    if a.history:
        if not a.code:
            print("--history 需要 --code")
            return 1
        try:
            info = normalize_code(a.code)
        except ValueError as e:
            print(f"参数错误：{e}")
            return 1
        return cmd_history(a.db, info["code"])
    if not a.code:
        print("参数错误：给一个 --code，或用 --list / --show / --history / --diff")
        return 1

    try:
        info = normalize_code(a.code)
    except ValueError as e:
        print(f"参数错误：{e}")
        return 1

    end = a.date or default_end()
    print(f"[开始] {info['display']}，基准日 {end}", file=sys.stderr)

    try:
        name, nodes, meta = fetch_kline(info, end, source=a.kline_source)
    except Exception as e:  # noqa: BLE001
        print(f"取数失败：{_short(e)}", file=sys.stderr)
        return 1

    fm, gap = None, None
    try:
        fm = fin_metrics(fetch_quarters(info, end), end)
        if not fm:
            gap = {"domain": "finance", "why": "东财单季利润表为空或未披露，业绩卡片不判断"}
    except Exception as e:  # noqa: BLE001
        gap = {"domain": "finance", "why": f"单季财务取数失败：{_short(e)}"}
        print(f"[缺口] 财务：{_short(e)}", file=sys.stderr)

    industry = load_industry(a.db, info["code"]) or fetch_industry(info)
    # 估值用不复权价：目标价和市值都是“当时真实成交价”口径，不能用 qfq 缩放。
    valuation_close = meta.get("raw_close") or nodes[-1].get("last")
    valuations, vgaps = build_valuations(
        info, end, valuation_close, meta, industry=industry, name=name)
    gaps = ([gap] if gap else []) + vgaps

    try:
        r = build_result(info, name, end, nodes, fm,
                         valuations=valuations, gaps=gaps, meta=meta)
    except RuntimeError as e:
        print(f"计算失败：{e}", file=sys.stderr)
        return 1

    if a.md:
        try:
            Path(a.md).write_text(render_markdown(r), encoding="utf-8")
            print(f"[已写] {a.md}", file=sys.stderr)
        except OSError as e:
            print(f"写 Markdown 失败：{e}", file=sys.stderr)

    if a.json:
        print(json.dumps(r, ensure_ascii=False, indent=2, default=str))
    elif not a.md:
        render_text(r)
    else:
        print(render_markdown(r))

    if not a.no_save:
        try:
            save_result(r, a.db)
            print(f"[已入库] top_watch {info['code']} {r['date']}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f"[警告] 结果未能入库：{_short(e)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
