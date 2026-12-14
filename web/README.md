# 报告库（Flask 网页面板）

股票商业前景报告的**唯一展示与归档入口**。报告正文（Markdown）存在
`web/data/reports.db`，页面每次请求现场渲染；不再生成单份 `.html` / `.md` 文件。

## 启动

```bash
pip install -r web/requirements.txt      # 只依赖 Flask；其余逻辑仍用标准库
python3 web/app.py                       # → http://127.0.0.1:5050/
python3 web/app.py --port 5050 --debug
```

从任意目录运行都可以（路径按 `web/` 自身位置解析）。报告库与结构化资料库的位置可覆盖：

```bash
python3 web/app.py --db /path/reports.db --prospect-db /path/prospect.db --no-archive
# 或环境变量：STOCK_PROSPECT_WEB_DB / STOCK_PROSPECT_DB
```

## 页面

| 路径 | 作用 |
|---|---|
| `/` | 报告库：按结论档位筛选、全文搜索、最近更新 |
| `/report/<id>` | 阅读：封面 / 结论卡 / 目录 / 表格药丸，浏览器打印即 PDF |
| `/report/<id>/raw` | Markdown 写作源，可一键复制 |
| `/report/<id>/versions` | 版本历史：入库时间、结论、改动原因、自检结果 |
| `/report/<id>/diff?a=..&b=..` | 两版正文逐行 diff + 元信息变化 |
| `/new` · `/report/<id>/edit` | 编辑器：实时预览 + 保存前自检；`Ctrl/⌘ + S` 保存 |

阅读页的样式来自 `scripts/report_html.py`（`/assets/report.css` 与 `/assets/report.js`），
与离线单文件渲染是同一套代码——写对了 Markdown 约定，网页面板自动排版。

## 写一份新报告

1. 首页点「＋ 新建报告」。
2. 正文按 `assets/report_template.md` 写（H1 带代码、引用块写报告日期、正文有一段
   `**结论**：Ⅲ 条件不齐　**瓶颈条件**：…`）。
3. 填「本次改动原因」——同一标的每次保存都追加一版，原因是多版趋势归因的唯一凭据。
4. 看右侧预览和自检：有 `error` 先改，别把缺口糊过去。
5. 保存后即进入报告库；归档会自动写一版结构化快照到 `data/prospect.db`（可关）。

也可以从命令行入库（适合 Agent 自动跑）：

```bash
python3 web/manage.py add --md /tmp/report.md --changed-why "2026 年报后重判"
cat /tmp/report.md | python3 web/manage.py add --changed-why "首版"
python3 web/manage.py list
python3 web/manage.py lint --code 600328          # 对库内最新版跑 report_lint 规则
python3 web/manage.py delete --code 600328 --yes
```

`import-md` 用于迁移旧的 `report/src/*.md`，按股票代码幂等：

```bash
python3 web/manage.py import-md report/src
```

## 数据与备份

```
web/data/reports.db          # 报告库：report（一份报告）+ report_version（每一版正文）
data/prospect.db             # 既有资料库；保存时登记 report 行与结构化快照
```

- 正文、元信息、自检结果、改动原因都在 `report_version` 里，旧版本只读保留。
- 备份整个 `web/data/reports.db` 即可；迁移机器时连同 `data/prospect.db` 一起带走。
- `--no-archive`（或页面启动参数）可关掉向 `data/prospect.db` 的快照写入，
  但那样 `prospect_db.py report-diff / report-trend` 就看不到新版本。

## 结构

```
web/
├── app.py              # Flask 应用与路由
├── store.py            # 报告库读写、元信息解析、自检、可选结构化归档
├── manage.py           # 命令行：init / add / import-md / list / lint / delete / serve
├── templates/          # base / index / report / editor / raw / versions / diff / 404
├── static/             # app.css（面板）、app.js、editor.js
├── requirements.txt
└── data/reports.db     # 本地数据（不入版本库）
```

## 测试

```bash
python3 -m unittest tests.test_web -v
python3 -m unittest discover -s tests -v     # 全量（含渲染器、数据库、采集解析）
```
