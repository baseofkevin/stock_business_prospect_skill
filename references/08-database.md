# 资料库：SQLite 的用法

分析股票前景最容易犯的错不是算错，是**每次从零开始**——上次的价格数据、上次的判断、上次列的风险，全部丢掉。这个库就是为了让资料和判断能累积。

脚本：`scripts/prospect_db.py`（纯标准库，无依赖）
采集：`scripts/collect.py`（按需拉公告/定期报告/价格，配置在 `data/sources.toml`）
数据库默认路径：**`data/prospect.db`（就在技能目录内）**，随技能一起迁移和备份。可用 `--db` 或环境变量 `STOCK_PROSPECT_DB` 指向别处。

> 放在技能目录内意味着：拷走整个技能文件夹 = 拷走全部资料与判断历史。代价是**升级技能时不要覆盖 `data/` 目录**；迁移前先 `export` 一份 JSON 兜底。

## 一、二十一张表各管什么

| 表 | 存什么 | 关键字段 | 为什么单独存 |
|---|---|---|---|
| `company` | 公司档案 | code, revenue_mix(JSON), **key_driver** | 把"单一最大利润驱动变量"钉在库里，后面所有指标围绕它 |
| `document` | 资料全文 | doc_type, **channel**, evidence_level, content, content_hash | 带全文检索，避免重复导入；**渠道与等级随身携带**，取用时不必再判断可信度 |
| `metric` | 时间序列主值 | (code, metric_key, period) 唯一；**basis** 记口径 | 长表结构，任何指标都能加，不需要改表 |
| `metric_obs` | 同一指标的多源观测 | (code, metric_key, period, **source, basis**) 唯一 | 主值只能留一个，但"谁说过什么"必须都留着，否则交叉验证无从谈起；`put-metric` 双写，旧库自动回填 |
| `event` | 事件与叙事 | event_type, impact, **verified**, verify_due | 事件与"是否被验证"分开存，能算出验证进度 |
| `thesis` | 核心论点 | statement, status, confidence | 论点独立于事件，能被反复检验 |
| `thesis_check` | 论点的验证记录 | result, evidence | 保留"当时的判断 + 当时看到什么"，防止事后合理化 |
| `tracking` | 跟踪指标台账 | threshold, freq, last_value, breached | 结论落地成可监控的东西 |
| `condition` | 必要条件台账 | exp_key, seq, statement, **status**, category, level, controllable, due_date | 报告里最核心的一张表；不进库就无法跨版本追问"上次缺的那条补上了吗" |
| `condition_check` | 条件状态迁移 | from_status, to_status, evidence_ids | 只追加不覆盖，保留"什么时候因为什么改了状态" |
| `falsifier` | 反证台账 | exp_key, metric_key, op, threshold, due_date, triggered | 把"若 X 出现则预期不成立"变成可监控命题，与 `track`/`breach` 联动 |
| `base_rate` | 参照类基率 | **scope, statement, sample_n, rate, period**, source, level, code | 没有它，「这次不一样」就没有成本；行业级不绑公司，`code` 可空 |
| `scenario` | 情景与主观概率 | **kind, trigger, profit, pe, value**, probability, probability_note | 只做区间，不合成总分；概率必须标「未校准主观概率」，合计 100% |
| `top_watch` | 四因子价格位置观察 | code, as_of, close, pos250, **warn_count**, target_price, ex_cash_pe, cash_anchor_3y, payload | 每次独立保存；四因子只描述状态、非加权计数，不合并总分、不输出买卖点 |
| `capital_action` | 产业资本台账 | code, scope, **actor/wallet**, action, direction, amount/price, **pct_float**, **status**, plan_ref, lockup_months, evidence_level | 三个钱包分开记；计划→进展→完成靠 `plan_ref` 串；资本状态只是状态，不是评分 |
| `source_health` | 采集源健康 | source, host, **ok, consecutive_fail**, total_ok/fail, last_ok_at, avg_ms | 不是研究数据，是排障数据；网络层的成功/失败不能混进证据等级 |
| `chain` | 预期链主表 | **premise**（原始叙事原话）, target_metric, target_date, status | 原话是复盘"当初怎么想"的唯一凭据，不许改写 |
| `chain_node` | 链条每一跳 | seq, kind, value, unit, source, level, lag_months, risk | 把叙事摊成可审计的换算步骤；缺哪跳能被程序查出来 |
| `chain_check` | 链验证记录 | node_seq, verdict, evidence, **next_check** | 每条挂复检时点，到期自动进 `pending` |
| `report` | 报告归档 | **version, prev_id, verdict, changed_why, doc_seen_id, event_seen_id** | 多版串成序列；水位记录本版归档时已看过哪些资料，用于精确切分"本版新增了什么" |
| `report_snapshot` | 归档时的世界状态 | kind, ref_key, status, num, text, extra | 库里数据会被覆盖，不快照就重建不出"当时我看到的是什么" |

