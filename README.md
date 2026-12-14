# stock_business_prospect_skill

一个用来回答**「这家公司将来会不会真的走到那一步」**的技能。不做评分评级，只做三件事：把资料搜集齐、标出证据有多硬、检验「预期 → 必要条件 → 是否齐备」这条链断在哪一环。

配套本地 SQLite 资料库与 Flask 报告库：核心逻辑纯标准库，只有网页面板需要 Flask。所有结论都能追到原文。

## 它解决什么问题

市场总会给出一个预期：*"它将来会做到 X"*。多数研究的失败不在结论错，而在**把愿望当条件**——链条中间某一跳从来没被验证过，报告里却写得像已经发生。

这个技能的产出物是一张**必要条件清单 + 反证清单**，以及一条能看出来的链：

```
行业需求起量 → 供给无法快速释放 → 公司有量价齐升的份额 → 成本/价格能兑现 → 估值尚未定价 → 市场最终认账
```

每一跳都要有证据、有等级、有日期。缺哪一跳，就明说缺哪一跳。

## 目录结构

```
SKILL.md                    技能主线（四问穿透 + 预期—验证—定价）
scripts/
  prospect_db.py            资料库：入库/检索/链条诊断/报告多版比对（约 3000 行，零依赖）
  net_fetch.py              统一联网层：按 host 节流 / 瞬态重试 / source_health 落库
  collect.py                按需采集：公告、定期报告、调研纪要、问询函、财务三表、一致预期、行情价格
  discover.py               多渠道发现：公告全文检索、搜索引擎、公众号、RSS
  report_html.py            报告渲染器：Markdown → 语义排版（面板与离线导出共用）
  report_lint.py            报告自检：结论/瓶颈/反证数/引用可追溯/裸数字/条件一致性/失效前提
  routing_check.py          技能路由测试：该触发/不该触发/边界用例，守住 description 声明的排除项
web/
  app.py                    Flask 报告库：首页/阅读/版本/diff/新建编辑（实时预览+自检）
  store.py                  报告库读写：正文、版本、元信息、自检、可选结构化归档
  manage.py                 命令行：add / import-md / list / lint / delete / serve
  templates/ static/        页面模板与面板样式
  data/reports.db           报告库（不入库，正文与每版都在这里）
data/
  sources.toml              采集配置（公司段全部可选，只给代码也能跑）
  prospect.db               本地资料库（不入库，自己攒）
references/
  01-industry-cycle.md      行业周期位置
  02-moat-valuechain.md     护城河与价值链
  03-business-model-finance.md  商业模式与财务穿透
  04-valuation-risk.md      估值与风险
  05-data-sources.md        资料渠道清单
  06-evidence-standards.md  A–E 五级证据标准与六种假可靠陷阱
  07-expectation-verification.md  预期验证方法
  08-database.md            数据库用法
  09-expectation-chain.md   预期链七跳与七项审查
  10-chain-research-playbook.md  链条研究手册
  11-certainty-conditions.md  必然性四层与Ⅰ/Ⅱ/Ⅲ/Ⅳ 档位
  12-report-versions.md     多版报告的趋势研判
  13-base-rates.md          基率与参照类：外部视角与失败者基率
  glossary.md               术语口径表：每个词只准一个意思（写报告/改代码前扫一眼）
assets/report_template.md   报告模板（只管章节骨架，样式在渲染器里）
docs/
  roadmap-2026-12.md        功能研究：从「写作纪律」到「可执行流程」
  rejected.md               想法台账：想过但不做/缓做/降级的事与理由
```

## 快速开始

