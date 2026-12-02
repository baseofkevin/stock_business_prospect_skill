#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
prospect_db.py — 股票商业前景分析的本地资料库（SQLite）

设计目标
--------
1. 沉淀资料：公告、年报、研报、笔记、截图说明、行情快照，全部入库存文本，支持全文检索。
2. 沉淀数据：价格、产量、开工率、财务指标按 (code, metric_key, period) 存成时间序列，不重复。
3. 沉淀假设：核心论点（thesis）与其验证记录分离存放，能看出"当初的判断后来对没对"。
4. 沉淀结论：每份报告的结论、分数、路径留档，便于下次对比变化。

只用 Python 标准库，无第三方依赖。

用法
----
    python3 prospect_db.py init
    python3 prospect_db.py add-doc  --code 000629 --type annual_report --title "2025年年报" \
        --date 2026-03-30 --path /path/to/钒钛股份.docx --level A
    python3 prospect_db.py search "钒电池" [--code 000629] [--limit 20]
    python3 prospect_db.py put-metric --code 000629 --key v2o5_price --period 2026-03-20 \
        --value 8.15 --unit 万元/吨 --source Mysteel --level B
    python3 prospect_db.py series --code 000629 --key v2o5_price [--limit 60]
    python3 prospect_db.py add-event --code 000629 --date 2026-10-30 --type narrative \
        --title "月度钒产品出口量创历史新高" --impact positive
    python3 prospect_db.py add-thesis --code 000629 --key vfb_ramp \
        --statement "钒电池电解液放量将在2027年体现为独立收入" --category model
    python3 prospect_db.py check-thesis --id 1 --result falsified --evidence "2026Q3财报未单列电解液收入"
    python3 prospect_db.py theses --code 000629
    python3 prospect_db.py track --code 000629 --key v2o5_price --threshold "低于7万元/吨" --freq 周
    python3 prospect_db.py save-report --code 000629 --path report.html --verdict Ⅲ \
        --conclusion "周期底部，成长未验证"
    python3 prospect_db.py stats
    python3 prospect_db.py export --code 000629 --out dump.json

数据库位置
----------
默认在技能目录内的 data/prospect.db，随技能文件夹一起迁移与备份；
可用环境变量 STOCK_PROSPECT_DB 或 --db 覆盖。
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import unicodedata
import zipfile
from datetime import datetime, date
from html.parser import HTMLParser

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.environ.get(
    "STOCK_PROSPECT_DB",
    os.path.join(SKILL_DIR, "data", "prospect.db"),
)

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS company (
    code            TEXT PRIMARY KEY,
    name            TEXT,
    exchange        TEXT,
    industry        TEXT,
    actual_controller TEXT,
    listed_date     TEXT,
    main_business   TEXT,
    revenue_mix     TEXT,          -- JSON: [{"seg":"钛产品","pct":43.7}, ...]
    key_driver      TEXT,          -- 单一最大利润驱动变量
    peer_group      TEXT,
    updated_at      TEXT
);

CREATE TABLE IF NOT EXISTS document (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT,
    doc_type        TEXT,          -- annual_report/quarterly/announcement/research/note/news/screenshot/policy
    title           TEXT NOT NULL,
    source          TEXT,          -- 巨潮/证券时报/Mysteel/公众号/自记
    url             TEXT,
    pub_date        TEXT,
    file_path       TEXT,
    evidence_level  TEXT,          -- A/B/C/D
    channel         TEXT,          -- 载体渠道：公众号/网站/研报/公告/监管/财报/截图/笔记/行业数据/社区
    summary         TEXT,
    content         TEXT,
    tags            TEXT,          -- 逗号分隔，便于按主题汇总
    content_hash    TEXT UNIQUE,
    created_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_doc_code ON document(code);
CREATE INDEX IF NOT EXISTS idx_doc_type ON document(doc_type);
CREATE INDEX IF NOT EXISTS idx_doc_date ON document(pub_date);

CREATE TABLE IF NOT EXISTS metric (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL,
    metric_key      TEXT NOT NULL, -- v2o5_price / tio2_price / gross_margin_q / revenue_q / shareholder_count ...
    period          TEXT NOT NULL, -- 2026 / 2026Q3 / 2026-03-20
    value           REAL,
    unit            TEXT,
    source          TEXT,
    evidence_level  TEXT,
    note            TEXT,
    created_at      TEXT,
    UNIQUE(code, metric_key, period)
);
CREATE INDEX IF NOT EXISTS idx_metric_key ON metric(code, metric_key, period);

CREATE TABLE IF NOT EXISTS event (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT,
    event_date      TEXT NOT NULL,
    event_type      TEXT,          -- capacity/price/policy/contract/capital/shareholder/governance/tech/narrative
    title           TEXT NOT NULL,
    detail          TEXT,
    impact          TEXT,          -- positive/neutral/negative
    verified        INTEGER DEFAULT 0,   -- 是否已被财报/数据验证
    verify_due      TEXT,          -- 计划验证时点
    source          TEXT,
    evidence_level  TEXT,
    created_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_event_code ON event(code, event_date);

CREATE TABLE IF NOT EXISTS thesis (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL,
    thesis_key      TEXT NOT NULL,
    statement       TEXT NOT NULL,
    category        TEXT,          -- industry/moat/model/finance/governance/valuation
    status          TEXT DEFAULT 'unverified',  -- unverified/partially/verified/falsified
    confidence      INTEGER DEFAULT 50,
    created_at      TEXT,
    updated_at      TEXT,
    UNIQUE(code, thesis_key)
);

CREATE TABLE IF NOT EXISTS thesis_check (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    thesis_id       INTEGER NOT NULL REFERENCES thesis(id) ON DELETE CASCADE,
    check_date      TEXT NOT NULL,
    result          TEXT,          -- supports/weakens/falsifies/inconclusive
    evidence        TEXT,
    evidence_level  TEXT,
    created_at      TEXT
);

CREATE TABLE IF NOT EXISTS tracking (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL,
    metric_key      TEXT NOT NULL,
    why             TEXT,
    source          TEXT,
    freq            TEXT,
    threshold       TEXT,
    last_value      REAL,
    last_date       TEXT,
    breached        INTEGER DEFAULT 0,
    created_at      TEXT,
    UNIQUE(code, metric_key)
);

CREATE TABLE IF NOT EXISTS report (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT,
    path            TEXT,
    verdict         TEXT,          -- 结论档位：Ⅰ已发生/Ⅱ条件基本齐备/Ⅲ条件不齐/Ⅳ逻辑不可能
    conclusion      TEXT,
    generated_at    TEXT
);

-- 报告快照：归档那一刻的"世界状态"，只写不改。
-- 必须存快照的原因：metric 会追加新值、thesis 会被 check-thesis 改写 status/confidence、
-- chain_node 会被新数据覆盖 value。若不快照，三个月后想复盘"当时我看到的是什么"就重建不出来。
CREATE TABLE IF NOT EXISTS report_snapshot (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id   INTEGER NOT NULL REFERENCES report(id) ON DELETE CASCADE,
    code        TEXT,
    kind        TEXT NOT NULL,     -- company/thesis/chain_node/metric/stat
    ref_key     TEXT NOT NULL,     -- thesis:<key> / chain:<chain_key>#<seq> / metric:<key>
    label       TEXT,
    status      TEXT,              -- thesis:status / chain:level / metric:unit
    num         REAL,              -- thesis:confidence / chain:value / metric:value
    text        TEXT,              -- thesis:statement / metric:period / chain:formula
    extra       TEXT,              -- JSON：risk/endogenous/unit/category 等
    captured_at TEXT,
    UNIQUE(report_id, kind, ref_key)
);
CREATE INDEX IF NOT EXISTS idx_snap_report ON report_snapshot(report_id);
CREATE INDEX IF NOT EXISTS idx_snap_code ON report_snapshot(code);

-- 预期链：一条产业叙事从驱动到估值的完整换算过程
CREATE TABLE IF NOT EXISTS chain (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL,
    key             TEXT NOT NULL,
    name            TEXT,
    premise         TEXT,          -- 原始叙事原话（复盘"当初怎么想"的唯一凭据）
    target_metric   TEXT,          -- 最终要验证的指标
    target_value    REAL,
    target_unit     TEXT,
    target_date     TEXT,          -- 预期兑现时点
    status          TEXT DEFAULT '观察中',  -- 观察中/部分兑现/已兑现/已证伪/已放弃
    confidence      INTEGER DEFAULT 50,
    created_at      TEXT,
    updated_at      TEXT,
    UNIQUE(code, key)
);

-- 链节点：每一跳是一次换算，六项必填（value/unit/source/level/lag/risk）
CREATE TABLE IF NOT EXISTS chain_node (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    chain_id        INTEGER NOT NULL REFERENCES chain(id) ON DELETE CASCADE,
    seq             INTEGER NOT NULL,
    name            TEXT,
    kind            TEXT,          -- driver/scale/coefficient/demand/supply/gap/price/company/profit/valuation
    formula         TEXT,          -- 如何从前一跳算到本跳
    value           REAL,
    unit            TEXT,
    source          TEXT,
    level           TEXT,          -- A/B/C/D
    lag_months      INTEGER DEFAULT 0,
    risk            TEXT,          -- 高/中/低：这一跳的确定性
    endogenous      INTEGER DEFAULT 0,  -- 1=本跳的数值被本链自身供给反噬（扩产压低价格）
    note            TEXT,
    UNIQUE(chain_id, seq)
);

-- 链验证：每次到点检验的记录，只追加不修改
CREATE TABLE IF NOT EXISTS chain_check (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    chain_id        INTEGER NOT NULL REFERENCES chain(id) ON DELETE CASCADE,
    node_seq        INTEGER,
    check_date      TEXT,
    verdict         TEXT,          -- supports/falsifies/partial/pending
    evidence        TEXT,
    level           TEXT,
    next_check      TEXT,
    created_at      TEXT
);
"""

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS document_fts USING fts5(
    title, summary, content, content='document', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS doc_ai AFTER INSERT ON document BEGIN
  INSERT INTO document_fts(rowid, title, summary, content)
  VALUES (new.id, new.title, new.summary, new.content);
END;
CREATE TRIGGER IF NOT EXISTS doc_ad AFTER DELETE ON document BEGIN
  INSERT INTO document_fts(document_fts, rowid, title, summary, content)
  VALUES ('delete', old.id, old.title, old.summary, old.content);
END;
CREATE TRIGGER IF NOT EXISTS doc_au AFTER UPDATE ON document BEGIN
  INSERT INTO document_fts(document_fts, rowid, title, summary, content)
  VALUES ('delete', old.id, old.title, old.summary, old.content);
  INSERT INTO document_fts(rowid, title, summary, content)
  VALUES (new.id, new.title, new.summary, new.content);
END;
"""


# ---------------------------------------------------------------- utils

def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today():
    return date.today().isoformat()


def connect(db_path):
    """打开数据库。目录不可写时给出明确指引，而不是抛裸 traceback。"""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    except OSError as e:
        raise SystemExit(
            f"❌ 无法创建数据库目录：{os.path.dirname(os.path.abspath(db_path))}\n"
            f"   原因：{e}\n"
            "   请把技能目录复制到可写位置，或显式指定一个可写数据库：\n"
            "     python3 scripts/prospect_db.py --db /path/to/prospect.db init\n"
            "   也可设置环境变量 STOCK_PROSPECT_DB。"
        ) from e
    try:
        conn = sqlite3.connect(db_path)
    except sqlite3.OperationalError as e:
        raise SystemExit(
            f"❌ 无法打开数据库：{db_path}\n"
            f"   原因：{e}\n"
            "   请检查该路径是否可写，或用 --db / STOCK_PROSPECT_DB 指定其他位置。"
        ) from e
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn, quiet=False):
    try:
        conn.executescript(SCHEMA)
    except sqlite3.OperationalError as e:
        msg = str(e)
        if "readonly" in msg.lower() or "unable to open database file" in msg.lower():
            raise SystemExit(
                "❌ 数据库不可写。默认库位于技能目录 data/prospect.db。\n"
                "   请把技能目录置于可写位置，或用 --db / STOCK_PROSPECT_DB "
                "指定一个可写数据库。\n"
                f"   底层错误：{e}"
            ) from e
        raise
    # 若历史库的 FTS 表不是 trigram 分词（中文无法按子串命中），重建
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name='document_fts'").fetchone()
    if row and row[0] and "trigram" not in row[0]:
        for trig in ("doc_ai", "doc_ad", "doc_au"):
            conn.execute(f"DROP TRIGGER IF EXISTS {trig}")
        conn.execute("DROP TABLE IF EXISTS document_fts")
        conn.commit()
    try:
        conn.executescript(FTS_SCHEMA)
        has_fts = True
        # 若 FTS 表为空而 document 有数据（表被重建过），回填
        n_fts = conn.execute("SELECT COUNT(*) FROM document_fts").fetchone()[0]
        n_doc = conn.execute("SELECT COUNT(*) FROM document").fetchone()[0]
        if has_fts and n_fts == 0 and n_doc > 0:
            conn.execute("INSERT INTO document_fts(document_fts) VALUES('rebuild')")
            conn.commit()
    except sqlite3.OperationalError as e:
        has_fts = False
        if not quiet:
            print(f"⚠️  FTS5 不可用（{e}），search 将退化为 LIKE 匹配")
    conn.commit()
    # 兼容旧库：补齐后续版本新增的列
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(document)")}
    if "tags" not in cols:
        try:
            conn.execute("ALTER TABLE document ADD COLUMN tags TEXT")
            conn.commit()
        except sqlite3.OperationalError:
            pass
    ncols = {r["name"] for r in conn.execute("PRAGMA table_info(chain_node)")}
    if ncols and "endogenous" not in ncols:
        try:
            conn.execute("ALTER TABLE chain_node ADD COLUMN endogenous INTEGER DEFAULT 0")
            conn.commit()
        except sqlite3.OperationalError:
            pass
    dcols = {r["name"] for r in conn.execute("PRAGMA table_info(document)")}
    if dcols and "channel" not in dcols:
        try:
            conn.execute("ALTER TABLE document ADD COLUMN channel TEXT")
            conn.commit()
            _backfill_channel(conn)
        except sqlite3.OperationalError:
            pass
    # 报告版本化：同一家公司第几份、上一份是谁、文件指纹、本次重跑原因
    rcols = {r["name"] for r in conn.execute("PRAGMA table_info(report)")}
    for col, ddl in (("version", "ALTER TABLE report ADD COLUMN version INTEGER"),
                     ("prev_id", "ALTER TABLE report ADD COLUMN prev_id INTEGER"),
                     ("file_hash", "ALTER TABLE report ADD COLUMN file_hash TEXT"),
                     ("changed_why", "ALTER TABLE report ADD COLUMN changed_why TEXT"),
                     # 归档时的资料/事件 id 水位。用 id 而不是时间区间切分，
                     # 因为同一家公司完全可能一天之内跑三版，日期区间会全部重叠。
                     ("doc_seen_id", "ALTER TABLE report ADD COLUMN doc_seen_id INTEGER"),
                     ("event_seen_id", "ALTER TABLE report ADD COLUMN event_seen_id INTEGER")):
        if rcols and col not in rcols:
            try:
                conn.execute(ddl)
                conn.commit()
            except sqlite3.OperationalError:
                pass
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_doc_channel ON document(channel)")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    if not quiet:
        print(f"✅ 数据库已就绪：{conn.execute('PRAGMA database_list').fetchone()[2]}")
        print(f"   全文检索(FTS5/trigram)：{'可用' if has_fts else '不可用，已退化为 LIKE 匹配'}")
    return has_fts


W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def extract_text(path):
    """从常见文档提取纯文本：docx/doc/pdf/pptx/ppt/xlsx/xls/md/txt/csv/html/rtf 等。"""
    if not path or not os.path.exists(path):
        return ""
    ext = os.path.splitext(path)[1].lower()
    from xml.etree import ElementTree as ET
    if ext == ".docx":
        try:
            z = zipfile.ZipFile(path)
            from xml.etree import ElementTree as ET
            root = ET.fromstring(z.read("word/document.xml"))
            lines = []
            for para in root.iter(W + "p"):
                s = "".join(t.text or "" for t in para.iter(W + "t"))
                if s.strip():
                    lines.append(s.strip())
            return "\n".join(lines)
        except Exception as e:  # noqa: BLE001
            return f"[docx 解析失败: {e}]"
    if ext in (".md", ".txt", ".csv"):
        for enc in ("utf-8", "gbk", "utf-16"):
            try:
                with open(path, encoding=enc) as f:
                    return f.read()
            except UnicodeDecodeError:
                continue
        return ""
    if ext == ".pptx":
        try:
            z = zipfile.ZipFile(path)
            names = [n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)]
            names.sort(key=lambda n: int(re.search(r"slide(\d+)\.xml", n).group(1)))
            out = []
            for i, n in enumerate(names, 1):
                root = ET.fromstring(z.read(n))
                txt = [t.text.strip() for t in root.iter()
                       if t.tag.endswith("}t") and t.text and t.text.strip()]
                if txt:
                    out.append(f"【第 {i} 页】\n" + "\n".join(txt))
            return "\n\n".join(out)
        except Exception as e:  # noqa: BLE001
            return f"[pptx 解析失败: {e}]"
    if ext == ".xlsx":
        try:
            z = zipfile.ZipFile(path)
            shared = []
            if "xl/sharedStrings.xml" in z.namelist():
                sroot = ET.fromstring(z.read("xl/sharedStrings.xml"))
                for si in sroot:
                    shared.append("".join(t.text or "" for t in si.iter()
                                          if t.tag.endswith("}t")))
            names = [n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n)]
            names.sort(key=lambda n: int(re.search(r"sheet(\d+)\.xml", n).group(1)))
            out = []
            for n in names:
                root = ET.fromstring(z.read(n))
                rows = []
                for row in root.iter():
                    if not row.tag.endswith("}row"):
                        continue
                    cells = []
                    for c in row:
                        if not c.tag.endswith("}c"):
                            continue
                        t, v = c.get("t"), None
                        for child in c:
                            if child.tag.endswith("}v"):
                                v = child.text
                            elif child.tag.endswith("}is"):
                                v = "".join(x.text or "" for x in child.iter()
                                            if x.tag.endswith("}t"))
                        if v is None:
                            continue
                        if t == "s":
                            try:
                                v = shared[int(v)]
                            except (ValueError, IndexError):
                                pass
                        cells.append(str(v))
                    if any(x.strip() for x in cells):
                        rows.append("\t".join(cells))
                if rows:
                    out.append(f"【{n.split('/')[-1]}】\n" + "\n".join(rows))
            return "\n\n".join(out)
        except Exception as e:  # noqa: BLE001
            return f"[xlsx 解析失败: {e}]"
    if ext in (".html", ".htm"):
        raw = ""
        for enc in ("utf-8", "gb18030"):
            try:
                with open(path, encoding=enc) as f:
                    raw = f.read()
                break
            except UnicodeDecodeError:
                continue
        if not raw:
            return ""
        hp = _HtmlText()
        try:
            hp.feed(raw)
        except Exception:  # noqa: BLE001
            pass
        return hp.text()
    if ext == ".pdf":
        import subprocess
        try:
            out = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", path, "-"],
                                 capture_output=True, timeout=180)
            txt = out.stdout.decode("utf-8", "ignore")
            if len(re.sub(r"\s+", "", txt)) < 50:
                return ("[PDF 无有效文本层，可能是扫描件/图片版，需 OCR 或视觉读取]\n"
                        + txt.strip())
            return txt
        except FileNotFoundError:
            return "[pdf 未解析：缺少 pdftotext，可安装 poppler-utils]"
        except Exception as e:  # noqa: BLE001
            return f"[pdf 解析失败: {e}]"
    if ext in (".doc", ".ppt", ".xls", ".rtf", ".wps", ".et", ".dps", ".odt", ".ods", ".odp"):
        return _office_convert_text(path)
    if ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff"):
        return (f"[图片需先转成文字再入库] 用视觉模型读出内容后执行：\n"
                f"  ingest --text '截图文字' --origin '{path}' --type snapshot")
    return f"[不支持自动解析的格式: {ext}]"