`document` 与 `metric` 的区别：**文本进 document，数字进 metric。** 数字不进 document，否则无法算趋势；文本不进 metric，否则检索不到。

`report` 与 `report_snapshot` 的区别：**report 存结论，snapshot 存依据。** 结论是一句话，依据是几十条状态。没有后者，两版之间的差异就无从计算。

## 二、标准工作流（每次分析都照这个顺序）

### Step 1 开局先查库，不要先联网

```bash
S=scripts/prospect_db.py

python3 $S index                        # 全库总览：档位/空窗/未满足/越界/到期复检
python3 $S index --json                 # 同一份数据的稳定 JSON（agent 用）
python3 $S profile --code 000629        # 公司档案：主营构成、核心驱动变量
python3 $S reports --code 000629        # 上次的结论档位（Ⅰ/Ⅱ/Ⅲ/Ⅳ）
python3 $S theses  --code 000629        # 上次的论点与状态
python3 $S pending                      # 待验证事件 + 未收敛论点 + 越界指标
python3 $S pending --json               # 同一份数据的稳定 JSON
python3 $S metrics --code 000629        # 已有哪些指标序列
```

`pending` 是每次分析的起点：**上次说了什么、哪些还没兑现、哪些已经越界。** 这一步能避免重复劳动，也能防止前后判断自相矛盾。

### Step 2 存量不足才联网补，补完立刻入库

```bash
# 日常随手存：链接（自动抓正文/标题/日期/类型/标签/数值）
python3 $S ingest --code 000629 --url "https://..."
# 本地文件：docx/doc/pdf/pptx/ppt/xlsx/xls/md/txt/csv/html/rtf
python3 $S ingest --code 000629 --path ~/Downloads/年报.pdf --type annual_report
# 截图：视觉读取后存，原图路径一并记下
python3 $S ingest --code 000629 --text "截图文字" --origin ~/截图.png --type snapshot
# 目录批量
python3 $S ingest-dir --code 000629 --dir ~/资料/钒钛 --recursive

# 数字
python3 $S put-metric --code 000629 --key v2o5_price --period 2026-10-30 \
  --value 7.95 --unit 万元/吨 --source Mysteel --level B
```

`ingest` 会自动做六件事：抓正文、定标题、判类型、提日期、打标签、**列出文中数值并给出 put-metric 的现成命令**。重复正文按哈希跳过，不会重复入库。

**入库纪律**：
- `--level` 可不填，按类型/渠道自动判；A=公告原文 / B=官方或协会数据 / C=媒体研报 / D=推断 / E=无法溯源（可记录，但不得进入事实层或结论）；
- 所有数字带 `--source`，否则三个月后无法回溯口径；
- `period` 格式统一：年 `2026`、季 `2026Q3`、日 `2026-10-30`。**格式不统一，序列就排不出序。**

常用 `metric_key` 命名（保持稳定，不要每次换名）：

```
价格类   v2o5_price  tio2_price  titanium_slag_price  spread_v2o5
产销量   output_q  sales_q  inventory_days  utilization
财务     revenue_y  revenue_q  net_profit_y  net_profit_q
         gross_margin_q  net_margin_q  ocf  capex  roe  roic  net_cash_ratio
估值     pe_ttm  pb  market_cap  ev
筹码     shareholder_count  margin_balance  inst_holding
需求     export_vol  order_backlog  bidding_amount
```

### Step 3 把叙事拆成可验证的论点

```bash
# 登记论点（一个论点 = 一句可证伪的话）
python3 $S add-thesis --code 000629 --key vfb_ramp --category model --confidence 30 \
  --statement "钒电池电解液放量将在2027年成为可单独辨认的收入与利润来源"

# 每次有新证据就记录，不动原文，只追加验证
python3 $S check-thesis --id 1 --result falsifies --level A \
  --evidence "2026Q3财报仍未单列电解液收入，合建线无盈利体现"

# 看单个论点的完整验证历史
python3 $S thesis-detail --id 1
```