```bash
cd scripts

# 1. 建库 + 建档
python3 prospect_db.py init
python3 prospect_db.py company --code 600328 --name 中盐化工

# 2. 按需采集（公告全文 / 定期报告 PDF / 调研纪要 / 问询函 / 期货价格）
python3 collect.py --code 600328 --dry-run     # 先看会拉什么
python3 collect.py --code 600328
# 两条 A 级免费线（巨潮，无需 token）：调研纪要 / 问询函及回复
python3 collect.py --code 600328 --only research --since 2026-01-01
python3 collect.py --code 600328 --only inquiry  --since 2025-01-01

# 3. 多渠道补料（先体检哪个渠道今天通）
python3 discover.py --engine-check
python3 discover.py --code 600328 --engine so,cninfo_ft

# 4. 随手存：链接 / 文件 / 截图文字
python3 prospect_db.py ingest --code 600328 --url "https://mp.weixin.qq.com/s/xxx"
python3 prospect_db.py ingest --code 600328 --path ~/Downloads/某研报.pdf --type research

# 5. 看存量、看缺什么
python3 prospect_db.py index                   # 全库总览：档位/空窗/未满足/越界/到期复检
python3 prospect_db.py index --json            # 给 agent 的稳定 JSON
python3 prospect_db.py pending --json          # 待办清单的稳定 JSON
python3 prospect_db.py browse --code 600328    # 渠道分布 + 证据等级分布
python3 prospect_db.py signal-scan --code 600328  # 存量读不完时：5 组景气关键词扫描，出待读清单（C 级线索）
python3 prospect_db.py pack --code 600328      # 抽成素材包，写报告前先读这个
python3 prospect_db.py gap --code 600328       # 空窗体检：上次跑到今天，该补什么

# 5b. 财务体检（东财 F10 年报三表，免费；自动抽取为 B 级）
python3 collect.py --code 600328 --only finance --fin-years 6
python3 prospect_db.py check-fin --code 600328 --years 5

# 5b2. 一致预期（C 级，只用于反推）
python3 collect.py --code 600328 --only consensus --consensus-years 4

# 采集排障：看每个源最近成功/失败、连续失败、平均延迟
python3 prospect_db.py source-health

# 5c. 交叉验证：多源指标偏差 / 疑似重复资料 / 报告引用
python3 prospect_db.py verify --code 600328

# 5d. 基率：同类事情成了几次（找不到就写「未取得失败者基率」）
python3 prospect_db.py base-rate-add --scope 纯碱扩产 \
  --statement "同类纯碱扩产项目 3 年内达产的比例" \
  --sample-n 24 --rate 41.7 --period 2010-2025 --source "协会" --level B --code 600328
python3 prospect_db.py base-rate-list --code 600328

# 5e. 隐含预期反推：市值要求多少净利/销量/行业占比
python3 prospect_db.py implied --code 600328 \
  --unit-profit 0.35 --consumption 1.2 --industry-demand 300

# 5f. 三档情景（只做区间，概率合计 100%，标「未校准主观概率」）
python3 prospect_db.py scenario-add --code 600328 --kind 悲观 \
  --trigger "纯碱价格跌破成本线，收入连续两季负增长" --profit 1.0 --pe 10 --prob 30
python3 prospect_db.py scenario-add --code 600328 --kind 中性 \
  --trigger "价格企稳，收入个位数增长" --profit 2.5 --pe 18 --prob 50
python3 prospect_db.py scenario-add --code 600328 --kind 乐观 \
  --trigger "下游需求超预期，毛利率修复" --profit 4.0 --pe 28 --prob 20
python3 prospect_db.py scenario-list --code 600328

# 5g. 价格位置观察（四因子，仅状态）+ 机构目标价 / 现金扣除与现金底线
python3 scripts/top_watch.py --code 600328
python3 scripts/top_watch.py --code 600328 --kline-source tencent   # 东财被 WAF 时更稳
python3 scripts/top_watch.py --code 600328 --md /tmp/top.md   # 报告片段（含两条结论草稿）
python3 scripts/top_watch.py --code 600328 --history          # 多版轨迹
python3 scripts/top_watch.py --code 600328 --diff             # 最近两版差异

# 5h. 产业资本：增持/减持/回购/定增/质押，三个钱包分开记
python3 scripts/collect.py --code 600328 --only capital --since 2025-01-01
python3 prospect_db.py capital-add --code 600328 --actor "某产业集团" --wallet industrial \
  --actor-type 产业集团 --action 定增认购 --direction in --amount 5 --pct-float 3 \
  --price 8.2 --price-kind 发行价 --status 完成 --start 2026-06-01 --level A
python3 prospect_db.py capital-list --code 600328 --since 2025-01-01
python3 prospect_db.py capital-summary --code 600328     # 净流向/实施率/价格锚/解禁/背离/缺口
python3 prospect_db.py capital-industry --code 600328    # 用 peer_group，不扫全市场

# 6. 链条诊断
python3 prospect_db.py chain-show --code 600328   # 缺哪跳、最弱跳、总时滞、内生性冲突

# 7. 必要条件与反证：报告里最核心的两张表，必须进库才能跨版本追问
python3 prospect_db.py cond-add --code 600328 --exp natron_transform --seq 1 \
  --statement "2028 年前天然碱产能达产 500 万吨" --category 供给 \
  --status 未满足 --evidence 421,425 --due 2028-04-30
python3 prospect_db.py cond-set --id 1 --status 部分满足 --evidence 439 --note "一期投产"
python3 prospect_db.py cond-gap --code 600328      # 只列挡路的条件
python3 prospect_db.py falsifier-add --code 600328 --exp natron_transform \
  --statement "2027Q2 纯碱价格跌破 1100 元/吨" --metric-key soda_ash_futures \
  --op 跌破 --threshold 1100 --unit 元/吨 --due 2027-04-30

# 8. 写报告：入库（网页里写，或从 stdin 入库）→ 自检 → 面板查看
#    不再生成 html/md 文件，正文与每版都在 web/data/reports.db
cat /tmp/600328.md | python3 web/manage.py add --code 600328 --verdict Ⅲ \
  --changed-why "半年报低于预期"
python3 web/manage.py lint --code 600328     # 与入库时同一套 report_lint 规则
python3 web/app.py                           # → http://127.0.0.1:5050/（阅读/版本/diff/打印）

# 9. 多版比对（入库时自动登记并快照论点、条件、链条、指标）
python3 prospect_db.py report-diff --code 600328   # 条件/论点/链条/指标逐项比，并做归因
python3 prospect_db.py report-trend --code 600328  # 多版轨迹：档位是否反复横跳、条件是否一直没补

# 10. 环境自检 / 备份恢复
python3 prospect_db.py doctor
python3 prospect_db.py export --code 600328 --out /tmp/600328.json
python3 prospect_db.py import --in /tmp/600328.json
```