def _office_convert_text(path):
    """老格式（doc/ppt/xls/rtf/wps 等）交给 LibreOffice 转文本。"""
    import shutil as _shutil
    import subprocess
    import tempfile

    if not _shutil.which("soffice"):
        return (f"[{os.path.splitext(path)[1]} 需 LibreOffice 转换，当前环境未安装] "
                "可先另存为 docx/xlsx/pptx 再入库")
    ext = os.path.splitext(path)[1].lower()
    target = "csv" if ext in (".xls", ".et", ".ods") else "txt"
    outdir = tempfile.mkdtemp(prefix="prospect_")
    try:
        subprocess.run(["soffice", "--headless", "--convert-to", target,
                        "--outdir", outdir, path],
                       capture_output=True, timeout=240)
        base = os.path.splitext(os.path.basename(path))[0]
        fp = os.path.join(outdir, f"{base}.{target}")
        if os.path.exists(fp):
            for enc in ("utf-8", "gbk"):
                try:
                    with open(fp, encoding=enc) as f:
                        return f.read()
                except UnicodeDecodeError:
                    continue
        return f"[{ext} 转换后未找到输出文本]"
    except Exception as e:  # noqa: BLE001
        return f"[{ext} 转换失败: {e}]"


def norm(s):
    return re.sub(r"\s+", " ", (s or "")).strip()


def die(msg):
    print(f"❌ {msg}", file=sys.stderr)
    sys.exit(1)


def print_rows(rows, cols=None, max_width=48):
    if not rows:
        print("（无记录）")
        return
    cols = cols or list(rows[0].keys())
    widths = {}
    for c in cols:
        w = len(str(c))
        for r in rows:
            v = r[c] if c in r.keys() else ""
            w = max(w, min(len(str(v)), max_width))
        widths[c] = w
    print(" | ".join(str(c).ljust(widths[c]) for c in cols))
    print("-+-".join("-" * widths[c] for c in cols))
    for r in rows:
        cells = []
        for c in cols:
            v = str(r[c] if c in r.keys() and r[c] is not None else "")
            if len(v) > max_width:
                v = v[: max_width - 1] + "…"
            cells.append(v.ljust(widths[c]))
        print(" | ".join(cells))


# ---------------------------------------------------------------- commands

def cmd_init(args):
    conn = connect(args.db)
    init_db(conn)