`--result` 四选一：`supports`（支持）/ `weakens`（削弱）/ `falsifies`（证伪）/ `inconclusive`（无结论）。

**规则：宁可记录"仍无结论"，也不要跳过验证。** 跳过验证的论点会在半年后变成一个自己都不记得来源的信念。

### Step 4 事件与叙事的登记

```bash
python3 $S add-event --code 000629 --date 2026-10-30 --type narrative \
  --title "月度钒产品出口量创历史新高（公司公众号）" \
  --impact positive --verify-due 2026-12-31 --level B
```

`event_type` 建议取值：`capacity`（产能/达产）、`price`（价格/调价）、`policy`、`contract`（订单/中标）、`capital`（回购/增持/减持/融资）、`shareholder`（户数/持仓）、`governance`、`tech`（技术路线）、`narrative`（叙事/舆情）。

带 `--verified` 表示已有财报或数据确认；不带则表示**待验证**，会出现在 `pending` 里。

### Step 5 把必要条件与反证写进库

报告模板里「必要条件清单」与「反证清单」是全文最重要的两张表。只写在 Markdown 里，换一版就无法回答"上次缺的第 3 条补上了吗"；所以必须进库。

```bash
# 登记条件：陈述必须可检验（含数字/日期/可观测动词），否则会被拒绝
python3 $S cond-add --code 000629 --exp vfb_demand --seq 1 \
  --statement "2027 年前钒液流新增装机年复合 >30%" --category 需求 \
  --status 未满足 --evidence 421,425 --due 2027-04-30

# 状态更新：只追加迁移记录，不覆盖历史
python3 $S cond-set --id 3 --status 部分满足 --evidence 439 --note "半年报首次单列"

# 看缺口：未满足 / 无法判断 / 已过检验时点
python3 $S cond-gap --code 000629
python3 $S cond-list --code 000629

# 反证：指标 + 方向 + 阈值 + 最晚检验时点
python3 $S falsifier-add --code 000629 --exp vfb_demand \
  --statement "2027Q1 钒电池新增装机低于 1GWh" --metric-key vfb_install \
  --op 低于 --threshold 1 --unit GWh --due 2027-04-30
python3 $S falsifier-check --id 1 --on --evidence 512   # 人工判定触发
python3 $S falsifier-list --code 000629 --all
```

条件状态只有四值：**已满足 / 部分满足 / 未满足 / 无法判断**。`--evidence` 给 document id，等级默认取所引证据里最弱的一条（宁可保守）；`--controllable/--not-controllable` 标记是否公司可控——瓶颈通常落在"不可控 + 时点最晚"那一条上。

`track` 的指标越界（`breach --on`）时，会列出挂着同一指标的未触发反证；再逐条 `falsifier-check`，不要只看指标不看结论。

### Step 5.5 财务体检（可选，但写 Step 4 前建议先跑）

```bash
python3 scripts/collect.py --code 600328 --only finance --fin-years 6
python3 $S check-fin --code 600328 --years 5
```

指标写在 `metric` 表，`metric_key` 固定为 revenue / operating_cost / gross_profit / gross_margin / net_profit / net_margin / deduct_net_profit / ocf / capex / fcf / receivables / inventory / total_assets / total_liabilities / equity / depreciation，`period` 为 `YYYY-12-31`，`source=东财F10`、`evidence_level=B`。默认不覆盖已有 A 级或手工值；要覆盖加 `--force`。`check-fin` 只读这些指标，缺什么就报 `【缺口】`，不会自己编。

### Step 5.6 交叉验证（写结论前跑）

```bash
python3 $S verify --code 600328
# 报告正文的引用检查（doc #id 是否存在 / E 级 / 跨标的）已内置在报告库保存时：
python3 web/manage.py lint --code 600328
```

`metric_obs` 存同一指标的多源观测；`verify` 按 `(metric_key, period, basis)` 聚合，默认 >10% 报「偏差」、>50% 报「冲突」、单位不一致报「单位冲突」。它只提示，不自动改 `metric.evidence_level`；建议动作写在 `references/06-evidence-standards.md`。

`put-metric` 新增两个参数：`--basis`（含税/不含税、合并/母公司、并网/中标）和 `--doc`（来源资料 id）。口径不同的两条观测不会被硬比，`verify` 会单独提示。

### Step 5.7 基率对照

```bash
python3 $S base-rate-add --scope 纯碱扩产 \
  --statement "同类纯碱扩产项目 3 年内达产的比例" \
  --sample-n 24 --rate 41.7 --period 2010-2025 \
  --source "中国纯碱工业协会" --level B --code 600328
python3 $S base-rate-list --code 600328
```