> 所有命令均可把 `python3 prospect_db.py` 换成 `python3 scripts/prospect_db.py`，前提是当前目录为技能根目录。若从其他目录运行，请先 `cd <技能目录>` 或使用绝对路径。`report_html.py` / `report_lint.py` 是独立脚本；报告入库、自检、展示统一走 `web/`（先 `pip install -r web/requirements.txt`）。
>
> 新增的 `cond-*` / `falsifier-*` 是「必要条件」与「反证」的台账：**只有进库，`report-diff` 才能回答"上次缺的那条补上了吗"**；只写在报告里的条件，下一版就会丢。`report_lint.py` 会在归档前检查结论段、瓶颈条件、反证条数、引用是否可追溯、裸数字，以及报告条件与库是否一致。
>
> `top_watch.py` 把四因子位置观察写入 `top_watch` 表（`UNIQUE(code, as_of)`），可多版 `--diff`。它只回答「现在处于什么位置、有几项警示」，**不回答该不该买/卖**；机构目标价与现金底线只作对照，不合成目标价。方法与边界见 `references/14-top-zone.md`。

## 报告库（Flask 面板）

报告不再落成单份 html/md 文件，而是统一进本地 **Flask 报告库**：

```bash
pip install -r web/requirements.txt
python3 web/app.py        # → http://127.0.0.1:5050/
```