def cmd_add_doc(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    text = extract_text(args.path) if args.path else ""
    if args.text:
        text = args.text
    body = norm(text)
    if not body:
        die("没有可入库的正文：请提供 --path 或 --text")
    h = hashlib.sha1((body[:200000]).encode("utf-8", "ignore")).hexdigest()
    tags = auto_tags(body, args.title, conn, args.code)
    cur = conn.execute(
        """INSERT OR IGNORE INTO document
           (code,doc_type,title,source,url,pub_date,file_path,evidence_level,
            summary,content,tags,content_hash,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (args.code, args.type, args.title, args.source, args.url, args.date,
         args.path, (args.level or "C").upper(), args.summary, body, tags, h, now()),
    )
    conn.commit()
    if cur.rowcount:
        print(f"✅ 已入库 #{cur.lastrowid}｜{args.title}｜{len(body)} 字｜证据 {args.level or 'C'}")
    else:
        print("⏭  内容已存在（相同正文哈希），跳过")


# ---------------------------------------------------------------- 一键入库
# 目标：日常看到的链接、文件、截图文字，一句话进来，自动整理好，随时可检索。

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")

_SKIP_TAGS = {"script", "style", "noscript", "nav", "footer", "header", "aside",
              "form", "svg", "iframe", "button", "select"}
_BLOCK_TAGS = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6",
               "tr", "td", "section", "article", "blockquote", "pre"}


class _HtmlText(HTMLParser):
    """极简正文抽取：丢脚本/样式/导航，按块级标签断行。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.buf = []
        self.skip = 0
        self.in_title = False
        self.title = ""

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self.skip += 1
        elif tag == "title":
            self.in_title = True
        elif tag in _BLOCK_TAGS:
            self.buf.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS:
            if self.skip > 0:
                self.skip -= 1
        elif tag == "title":
            self.in_title = False
        elif tag in _BLOCK_TAGS:
            self.buf.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
            return
        if self.skip:
            return
        s = data.strip()
        if s:
            self.buf.append(s)

    def text(self):
        out = []
        for x in self.buf:
            if x == "\n":
                if out and out[-1] != "\n":
                    out.append("\n")
            else:
                if out and out[-1] not in ("\n", " "):
                    out.append(" ")
                out.append(x)
        return "".join(out)


def fetch_url(url, timeout=25, insecure=False):
    """抓网页，返回 (标题, 正文, 最终URL)。

    默认验证 TLS 证书；只有显式 insecure=True 才跳过校验。
    """
    import gzip
    import ssl
    import urllib.request

    def _get(ctx):
        req = urllib.request.Request(url, headers={
            "User-Agent": _UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.5",
            "Accept-Encoding": "gzip",
        })
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    pass
            return raw, resp.headers.get_content_charset(), resp.geturl()

    ctx = ssl.create_default_context()
    if insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    raw, charset, final = _get(ctx)

    for cs in [charset, "utf-8", "gb18030"]:
        if not cs:
            continue
        try:
            html = raw.decode(cs)
            break
        except (LookupError, UnicodeDecodeError):
            continue
    else:
        html = raw.decode("utf-8", "ignore")

    p = _HtmlText()
    try:
        p.feed(html)
    except Exception:
        pass
    return re.sub(r"\s+", " ", p.title).strip(), p.text(), final


def _clean_title(t, limit=120):
    """标题去标签、去站点后缀噪声，避免入库后标题带 <BR/> 这类残留。"""
    t = re.sub(r"<[^>]{1,20}>", " ", t or "")
    t = t.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    t = re.sub(r"\s+", " ", t).strip(" -_|·")
    # 公告标题常见 "中盐化工:中盐化工2026年第三季度报告" —— 冒号前是公司名，
    # 后面又重复一次，去掉前缀，否则列表里每行都多出一截。
    m = re.match(r"^([^:：]{2,10})[:：]\s*(.+)$", t)
    if m and (m.group(1) in m.group(2) or t.count(":") + t.count("：") > 1):
        t = m.group(2).strip()
    return t[:limit].strip() or "未命名"


def _clean_body(text):
    """去掉导航残留：过短且无数字的行多为菜单项。"""
    lines = []
    for ln in text.split("\n"):
        s = re.sub(r"[ \t\u3000]+", " ", ln).strip()
        if s:
            lines.append(s)
    keep = [ln for i, ln in enumerate(lines)
            if i < 3 or len(ln) >= 8 or re.search(r"\d", ln)]
    return "\n".join(keep)


_TYPE_HINTS = [
    ("annual_report", ["年度报告", "年报", "annual report"]),
    ("quarterly", ["季度报告", "季报", "半年度报告", "三季报"]),
    ("announcement", ["公告", "决议", "提示性", "投资者关系活动", "调研"]),
    ("policy", ["实施方案", "规划", "通知", "办法", "指导意见", "实施细则", "发改", "能源局", "工信部"]),
    ("research", ["研报", "深度报告", "投资价值", "首次覆盖", "目标价", "评级"]),
    ("snapshot", ["行情", "盘面", "截图", "k线", "涨幅", "成交量"]),
    ("news", ["记者", "报道", "日讯", "消息", "表示", "获悉"]),
]

_LEVEL_BY_TYPE = {
    "annual_report": "A", "quarterly": "A", "announcement": "A", "policy": "A",
    "research": "B", "news": "C", "snapshot": "C", "note": "D",
}

_TAG_POOL = [
    # 主题词表：与具体行业无关，任何标的都适用（行业词从公司档案和已入库标签自动学习）
    "产能", "产量", "销量", "开工率", "库存", "价格", "价差", "成本", "毛利", "净利",
    "营收", "现金流", "负债", "减值", "折旧", "在建工程", "资本开支", "投资",
    "投产", "达产", "扩产", "减产", "检修", "停产", "关停", "出清", "开工", "复工",
    "需求", "供给", "过剩", "缺口", "进口", "出口", "库存天数", "订单", "排产",
    "招标", "中标", "长协", "现货", "期货", "价格战", "反内卷", "限产",
    "政策", "规划", "补贴", "监管", "处罚", "诉讼", "环评", "能评", "备案",
    "重组", "注入", "收购", "定增", "配股", "可转债", "回购", "增持", "减持",
    "分红", "解禁", "股权激励", "股东", "实控人", "管理层", "董事会",
    "技术", "替代", "渗透率", "单耗", "良率", "专利", "研发", "试验",
    "一体化", "循环经济", "资源", "矿权", "储量", "品位", "自给率",
    "风险", "担保", "关联交易", "商誉", "诉讼",
]


def guess_type(text, title=""):
    blob = (title + " " + text[:3000]).lower()
    best, score = "news", 0
    for t, kws in _TYPE_HINTS:
        s = sum(blob.count(k.lower()) for k in kws)
        if s > score:
            best, score = t, s
    return best


_CHANNEL_RULES = [
    ("公众号", ("mp.weixin.qq.com", "weixin.qq.com/s", "weixin.qq.com/mp")),
    ("监管/官方", ("csrc.gov.cn", "sse.com.cn", "szse.cn", "cninfo.com.cn", "gov.cn",
                "ndrc", "miit", "stats.gov", "chinaclear", "sac.net.cn")),
    ("研报", ("research.", "yanbao", "htsc.com", "citics.com", "cmschina", "swsresearch",
            "dfcfw.com/report", "10jqka.com.cn/report", "chinastock.com.cn")),
    ("行业数据", ("mysteel", "sci99", "100ppi", "oilchem", "qhrb.com.cn", "oilgas",
              "chinasalt.com.cn", "eca.com.cn", "cnfia")),
    ("社区", ("xueqiu", "guba.", "zhihu", "weibo", "bilibili", "douyin", "tieba", "v2ex")),
    ("财经媒体", ("eastmoney", "sina.com", "stcn.com", "cls.cn", "yicai", "21jingji",
              "jiemian", "thepaper", "chinatimes", "cnstock", "cs.com.cn", "xinhuanet",
              "people.com.cn", "cailianpress", "cnfin", "hexun", "caixin")),
]

# 渠道 → 默认证据等级（用户不显式指定时用）
_LEVEL_BY_CHANNEL = {
    "监管/官方": "A", "研报": "B", "行业数据": "B", "公告": "A", "财报": "A",
    "公众号": "C", "财经媒体": "C", "网站": "C", "截图": "C", "社区": "D", "笔记": "D",
}

_CHANNEL_ORDER = ["公告", "财报", "监管/官方", "研报", "行业数据", "财经媒体",
                  "公众号", "网站", "社区", "截图", "笔记", "文件"]

# 从来源名/标题里认渠道（--text 手工录入时没有 URL，只能靠这两个字段）
_CHANNEL_HINTS = [
    ("公众号", ("公众号", "微信", "mp.weixin")),
    ("财报", ("年报", "季报", "半年报", "年度报告", "季度报告")),
    ("监管/官方", ("证监会", "交易所", "发改委", "工信部", "统计局", "能源局", "监管局", "决定书")),
    ("研报", ("研报", "研究报告", "证券研究", "深度报告")),
    ("公告", ("公告", "采购平台", "招标", "中标", "披露")),
    ("行业数据", ("协会", "海关", "卓创", "隆众", "Mysteel", "生意社", "金联创", "百川")),
    ("财经媒体", ("财联社", "证券时报", "中国证券报", "上海证券报", "新浪", "东方财富",
              "华夏时报", "中国经营报", "期货日报", "第一财经", "界面", "21世纪", "澎湃")),
    ("社区", ("雪球", "股吧", "知乎", "微博", "bilibili")),
    ("笔记", ("笔记", "自记", "手记", "随手记")),
]


def _domain(u):
    m = re.match(r"https?://([^/]+)", u or "")
    return (m.group(1).lower() if m else "")


def classify_channel(url=None, path=None, origin=None, dtype=None, text=None,
                     source=None, title=None):
    """判断这条资料的载体渠道：公众号 / 网站 / 财经媒体 / 研报 / 监管/官方 / 行业数据 / 社区 / 截图 / 文件。
    判据优先级：内容类型 → 域名 → 来源名/标题 → 文件特征。"""
    if dtype in ("annual_report", "quarterly"):
        return "财报"
    if dtype == "announcement":
        return "公告"
    if dtype == "policy":
        return "监管/官方"
    if dtype == "snapshot":
        return "截图"
    if dtype == "note":
        return "笔记"
    probe = (_domain(url) + " " + _domain(origin) + " " + (path or "") + " " + (origin or "")).lower()
    if any(k in probe for k in (".png", ".jpg", ".jpeg", ".webp", ".gif", "screenshot")):
        return "截图"
    for name, keys in _CHANNEL_RULES:
        if any(k in probe for k in keys):
            return name
    hint = f"{source or ''} {title or ''}"
    for name, keys in _CHANNEL_HINTS:
        if any(k in hint for k in keys):
            return name
    if path:
        return "文件"
    return "网站"


def _backfill_channel(conn):
    """给历史资料补渠道字段。"""
    rows = conn.execute(
        "SELECT id,doc_type,url,file_path,source FROM document WHERE channel IS NULL").fetchall()
    for r in rows:
        ch = classify_channel(url=r["url"], path=r["file_path"],
                              origin=r["source"], dtype=r["doc_type"])
        conn.execute("UPDATE document SET channel=? WHERE id=?", (ch, r["id"]))
    conn.commit()


def auto_tags(text, title, conn, code):
    blob = title + " " + text[:6000]
    pool = list(_TAG_POOL)
    if code:
        r = conn.execute(
            "SELECT name, industry, main_business, key_driver, peer_group FROM company WHERE code=?",
            (code,)).fetchone()
        if r:
            for v in (r["name"], r["industry"], r["main_business"], r["key_driver"], r["peer_group"]):
                if v:
                    pool += [x.strip() for x in re.split(r"[,，、/;；\s]+", v) if len(x.strip()) >= 2]
        # 向已入库的标签学习：这个标的反复出现的主题词，比通用词表更贴合
        learned = {}
        for row in conn.execute("SELECT tags FROM document WHERE code=? AND tags IS NOT NULL", (code,)):
            for t in (row["tags"] or "").split(","):
                t = t.strip()
                if len(t) >= 2:
                    learned[t] = learned.get(t, 0) + 1
        pool += [t for t, n in sorted(learned.items(), key=lambda kv: -kv[1])[:40] if n >= 2]
    out, seen = [], set()
    for t in pool:
        if t and t not in seen and len(t) >= 1 and blob.count(t) >= 2:
            out.append(t)
            seen.add(t)
    return ",".join(out[:12])


_NUM_PAT = re.compile(
    r"(\d+(?:\.\d+)?)\s*(GWh|MWh|GW|MW|万吨/年|万吨|亿吨|亿元|万元|元/吨|元/Wh|元/kWh|元/kW|%|倍|吨|户)")


def extract_numbers(text, top=12):
    out, seen = [], set()
    for m in _NUM_PAT.finditer(text):
        key = (m.group(1), m.group(2))
        if key in seen:
            continue
        seen.add(key)
        a = max(0, m.start() - 20)
        ctx = re.sub(r"\s+", " ", text[a:m.end() + 14])
        out.append((m.group(1), m.group(2), ctx))
        if len(out) >= top:
            break
    return out


def guess_date(text):
    m = re.search(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", text[:3000])
    if m:
        y, mo, d = m.groups()
        return f"{y}-{int(mo):02d}-{int(d):02d}"
    m = re.search(r"(20\d{2})[-/年](\d{1,2})月?", text[:3000])
    if m:
        y, mo = m.groups()
        return f"{y}-{int(mo):02d}-01"
    return None


def _domain(url):
    m = re.match(r"https?://([^/]+)", url or "")
    return m.group(1).replace("www.", "") if m else (url or "")


_NAV_NOISE = ("扫一扫", "下载APP", "登录", "注册", "首页 >", "上一版", "下一版", "版权声明",
              "免责声明", "广告刊例", "关于我们", "报刊订阅", "无障碍", "当前位置",
              "点击查看", "更多>", "返回顶部", "责任编辑", "APP专享")


def _summarize(body, n=160):
    """摘要不能取开头——网页开头往往是导航栏。优先挑"数字密度最高且不像导航"的句子。"""
    flat = re.sub(r"\s+", " ", body).strip()
    if len(flat) <= n:
        return flat
    sents = re.split(r"(?<=[。；！？])", flat)
    best, best_score = "", -1.0
    for s in sents:
        s = s.strip()
        if len(s) < 18:
            continue
        if any(k in s for k in _NAV_NOISE):
            continue
        # 导航条特征：空格或竖线极多
        if s.count(" ") + s.count("|") > max(6, len(s) / 10):
            continue
        nums = len(re.findall(r"\d+(?:\.\d+)?%?", s))
        if nums == 0 and len(s) < 40:
            continue
        score = nums * 3 + min(len(s), 120) / 120
        if score > best_score:
            best, best_score = s, score
    if not best:
        return flat[:n]
    return (best[:n] + "…") if len(best) > n else best


def cmd_ingest(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    q = getattr(args, "quiet", False)

    origin, src = "", args.source
    # --no-fetch：本地已有正文（如已下载的公告 PDF），url 只做溯源记录，不再抓网页。
    # 采集脚本靠这个避免"下载了 PDF 却又去抓了一遍简介页"。
    if args.url and not getattr(args, "no_fetch", False):
        print(f"🌐 抓取 {args.url}")
        try:
            htitle, htext, final = fetch_url(
                args.url, insecure=getattr(args, "insecure", False))
        except Exception as e:
            die(f"抓取失败：{type(e).__name__}: {e}")
        body = _clean_body(htext)
        origin = final
        title = args.title or htitle or final
        src = src or _domain(final)
    elif args.path:
        body = norm(extract_text(args.path))
        origin = args.path
        title = args.title or os.path.basename(args.path)
        src = src or "本地文件"
    elif args.text:
        body = norm(args.text)
        origin = args.origin or ""
        title = args.title or (body.split("\n")[0][:60] if body else "未命名")
        src = src or ("截图" if args.type == "snapshot" else "手工录入")
    else:
        die("请提供 --url / --path / --text 之一")

    if body.startswith("[") and any(k in body[:80] for k in
                                    ("解析失败", "不支持", "未解析", "需先", "无有效文本层", "需 LibreOffice", "转换")):
        if q:
            print(f"   ⚠️  未解析：{os.path.basename(args.path or '')}｜{body[:48]}")
        else:
            print(f"⚠️  {body}")
        return
    if not body or len(body) < 20:
        if q:
            print(f"   ⏭  正文太短：{os.path.basename(args.path or '')}")
        else:
            print("⏭  正文太短（<20 字），未入库。"
                  "若是扫描件/图片，先用视觉读取文字，再 --text 入库")
        return

    dtype = args.type if args.type and args.type != "auto" else guess_type(body, title)
    title = _clean_title(title)
    channel = getattr(args, "channel", None) or classify_channel(url=args.url, path=args.path,
                                              origin=args.origin, dtype=dtype,
                                              source=src, title=title)
    level = (args.level or _LEVEL_BY_TYPE.get(dtype)
             or _LEVEL_BY_CHANNEL.get(channel, "C")).upper()
    pub = args.date or guess_date(body) or today()
    tags = args.tags or auto_tags(body, title, conn, args.code)
    h = hashlib.sha1(body[:200000].encode("utf-8", "ignore")).hexdigest()

    cur = conn.execute(
        """INSERT OR IGNORE INTO document
           (code,doc_type,title,source,url,pub_date,file_path,evidence_level,channel,
            summary,content,tags,content_hash,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (args.code, dtype, title, src, args.url, pub, args.path or args.origin,
         level, channel, args.summary or _summarize(body), body, tags, h, now()),
    )
    conn.commit()

    if not cur.rowcount:
        if q:
            print(f"   ⏭  重复：{os.path.basename(args.path or args.title or '')}")
        else:
            print("⏭  相同正文已存在，跳过。用 search 检索原文即可。")
        return

    if q:
        print(f"   ✅ #{cur.lastrowid} {channel}/{dtype} {len(body):>7}字  {title[:44]}")
        return

    print(f"✅ 已入库 #{cur.lastrowid}｜渠道 {channel}")
    print(f"   标题：{title}")
    print(f"   类型：{dtype}｜来源：{src}｜日期：{pub}｜证据：{level}｜{len(body)} 字")
    if tags:
        print(f"   标签：{tags}")
    if origin:
        print(f"   原文：{origin}")

    nums = extract_numbers(body)
    if nums:
        print("\n   📊 文中数值（择要可存为时间序列）")
        for v, u, ctx in nums:
            print(f"   · {v} {u}  …{ctx}")
        print(f"\n   → python3 prospect_db.py put-metric --code {args.code or '<代码>'} "
              f"--key <指标名> --period {pub} --value {nums[0][0]} --unit {nums[0][1]} --level {level}")


def cmd_ingest_dir(args):
    """批量导入目录下的所有可解析文档（docx/doc/pdf/pptx/ppt/xlsx/xls/md/txt/csv/html…）。"""
    conn = connect(args.db)
    init_db(conn, quiet=True)
    exts = {".docx", ".doc", ".pdf", ".pptx", ".ppt", ".xlsx", ".xls", ".md",
            ".txt", ".csv", ".html", ".htm", ".rtf", ".wps", ".et", ".dps"}
    files = []
    for root, dirs, fs in os.walk(args.dir):
        if not args.recursive and os.path.abspath(root) != os.path.abspath(args.dir):
            dirs[:] = []
            continue
        for f in fs:
            if os.path.splitext(f)[1].lower() in exts:
                files.append(os.path.join(root, f))
    files.sort()
    print(f"📂 {args.dir}｜发现 {len(files)} 个可解析文件")
    if not files:
        return
    failed = 0
    for fp in files:
        ns = argparse.Namespace(
            db=args.db, code=args.code, url=None, path=fp, text=None, origin=None,
            title=None, type=args.type, source=None, date=None, level=args.level,
            tags=None, summary=None, quiet=True,
            channel=None, no_fetch=False, insecure=False)
        try:
            cmd_ingest(ns)
        except SystemExit:
            failed += 1
            continue
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"   ❌ {os.path.basename(fp)}｜{type(e).__name__}: {e}")
    print(f"\n完成：成功 {len(files) - failed} / {len(files)}。"
          "用 docs --code 看清单，用 tags 看主题分布，用 search 检索正文。")
    if failed:
        raise SystemExit(1)


def cmd_browse(args):
    """按渠道看资料分布：自己随手存的公众号/网站/截图分别有多少、够不够写报告。"""
    conn = connect(args.db)
    init_db(conn, quiet=True)
    w, p = " WHERE 1=1", []
    if args.code:
        w += " AND code=?"; p.append(args.code)
    rows = conn.execute(
        f"""SELECT COALESCE(NULLIF(channel,''),'未分类') channel, COUNT(*) n,
                   SUM(CASE WHEN evidence_level='A' THEN 1 ELSE 0 END) a,
                   SUM(CASE WHEN evidence_level='B' THEN 1 ELSE 0 END) b,
                   SUM(CASE WHEN evidence_level='C' THEN 1 ELSE 0 END) c,
                   SUM(CASE WHEN evidence_level='D' THEN 1 ELSE 0 END) d,
                   MAX(pub_date) latest
            FROM document{w} GROUP BY channel""", p).fetchall()
    order = {k: i for i, k in enumerate(_CHANNEL_ORDER)}
    rows = sorted(rows, key=lambda r: (order.get(r["channel"], 99), -r["n"]))
    total = sum(r["n"] for r in rows)
    print(f"📚 {args.code or '全部'} 资料总览：{total} 条，{len(rows)} 个渠道\n")
    print_rows(rows, ["channel", "n", "a", "b", "c", "d", "latest"])
    for r in rows:
        items = conn.execute(
            f"""SELECT id,pub_date,doc_type,evidence_level,title FROM document
                WHERE COALESCE(NULLIF(channel,''),'未分类')=?{(' AND code=?' if args.code else '')}
                ORDER BY COALESCE(pub_date,'') DESC, id DESC LIMIT ?""",
            [r["channel"]] + ([args.code] if args.code else []) + [args.recent]).fetchall()
        print(f"\n▌{r['channel']}（{r['n']} 条）")
        for it in items:
            print(f"  #{it['id']:<4} {it['pub_date'] or '----------'}  [{it['evidence_level'] or '-'}] "
                  f"{it['title'][:58]}")


def cmd_pack(args):
    """把某个标的的全部存量资料+指标+事件+论点，拼成一份可直接用于写报告的素材包。"""
    conn = connect(args.db)
    init_db(conn, quiet=True)
    q = "SELECT * FROM document WHERE code=?"
    p = [args.code]
    if args.channel:
        q += " AND channel=?"; p.append(args.channel)
    if args.tag:
        q += " AND (','||tags||',') LIKE ?"; p.append(f"%,{args.tag},%")
    if args.since:
        q += " AND pub_date>=?"; p.append(args.since)
    q += " ORDER BY COALESCE(pub_date,'') DESC, id DESC LIMIT ?"
    p.append(args.limit)
    rows = conn.execute(q, p).fetchall()
    comp = conn.execute("SELECT * FROM company WHERE code=?", (args.code,)).fetchone()

    L = []
    L.append(f"# {comp['name'] if comp else args.code}（{args.code}）素材包")
    L.append("")
    L.append(f"> 生成：{now()}｜筛选：渠道={args.channel or '全部'}｜主题={args.tag or '全部'}"
             f"｜{len(rows)} 条")
    L.append("")
    L.append("## 一、资料清单（按渠道）")
    order = {k: i for i, k in enumerate(_CHANNEL_ORDER)}
    buckets = {}
    for r in rows:
        buckets.setdefault(r["channel"] or "未分类", []).append(r)
    for ch in sorted(buckets, key=lambda k: (order.get(k, 99), -len(buckets[k]))):
        L.append("")
        L.append(f"### {ch}（{len(buckets[ch])} 条）")
        L.append("")
        for r in buckets[ch]:
            L.append(f"- **[{r['pub_date'] or '-'}] {r['title']}**　"
                     f"`{r['doc_type']}`/`{r['evidence_level'] or '-'}`　#{r['id']}")
            if r["summary"]:
                L.append(f"  - 摘要：{r['summary']}")
            if r["tags"]:
                L.append(f"  - 标签：{r['tags']}")
            if r["url"]:
                L.append(f"  - 原文：{r['url']}")

    L.append("")
    L.append("## 二、已登记指标")
    L.append("")
    mkeys = conn.execute(
        "SELECT DISTINCT metric_key FROM metric WHERE code=? ORDER BY metric_key",
        (args.code,)).fetchall()
    if not mkeys:
        L.append("（无）")
    for r in mkeys:
        k = r["metric_key"]
        ms = conn.execute("SELECT period,value,unit,source,evidence_level FROM metric WHERE code=? AND metric_key=?",
                          (args.code, k)).fetchall()
        ms = sorted(ms, key=lambda x: period_sort_key(x["period"]), reverse=True)[:6]
        bits = "、".join(f"{m['period']} {m['value']:g}{m['unit'] or ''}" for m in ms)
        L.append(f"- `{k}`：{bits}　（{ms[0]['source'] if ms else ''}/{ms[0]['evidence_level'] if ms else ''}）")

    L.append("")
    L.append("## 三、事件时间线")
    L.append("")
    evs = conn.execute(
        "SELECT event_date,event_type,title,impact,evidence_level FROM event WHERE code=? "
        "ORDER BY event_date DESC LIMIT ?", (args.code, args.events)).fetchall()
    if not evs:
        L.append("（无）")
    for e in evs:
        L.append(f"- {e['event_date']}　[{e['impact'] or '-'}]　{e['title']}　"
                 f"（{e['event_type']}·{e['evidence_level'] or '-'}）")

    L.append("")
    L.append("## 四、论点与验证状态")
    L.append("")
    ths = conn.execute(
        "SELECT id,thesis_key,category,status,confidence,statement FROM thesis WHERE code=? ORDER BY id",
        (args.code,)).fetchall()
    if not ths:
        L.append("（无）")
    for t in ths:
        L.append(f"- **#{t['id']} {t['thesis_key']}**　`{t['category']}`｜{t['status']}｜置信 {t['confidence']}%")
        L.append(f"  - {t['statement']}")
        for c in conn.execute("SELECT check_date,result,evidence FROM thesis_check WHERE thesis_id=? "
                              "ORDER BY id DESC LIMIT 3", (t["id"],)).fetchall():
            L.append(f"  - 验证 {c['check_date']} `{c['result']}`：{re.sub(r'[\s]+', ' ', c['evidence'] or '')[:120]}")

    L.append("")
    L.append("## 五、预期链")
    L.append("")
    chs = conn.execute("SELECT * FROM chain WHERE code=?", (args.code,)).fetchall()
    if not chs:
        L.append("（无）")
    for ch in chs:
        L.append(f"### {ch['name']}（{ch['key']}）｜{ch['status']}｜置信 {ch['confidence']}%")
        L.append(f"- 原始叙事：{ch['premise'] or '-'}")
        L.append(f"- 兑现目标：{ch['target_metric']} {ch['target_value'] or ''} {ch['target_unit'] or ''} @ {ch['target_date'] or '-'}")
        nodes = conn.execute("SELECT seq,name,kind,value,unit,level,risk,endogenous "
                             "FROM chain_node WHERE chain_id=? ORDER BY seq", (ch["id"],)).fetchall()
        for n in nodes:
            flag = " ⚠️内生" if n["endogenous"] else ""
            val = "" if n["value"] is None else f"{n['value']:g}"
            L.append(f"  {n['seq']}. {n['name']}＝{val}{n['unit'] or ''}"
                     f"（{n['kind']}·{n['level'] or '?'}·风险{n['risk'] or '?'}）{flag}")

    out = "\n".join(L)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(out + "\n")
        print(f"✅ 素材包已写入 {args.out}｜{len(rows)} 条资料｜{len(out)} 字")
    else:
        print(out)


def cmd_reclassify(args):
    """规则更新后重算全部资料的渠道归类（不动正文与等级）。"""
    conn = connect(args.db)
    init_db(conn, quiet=True)
    rows = conn.execute("SELECT id,code,doc_type,title,source,url,file_path,channel,content,summary FROM document").fetchall()
    changed = 0
    for r in rows:
        ch = classify_channel(url=r["url"], path=r["file_path"], origin=r["source"],
                              dtype=r["doc_type"], source=r["source"], title=r["title"])
        clean = _clean_title(r["title"])
        summ = _summarize(r["content"] or "")
        if ch != r["channel"] or clean != r["title"] or (args.summary and summ != r["summary"]):
            conn.execute("UPDATE document SET channel=?, title=?, summary=? WHERE id=?",
                         (ch, clean, summ if args.summary else r["summary"], r["id"]))
            changed += 1
            if args.verbose:
                print(f"  #{r['id']} {r['channel'] or '-'} → {ch}｜{clean[:40]}")
    conn.commit()
    print(f"✅ 已重算 {len(rows)} 条资料的渠道，{changed} 条有变化")


def cmd_docs(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    q = ("SELECT id,code,pub_date,channel,doc_type,title,source,evidence_level,tags,"
         "length(content) chars FROM document WHERE 1=1")
    p = []
    if args.code:
        q += " AND code=?"; p.append(args.code)
    if args.type:
        q += " AND doc_type=?"; p.append(args.type)
    if args.channel:
        q += " AND channel=?"; p.append(args.channel)
    if args.tag:
        q += " AND (','||tags||',') LIKE ?"; p.append(f"%,{args.tag},%")
    if args.since:
        q += " AND pub_date>=?"; p.append(args.since)
    q += " ORDER BY COALESCE(pub_date,'') DESC, id DESC LIMIT ?"
    p.append(args.limit)
    rows = conn.execute(q, p).fetchall()
    cond = " WHERE code=?" if args.code else ""
    total = conn.execute(f"SELECT COUNT(*) FROM document{cond}",
                         [args.code] if args.code else []).fetchone()[0]
    print(f"📚 资料 {len(rows)}/{total} 条")
    print_rows(rows, ["id", "code", "pub_date", "channel", "doc_type", "title", "source",
                      "evidence_level", "tags", "chars"], max_width=28)


def cmd_doc(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    r = conn.execute("SELECT * FROM document WHERE id=?", (args.id,)).fetchone()
    if not r:
        die(f"未找到资料 #{args.id}")
    print(f"#{r['id']} {r['title']}")
    print(f"  类型 {r['doc_type']}｜来源 {r['source']}｜日期 {r['pub_date']}｜证据 {r['evidence_level']}")
    if r["tags"]:
        print(f"  标签 {r['tags']}")
    if r["url"]:
        print(f"  链接 {r['url']}")
    if r["file_path"]:
        print(f"  文件 {r['file_path']}")
    if r["summary"]:
        print(f"\n摘要：{r['summary']}")
    print(f"\n{'-' * 70}\n{r['content']}")


def cmd_tags(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    p = [args.code] if args.code else []
    w = " WHERE code=?" if args.code else ""
    cnt = {}
    for r in conn.execute(f"SELECT tags FROM document{w}", p):
        for t in (r["tags"] or "").split(","):
            t = t.strip()
            if t:
                cnt[t] = cnt.get(t, 0) + 1
    print(f"🏷  标签分布（前 {args.limit}）")
    for t, c in sorted(cnt.items(), key=lambda x: (-x[1], x[0]))[:args.limit]:
        print(f"   {t:<12} {'█' * min(c, 40)} {c}")


def _fts_expr(q):
    """把用户输入切成词，用 AND 组合成 trigram 可用的 FTS 表达式。"""
    terms = [t for t in re.split(r"\s+", (q or "").strip()) if len(t) >= 3]
    if not terms:
        return None
    return " AND ".join('"' + t.replace('"', '""') + '"' for t in terms)


def cmd_search(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    q = args.query
    code_filter_d = " AND d.code = ?" if args.code else ""
    code_filter_bare = " AND code = ?" if args.code else ""
    params_base = [args.code] if args.code else []

    rows = []
    expr = _fts_expr(q)
    if expr:
        try:
            sql = f"""SELECT d.id, d.code, d.doc_type, d.title, d.pub_date, d.evidence_level,
                             snippet(document_fts, 2, '【', '】', '…', 28) AS hit
                      FROM document_fts JOIN document d ON d.id = document_fts.rowid
                      WHERE document_fts MATCH ? {code_filter_d}
                      ORDER BY rank LIMIT ?"""
            rows = conn.execute(sql, [expr] + params_base + [args.limit]).fetchall()
        except sqlite3.OperationalError as e:
            rows = []
            if args.debug:
                print(f"（FTS 未命中：{e}，转 LIKE）")

    if not rows:
        terms = [t for t in re.split(r"\s+", q.strip()) if t] or [q]
        conds, params = [], []
        for t in terms:
            like = f"%{t}%"
            conds.append("(title LIKE ? OR summary LIKE ? OR content LIKE ?)")
            params += [like, like, like]
        where = " AND ".join(conds)
        hit_col = "substr(content, max(1, instr(content, ?) - 40), 130)"
        params_hit = [terms[0]]
        sql = f"""SELECT id, code, doc_type, title, pub_date, evidence_level,
                         {hit_col} AS hit
                  FROM document
                  WHERE ({where}) {code_filter_bare}
                  ORDER BY pub_date DESC LIMIT ?"""
        rows = conn.execute(sql, params_hit + params + params_base + [args.limit]).fetchall()
    print(f"🔍 「{q}」命中 {len(rows)} 条")
    print_rows(rows, ["id", "code", "doc_type", "title", "pub_date", "evidence_level", "hit"])


def cmd_put_metric(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    conn.execute(
        """INSERT INTO metric (code,metric_key,period,value,unit,source,evidence_level,note,created_at)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(code,metric_key,period) DO UPDATE SET
             value=excluded.value, unit=excluded.unit, source=excluded.source,
             evidence_level=excluded.evidence_level, note=excluded.note, created_at=excluded.created_at""",
        (args.code, args.key, args.period, args.value, args.unit,
         args.source, (args.level or "C").upper(), args.note, now()),
    )
    conn.commit()
    # 同步 tracking 的最新值（按归一化时点比较，避免写入历史值时覆盖最新值）
    allm = conn.execute(
        "SELECT value, period FROM metric WHERE code=? AND metric_key=?",
        (args.code, args.key)).fetchall()
    if allm:
        latest = max(allm, key=lambda r: period_sort_key(r["period"]))
        conn.execute(
            """UPDATE tracking SET last_value=?, last_date=? WHERE code=? AND metric_key=?""",
            (latest["value"], latest["period"], args.code, args.key),
        )
    conn.commit()
    print(f"✅ {args.code} {args.key} @ {args.period} = {args.value}{(' ' + args.unit) if args.unit else ''}")


def period_sort_key(p):
    """把 2026Q3 / 2026Q1-Q3 / 2026H1 / 2026-11-22 / 2025 归一化成可比较的 (年, 月)。
    纯字符串排序会把 2026Q1-Q3 排到 2026-11-22 前面，导致『最新值』取错。"""
    s = str(p or "")
    m = re.match(r"(\d{4})", s)
    if not m:
        return (0, 0)
    y = int(m.group(1))
    q = re.search(r"Q([1-4])", s)
    if q:
        return (y, int(q.group(1)) * 3)
    h = re.search(r"H([12])", s)
    if h:
        return (y, int(h.group(1)) * 6)
    md = re.match(r"\d{4}-(\d{1,2})(?:-(\d{1,2}))?", s)
    if md:
        return (y, int(md.group(1)) + (int(md.group(2) or 0)) / 100)
    return (y, 12)


def cmd_series(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    sql = "SELECT period,value,unit,source,evidence_level,note FROM metric WHERE code=? AND metric_key=?"
    rows = list(conn.execute(sql, (args.code, args.key)).fetchall())
    rows.sort(key=lambda r: period_sort_key(r["period"]), reverse=True)
    rows = rows[:args.limit]
    print(f"📈 {args.code} {args.key} 共 {len(rows)} 条（新→旧）")
    print_rows(rows, ["period", "value", "unit", "source", "evidence_level", "note"])
    if len(rows) >= 2:
        vals = [r["value"] for r in rows if r["value"] is not None]
        if len(vals) >= 2:
            note = ""
            units = {r["unit"] for r in rows if r["unit"]}
            if len(units) > 1:
                note = f"｜⚠️ 单位不一致：{'/'.join(sorted(units))}，勿直接比较"
            print(f"\n最新 {vals[0]}｜区间 {min(vals)} ~ {max(vals)}｜均 {sum(vals)/len(vals):.4g}{note}")


def cmd_metrics(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    rows = conn.execute(
        """SELECT metric_key, COUNT(*) n, MIN(period) first, MAX(period) last
           FROM metric WHERE code=? GROUP BY metric_key ORDER BY n DESC""",
        (args.code,),
    ).fetchall()
    print(f"📊 {args.code} 指标清单")
    print_rows(rows, ["metric_key", "n", "first", "last"])


def cmd_add_event(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    cur = conn.execute(
        """INSERT INTO event (code,event_date,event_type,title,detail,impact,verified,verify_due,source,evidence_level,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (args.code, args.date, args.type, args.title, args.detail,
         args.impact or "neutral", 1 if args.verified else 0, args.verify_due,
         args.source, (args.level or "C").upper(), now()),
    )
    conn.commit()
    print(f"✅ 事件已记录 #{cur.lastrowid}｜{args.date}｜{args.title}")


def cmd_events(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    sql = "SELECT event_date,event_type,title,impact,verified,verify_due FROM event WHERE code=?"
    p = [args.code]
    if args.type:
        sql += " AND event_type=?"
        p.append(args.type)
    if args.pending:
        sql += " AND verified=0"
    sql += " ORDER BY event_date DESC LIMIT ?"
    p.append(args.limit)
    rows = conn.execute(sql, p).fetchall()
    print(f"🗂  {args.code} 事件 {len(rows)} 条")
    print_rows(rows, ["event_date", "event_type", "title", "impact", "verified", "verify_due"])


def cmd_add_thesis(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    cur = conn.execute(
        """INSERT INTO thesis (code,thesis_key,statement,category,status,confidence,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(code,thesis_key) DO UPDATE SET
             statement=excluded.statement, category=excluded.category,
             confidence=excluded.confidence, updated_at=excluded.updated_at""",
        (args.code, args.key, args.statement, args.category,
         args.status or "unverified", args.confidence, now(), now()),
    )
    conn.commit()
    row = conn.execute("SELECT id FROM thesis WHERE code=? AND thesis_key=?", (args.code, args.key)).fetchone()
    print(f"✅ 论点 #{row['id']}｜{args.key}｜{args.status or 'unverified'}｜置信 {args.confidence}")
    print(f"   {args.statement}")


def cmd_check_thesis(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    row = conn.execute("SELECT * FROM thesis WHERE id=?", (args.id,)).fetchone()
    if not row:
        die(f"未找到论点 #{args.id}")
    conn.execute(
        """INSERT INTO thesis_check (thesis_id,check_date,result,evidence,evidence_level,created_at)
           VALUES (?,?,?,?,?,?)""",
        (args.id, args.date or today(), args.result, args.evidence,
         (args.level or "B").upper(), now()),
    )
    status_map = {"supports": "partially", "weakens": "partially",
                  "falsifies": "falsified", "inconclusive": row["status"]}
    new_status = args.status or status_map.get(args.result, row["status"])
    conf = args.confidence if args.confidence is not None else row["confidence"]
    conn.execute("UPDATE thesis SET status=?, confidence=?, updated_at=? WHERE id=?",
                 (new_status, conf, now(), args.id))
    conn.commit()
    print(f"✅ 已记录验证｜论点 #{args.id}｜{args.result} → 状态 {new_status}｜置信 {conf}")


def cmd_theses(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    rows = conn.execute(
        """SELECT t.id, t.thesis_key, t.category, t.status, t.confidence,
                  substr(t.statement,1,40) AS statement,
                  (SELECT COUNT(*) FROM thesis_check c WHERE c.thesis_id=t.id) AS checks
           FROM thesis t WHERE t.code=? ORDER BY t.id""",
        (args.code,),
    ).fetchall()
    print(f"🎯 {args.code} 论点 {len(rows)} 条")
    print_rows(rows, ["id", "thesis_key", "category", "status", "confidence", "checks", "statement"])


def cmd_thesis_detail(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    t = conn.execute("SELECT * FROM thesis WHERE id=?", (args.id,)).fetchone()
    if not t:
        die(f"未找到论点 #{args.id}")
    print(f"#{t['id']} [{t['thesis_key']}] {t['category']} | {t['status']} | 置信 {t['confidence']}")
    print(f"命题：{t['statement']}")
    print(f"创建 {t['created_at']}　更新 {t['updated_at']}\n验证记录：")
    rows = conn.execute(
        "SELECT check_date,result,evidence,evidence_level FROM thesis_check WHERE thesis_id=? ORDER BY check_date",
        (args.id,),
    ).fetchall()
    print_rows(rows, ["check_date", "result", "evidence", "evidence_level"])


def cmd_track(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    conn.execute(
        """INSERT INTO tracking (code,metric_key,why,source,freq,threshold,created_at)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(code,metric_key) DO UPDATE SET
             why=excluded.why, source=excluded.source, freq=excluded.freq, threshold=excluded.threshold""",
        (args.code, args.key, args.why, args.source, args.freq, args.threshold, now()),
    )
    # 若库里已有该指标，回填最新值
    allm = conn.execute(
        "SELECT value, period FROM metric WHERE code=? AND metric_key=?",
        (args.code, args.key)).fetchall()
    m = max(allm, key=lambda r: period_sort_key(r["period"])) if allm else None
    if m:
        conn.execute("UPDATE tracking SET last_value=?, last_date=? WHERE code=? AND metric_key=?",
                     (m["value"], m["period"], args.code, args.key))
    conn.commit()
    print(f"✅ 跟踪项：{args.code} {args.key}｜{args.freq or '-'}｜阈值 {args.threshold or '-'}"
          + (f"｜当前 {m['value']} ({m['period']})" if m else ""))


def cmd_tracking(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    rows = conn.execute(
        """SELECT metric_key, why, source, freq, threshold, last_value, last_date, breached
           FROM tracking WHERE code=? ORDER BY metric_key""",
        (args.code,),
    ).fetchall()
    print(f"📋 {args.code} 跟踪项 {len(rows)} 条")
    print_rows(rows, ["metric_key", "freq", "threshold", "last_value", "last_date", "breached", "why"])


def cmd_breach(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    conn.execute("UPDATE tracking SET breached=? WHERE code=? AND metric_key=?",
                 (1 if args.on else 0, args.code, args.key))
    conn.commit()
    print(f"{'⚠️  已标记越界' if args.on else '✅ 已解除越界'}：{args.code} {args.key}")


_STATUS_LABEL = {"unverified": "未验证", "partially": "部分成立",
                 "verified": "已验证", "falsified": "已证伪"}
_STATUS_RANK = {"falsified": -1, "unverified": 0, "partially": 1, "verified": 2}
_VERDICT_ORDER = {"Ⅰ": 1, "Ⅱ": 2, "Ⅲ": 3, "Ⅳ": 4}
_VERDICT_DESC = {"Ⅰ": "已发生", "Ⅱ": "条件基本齐备", "Ⅲ": "条件不齐", "Ⅳ": "逻辑不可能"}
_RESULT_LABEL = {"supports": "支持", "weakens": "削弱",
                 "falsifies": "证伪", "inconclusive": "无结论"}


def _file_hash(path):
    """报告文件指纹：用于识别『同一份文件被重复归档』。"""
    try:
        h = hashlib.sha1()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()[:16]
    except Exception:
        return None


def _latest_metric_rows(conn, code):
    """每个 metric_key 取最新一期。必须用 period_sort_key，字符串排序会把 2026Q1-Q3 排到 2026-11-22 之后。"""
    rows = conn.execute(
        "SELECT metric_key,period,value,unit,source,evidence_level FROM metric WHERE code=?",
        (code,)).fetchall()
    best = {}
    for r in rows:
        k = r["metric_key"]
        if k not in best or period_sort_key(r["period"]) > period_sort_key(best[k]["period"]):
            best[k] = r
    return best


def capture_snapshot(conn, report_id, code):
    """把归档这一刻的全部判断依据落成快照。

    快照必须独立存，不能靠现表回查——metric 会追加新值、thesis 会被
    check-thesis 改写 status/confidence、chain_node 的 value 会被新数据覆盖。
    不存快照，三个月后想复盘『当时我基于什么下的判断』就永远重建不出来，
    也就无法区分『判断错了』和『当时信息就是这样』。
    """
    ts = now()
    n = 0

    def put(kind, ref_key, label, status=None, num=None, text=None, extra=None):
        nonlocal n
        try:
            conn.execute(
                """INSERT OR IGNORE INTO report_snapshot
                   (report_id,code,kind,ref_key,label,status,num,text,extra,captured_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (report_id, code, kind, ref_key, label, status, num, text,
                 json.dumps(extra, ensure_ascii=False) if extra else None, ts))
            n += 1
        except sqlite3.OperationalError:
            pass

    c = conn.execute("SELECT * FROM company WHERE code=?", (code,)).fetchone()
    if c:
        put("company", "self", c["name"] or code, num=None,
            text=c["key_driver"], extra={"industry": c["industry"],
                                         "controller": c["actual_controller"],
                                         "business": c["main_business"]})

    for t in conn.execute("SELECT * FROM thesis WHERE code=? ORDER BY id", (code,)).fetchall():
        put("thesis", t["thesis_key"], t["statement"], status=t["status"],
            num=t["confidence"], text=t["statement"],
            extra={"category": t["category"], "id": t["id"]})

    chains = conn.execute("SELECT * FROM chain WHERE code=?", (code,)).fetchall()
    for ch in chains:
        put("chain", f"chain:{ch['key']}#0", ch["name"], status=ch["status"],
            num=ch["confidence"], text=ch["premise"],
            extra={"target_metric": ch["target_metric"], "target_value": ch["target_value"],
                   "target_unit": ch["target_unit"], "target_date": ch["target_date"]})
        for nd in conn.execute("SELECT * FROM chain_node WHERE chain_id=? ORDER BY seq",
                               (ch["id"],)).fetchall():
            put("chain_node", f"chain:{ch['key']}#{nd['seq']}", nd["name"],
                status=nd["level"], num=nd["value"], text=nd["formula"],
                extra={"kind": nd["kind"], "unit": nd["unit"], "risk": nd["risk"],
                       "endogenous": bool(nd["endogenous"]), "lag": nd["lag_months"],
                       "source": nd["source"], "chain": ch["key"]})

    for k, r in _latest_metric_rows(conn, code).items():
        put("metric", k, k, status=r["unit"], num=r["value"], text=r["period"],
            extra={"source": r["source"], "level": r["evidence_level"]})

    # 事件只存计数与最新日期，明细按时间区间从 event 表现查
    ev = conn.execute("SELECT COUNT(*) c, MAX(event_date) d FROM event WHERE code=?",
                      (code,)).fetchone()
    if ev and ev["c"]:
        put("event", "__count__", "事件数", num=ev["c"], text=ev["d"])

    conn.commit()
    return n


def _snap_map(conn, report_id):
    d = {}
    for r in conn.execute("SELECT * FROM report_snapshot WHERE report_id=?", (report_id,)).fetchall():
        d[(r["kind"], r["ref_key"])] = r
    return d


def _extra(r):
    try:
        return json.loads(r["extra"]) if r and r["extra"] else {}
    except Exception:
        return {}


def _disp_len(s):
    """终端显示宽度：中文占 2 列。用 len() 对齐含中文的列会错位。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in str(s))


def _pad(s, w, right=False):
    s = str(s)
    gap = max(0, w - _disp_len(s))
    return (" " * gap + s) if right else (s + " " * gap)


def _fmt_num(x):
    if x is None:
        return "-"
    try:
        f = float(x)
    except Exception:
        return str(x)
    if f.is_integer() and abs(f) < 1e9:
        return f"{int(f):,}"
    return f"{f:,.6g}"


def _pct(old, new):
    if old in (None, 0) or new is None:
        return ""
    try:
        return f"{(float(new) - float(old)) / abs(float(old)) * 100:+.1f}%"
    except Exception:
        return ""


def _arrow(rank_a, rank_b):
    if rank_a is None or rank_b is None:
        return ""
    return "↑" if rank_b > rank_a else ("↓" if rank_b < rank_a else "→")


def _span_days(d1, d2):
    try:
        a = datetime.fromisoformat(str(d1)[:19])
        b = datetime.fromisoformat(str(d2)[:19])
        return (b - a).days
    except Exception:
        return None


def cmd_save_report(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    v = (args.verdict or "").strip()
    if v.isascii():
        # 允许 1/2/3/4 与 I/II/III/IV，中文罗马数字不好敲
        v = {"1": "Ⅰ", "2": "Ⅱ", "3": "Ⅲ", "4": "Ⅳ",
             "I": "Ⅰ", "II": "Ⅱ", "III": "Ⅲ", "IV": "Ⅳ"}.get(v.upper(), v)
    prev = conn.execute(
        "SELECT id,version,verdict,conclusion,file_hash,generated_at FROM report "
        "WHERE code=? ORDER BY id DESC LIMIT 1", (args.code,)).fetchone()
    version = ((prev["version"] or 1) + 1) if prev else 1
    fh = _file_hash(args.path) if args.path else None
    dmax = conn.execute("SELECT COALESCE(MAX(id),0) m FROM document").fetchone()["m"]
    emax = conn.execute("SELECT COALESCE(MAX(id),0) m FROM event").fetchone()["m"]
    cur = conn.execute(
        "INSERT INTO report (code,path,verdict,conclusion,generated_at,version,prev_id,"
        "file_hash,changed_why,doc_seen_id,event_seen_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (args.code, args.path, v, args.conclusion, now(), version,
         prev["id"] if prev else None, fh, args.changed_why, dmax, emax))
    rid = cur.lastrowid
    conn.commit()

    print(f"✅ 报告已归档 #{rid}｜第 {version} 版｜结论 {v or '-'} {_VERDICT_DESC.get(v, '')}")
    if args.changed_why:
        print(f"   本次重跑原因：{args.changed_why}")
    if not args.no_snapshot:
        n = capture_snapshot(conn, rid, args.code)
        print(f"   快照已存 {n} 条——此后库内指标被更新、论点被改写，本版记录都不会变")
    if prev:
        if fh and prev["file_hash"] and fh == prev["file_hash"]:
            print("   ⚠️  正文与该司上一版完全一致。若本意是『复查后无变化』，这么记是对的；"
                  "若是重新生成，说明判断没有实质改写")
        print(f"   上一版 #{prev['id']}（{str(prev['generated_at'])[:10]}）"
              f"结论 {prev['verdict'] or '-'}　→ report-diff --code {args.code} 看差异")


def cmd_report_show(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    r = conn.execute("SELECT * FROM report WHERE id=?", (args.id,)).fetchone()
    if not r:
        die(f"报告 #{args.id} 不存在")
    print(f"📄 报告 #{r['id']}｜{r['code']}｜第 {r['version'] or 1} 版｜"
          f"结论 {r['verdict'] or '-'} {_VERDICT_DESC.get(r['verdict'], '')}")
    print(f"   归档 {r['generated_at']}｜原因：{r['changed_why'] or '-'}")
    print(f"   路径 {r['path'] or '-'}")
    if r["conclusion"]:
        print(f"   结论原文：{r['conclusion']}")
    m = _snap_map(conn, args.id)
    if not m:
        print("\n（本版未存快照）")
        return
    print(f"\n① 快照构成（{len(m)} 条）")
    for kind, label in (("company", "公司档案"), ("thesis", "论点"),
                        ("chain", "预期链"), ("chain_node", "链条跳"),
                        ("metric", "指标"), ("event", "事件计数")):
        print(f"   {label:<6}{sum(1 for k in m if k[0] == kind):>4}")

    th = [(k, v) for k, v in m.items() if k[0] == "thesis"]
    if th:
        print("\n② 论点状态")
        print_rows([{"key": k[1], "status": _STATUS_LABEL.get(v["status"], v["status"] or "-"),
                     "conf": v["num"], "statement": (v["label"] or "")[:40]}
                    for k, v in th], ["key", "status", "conf", "statement"], max_width=34)

    nodes = [(k, v) for k, v in m.items() if k[0] == "chain_node"]
    changed = [x for x in nodes if x[1]["num"] is not None]
    if changed:
        print("\n③ 链条关键跳（含数值）")

        def _v(node):
            n = node["num"]
            if n is None:
                return "-"
            if _extra(node).get("kind") == "time" and float(n).is_integer():
                return str(int(n))   # 年份不加千分位
            return _fmt_num(n)

        print_rows([{"seq": k[1].split("#")[-1], "name": (v["label"] or "")[:22],
                     "value": _v(v), "unit": _extra(v).get("unit") or "",
                     "level": v["status"], "risk": _extra(v).get("risk")}
                    for k, v in changed], ["seq", "name", "value", "unit", "level", "risk"],
                   max_width=22)


def _water(conn, rep, kind):
    """取归档时刻的 id 水位。旧记录没有水位时，按归档时间退化估算。

    用 id 而不是时间区间，是因为同一家公司完全可能一天内跑三版报告，
    日期区间会全部重叠，导致『本版新增了什么』永远是 0。
    """
    col = "doc_seen_id" if kind == "doc" else "event_seen_id"
    try:
        v = rep[col]
    except (IndexError, KeyError):
        v = None
    if v is not None:
        return v
    table = "document" if kind == "doc" else "event"
    r = conn.execute(
        f"SELECT COALESCE(MAX(id),0) m FROM {table} WHERE created_at<=?",
        (rep["generated_at"],)).fetchone()
    return r["m"] if r else 0


def cmd_report_diff(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    a = b = None
    if args.from_id and args.to_id:
        a = conn.execute("SELECT * FROM report WHERE id=?", (args.from_id,)).fetchone()
        b = conn.execute("SELECT * FROM report WHERE id=?", (args.to_id,)).fetchone()
        if not a or not b:
            die("指定的报告不存在")
    elif args.code:
        rs = conn.execute("SELECT * FROM report WHERE code=? ORDER BY id DESC LIMIT 2",
                          (args.code,)).fetchall()
        if len(rs) < 2:
            die(f"{args.code} 只归档了 {len(rs)} 版，至少两版才能比对。"
                f"用 --from/--to 指定任意两份")
        b, a = rs[0], rs[1]
    else:
        die("需要 --code，或同时给 --from 与 --to")

    ma, mb = _snap_map(conn, a["id"]), _snap_map(conn, b["id"])
    if not ma or not mb:
        die("其中一版没有快照（可能是旧版归档的），无法做结构化比对。"
            "只做文本比对可直接 diff 两个写作源（report/src/*.md）")

    days = _span_days(a["generated_at"], b["generated_at"])
    print(f"📊 报告 #{a['id']} → #{b['id']}｜{b['code']}")
    print(f"   {str(a['generated_at'])[:10]} → {str(b['generated_at'])[:10]}"
          + (f"（间隔 {days} 天）" if days is not None else ""))
    if b["changed_why"]:
        print(f"   本版重跑原因：{b['changed_why']}")

    # ① 结论
    print("\n① 结论")
    ra, rb = _VERDICT_ORDER.get(a["verdict"]), _VERDICT_ORDER.get(b["verdict"])
    move = ""
    if ra and rb:
        move = "改善 ↑" if rb < ra else ("恶化 ↓" if rb > ra else "未变 →")
    va = f"{a['verdict'] or '-'} {_VERDICT_DESC.get(a['verdict'], '')}"
    vb = f"{b['verdict'] or '-'} {_VERDICT_DESC.get(b['verdict'], '')}"
    print(f"   档位　{va}　→　{vb}　{move}".replace("未变 →", "未变"))
    if a["conclusion"]:
        print(f"   #{a['id']} {a['conclusion'][:100]}")
    if b["conclusion"]:
        print(f"   #{b['id']} {b['conclusion'][:100]}")

    # ② 论点迁移
    ka = {k[1]: v for k, v in ma.items() if k[0] == "thesis"}
    kb = {k[1]: v for k, v in mb.items() if k[0] == "thesis"}
    added = [k for k in kb if k not in ka]
    removed = [k for k in ka if k not in kb]
    moved = []
    for k in ka:
        if k not in kb:
            continue
        sa, sb = ka[k]["status"], kb[k]["status"]
        ca = ka[k]["num"] if ka[k]["num"] is not None else 50
        cb = kb[k]["num"] if kb[k]["num"] is not None else 50
        if sa != sb or abs(cb - ca) >= args.threshold:
            moved.append((k, ka[k], kb[k], ca, cb))
    print(f"\n② 论点迁移（变化 {len(moved)} 条／新增 {len(added)}／删除 {len(removed)}）")
    for k, x, y, ca, cb in moved:
        d = _arrow(_STATUS_RANK.get(x["status"]), _STATUS_RANK.get(y["status"]))
        if d == "" and cb != ca:
            d = "↑" if cb > ca else "↓"
        print(f"   {d} {k:<20}{_STATUS_LABEL.get(x['status'], x['status'] or '-')} {ca:.0f}"
              f" → {_STATUS_LABEL.get(y['status'], y['status'] or '-')} {cb:.0f}"
              f"｜{(y['label'] or '')[:38]}")
    for k in added:
        print(f"   + {k:<20}新增：{_STATUS_LABEL.get(kb[k]['status'], '未验证')} "
              f"{kb[k]['num'] if kb[k]['num'] is not None else 50:.0f}｜{(kb[k]['label'] or '')[:38]}")
    for k in removed:
        print(f"   - {k:<20}本版未再跟踪：{(ka[k]['label'] or '')[:38]}")

    # ③ 链条
    na = {k[1]: v for k, v in ma.items() if k[0] in ("chain_node", "chain")}
    nb = {k[1]: v for k, v in mb.items() if k[0] in ("chain_node", "chain")}
    print("\n③ 预期链")
    printed_chain = False
    for key in nb:
        if not key.startswith("chain:"):
            continue
        if "#0" in key:
            continue
        x, y = na.get(key), nb[key]
        if not x:
            print(f"   + {key} 新增跳")
            printed_chain = True
            continue
        ex, ey = _extra(x), _extra(y)
        dv = ""
        if x["num"] is not None and y["num"] is not None and abs(y["num"] - x["num"]) > 1e-9:
            if ey.get("kind") == "time":
                # 年份/时点不能走千分位，也不该算百分比——要直接说延后几年
                gap = y["num"] - x["num"]
                word = "延后" if gap > 0 else "提前"
                fmt = (lambda z: f"{int(z)}") if float(y["num"]).is_integer() else (lambda z: f"{z:g}")
                dv = f"{fmt(x['num'])} → {fmt(y['num'])}（{word} {abs(gap):g}）"
            else:
                dv = (f"{_fmt_num(x['num'])} → {_fmt_num(y['num'])} "
                      f"{ey.get('unit') or ''} {_pct(x['num'], y['num'])}")
        lv = ""
        if x["status"] != y["status"]:
            lv = f"证据 {x['status'] or '?'}→{y['status'] or '?'}"
        rk = ""
        if ex.get("risk") != ey.get("risk"):
            rk = f"风险 {ex.get('risk') or '?'}→{ey.get('risk') or '?'}"
        endo = " ⚠️内生性" if (ey.get("endogenous") and not ex.get("endogenous")) else ""
        if dv or lv or rk or endo:
            printed_chain = True
            tag = "⏱" if ey.get("kind") == "time" else "·"
            print(f"   {tag} {key.split('#')[-1]:>3} 跳 {(y['label'] or '')[:20]:<22}"
                  f"{'｜'.join(p for p in (dv, lv, rk) if p)}{endo}")
    if not printed_chain:
        print("   链条无变化")

    # ④ 指标
    ga = {k[1]: v for k, v in ma.items() if k[0] == "metric"}
    gb = {k[1]: v for k, v in mb.items() if k[0] == "metric"}
    chg = []
    for k in gb:
        x, y = ga.get(k), gb[k]
        if not x:
            chg.append((k, None, y))
        elif x["num"] is not None and y["num"] is not None and abs(y["num"] - x["num"]) > 1e-9:
            chg.append((k, x, y))
    print(f"\n④ 指标（{len(chg)} 项变化）")
    for k, x, y in chg[:args.limit]:
        if x is None:
            print(f"   + {k:<24}新增 {_fmt_num(y['num'])} {y['status'] or ''}")
        else:
            print(f"   · {k:<24}{_fmt_num(x['num'])} → {_fmt_num(y['num'])} {y['status'] or ''} "
                  f"{_pct(x['num'], y['num'])}　[{x['text']} → {y['text']}]")
    if len(chg) > args.limit:
        print(f"   …另有 {len(chg) - args.limit} 项")

    # ⑤ 事件增量（按 id 水位切分：同一家公司一天内可能跑多版，日期区间会重叠）
    lo = _water(conn, a, "event")
    hi = _water(conn, b, "event")
    evs = conn.execute(
        "SELECT event_date,event_type,title,evidence_level FROM event "
        "WHERE code=? AND id>? AND id<=? ORDER BY event_date",
        (b["code"], lo, hi)).fetchall()
    print(f"\n⑤ 两版之间新增事件 {len(evs)} 条")
    for e in evs[:args.limit]:
        print(f"   {e['event_date']} [{e['evidence_level'] or '?'}] {e['title'][:64]}")

    # ⑥ 归因
    dlo = _water(conn, a, "doc")
    dhi = _water(conn, b, "doc")
    docs = conn.execute(
        "SELECT evidence_level,COUNT(*) c FROM document WHERE code=? AND id>? AND id<=? "
        "GROUP BY evidence_level", (b["code"], dlo, dhi)).fetchall()
    dv = {d["evidence_level"] or "?": d["c"] for d in docs}
    hard = dv.get("A", 0) + dv.get("B", 0)
    verdict_moved = bool(ra and rb and ra != rb)
    time_slip = False
    for key in nb:
        if "#0" in key or not key.startswith("chain:"):
            continue
        x, y = na.get(key), nb.get(key)
        if x and y and _extra(y).get("kind") == "time" and x["num"] is not None \
                and y["num"] is not None and y["num"] > x["num"]:
            time_slip = True
    print("\n⑥ 归因")
    print(f"   证据增量：A/B 级新增 {hard} 条，C 级及以下 {dv.get('C', 0) + dv.get('D', 0)} 条")
    print(f"   指标变化：{len(chg)} 项　事件新增：{len(evs)} 条")
    if verdict_moved and hard:
        print("   → 判断移动有硬证据支撑（A/B 级资料进场）。这是最健康的修正方式")
    elif verdict_moved and not hard:
        print("   → ⚠️ 判断变了但没有新的 A/B 级证据，可能被价格或情绪带走")
    elif not verdict_moved and hard:
        print("   → 证据够了但判断没动：要么原判断稳，要么新证据还没被消化")
    else:
        print("   → 判断稳定，变化仅在数据层")
    if time_slip:
        print("   → ⏱ 时间表被后推，但结论档位没降。这在形式上不是证伪，实质上是预期延期——"
              "要单独记，否则三次延期后会被当成『一直没变』")


def cmd_report_baseline(args):
    """给历史报告补一份基线快照，让它能进入后续比对。

    注意：这是按『当前』库状态回填的，不等于归档当时的状态。所以会在
    changed_why 里打上标记，避免日后误读成当时的真实判断。
    """
    conn = connect(args.db)
    init_db(conn, quiet=True)
    if args.id:
        r = conn.execute("SELECT * FROM report WHERE id=?", (args.id,)).fetchone()
        if not r:
            die(f"报告 #{args.id} 不存在")
    else:
        r = conn.execute(
            "SELECT * FROM report WHERE code=? ORDER BY id DESC LIMIT 1",
            (args.code,)).fetchone()
        if not r:
            die(f"{args.code} 还没有归档过报告，先把报告落盘并用 save-report 归档")
    have = conn.execute("SELECT COUNT(*) c FROM report_snapshot WHERE report_id=?",
                        (r["id"],)).fetchone()["c"]
    if have and not args.force:
        print(f"报告 #{r['id']} 已有 {have} 条快照，无需回填（--force 可覆盖）")
        return
    if have and args.force:
        conn.execute("DELETE FROM report_snapshot WHERE report_id=?", (r["id"],))
    n = capture_snapshot(conn, r["id"], r["code"])
    mark = "[基线快照·按当前库状态回填]"
    why = (r["changed_why"] + " " if r["changed_why"] else "") + mark
    conn.execute("UPDATE report SET changed_why=? WHERE id=?", (why, r["id"]))
    conn.commit()
    print(f"✅ 报告 #{r['id']}（{r['code']} 第 {r['version'] or 1} 版）已回填 {n} 条快照")
    print(f"   ⚠️ 内容取自当前库状态，不代表 {str(r['generated_at'])[:10]} 当时的真实数据")


def cmd_report_trend(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    reps = conn.execute("SELECT * FROM report WHERE code=? ORDER BY id", (args.code,)).fetchall()
    if not reps:
        die(f"{args.code} 还没有归档过报告")
    code_name = args.code
    c = conn.execute("SELECT name FROM company WHERE code=?", (args.code,)).fetchone()
    if c and c["name"]:
        code_name = f"{args.code} {c['name']}"

    print(f"📈 报告演进轨迹｜{code_name}｜共 {len(reps)} 版")
    print()
    for i, r in enumerate(reps):
        d = _span_days(reps[0]["generated_at"], r["generated_at"])
        gap = "起始" if i == 0 else (f"+{d}天" if d is not None else "-")
        why = f"｜{r['changed_why']}" if r["changed_why"] else ""
        print(f"   #{r['id']} 第{r['version'] or 1}版 {str(r['generated_at'])[:10]} "
              f"{_pad(gap, 8)}{r['verdict'] or '-'} {_VERDICT_DESC.get(r['verdict'], '')}{why}")
        if r["conclusion"]:
            print(f"         {r['conclusion'][:96]}")

    if len(reps) < 2:
        print("\n只有一版，暂无趋势。下次复查归档第二版后即可比对。")
        return

    maps = [_snap_map(conn, r["id"]) for r in reps]
    if not all(maps):
        print("\n⚠️ 部分版本没有快照，只能显示已有快照的版本")

    # 档位轨迹
    seq = " → ".join((r["verdict"] or "-") for r in reps)
    ranks = [(_VERDICT_ORDER.get(r["verdict"]), i) for i, r in enumerate(reps)
             if _VERDICT_ORDER.get(r["verdict"])]
    judge = ""
    if len(ranks) >= 2:
        first, last = ranks[0][0], ranks[-1][0]
        judge = "判断整体上移（条件在补齐）" if last < first else (
            "判断整体下移（条件在恶化）" if last > first else "档位未变")
    print(f"\n① 档位轨迹　{seq}　{judge}")

    # 论点矩阵
    keys, seen = [], set()
    for m in maps:
        for k, v in m.items():
            if k[0] == "thesis" and k[1] not in seen:
                seen.add(k[1])
                keys.append(k[1])
    if keys:
        marks = {"verified": "✓", "partially": "⚠", "unverified": "○", "falsified": "✗"}
        print(f"\n② 论点轨迹（✓已验证 ⚠部分 ○未验证 ✗证伪 · 当时未跟踪）")
        head = "".join(_pad("#" + str(r["id"]), 7, right=True) for r in reps)
        print(f"   {_pad('论点', 24)}{head}")
        flips, stable = [], []
        for k in keys:
            cells, prev, nflip = [], None, 0
            for m in maps:
                v = m.get(("thesis", k))
                if not v:
                    cells.append(_pad("·", 7, right=True))
                    continue
                mk = marks.get(v["status"], "?")
                cf = v["num"] if v["num"] is not None else 50
                cells.append(_pad(f"{mk}{cf:>3.0f}", 7, right=True))
                if prev is not None and v["status"] != prev:
                    nflip += 1
                prev = v["status"]
            print(f"   {_pad(k[:22], 24)}{''.join(cells)}")
            if nflip >= 2:
                flips.append(k)
            elif nflip == 0 and len([1 for m in maps if ("thesis", k) in m]) >= 2:
                stable.append(k)
        if flips:
            print(f"   反复横跳：{'、'.join(flips)}——状态来回变，说明这条判断本身还没被真正验证清楚")
        if stable:
            print(f"   始终未变：{'、'.join(stable[:6])}——要么很确定，要么一直没去找反证")

    # 链条数值轨迹
    node_keys, seen = [], set()
    for m in maps:
        for k, v in m.items():
            if k[0] == "chain_node" and k[1] not in seen:
                seen.add(k[1])
                node_keys.append(k[1])
    if node_keys:
        print("\n③ 链条轨迹（只列有变化的跳）")
        shown = 0
        for k in node_keys:
            vals, unit, kind, name = [], "", "", k
            nums = []
            for m in maps:
                v = m.get(("chain_node", k))
                if not v:
                    vals.append("-")
                    nums.append(None)
                    continue
                e = _extra(v)
                unit = e.get("unit") or unit
                kind = e.get("kind") or kind
                name = (v["label"] or name)[:18]
                nums.append(v["num"])
                if v["num"] is None:
                    vals.append("-")
                elif kind == "time" and float(v["num"]).is_integer():
                    # 年份不能加千分位
                    vals.append(str(int(v["num"])))
                else:
                    vals.append(_fmt_num(v["num"]))
            real = [x for x in nums if x is not None]
            if len(real) < 2 or len(set(real)) == 1:
                continue  # 没动过的跳不占篇幅
            shown += 1
            tag = "⏱" if kind == "time" else " "
            tail = "" if kind == "time" else (f" {unit}" if unit else "")
            print(f"   {tag}{k.split('#')[-1]:>3} 跳 {_pad(name, 22)}{' → '.join(vals)}{tail}")
        if not shown:
            print("   链条各跳数值均未变化")

    # 指标轨迹（只列变化的）
    met_keys, seen = [], set()
    for m in maps:
        for k, v in m.items():
            if k[0] == "metric" and k[1] not in seen:
                seen.add(k[1])
                met_keys.append(k[1])
    rows = []
    for k in met_keys:
        vals = [m.get(("metric", k)) for m in maps]
        nums = [v["num"] if v else None for v in vals]
        real = [x for x in nums if x is not None]
        if len(real) >= 2 and len(set(real)) > 1:
            unit = next((v["status"] for v in vals if v and v["status"]), "")
            rows.append((k, nums, unit))
    print(f"\n④ 指标轨迹（{len(rows)} 项在版本间发生过变化）")
    for k, nums, unit in rows[:args.limit]:
        cells = [(_fmt_num(x) if x is not None else "-") for x in nums]
        first = next((x for x in nums if x is not None), None)
        last = next((x for x in reversed(nums) if x is not None), None)
        print(f"   {_pad(k, 26)}{' → '.join(cells)} {unit}　{_pct(first, last)} 累计")
    if len(rows) > args.limit:
        print(f"   …另有 {len(rows) - args.limit} 项")



def cmd_reports(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    sql = ("SELECT id,code,version,verdict,changed_why,conclusion,generated_at "
           "FROM report")
    p = []
    if args.code:
        sql += " WHERE code=?"
        p.append(args.code)
    sql += " ORDER BY id DESC LIMIT ?"
    p.append(args.limit)
    rows = conn.execute(sql, p).fetchall()
    print_rows(rows, ["id", "code", "version", "verdict", "changed_why",
                      "conclusion", "generated_at"], max_width=34)
    codes = [r["code"] for r in rows if r["code"]]
    multi = {c for c in codes if codes.count(c) >= 2}
    if multi:
        print(f"\n多版公司：{'、'.join(sorted(multi))}　→ report-diff / report-trend 可比对")


def cmd_stats(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    print(f"数据库：{args.db}\n")
    for tbl in ("company", "document", "metric", "event", "thesis", "thesis_check",
                "tracking", "chain", "chain_node", "chain_check", "report",
                "report_snapshot"):
        try:
            n = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            print(f"  {tbl:<14} {n:>6}")
        except sqlite3.OperationalError:
            pass
    print("\n按标的统计：")
    rows = conn.execute(
        """SELECT code,
                  (SELECT COUNT(*) FROM document d WHERE d.code=m.code) docs,
                  COUNT(*) metrics
           FROM metric m GROUP BY code ORDER BY metrics DESC LIMIT 20"""
    ).fetchall()
    print_rows(rows, ["code", "docs", "metrics"])


EXPORT_TABLES = (
    "company", "document", "metric", "event", "thesis", "thesis_check",
    "tracking", "chain", "chain_node", "chain_check", "report", "report_snapshot",
)


def cmd_export(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    data = {}
    for tbl in EXPORT_TABLES:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})")}
        if args.code and "code" in cols:
            rows = conn.execute(f"SELECT * FROM {tbl} WHERE code=?", (args.code,))
        elif args.code and tbl == "thesis_check":
            rows = conn.execute(
                "SELECT * FROM thesis_check WHERE thesis_id IN "
                "(SELECT id FROM thesis WHERE code=?)", (args.code,))
        elif args.code and tbl == "chain_check":
            rows = conn.execute(
                "SELECT * FROM chain_check WHERE chain_id IN "
                "(SELECT id FROM chain WHERE code=?)", (args.code,))
        else:
            rows = conn.execute(f"SELECT * FROM {tbl}")
        data[tbl] = [dict(r) for r in rows]
    payload = {"schema_version": 2, "exported_at": now(), "data": data}
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
    print(f"✅ 已导出 {args.out}｜{sum(len(v) for v in data.values())} 条记录")


def cmd_import(args):
    """从 export 生成的 JSON 恢复数据；按主键覆盖，缺列兼容。"""
    conn = connect(args.db)
    init_db(conn, quiet=True)
    with open(args.input, encoding="utf-8") as f:
        payload = json.load(f)
    data = payload.get("data", payload)
    total = 0
    for tbl in EXPORT_TABLES:
        rows = data.get(tbl) or []
        if not rows:
            continue
        db_cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})")}
        for row in rows:
            cols = [c for c in row if c in db_cols]
            if not cols:
                continue
            ph = ",".join("?" for _ in cols)
            conn.execute(
                f"INSERT OR REPLACE INTO {tbl} ({','.join(cols)}) VALUES ({ph})",
                [row[c] for c in cols],
            )
            total += 1
    conn.commit()
    print(f"✅ 已从 {args.input} 恢复 {total} 条记录")


def cmd_doctor(args):
    """环境自检：数据库、写权限、FTS、PDF 提取、配置文件。"""
    import shutil
    from pathlib import Path

    print("🩺 stock-business-prospect 环境自检")
    print(f"   Python：{sys.version.split()[0]}")
    db = Path(args.db)
    print(f"   数据库：{db}")
    try:
        conn = connect(str(db))
        has_fts = init_db(conn, quiet=True)
        n = conn.execute("SELECT COUNT(*) c FROM document").fetchone()["c"]
        print(f"   ✅ 数据库可打开，document {n} 条，FTS5/trigram：{'可用' if has_fts else '不可用'}")
    except SystemExit as e:
        print(f"   ❌ {e}")
        return 1
    cfg = Path(args.config)
    print(f"   {'✅' if cfg.exists() else '⚠️ '} 采集配置：{cfg}"
          f"{'（存在）' if cfg.exists() else '（不存在，只走通用公告线）'}")
    pdftotext = shutil.which("pdftotext")
    print(f"   {'✅' if pdftotext else '⚠️ '} pdftotext：{pdftotext or '未安装，PDF 正文抽取将跳过'}")
    return 0


def cmd_company(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    conn.execute(
        """INSERT INTO company (code,name,exchange,industry,actual_controller,listed_date,
                                main_business,revenue_mix,key_driver,peer_group,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(code) DO UPDATE SET
             name=COALESCE(excluded.name,name), exchange=COALESCE(excluded.exchange,exchange),
             industry=COALESCE(excluded.industry,industry),
             actual_controller=COALESCE(excluded.actual_controller,actual_controller),
             main_business=COALESCE(excluded.main_business,main_business),
             revenue_mix=COALESCE(excluded.revenue_mix,revenue_mix),
             key_driver=COALESCE(excluded.key_driver,key_driver),
             peer_group=COALESCE(excluded.peer_group,peer_group),
             updated_at=excluded.updated_at""",
        (args.code, args.name, args.exchange, args.industry, args.controller,
         args.listed, args.business, args.revenue_mix, args.driver, args.peers, now()),
    )
    conn.commit()
    print(f"✅ 公司档案已保存：{args.code} {args.name or ''}")


def cmd_profile(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    r = conn.execute("SELECT * FROM company WHERE code=?", (args.code,)).fetchone()
    if not r:
        die(f"{args.code} 档案不存在")
    for k in r.keys():
        if r[k]:
            print(f"{k:<18}: {r[k]}")


# ---------------------------------------------------------------- 预期链

_KIND_LABEL = {
    "driver": "驱动", "scale": "规模", "coefficient": "系数", "demand": "需求",
    "supply": "供给", "gap": "缺口", "price": "价格", "company": "公司",
    "profit": "利润", "valuation": "估值", "capex": "投资", "time": "时点",
}


def _get_chain(conn, key):
    return conn.execute("SELECT * FROM chain WHERE key=?", (key,)).fetchone()


def cmd_chain_add(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    conn.execute(
        """INSERT INTO chain (code,key,name,premise,target_metric,target_value,
                              target_unit,target_date,status,confidence,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(code,key) DO UPDATE SET
             name=excluded.name, premise=excluded.premise,
             target_metric=excluded.target_metric, target_value=excluded.target_value,
             target_unit=excluded.target_unit, target_date=excluded.target_date,
             confidence=excluded.confidence, updated_at=excluded.updated_at""",
        (args.code, args.key, args.name, args.premise, args.target, args.target_value,
         args.target_unit, args.target_date, args.status, args.confidence, now(), now()),
    )
    conn.commit()
    print(f"✅ 链已登记：{args.code} / {args.key}｜{args.name or ''}")


def cmd_chain_node(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    ch = _get_chain(conn, args.chain)
    if not ch:
        die(f"未找到链 {args.chain}，先用 chain-add 建立")
    conn.execute(
        """INSERT INTO chain_node (chain_id,seq,name,kind,formula,value,unit,
                                   source,level,lag_months,risk,endogenous,note)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(chain_id,seq) DO UPDATE SET
             name=excluded.name, kind=excluded.kind, formula=excluded.formula,
             value=excluded.value, unit=excluded.unit, source=excluded.source,
             level=excluded.level, lag_months=excluded.lag_months,
             risk=excluded.risk, endogenous=excluded.endogenous, note=excluded.note""",
        (ch["id"], args.seq, args.name, args.kind, args.formula, args.value, args.unit,
         args.source, (args.level or "").upper() or None, args.lag or 0, args.risk,
         1 if args.endogenous else 0, args.note),
    )
    conn.execute("UPDATE chain SET updated_at=? WHERE id=?", (now(), ch["id"]))
    conn.commit()
    v = "-" if args.value is None else f"{args.value:g}"
    print(f"✅ 第 {args.seq} 跳「{args.name}」{v} {args.unit or ''}｜"
          f"{_KIND_LABEL.get(args.kind, args.kind)}｜{args.level or '?'}级｜"
          f"时滞 {args.lag or 0} 月｜风险 {args.risk or '?'}"
          + ("｜⚠️ 内生性" if args.endogenous else ""))


def _print_chain_diagnosis(nodes, ch, checks):
    print("\n🔍 链条诊断")
    kinds = [n["kind"] for n in nodes]
    problems = []
    if nodes:
        if "supply" not in kinds:
            problems.append("缺 供给跳(S4)：只算需求不算供给，无法判断缺口与价格——这是最高频错误")
        if "coefficient" not in kinds:
            problems.append("缺 单耗系数跳(S2)：无法从规模换算出需求量，链条第二跳就断")
        if "valuation" not in kinds:
            problems.append("缺 估值跳(S7)：没有反推市场已定价多少，无法判断是否透支")
        if "company" not in kinds:
            problems.append("缺 公司量价跳(S6)：从行业空间直接跳到『公司受益』，"
                            "中间缺了份额与价值占比的换算——这是第二高频错误")
        if "driver" not in kinds:
            problems.append("缺 驱动跳(D)：叙事来源不明，可信度无从判断")

    if nodes:
        rk = {"高": 0, "中": 1, "低": 2}
        lk = {"D": 0, "C": 1, "B": 2, "A": 3}
        w = sorted(nodes, key=lambda n: (rk.get(n["risk"], 3), lk.get(n["level"], 0)))[0]
        tip = ""
        if w["risk"] == "高" or (w["level"] in ("C", "D") and w["risk"] != "低"):
            tip = "  ← 优先补实证"
        print(f"   ⚠️ 最弱跳：第 {w['seq']} 跳「{w['name']}」"
              f"（{_KIND_LABEL.get(w['kind'], w['kind'])}·{w['level'] or '?'}级·风险{w['risk'] or '?'}）{tip}")

        lag = sum(n["lag_months"] or 0 for n in nodes)
        if lag:
            print(f"   ⏱ 总时滞 {lag} 个月（约 {lag / 12:.1f} 年）——这是叙事到收入确认的『真空期』长度")

        endo = [(n["seq"], n["name"], n["note"]) for n in nodes if n["endogenous"]]
        if endo:
            print("   🔄 内生性冲突（本链最隐蔽的缺陷）：")
            for seq, name, note in endo:
                print(f"      第 {seq} 跳「{name}」的数值由本链自身的供给决定——"
                      f"扩产越成功，这一跳越坏")
                if note:
                    clean = re.sub(r"\s+", " ", note)[:100]
                    print(f"      └ {clean}")

        for p in problems:
            print(f"   ❌ {p}")

    if ch["target_date"]:
        try:
            d = datetime.strptime(ch["target_date"][:10], "%Y-%m-%d").date()
            delta = (d - date.today()).days
            when = f"还有 {delta} 天" if delta >= 0 else f"已过期 {-delta} 天"
            print(f"   📅 兑现日 {ch['target_date']}｜{when}")
        except ValueError:
            print(f"   📅 兑现日 {ch['target_date']}")

    checked = {c["node_seq"] for c in checks if c["node_seq"] is not None}
    print(f"   🧪 验证进度 {len(checked)}/{len(nodes)} 跳已检验"
          + ("｜尚未开始" if not checked else ""))

    if checks:
        print("\n   验证记录：")
        for c in checks[-6:]:
            ev = re.sub(r"\s+", " ", c["evidence"] or "")[:58]
            print(f"   · {c['check_date']} 第{c['node_seq'] or '-'}跳 {c['verdict']}｜{ev}"
                  + (f"｜下次 {c['next_check']}" if c["next_check"] else ""))


def cmd_chain_show(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    q, p = "SELECT * FROM chain WHERE 1=1", []
    if args.code:
        q += " AND code=?"; p.append(args.code)
    if args.key:
        q += " AND key=?"; p.append(args.key)
    chains = conn.execute(q + " ORDER BY code, id", p).fetchall()
    if not chains:
        print("（无链条记录。用 chain-add 建立，chain-node 逐跳填数）")
        return
    for ch in chains:
        nodes = conn.execute("SELECT * FROM chain_node WHERE chain_id=? ORDER BY seq",
                             (ch["id"],)).fetchall()
        checks = conn.execute("SELECT * FROM chain_check WHERE chain_id=? ORDER BY check_date",
                              (ch["id"],)).fetchall()
        print(f"\n{'=' * 78}")
        print(f"🔗 {ch['name'] or ch['key']}   [{ch['code']} / {ch['key']}]")
        print(f"   状态：{ch['status']}｜置信度 {ch['confidence']}%｜{len(nodes)} 跳")
        if ch["premise"]:
            print(f"   原始叙事：{ch['premise']}")
        if ch["target_metric"]:
            tv = "" if ch["target_value"] is None else f" → {ch['target_value']:g}"
            print(f"   兑现目标：{ch['target_metric']}{tv} {ch['target_unit'] or ''}"
                  + (f" @ {ch['target_date']}" if ch["target_date"] else ""))
        if nodes:
            print()
            rows = []
            for n in nodes:
                d = dict(n)
                v = d.get("value")
                d["value"] = "" if v is None else f"{v:g}"
                d["unit"] = d.get("unit") or ""
                rows.append(d)
            print_rows(rows, ["seq", "name", "kind", "value", "unit", "source",
                              "level", "lag_months", "risk"], max_width=24)
        _print_chain_diagnosis(nodes, ch, checks)
    print()


def cmd_chain_list(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    p = [args.code] if args.code else []
    w = " WHERE c.code=?" if args.code else ""
    rows = conn.execute(
        f"""SELECT c.code, c.key, c.name, c.status, c.confidence,
                   (SELECT COUNT(*) FROM chain_node n WHERE n.chain_id=c.id) nodes,
                   (SELECT COUNT(DISTINCT node_seq) FROM chain_check k WHERE k.chain_id=c.id) checked,
                   c.target_metric, c.target_value, c.target_date
            FROM chain c{w} ORDER BY c.code, c.id""", p).fetchall()
    print(f"🔗 链条 {len(rows)} 条")
    print_rows(rows, ["code", "key", "name", "status", "confidence", "nodes",
                      "checked", "target_metric", "target_value", "target_date"], max_width=24)


def cmd_chain_check(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    ch = _get_chain(conn, args.chain)
    if not ch:
        die(f"未找到链 {args.chain}")
    conn.execute(
        """INSERT INTO chain_check (chain_id,node_seq,check_date,verdict,evidence,
                                    level,next_check,created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (ch["id"], args.node, args.date or today(), args.verdict,
         args.evidence, (args.level or "").upper() or None, args.next_check, now()),
    )
    conn.execute("UPDATE chain SET updated_at=? WHERE id=?", (now(), ch["id"]))
    conn.commit()
    icon = {"supports": "✅", "falsifies": "❌", "partial": "⚠️", "pending": "⏳"}.get(args.verdict, "·")
    ev = re.sub(r"\s+", " ", args.evidence or "")[:70]
    print(f"{icon} 第 {args.node or '-'} 跳 {args.verdict}｜{ev}")


def cmd_chain_timeline(args):
    conn = connect(args.db)
    init_db(conn, quiet=True)
    p = [args.code] if args.code else []
    cf = " AND c.code=?" if args.code else ""
    rows = []
    for r in conn.execute(
            "SELECT c.code,c.key,c.name,c.target_date FROM chain c WHERE c.target_date IS NOT NULL" + cf, p):
        rows.append({"日期": r["target_date"], "类型": "兑现日", "标的": r["code"],
                     "链条": r["key"], "说明": f"预期「{r['name'] or r['key']}」兑现"})
    for r in conn.execute(
            "SELECT c.code,c.key,k.next_check,k.node_seq,k.verdict FROM chain_check k "
            "JOIN chain c ON c.id=k.chain_id WHERE k.next_check IS NOT NULL" + cf, p):
        rows.append({"日期": r["next_check"], "类型": "复检", "标的": r["code"],
                     "链条": r["key"],
                     "说明": f"检验第 {r['node_seq'] or '-'} 跳（上次 {r['verdict'] or '-'}）"})
    rows.sort(key=lambda x: x["日期"] or "")
    print(f"📅 预期日历 {len(rows)} 项")
    print_rows(rows, ["日期", "类型", "标的", "链条", "说明"], max_width=34)


def cmd_pending(args):
    """列出待验证的事件与未收敛的论点——下次分析的第一站。"""
    conn = connect(args.db)
    init_db(conn, quiet=True)
    print("① 待验证事件（已发生但未被财报/数据确认）")
    rows = conn.execute(
        """SELECT event_date,event_type,title,verify_due FROM event
           WHERE verified=0 ORDER BY COALESCE(verify_due,event_date) LIMIT 30"""
    ).fetchall()
    print_rows(rows, ["event_date", "event_type", "title", "verify_due"])
    print("\n② 未收敛的论点")
    rows = conn.execute(
        """SELECT id,code,thesis_key,status,confidence,substr(statement,1,44) statement
           FROM thesis WHERE status IN ('unverified','partially') ORDER BY code,id"""
    ).fetchall()
    print_rows(rows, ["id", "code", "thesis_key", "status", "confidence", "statement"])
    print("\n③ 已越界的跟踪指标")
    rows = conn.execute(
        "SELECT code,metric_key,threshold,last_value,last_date FROM tracking WHERE breached=1"
    ).fetchall()
    print_rows(rows, ["code", "metric_key", "threshold", "last_value", "last_date"])
    print("\n④ 到期该复检的预期链")
    rows = conn.execute(
        """SELECT c.code, c.key, c.name, k.next_check, k.node_seq, k.verdict
           FROM chain_check k JOIN chain c ON c.id = k.chain_id
           WHERE k.next_check IS NOT NULL AND k.next_check <= date('now')
           ORDER BY k.next_check LIMIT 20"""
    ).fetchall()
    print_rows(rows, ["code", "key", "name", "next_check", "node_seq", "verdict"])


def cmd_gap(args):
    """空窗体检：距上次跑过了多久、这期间库里多了什么、有没有到期该复检的点。

    不定期跑的公司，真正的风险不是漏数据，是拿很久以前的判断继续往下结论。
    这个命令把三件事摊在一张表上，让人在动手前先决定"这次到底要补什么"，
    而不是把上次的报告重写一遍。
    """
    conn = connect(args.db)
    init_db(conn, quiet=True)

    codes = [r["code"] for r in conn.execute(
        """SELECT code FROM company UNION SELECT code FROM report
           UNION SELECT code FROM document UNION SELECT code FROM metric
           UNION SELECT code FROM thesis UNION SELECT code FROM chain""")]
    codes = sorted({c for c in codes if c})
    if args.code:
        codes = [c for c in codes if c == args.code] or [args.code]

    if not codes:
        print("库是空的。先用 ingest / company 存点东西，再看空窗。")
        return

    lib_updated = conn.execute(
        "SELECT MAX(created_at) FROM document").fetchone()[0]
    print(f"🕳  空窗体检　今天 {today()}　库内最近一次入库 "
          f"{str(lib_updated)[:16] if lib_updated else '（空）'}\n")

    head, detail = [], []
    for code in codes:
        rep = conn.execute(
            "SELECT id,version,verdict,generated_at,changed_why,doc_seen_id "
            "FROM report WHERE code=? ORDER BY id DESC LIMIT 1", (code,)).fetchone()
        nm = conn.execute("SELECT name FROM company WHERE code=?", (code,)).fetchone()
        rep_date = str(rep["generated_at"])[:10] if rep and rep["generated_at"] else None
        gap = _span_days(rep_date, today()) if rep_date else None
        if gap is not None and gap < 0:
            gap = 0

        ndoc = conn.execute(
            "SELECT COUNT(*) FROM document WHERE code=?", (code,)).fetchone()[0]
        if rep is not None and rep["doc_seen_id"]:
            new_doc = conn.execute(
                "SELECT COUNT(*) FROM document WHERE code=? AND id>?",
                (code, rep["doc_seen_id"])).fetchone()[0]
        else:
            # 基线快照 / 首跑：没有水位就无从判断"新增"，退化成显示库内总量（带"全"标记）
            new_doc = None
        last_doc = conn.execute(
            "SELECT MAX(COALESCE(NULLIF(pub_date,''),created_at)) FROM document WHERE code=?",
            (code,)).fetchone()[0]
        periods = [r["period"] for r in conn.execute(
            "SELECT DISTINCT period FROM metric WHERE code=?", (code,))]
        last_metric = max(periods, key=period_sort_key) if periods else None

        head.append({
            "code": code,
            "名称": (nm["name"] if nm and nm["name"] else "-"),
            "上次报告": rep_date or "未跑过",
            "版": rep["version"] if rep is not None and rep["version"] else "-",
            "档": (rep["verdict"] if rep is not None else "") or "-",
            "空窗": f"{gap}天" if gap is not None else "-",
            "新增资料": new_doc if new_doc is not None else f"{ndoc}全",
            "最新资料": str(last_doc)[:10] if last_doc else "-",
            "最新指标期": last_metric or "-",
        })

        # ——该补什么：只列"与上次报告相比确实变了"的东西
        fixes = []
        if rep is not None and rep["doc_seen_id"]:
            for r in conn.execute(
                    "SELECT id,COALESCE(pub_date,created_at) d,evidence_level,title "
                    "FROM document WHERE code=? AND id>? ORDER BY id LIMIT 12",
                    (code, rep["doc_seen_id"])):
                fixes.append(f"新资料 #{r['id']} {str(r['d'])[:10]} "
                             f"[{r['evidence_level'] or '-'}] {str(r['title'])[:44]}")
        elif rep is not None:
            # 没有水位（首跑/基线）：分不清哪条是"之后新增"，只能列最近入库的
            for r in conn.execute(
                    "SELECT id,COALESCE(pub_date,created_at) d,evidence_level,title "
                    "FROM document WHERE code=? ORDER BY id DESC LIMIT 8", (code,)):
                fixes.append(f"近期入库 #{r['id']} {str(r['d'])[:10]} "
                             f"[{r['evidence_level'] or '-'}] {str(r['title'])[:44]}")
        for r in conn.execute(
                """SELECT c.key,k.next_check,k.node_seq,k.verdict FROM chain_check k
                   JOIN chain c ON c.id=k.chain_id
                   WHERE c.code=? AND k.next_check IS NOT NULL
                     AND k.next_check<=date('now')
                   ORDER BY k.next_check""", (code,)):
            fixes.append(f"链条复检到期 {r['key']} 第{r['node_seq'] or '-'}跳 "
                         f"应于 {r['next_check']}（上次 {r['verdict'] or '-'}）")
        for r in conn.execute(
                "SELECT event_date,title,verify_due FROM event WHERE code=? AND verified=0 "
                "AND verify_due IS NOT NULL AND verify_due<=date('now') "
                "ORDER BY verify_due LIMIT 10", (code,)):
            fixes.append(f"事件待验证 应于 {r['verify_due']}"
                         f"（{r['event_date']} {str(r['title'])[:30]}）")
        for r in conn.execute(
                "SELECT metric_key,threshold,last_value,last_date FROM tracking "
                "WHERE code=? AND breached=1", (code,)):
            fixes.append(f"指标越界 {r['metric_key']} 阈值{r['threshold']} "
                         f"现值{r['last_value']}（{r['last_date']}）")
        for r in conn.execute(
                "SELECT thesis_key,status FROM thesis WHERE code=? AND status='unverified'",
                (code,)):
            fixes.append(f"论点从未验证 {r['thesis_key']}")
        detail.append((code, rep, gap, fixes))

    print_rows(head, ["code", "名称", "上次报告", "版", "档", "空窗",
                      "新增资料", "最新资料", "最新指标期"], max_width=22)
    if any(isinstance(h["新增资料"], str) for h in head):
        print("\n（新增资料带「全」= 该版报告没有水位，显示的是库内总量；"
              "下次 save-report 起就有水位了）")

    for code, rep, gap, fixes in detail:
        print(f"\n── {code} ──")
        if rep is None:
            print("  库里还没有这个标的的报告结论。这次是首跑，不用比对，直接走七步。")
            continue
        why = rep["changed_why"] or "（未填 changed_why，趋势归因会失真）"
        print(f"  上次 #{rep['id']} 第{rep['version'] or 1}版　{str(rep['generated_at'])[:10]}"
              f"　档位 {rep['verdict'] or '-'}　重跑原因：{why}")
        if gap is not None and gap > 180 and not fixes:
            print(f"  ⚠️  已空窗 {gap} 天且期间零新增：这次的结论大概是「不变」。"
                  f"若真要重跑，先换问题或换口径，否则只是重抄一遍。")
        if not fixes:
            print("  空窗干净：没有新资料、没有到期复检点、没有越界指标。"
                  "重跑只会得到同一结论——除非你换了要判断的那个预期。")
        else:
            print(f"  该补 {len(fixes)} 项：")
            for f in fixes:
                print(f"    · {f}")


# ---------------------------------------------------------------- parser

def build_parser():
    p = argparse.ArgumentParser(description="股票商业前景分析 · 本地资料库")
    p.add_argument("--db", default=DEFAULT_DB, help=f"数据库路径（默认 {DEFAULT_DB}）")
    p.add_argument("--config", default=os.path.join(SKILL_DIR, "data", "sources.toml"),
                   help="采集配置文件，供 doctor 检查")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="初始化数据库").set_defaults(func=cmd_init)

    c = sub.add_parser("company", help="写入/更新公司档案")
    c.add_argument("--code", required=True)
    c.add_argument("--name")
    c.add_argument("--exchange")
    c.add_argument("--industry")
    c.add_argument("--controller")
    c.add_argument("--listed")
    c.add_argument("--business")
    c.add_argument("--revenue-mix", dest="revenue_mix", help="JSON 字符串")
    c.add_argument("--driver", help="单一最大利润驱动变量")
    c.add_argument("--peers")
    c.set_defaults(func=cmd_company)

    c = sub.add_parser("profile", help="查看公司档案")
    c.add_argument("--code", required=True)
    c.set_defaults(func=cmd_profile)

    c = sub.add_parser("add-doc", help="导入资料（docx/md/txt/pdf 或直接文本）")
    c.add_argument("--code")
    c.add_argument("--type", default="note")
    c.add_argument("--title", required=True)
    c.add_argument("--source")
    c.add_argument("--url")
    c.add_argument("--date")
    c.add_argument("--path")
    c.add_argument("--text", help="直接传入正文")
    c.add_argument("--summary")
    c.add_argument("--level", choices=["A", "B", "C", "D", "E"])
    c.set_defaults(func=cmd_add_doc)

    c = sub.add_parser("search", help="全文检索资料")
    c.add_argument("query")
    c.add_argument("--code")
    c.add_argument("--limit", type=int, default=15)
    c.add_argument("--debug", action="store_true")
    c.set_defaults(func=cmd_search)

    c = sub.add_parser("put-metric", help="写入时间序列指标")
    c.add_argument("--code", required=True)
    c.add_argument("--key", required=True)
    c.add_argument("--period", required=True)
    c.add_argument("--value", type=float, required=True)
    c.add_argument("--unit")
    c.add_argument("--source")
    c.add_argument("--level", choices=["A", "B", "C", "D", "E"])
    c.add_argument("--note")
    c.set_defaults(func=cmd_put_metric)

    c = sub.add_parser("series", help="查看某指标的时间序列")
    c.add_argument("--code", required=True)
    c.add_argument("--key", required=True)
    c.add_argument("--limit", type=int, default=40)
    c.set_defaults(func=cmd_series)

    c = sub.add_parser("metrics", help="列出某标的所有指标")
    c.add_argument("--code", required=True)
    c.set_defaults(func=cmd_metrics)

    c = sub.add_parser("add-event", help="记录事件/叙事")
    c.add_argument("--code")
    c.add_argument("--date", required=True)
    c.add_argument("--type", default="narrative")
    c.add_argument("--title", required=True)
    c.add_argument("--detail")
    c.add_argument("--impact", choices=["positive", "neutral", "negative"])
    c.add_argument("--verified", action="store_true")
    c.add_argument("--verify-due", dest="verify_due")
    c.add_argument("--source")
    c.add_argument("--level", choices=["A", "B", "C", "D", "E"])
    c.set_defaults(func=cmd_add_event)

    c = sub.add_parser("events", help="查询事件")
    c.add_argument("--code", required=True)
    c.add_argument("--type")
    c.add_argument("--pending", action="store_true")
    c.add_argument("--limit", type=int, default=30)
    c.set_defaults(func=cmd_events)

    c = sub.add_parser("add-thesis", help="登记核心论点/假设")
    c.add_argument("--code", required=True)
    c.add_argument("--key", required=True)
    c.add_argument("--statement", required=True)
    c.add_argument("--category", default="model")
    c.add_argument("--status")
    c.add_argument("--confidence", type=int, default=50)
    c.set_defaults(func=cmd_add_thesis)

    c = sub.add_parser("check-thesis", help="记录论点的验证结果")
    c.add_argument("--id", type=int, required=True)
    c.add_argument("--result", required=True,
                   choices=["supports", "weakens", "falsifies", "inconclusive"])
    c.add_argument("--evidence")
    c.add_argument("--date")
    c.add_argument("--status", choices=["unverified", "partially", "verified", "falsified"])
    c.add_argument("--confidence", type=int)
    c.add_argument("--level", choices=["A", "B", "C", "D", "E"])
    c.set_defaults(func=cmd_check_thesis)

    c = sub.add_parser("theses", help="列出论点")
    c.add_argument("--code", required=True)
    c.set_defaults(func=cmd_theses)

    c = sub.add_parser("thesis-detail", help="查看论点及验证记录")
    c.add_argument("--id", type=int, required=True)
    c.set_defaults(func=cmd_thesis_detail)

    c = sub.add_parser("track", help="登记跟踪指标与阈值")
    c.add_argument("--code", required=True)
    c.add_argument("--key", required=True)
    c.add_argument("--why")
    c.add_argument("--source")
    c.add_argument("--freq")
    c.add_argument("--threshold")
    c.set_defaults(func=cmd_track)

    c = sub.add_parser("tracking", help="查看跟踪项")
    c.add_argument("--code", required=True)
    c.set_defaults(func=cmd_tracking)

    c = sub.add_parser("breach", help="标记/解除跟踪项越界")
    c.add_argument("--code", required=True)
    c.add_argument("--key", required=True)
    c.add_argument("--on", action="store_true", default=True)
    c.add_argument("--off", dest="on", action="store_false")
    c.set_defaults(func=cmd_breach)

    c = sub.add_parser("save-report", help="归档报告结论（四档逻辑状态，不评分）")
    c.add_argument("--code")
    c.add_argument("--path")
    c.add_argument("--verdict", choices=["Ⅰ", "Ⅱ", "Ⅲ", "Ⅳ", "1", "2", "3", "4",
                            "I", "II", "III", "IV"],
                   help="Ⅰ已发生 / Ⅱ条件基本齐备 / Ⅲ条件不齐 / Ⅳ逻辑不可能")
    c.add_argument("--conclusion")
    c.add_argument("--changed-why", help="本次重跑的原因，如『2026年报披露』『价格跌破900』"
                                         "——趋势归因的唯一凭据，别省")
    c.add_argument("--no-snapshot", action="store_true",
                   help="不存快照（默认存，存了才能做报告间结构化比对）")
    c.set_defaults(func=cmd_save_report)

    c = sub.add_parser("reports", help="历史报告结论（同一公司的多版会串成序列）")
    c.add_argument("--code")
    c.add_argument("--limit", type=int, default=20)
    c.set_defaults(func=cmd_reports)

    c = sub.add_parser("report-show", help="看某一版报告的快照（当时的世界状态）")
    c.add_argument("--id", type=int, required=True)
    c.set_defaults(func=cmd_report_show)

    c = sub.add_parser("report-diff", help="任意两版报告的结构化差异（默认最近两版）")
    c.add_argument("--code")
    c.add_argument("--from", dest="from_id", type=int)
    c.add_argument("--to", dest="to_id", type=int)
    c.add_argument("--threshold", type=float, default=5,
                   help="论点置信度变化阈值，小于该值不算变化（默认 5）")
    c.add_argument("--limit", type=int, default=20)
    c.set_defaults(func=cmd_report_diff)

    c = sub.add_parser("report-trend", help="多版报告的演进轨迹：判断是怎么一步步移动的")
    c.add_argument("--code", required=True)
    c.add_argument("--limit", type=int, default=20)
    c.set_defaults(func=cmd_report_trend)

    c = sub.add_parser("report-baseline", help="给历史报告补基线快照，使其能进入后续比对")
    c.add_argument("--code", required=True)
    c.add_argument("--id", type=int, help="指定某一版；不填则取该司最后一版")
    c.add_argument("--force", action="store_true", help="已有快照时覆盖重存")
    c.set_defaults(func=cmd_report_baseline)

    c = sub.add_parser("ingest", help="一键入库：URL/文件/截图文字，自动整理")
    c.add_argument("--code")
    c.add_argument("--url")
    c.add_argument("--path")
    c.add_argument("--text")
    c.add_argument("--origin", help="原文出处（如截图路径），配合 --text 使用")
    c.add_argument("--title")
    c.add_argument("--type", default="auto",
                   help="auto/annual_report/quarterly/announcement/research/note/news/snapshot/policy")
    c.add_argument("--source")
    c.add_argument("--date")
    c.add_argument("--level", help="A/B/C/D，默认按类型自动判定")
    c.add_argument("--tags", help="逗号分隔，不填自动提取")
    c.add_argument("--channel", help="载体渠道：公众号/网站/研报/公告/财报/监管/行业数据/社区/截图/笔记，不填自动判定")
    c.add_argument("--summary")
    c.add_argument("--no-fetch", action="store_true", dest="no_fetch",
                   help="url 只作溯源记录，不抓网页（本地已有正文时用，如已下载的公告 PDF）")
    c.add_argument("--insecure", action="store_true",
                   help="抓网页时关闭 TLS 证书校验（仅排障用）")
    c.set_defaults(func=cmd_ingest)

    c = sub.add_parser("ingest-dir", help="批量导入目录（支持 docx/doc/pdf/pptx/ppt/xlsx/xls/md/txt/csv/html）")
    c.add_argument("--dir", required=True)
    c.add_argument("--code")
    c.add_argument("--type", default="auto")
    c.add_argument("--level")
    c.add_argument("--recursive", action="store_true", help="递归子目录")
    c.set_defaults(func=cmd_ingest_dir)

    c = sub.add_parser("docs", help="列出已入库资料")
    c.add_argument("--code")
    c.add_argument("--type")
    c.add_argument("--channel", help="按载体渠道过滤：公众号/网站/研报/截图…")
    c.add_argument("--tag")
    c.add_argument("--since")
    c.add_argument("--limit", type=int, default=20)
    c.set_defaults(func=cmd_docs)

    c = sub.add_parser("browse", help="按渠道看资料分布：公众号/网站/截图各有多少、最近存了什么")
    c.add_argument("--code")
    c.add_argument("--recent", type=int, default=3, help="每个渠道列几条最近资料")
    c.set_defaults(func=cmd_browse)

    c = sub.add_parser("pack", help="生成素材包：资料+指标+事件+论点+链条，直接用于写报告")
    c.add_argument("--code", required=True)
    c.add_argument("--channel")
    c.add_argument("--tag")
    c.add_argument("--since")
    c.add_argument("--limit", type=int, default=60)
    c.add_argument("--events", type=int, default=20)
    c.add_argument("--out", help="写入文件；不填则打印")
    c.set_defaults(func=cmd_pack)

    c = sub.add_parser("reclassify", help="按最新规则重算资料渠道归类与摘要")
    c.add_argument("--verbose", action="store_true")
    c.add_argument("--summary", action="store_true", help="同时重算摘要（挑数字密度最高的句子）")
    c.set_defaults(func=cmd_reclassify)

    c = sub.add_parser("doc", help="查看单条资料全文")
    c.add_argument("--id", type=int, required=True)
    c.set_defaults(func=cmd_doc)

    c = sub.add_parser("tags", help="标签分布：资料攒了哪些主题")
    c.add_argument("--code")
    c.add_argument("--limit", type=int, default=30)
    c.set_defaults(func=cmd_tags)

    c = sub.add_parser("chain-add", help="登记一条预期链")
    c.add_argument("--code", required=True)
    c.add_argument("--key", required=True)
    c.add_argument("--name")
    c.add_argument("--premise", help="原始叙事原话")
    c.add_argument("--target", help="最终要验证的指标")
    c.add_argument("--target-value", type=float)
    c.add_argument("--target-unit")
    c.add_argument("--target-date")
    c.add_argument("--status", default="观察中")
    c.add_argument("--confidence", type=int, default=50)
    c.set_defaults(func=cmd_chain_add)

    c = sub.add_parser("chain-node", help="写入链条的一跳")
    c.add_argument("--chain", required=True, help="链条 key")
    c.add_argument("--seq", type=int, required=True)
    c.add_argument("--name", required=True)
    c.add_argument("--kind", required=True,
                   help="driver/scale/coefficient/demand/supply/gap/price/company/profit/valuation/capex/time")
    c.add_argument("--formula")
    c.add_argument("--value", type=float)
    c.add_argument("--unit")
    c.add_argument("--source")
    c.add_argument("--level")
    c.add_argument("--lag", type=int, default=0, help="相对上一跳的时滞（月）")
    c.add_argument("--risk", choices=["高", "中", "低"])
    c.add_argument("--endogenous", action="store_true",
                   help="标记本跳会被本链自身供给反噬（如扩产压低售价）")
    c.add_argument("--note")
    c.set_defaults(func=cmd_chain_node)

    c = sub.add_parser("chain-show", help="查看链条 + 自动诊断（缺跳/最弱跳/时滞）")
    c.add_argument("--code")
    c.add_argument("--key")
    c.set_defaults(func=cmd_chain_show)

    c = sub.add_parser("chain-list", help="链条汇总")
    c.add_argument("--code")
    c.set_defaults(func=cmd_chain_list)

    c = sub.add_parser("chain-check", help="记录链条某一跳的验证结果")
    c.add_argument("--chain", required=True)
    c.add_argument("--node", type=int)
    c.add_argument("--verdict", required=True,
                   choices=["supports", "falsifies", "partial", "pending"])
    c.add_argument("--evidence")
    c.add_argument("--level")
    c.add_argument("--date")
    c.add_argument("--next-check")
    c.set_defaults(func=cmd_chain_check)

    c = sub.add_parser("chain-timeline", help="预期日历：兑现日与复检时点")
    c.add_argument("--code")
    c.set_defaults(func=cmd_chain_timeline)

    c = sub.add_parser("pending", help="待办清单：待验证事件/未收敛论点/越界指标")
    c.set_defaults(func=cmd_pending)

    c = sub.add_parser("gap", help="空窗体检：距上次跑多久、期间新增了什么、该补什么")
    c.add_argument("--code", help="只看一个标的")
    c.set_defaults(func=cmd_gap)

    c = sub.add_parser("stats", help="库内统计")
    c.set_defaults(func=cmd_stats)

    c = sub.add_parser("export", help="导出全部数据为 JSON（备份/交接）")
    c.add_argument("--code")
    c.add_argument("--out", required=True)
    c.set_defaults(func=cmd_export)

    c = sub.add_parser("import", help="从 export 生成的 JSON 恢复数据")
    c.add_argument("--in", dest="input", required=True, help="导出文件路径")
    c.set_defaults(func=cmd_import)

    c = sub.add_parser("doctor", help="环境自检：数据库写权限、FTS、pdftotext、配置")
    c.set_defaults(func=cmd_doctor)

    return p


def main():
    args = build_parser().parse_args()
    rc = args.func(args)
    if isinstance(rc, int):
        raise SystemExit(rc)


if __name__ == "__main__":
    main()