`base_rate` 可以绑 `code`，也可以留空做行业级；`base-rate-list --code` 会把行业级一起带出来。成功率按 0–100 存，样本数必须 > 0，来源资料 id 会校验存在。方法见 `references/13-base-rates.md`。

归档报告时，当前标的相关的基率会作为 `report_snapshot.kind='base_rate'` 一并快照——否则三个月后基率被删改，就无法回答“当时报告引的是哪条基率”。

### Step 5.8 情景与概率

```bash
python3 $S scenario-add --code 600328 --kind 悲观 \
  --trigger "纯碱价格跌破成本线，收入连续两季负增长" \
  --profit 1.0 --pe 10 --prob 30
python3 $S scenario-add --code 600328 --kind 中性 --trigger "..." --profit 2.5 --pe 18 --prob 50
python3 $S scenario-add --code 600328 --kind 乐观 --trigger "..." --profit 4.0 --pe 28 --prob 20
python3 $S scenario-list --code 600328
```

`scenario` 每 (code, kind) 一条，重复登记会覆盖同一档；`value = profit × pe` 自动算。`scenario-list` 输出区间与概率合计，不等于 100% 会警告。归档时情景也会进 `report_snapshot`，复盘时能看到“当时三档假设是什么”。

### Step 5.9 采集源健康（排障，不是研究步骤）

```bash
python3 $S source-health
python3 $S source-health --json
```

每个来源一行：最近是否成功、连续失败几次、总成功/失败、最近成功时间、平均延迟。`net_fetch.py` 在每次请求后自动写，不用手工维护。

三条读法：

- **✅ 正常**只说明网络通，不说明数据对；证据等级仍按 `document` / `metric` 判。
- **⚠️ 最近失败**先看 `last_error`，再决定是重试、换时间，还是换源。
- **⛔ 连续失败 ≥3** 不要继续轰同一个 host；调大 `--min-interval`，或隔一段时间再跑。

### Step 5.10 价格位置观察与两条估值

```bash
python3 scripts/top_watch.py --code 600328
python3 scripts/top_watch.py --code 600328 --history
python3 scripts/top_watch.py --code 600328 --diff
```

`top_watch` 每 (code, as_of) 一条，重复跑同一天会覆盖；`--history` 看全部版本，`--diff` 比最近两版。`payload` 里存完整四张卡、`valuations`（机构目标价 + 现金扣除/现金底线）、两条 `conclusions`、K 线与财务快照。口径、阈值与边界见 `references/14-top-zone.md`。

### Step 5.11 产业资本核验（行为证据）

```bash
python3 scripts/collect.py --code 600328 --only capital --since 2025-01-01
python3 $S capital-add --code 002565 --actor "顺灏投资" --wallet insider \
  --actor-type 控股股东 --action 减持 --direction out --shares 3124.5 \
  --pct-float 2.95 --status 完成 --start 2026-10-29 --doc-id 512 --level A
python3 $S capital-list --code 002565 --since 2025-01-01
python3 $S capital-set --id 3 --status 终止 --note "股东大会未通过"
python3 $S capital-summary --code 002565
python3 $S capital-industry --code 600328
```

一条动作一行：计划、进展、完成各一行，共用 `plan_ref`。`capital-summary` 只出六块——12M 净流向（分钱包）、实施率、价格锚 vs 现价、解禁日历、矛盾/背离、缺口——**不出总分、不出买卖点**。`capital-industry` 用 `company.peer_group`，不扫全市场。

**三条纪律**：计划≠实施、回购≠增持、增持≠看好；资本证据只能证伪，不能单独把档位升到 Ⅱ。口径见 `references/15-industrial-capital.md`。

### Step 6 把结论落地成跟踪项

```bash
python3 $S track --code 000629 --key v2o5_price --freq 周 \
  --why "钒产品约占四成收入，价格是最直接的利润杠杆" \
  --source Mysteel --threshold "低于7万元/吨 → 钒业务转亏"
```

每个跟踪项必须有 `--why` 和 `--threshold`：**没有阈值的指标不是跟踪，是围观。**

价格类指标后续用 `put-metric` 更新，`last_value/last_date` 会自动同步；确认越界时 `breach --on`。

### Step 7 报告归档与版本