- **首页**：按结论档位筛选、全文搜索、最近更新；每张卡片直接给出结论、瓶颈与版本。
- **阅读页**：深色封面（公司名 + 代码 + 报告日期/数据截止/判断目的），结论卡贴在封面下沿，**结论与瓶颈条件永远在第一屏**；表格里 A/B/C/D/E、已满足/未满足、Ⅰ/Ⅱ/Ⅲ/Ⅳ 自动上色成药丸；目录随滚动高亮；`【缺口】` 自动标红。浏览器打印即 PDF。
- **版本与 diff**：同一标的每次保存追加一版，旧版只读保留；两版可逐行 diff，并对比档位/结论/瓶颈/日期/改动原因。
- **编辑器**：左侧 Markdown、右侧实时预览，保存前跑 `report_lint.py` 的全部规则；`Ctrl/⌘+S` 保存。
- 保存时自动向 `data/prospect.db` 登记一版并快照论点、条件、链条、指标，`report-diff` / `report-trend` 照旧可用。

正文（Markdown）存在 `web/data/reports.db` 的 `report_version` 表里；样式只在 `scripts/report_html.py` 实现一次，面板与离线导出共用。需要临时发单文件时：`python3 scripts/report_html.py --md draft.md --out /tmp/x.html`。

## 价格位置观察（四因子，仅状态）

当问题不是「这家公司好不好」，而是「**股价是不是已经到顶部区域了**」，用 `scripts/top_watch.py`：

```bash
python3 scripts/top_watch.py --code 600519
```

它把四张卡分开看——**动量**（20 日涨幅 × 距 250 日高点）、**换手**（20 日均换手自身分位 + 1 月/1 年比）、**业绩**（单季归母净利同比/环比加速度 + 单季营收）、**量价**（5 日/20 日量比 × 高位 × 5 日振幅/涨跌）。四张卡相关，不能当四个独立证据。

三条口径：

1. **先判位置前提**：接近 250 日高点 / 高位小幅回落 / 中高位回落，才进入顶部计数；历史顶已过、仅局部高点、未处于明显高位只作背景。
2. **业绩只作背景**：加速/减速不是价格顶部信号，`counted=False`，不进入警示计数；低基数保护保留。
3. **位置用前复权 qfq**：避免除权除息让 raw 高点虚高；展示另给不复权收盘。

每张卡给 `warn / positive / neutral / insufficient`，最后只对动量/换手/量价做**非加权计数**，不给分数、不给概率、不判顶，也不输出买卖点或仓位。数据不足时写“可判断 N 项中 X 项警示，M 项数据不足”。

同时给两条估值对照，**不参与四因子计数**：

- **机构目标价**：近一年研报里明确给出的目标价均值、区间、样本数、距现价空间；卖方观点，不是公司承诺。
- **现金扣除与现金底线**：扣现金市值 = 总市值 − 货币资金；扣现金 PE = 扣现金市值 ÷ 最近年报净利润总额；底线价值(N) = 货币资金 + N × 最近年报净利润总额（N=3/5/10/15/20，情景假设，不是目标价）。金融股不适用。

脚本会输出**恰好两条结论草稿**：结论一价格位置、结论二估值对照；报告 AI 必须复核改写，不能增删为三条/四条，也不能合成一个评分。结果默认写入 `top_watch` 表，`--history` / `--diff` 可看多版变化。方法与边界见 `references/14-top-zone.md`；报告模板第十四、十五节分别预留价格位置与估值对照这两条结论。

## 产业资本：只作行为证据

当问题变成「**大股东和产业资本在增持还是减持、按什么价格、锁多久**」，用 `capital-*` 系列命令：

- **三个钱包分开记**：产业资本（同行/上下游/产业集团/产业基金）、内部人（实控人/董监高/员工持股）、公司资本（回购/分红）。合成一个「净增持」会把护盘、福利、财务投资都算成背书。
- **四要素**：主体、金额或股数、价格、约束（锁定/资金来源/对赌）。缺一只能写【待核实】；「拟/计划/上限」不得写成已实施。
- **四状态**：背书 / 象征 / 背离 / 无信号。不是评分，也不进入档位卡；**资本证据只能证伪，不能单独把预期升到 Ⅱ**。
- **行业层看供给**：新建（加供给）、并购（减竞争）、入股（锁量）；景气高点集中扩产是见顶信号，不是行业利好。
- **赛道层看政策与浪潮**：先看是否属于当前五年规划（现在是十五五，2026–2030）的重点/相关产业，再看处于历史浪潮的 0–5 哪一段（2016–2020 消费、2020–2021 新能源、2023–2026 AI 是参照，不是模板），最后看公司收入/毛利/订单/产能的真实暴露；未来候选只进观察池，必须带验证时点与失效条件。政策标签不等于订单，行业空间不等于公司收入。