```bash
python3 $S save-report --code 600328 \
  --verdict Ⅲ --changed-why "2026年报披露，在建工程仅完成计划 12%" \
  --conclusion "工期风险上升，成本方向仍成立"
```

归档时自动做三件事：记版本号与上一版 id、算正文指纹（网页入库时按 Markdown 计算）、**把当时的全库状态存成快照**。

快照存七类：公司档案、每条论点的状态与置信度、**每条必要条件的状态/等级/证据/检验时点**、链条元信息、每个链条跳的数值/等级/风险/内生标记、每个指标的最新值与期间、事件数量与最新日期。同时记 `doc_seen_id` / `event_seen_id` 两个水位——本版归档时已经看过哪些资料和事件。

**为什么必须用 id 水位而不是日期区间**：同一家公司完全可能一天内跑三版，日期区间会全部重叠，"本版新增了什么"永远是 0。

**为什么必须存快照**：`metric` 会追加新期、`thesis` 会被 `check-thesis` 原地改写 status/confidence、`chain_node.value` 会被覆盖。不存快照，三个月后打开库看到的是"新数据配旧结论"，而这个组合从未真实存在过。

`--changed-why` 不能省。它是趋势归因的唯一凭据。

```bash
python3 $S reports --code 600328           # 全部版本（多版的会提示可比对）
python3 $S report-show --id 3              # 某版当时的完整世界状态
python3 $S report-diff --code 600328       # 最近两版：七节差异（含条件迁移）+ 归因判定
python3 $S report-diff --from 1 --to 4     # 任意两版
python3 $S report-trend --code 600328      # 全部版本串成轨迹
python3 $S report-baseline --code 600328   # 给旧报告补基线快照（会标注"按当前库状态回填"）
```

多版比对的方法论（四种演进形态、归因四类、反模式）见 `references/12-report-versions.md`。

### Step 8 把叙事摊成预期链

```bash
# 1) 建链：premise 必须是原话，不许改写
python3 $S chain-add --code 000629 --key vfb_demand \
  --premise "2025年装机2-3GW、用钒4万多吨、2027年需求高峰" \
  --target v2o5_price --target-value 12 --target-unit "万元/吨" --target-date 2027-12-31

# 2) 逐跳填数（六项必填：value/unit/source/level/lag/risk）
python3 $S chain-node --chain vfb_demand --seq 2 --name "2025新增装机" \
  --kind scale --value 4.45 --unit GWh --source "亚化咨询" --level B --lag 0 --risk 中

# 3) 看诊断：缺跳、最弱跳、总时滞、验证进度
python3 $S chain-show --code 000629
```

`kind` 取值与顺序：

| kind | 含义 | 缺了会怎样 |
|---|---|---|
| driver | 驱动（政策/技术/项目） | 来源不明，可信度无从判断 |
| scale | 规模（GW/GWh/万吨） | — |
| coefficient | 单耗系数 | 无法从规模换算需求，第二跳就断 |
| demand | 总需求 | — |
| **supply** | **供给** | ⚠️ 只算需求不算供给，最高频错误，程序会报警 |
| gap / price | 缺口、价格 | — |
| **company** | **公司量价** | ⚠️ 从行业空间跳到"公司受益"，缺份额与价值占比换算 |
| profit | 利润 | — |
| valuation | 估值 | 不知道市场已定价多少，无法判断是否透支 |

`chain-show` 会自动报四件事：**缺哪跳、最弱跳在哪、总时滞（= 叙事到收入确认的真空期）、验证进度**。总时滞 = 每跳 `lag_months` 累加，就是你必须等待、而资金先要承担的时间。

## 三、资料归类：两条轴

自己随手存的链接、截图、笔记，最容易变成一堆找不回来的碎片。所以入库时强制打两个维度：

| 轴 | 字段 | 取值 | 判据 |
|---|---|---|---|
| 载体渠道 | `channel` | 公告 / 财报 / 监管/官方 / 研报 / 行业数据 / 财经媒体 / **公众号** / **网站** / 社区 / **截图** / 笔记 / 文件 | 域名优先（mp.weixin→公众号，csrc/sse→监管/官方，mysteel/qhrb→行业数据，xueqiu→社区），其次来源名与标题（"年报"→财报、"采购平台"→公告"），最后看文件后缀 |
| 内容类型 | `doc_type` | annual_report / quarterly / announcement / policy / research / news / note / snapshot | 正文关键词 |

**证据等级默认跟渠道走**：监管/官方·公告·财报 → A；研报·行业数据 → B；公众号·财经媒体·网站·截图 → C；社区·笔记 → D。用 `--level` 可覆盖（比如公众号转载的公告原文，可手动标 A，但要在 `--summary` 里注明转载源）。

**标签**：通用主题词表（产能/价格/库存/政策/成本/减值/招标/矿权…）+ 从公司档案（行业、主营、驱动变量、同业）抽词 + **从已入库标签学习**（同一标的反复出现的词优先）。所以标签会随资料积累而越来越准，不用手写。

```bash
$S browse --code 000629              # 渠道分布 + 每个渠道最近几条
$S docs --code 000629 --channel 公众号   # 只看公众号
$S reclassify --summary              # 规则升级后重算渠道与摘要
```

`reclassify` 只改归类与摘要，不动正文和等级，可以放心反复跑。

## 四、素材包：写报告时一次抽干

```bash
$S pack --code 000629                        # 全部：资料(按渠道)+指标+事件+论点+链条
$S pack --code 000629 --tag 价格 --out 价格素材.md
$S pack --code 000629 --channel 公众号 --since 2026-01-01
```

输出是一份 Markdown 底板，五个部分：资料清单（按渠道分组，带摘要/标签/原文链接）→ 已登记指标（每个 key 取最近 6 期）→ 事件时间线 → 论点与最近 3 条验证记录 → 预期链（含内生性标记）。

**用法**：写报告前先 `pack` 一遍，看清楚"哪些结论有 A 级支撑、哪些只有公众号"，再决定补什么资料。这一步能避免两个毛病：**用 C 级线索写结论**，以及**重复联网找已经存在库里的东西**。

## 五、检索技巧

```bash
python3 $S search "电解液 达产" --code 000629     # 多个词是 AND
python3 $S search "毛利率" --limit 20
python3 $S search "钒电池" --debug               # 看 FTS 是否命中，或退化为 LIKE
```

- 中文用 **trigram 分词**，可直接按子串命中（如搜"电解液"能命中"电解液的电解液生产还没有达产"）。
- 词长 <3 字符时自动退化为 LIKE 匹配。
- 搜不到时先缩短关键词，再考虑是否资料没入库。

## 六、维护

```bash
python3 $S stats                          # 各表条数 + 按标的统计
python3 $S export --code 000629 --out 000629.json   # 导出全部相关表（备份/交接）
python3 $S import --in 000629.json                  # 从 JSON 恢复
python3 $S doctor                                   # 自检：库写权限/FTS/pdftotext/配置
python3 $S init                                     # 幂等，可随时跑；会检测并重建索引
```

> `export` 会导出 company/document/metric/event/thesis/thesis_check/tracking/chain/chain_node/chain_check/report/report_snapshot；`import` 按主键覆盖恢复。

`init` 是幂等的，可以放心反复执行；如果 FTS 索引因版本变化失效，会自动重建并回填。

## 七、JSON 输出（agent 用）

查询类只读命令都支持 `--json`，输出不带标题、emoji、提示语，可直接解析：

```bash
$S index --json                         # 全库总览
$S pending --json                       # 八组待办
$S gap --json                           # 空窗体检
$S profile --code 000629 --json         # 公司档案
$S browse --code 000629 --json          # 渠道分布 + 明细
$S docs --code 000629 --json            # 资料清单
$S search "电解液" --code 000629 --json  # 检索结果
$S series --code 000629 --key price --json
$S metrics --code 000629 --json
$S theses --code 000629 --json
$S cond-list --code 000629 --json
$S cond-gap --code 000629 --json
$S falsifier-list --code 000629 --json
$S scenario-list --code 000629 --json
$S chain-list --code 000629 --json
$S chain-show --code 000629 --json
$S chain-timeline --code 000629 --json
$S capital-list --code 002565 --json
$S capital-summary --code 002565 --json
$S capital-industry --code 600328 --json
$S stats --json
$S reports --code 000629 --json
$S report-show --id 12 --json
$S source-health --json
```

边界：`check-fin`、`verify`、`implied`、`report-diff`、`report-trend`、`report-baseline`、`pack` 输出的是判断过程或复合文稿，仍以人读为主；不要为了 JSON 把分析拍平成字段。

## 八、多标的并行

同一个库可以放多只股票，用 `code` 区分。做横向比较时：

```bash
for c in 000629 002601 600096; do python3 $S theses --code $c; done
```

**横向比较的价值**：当某只股票的论点数、验证通过率、跟踪项越界数明显异于同类，往往就是预期差所在。