判据、阈值、六种背离与反证模板见 `references/15-industrial-capital.md`；五年规划、历史浪潮、未来候选与公司暴露的口径见 `references/16-policy-waves.md`；报告模板第六节预留了台账与赛道对照。

## 两个设计选择，写在前面

**不做综合打分。** 打分会把「资料不够」和「逻辑不成立」混成同一个数字。这里只给四档逻辑状态：

| 档 | 含义 |
|---|---|
| Ⅰ | 已发生（结果已在报表里） |
| Ⅱ | 条件齐备（必要跳都有 A/B 级证据支撑） |
| Ⅲ | 条件不齐（能指出缺哪一跳） |
| Ⅳ | 逻辑不可能（存在结构性反证） |

**证据分五级，判据只有一句「说错话要不要负责」。** 交易所问询函要负责（A），券商研报基本不用（C），公众号「XX 要爆发」完全不用（D）。分级不是为了排序，是为了知道**哪份材料能承担结论**。

## 关于自动化

采集、计算、检索、比对全部是纯 Python，可无人值守跑。但**判断那一步不自动化**：证据定级、发现内生性冲突、顺着一个不起眼的参数反推出反证——这些没有规则可循，模板化之后会退化成套话。技能的作用是「开工前把料备齐、把缺的那一跳标出来」，判断留在报告里做。

## 测试

```bash
python3 -m unittest discover -s tests -v      # 函数级：数据库/入库/渲染/自检/采集解析/Web 面板
python3 -m unittest tests.test_web -v          # 只跑报告库：入库/阅读/版本/diff/预览
python3 scripts/routing_check.py               # 路由级：该触发/不该触发/边界用例
```

两套测试管的是不同的事：单测证明「函数算得对」，路由检查证明「这个技能会被正确调用」。后者出错时不会抛异常，只会悄悄给错答案，所以用 `tests/skill-routing.json` 单独守，**不该触发的用例容错为 0**。

## 依赖

- Python 3.11+（使用标准库 `tomllib` 读取采集配置；低版本会退回空配置）
- 采集与分析只用标准库；报告库面板需要 Flask（`pip install -r web/requirements.txt`）
- 抽取 PDF 正文需要系统有 `pdftotext`（poppler-utils），没有则跳过 PDF 正文、保留原件路径

## 注意

- 默认库固定在技能目录 `data/prospect.db`。如果技能安装在只读目录，请先 `python3 scripts/prospect_db.py doctor` 检查，或用 `--db` / `STOCK_PROSPECT_DB` 指向可写位置。
- `data/prospect.db`、`data/pdf/` 与 `web/data/reports.db` 不入版本库：体积大或属于本地研判记录。clone 后是空库，按需自己采、自己写。
- 搜索引擎是弱依赖，同一 IP 连续请求会被拦。设计上「接口优先（巨潮/东财）、搜索兜底、手投永远可用」，任一渠道失效不中断整轮。
- 网络抓取默认校验 TLS 证书；只有显式 `--insecure` 才关闭校验，仅用于排障。
- 查询类只读命令支持 `--json`（`index / pending / gap / profile / browse / docs / search / series / metrics / theses / cond-list / reports / report-show / source-health` 等），分析型命令（`check-fin / verify / implied / report-diff / report-trend / report-baseline / pack`）保留人读输出。
- 所有联网请求走 `scripts/net_fetch.py`：同一 host 默认至少间隔 0.4 秒（巨潮 0.6、东财研报 0.6），429/5xx/超时按指数退避重试 2 次；每次结果写 `source_health`。可用 `collect.py --min-interval 0.8 --retries 3` 调慢/调稳，`--no-health` 关闭健康落库。失败先看 `prospect_db.py source-health`，不要靠重跑猜。
- 本项目是研究工具，不构成投资建议。
