# 功能完善研究：让「必然性检验」从写作纪律变成可执行流程

> 研究日期：2026-12-06　对象：`stock_business_prospect_skill`　方法：代码与库实测 + 外部资料检索
>
> 判断标准只有一条：**这项功能能不能让「预期 → 必要条件 → 是否齐备 → 何时能验证」这条链更难被含糊过去。**

---

## 0. 一页结论

这个项目的骨架已经完整：采集 → 入库 → 定级 → 链条 → 报告 → 多版比对，每一环都有对应的命令和表。真正的短板不是「数据源还不够多」，而是**方法论里最核心的三类对象没有进数据库**：

| 方法论里的核心对象 | 现在在哪 | 后果 |
|---|---|---|
| **必要条件清单**（四类、六项、状态） | 只写在 Markdown 报告里 | 不能追踪、不能快照、不能 diff，跨版本无法回答「上次缺的那条补上了吗」 |
| **反证清单**（指标 + 阈值 + 时点） | 报告里几条 bullet，`track` 只存指标 | 「反证」和「监控」是两套东西，越界了也说不清证伪了哪条预期 |
| **基率 / 参照类** | 没有 | 每个故事都只能「这次不一样」，无法用同类样本的兑现率压住乐观 |

> **实现状态（2026-12-07）**：P0-1（`condition`/`condition_check` + `cond-*`）、P0-2（`falsifier` + `falsifier-*`）、P0-6（`scripts/report_lint.py`）已落地；快照、`report-diff`、`report-trend`、`pending`、`pack`、`stats`、`export` 均已接入条件；`schema_version=6`。P0-3 已部分落地（东财 F10 三表 + `check-fin`）；P0-4 已部分落地（巨潮调研纪要 + 问询函）；P0-5 已部分落地（`metric_obs` + `verify`）；P1-1 已部分落地（`implied` 反推）；P1-2 已部分落地（东财一致预期）；P1-4 已部分落地（`base_rate` + `base-rate-*` + 报告 W7）；P1-5 已部分落地（`scenario` + `scenario-*` + 报告 W8）；P1-7 已部分落地（`net_fetch` + `source_health`）；P1-8 查询类已落地（`index` + 查询类 `--json`）；P1-6 按决定不做，从后续计划移除；其余 P1/P2 未动。

另有两个「性价比极高」的缺口：

1. **定期报告只存了正文，没有把三张表变成指标**。库里有 7 家公司、561 份资料，但 `metric` 只有 179 条，且多为手工 `put-metric`。Step 4「财务验证」实际上仍靠人抄数——这恰恰是最容易自动化、也最该自动化的部分。
2. **两条白送的 A 级证据线没接**：巨潮的**调研纪要 / 业绩说明会**（个股页 `#research`，`tabName=relation`）和交易所的**问询函 / 监管函**。前者是「管理层最新口径」，后者是「市场没看懂的疑点」，都是公告正文里没有的。

**建议的顺序**：先把「条件、反证」两类对象结构化（P0-1/2），让三表可算（P0-3），再接两条 A 级证据线（P0-4），最后做证据的交叉验证与报告自检（P0-5/6）；基率（P1-4）与情景（P1-5）放第二批。扩源（互动易、一致预期、招投标、环评）放在 P1/P2——**在条件不可追踪之前，加源只会让报告更厚，不会让结论更硬。**

---

## 1. 研究范围与方法

- **实测**：读 `SKILL.md`、4 个脚本、12 份 references、测试；跑 `doctor` / `stats` / `browse` / `gap` / `chain-list` / `metrics`；检查 `data/prospect.db` 的真实存量与渠道分布。
- **外部检索**：A 股数据接口、巨潮/交易所/互动平台、XBRL、统计局、海关、专利、环评、招投标；同类产品（萝卜投研、TradingAgents、AI Berkshire、Vibe-Trading、a-stock-data）；方法论（Expectations Investing、基率、反证、贝叶斯更新、MCP/混合检索）。
- **取舍**：只保留对「证伪」有直接帮助的功能；纯提效但不动结论的，放 P2 或明确不做。

---

## 2. 实测现状

### 2.1 已经做得好的

| 能力 | 现状 |
|---|---|
| 采集 | `em_ann` / `cninfo_ann` / `cninfo_rep` + 期货/行情/`page_regex`，公司配置可全空，只给代码也能跑 |
| 入库 | 按 URL + 正文指纹去重；PDF 原件留存、正文抽进 FTS5（trigram，中文子串可搜） |
| 渠道判定 | 域名 + 来源 + 类型三路规则，可 `reclassify` 重算 |
| 链条 | `chain` / `chain_node` / `chain_check`，自动查缺供给跳、最弱跳、总时滞、内生性冲突 |
| 版本 | `save-report` 自动快照当时世界状态；`report-diff` 归因证据驱动/数据驱动/判断漂移；`report-trend` 查反复横跳与时点后推 |
| 报告 | Flask 报告库（正文存 SQLite，网页现场渲染），A/B/C/D/E、已满足/未满足、Ⅰ/Ⅱ/Ⅲ/Ⅳ 自动上色，`【缺口】` 标红 |
| 工程 | 纯标准库、零依赖、离线可跑；`export/import` 全表备份 |

### 2.2 真实使用暴露的问题

`stats` 显示 7 家公司共 561 份资料、179 条指标、9 条链、9 份报告。以 `300470` 为例，`browse` 只有两个渠道：

```
channel | n  | a  | b | c | d | latest
公告     | 76 | 76 | 0 | 0 | 0 | 2026-11-27
财报     | 7  | 7  | 0 | 0 | 0 | 2026-10-23
```

这意味着：**所有证据都是 A 级，但全部来自公司自己**。而方法论反复强调「公告只写公司愿意写的」「对手扩产、客户招标、上游投产往往在别家公告里」——渠道单一，恰好把最该找的反证挡在门外。

同时，`metric` 里 `revenue` / `net_profit` 每个公司只有 2 个报告期，`gross_margin` 甚至按业务板块拆成 `gross_margin_increment` 等手工 key，说明三表数据是**人读 PDF 抄进去的**，不是程序抽的。这带来两个后果：

- 每家公司每次更新要重抄一遍，漏抄、抄错无人校验；
- 「五个勾稽问题」（净现比、应收/存货增速、资本开支 vs 折旧）无法自动算，只能靠报告作者自觉。

### 2.3 代码层面的具体缺口

| 位置 | 现状 | 影响 |
|---|---|---|
| `collect.py` | 无节流、无重试、无 429 退避 | 东财按 IP 限流，连续采集易被临时封禁 |
| `collect.py` | 只做 `pdftotext` 全文 | 三表数字没进 `metric`；扫描版 PDF 直接空正文 |
| `prospect_db.py` | 证据等级按渠道固定（公告=A、研报=B…） | 「三源规则」写在文档里，程序不检查；同指标两源差 50% 也不会报警 |
| `prospect_db.py` | 无 `condition` / `falsifier` / `base_rate` / `scenario` 表 | 核心产出不可追踪 |
| `report_html.py` | 只有语义着色，无图表 | 价格序列、毛利率、档位轨迹、链条时滞都只能读表 |
| `tests/` | 4 个测试类 | 解析器、迁移、报告自检无覆盖 |
| 全局 | 无 `schema_version` | 加表加列后，老库升级靠 `init_db` 里的 `ALTER` 容忍，迟早出问题 |

---

## 3. 把「主要目的」拆成五个交付节点

项目要回答的是：**支撑这个预期的必要条件有哪些？现在满足了几条？哪一条最可能不成立？什么时候能用数据验证？**

把它拆成可检查的节点，缺口就清楚了：

| 节点 | 合格标准 | 现在 | 缺口 |
|---|---|---|---|
| **A 料齐** | 公告/财报/纪要/问询/研报/行业数据/对手/客户，至少 4 类渠道 | 2 类（公告、财报） | 纪要、问询、研报、行业数据、互动问答 |
| **B 证据硬** | 关键数字有 2 个独立来源；等级可复核；冲突有记录 | 等级靠渠道，无交叉验证 | 冲突检测、等级校正、来源健康度 |
| **C 条件清** | 每条条件有类型/状态/证据/等级/时点；缺哪条能点名 | 只存在于报告文字 | `condition` 表 + 命令 + 快照 + diff |
| **D 时点明** | 每条的检验时点、到期提醒、时点后推记录 | `chain_timeline` + `pending` 部分覆盖 | 与条件/反证联动；后推次数与幅度统计 |
| **E 可复核** | 结论能追到 doc id / metric id；缺口显式；无裸数字 | 靠作者自觉 | `report-lint`、引用校验、`pack` 带 id |

**结论：B/C/D/E 四节点都能用程序兜底，A 节点只需补两条高价值渠道。** 这是本报告全部建议的来源。

---

## 4. 外部调研

### 4.1 值得接的数据源（按性价比排序）

| 来源 | 能给什么 | 入口 / 形态 | 证据等级 | 难度 |
|---|---|---|---|---|
| **巨潮 调研纪要/业绩说明会** | 管理层最新口径、机构问了什么 | 个股页 `#research`，`tabName=relation`；与公告同源 | A | 低 |
| **交易所问询函/监管函** | 市场没看懂的疑点、比年报更细的数据 | 深交所 `szse.cn/api/report/ShowReport/data?...CATALOGID=main_wxhj`（2020 年公开抓法，需实测是否仍有效）；上交所 `query.sse.com.cn` | A | 中 |
| **巨潮 XBRL**（2026 起定期报告 PDF 与 XBRL 同步强制披露） | 三张主表 + 附注关键科目，机器可读 | 巨潮定期报告页附 XBRL；避免 PDF 表格抽取的错位问题 | A | 中 |
| **东财 `reportapi` 研报 + 同花顺一致预期** | 卖方预测、评级、一致 EPS | `reportapi.eastmoney.com/report/list`；`basic.10jqka.com.cn/api/stock/profit_forecast/` | C（观点，仅用于反推） | 低 |
| **互动易 / 上证 e 互动** | 散户关注点、公司回复含金量 | `irm.cninfo.com.cn/newircs/index/queryKeyboardInfo` + `/newircs/company/question`（参数走 query string）；`sns.sseinfo.com/allcompany.do` + `userfeeds.do` | C–B（回复内容是公司口径，可升 B） | 中 |
| **东财资金面** | 股东户数、两融、大宗、龙虎榜、解禁、质押 | `datacenter-web.eastmoney.com` 的 `RPT_*` 报表接口 | B | 低 |
| **国家统计局** | 产量、PPI、投资、工业利润 | `data.stats.gov.cn/dg/website/publicrelease/web/external`（V2.0，UUID + 时间分片） | A | 中 |
| **海关总署** | 分商品进出口量价 | `stats.customs.gov.cn`（页面查询，无公开 API） | A | 中高 |
| **专利（CNIPA）** | 技术路线与申请方向 | `epub.cnipa.gov.cn`；已有 `cnipa-mcp` 之类封装 | B | 中 |
| **环评 / 能评公示** | 新增产能的前瞻信号 | 各省生态环境厅 + 地方公共数据开放平台（接口各异） | A/B | 高 |
| **招投标 / 中标** | 需求与订单的实证 | 中国招标投标公共服务平台、全国公共资源交易平台；结构化第三方（如天镜）收费 | B | 高 |

> 说明：巨潮 2026 年起 XBRL 同步强制披露这一点来自公开报道，接入前应先用一只票实测文件可得性与字段映射，不要直接写死。

### 4.2 同类产品在做什么

- **萝卜投研**：研报全文 + 60 万指标 + 股权穿透图谱 + 一致预期 + AI 搜索「Pro 模式」（搜完一轮会自己补搜、交叉验证）。它证明了两件事：**一致预期与股权穿透是刚需**；**「补搜 + 交叉验证」是可以产品化的**——正好对应本项目的 B 节点。
- **TradingAgents**：把投研流程拆成「分析师 → 多空辩论 → 交易员 → 风控三人组 → 基金经理」的串行流水线，核心不是「人多」，而是**分工 + 对抗 + 流程**，并带记忆复盘。可借鉴的是**结构化对抗**：报告里固定安排「反方陈述 + 逐条回应」，而不是让作者自由发挥。
- **AI Berkshire**：四位大师视角并行 + 强制输出「通过/不通过/灰色地带」+ **信息丰富度 A/B/C 评级**（防止「资料多 = 确定性高」）。最后这一点对本项目尤其重要：证据等级不应只跟渠道走，还应跟**资料密度与交叉验证程度**走。
- **Vibe-Trading / a-stock-data**：把东财、巨潮、同花顺、交易所的免鉴权接口整理成 15 层 87 个端点，并明确提示「东财按源 IP 限流，需 per-host 节流」。这是现成的接口地图，也印证了节流/重试必须补。
- **MCP 生态**：`mcp-sqlite` / `mcp-alchemy` 让任意 agent 直接查库；`sqlite-vec` + FTS5 的混合检索（BM25 + 向量 + RRF）已有成熟做法。对本项目意味着：**不必自己造 agent，把库暴露成工具即可**。

### 4.3 方法论上可补的三块

| 方法 | 出处 | 落到本项目 |
|---|---|---|
| **隐含预期反推（PIE / reverse DCF）** | Rappaport & Mauboussin《Expectations Investing》 | Step 6 现在是手工四步算式，可做成 `implied` 命令：输入市值/PE/单位净利/单耗，输出「市场隐含的销量与规模」并对照链条第 4 跳 |
| **基率 / 参照类预测** | Mauboussin《The Base Rate Book》；Kahneman 的 outside view | 每个「别人做到过」的论据都要配同期失败者基率；答不出基率就降级为个案。需要一张 `base_rate` 表 |
| **防自欺检查表** | 社区实践（信源分层 L0–L3、基率强制、反证检索、Prior Removal Test） | 与本项目「证据五级 + 反证清单」高度同构，可直接吸收为 `references/13-red-team.md` 与 `report-lint` 规则 |

另外一个可以直接借用的判断：**预期之死往往不是被证伪，而是被无限后推**。项目已有 `report-trend` 的「时点每次后推、档位始终不降」提示，但只是文字提醒；应把它变成一个可计算的指标（后推次数、累计后推月数、每次后推的证据等级），在 `report-trend` 里直接给红/黄牌。

---

## 5. 功能建议

> 每条都按「问题 → 方案 → 接口 → 验收 → 风险」写。P0 是让核心目的成立的必要条件；P1 是显著提升；P2 是锦上添花。

### P0-1 必要条件进库：`condition` 表 + 四条命令（✅ 已实现）

**问题**：报告模板里「必要条件清单」是全文最重要的一张表，但它只活在 Markdown 里。换一版报告，无法回答「上次缺的第 3 条补上了吗」；`report_snapshot` 也只快照 thesis/chain/metric，不快照条件。

**方案**：
- 新表 `condition`（一条条件一行）+ `condition_check`（只追加的状态迁移）。
- 命令：`cond-add` / `cond-set`（改状态并留痕）/ `cond-list`（按预期分组，标出未满足与过期）/ `cond-gap`（只列「未满足 / 无法判断 / 已过检验时点」）。
- `pack` 增加「条件现状」区块；`save-report` 快照 `kind='condition'`；`report-diff` 增加「条件状态迁移」一节。

**接口示意**：
```bash
python3 scripts/prospect_db.py cond-add --code 300470 --exp increment_to_stock --seq 1 \
  --statement "2027 年前增量业务收入占比达到 30%" --category 商业 \
  --status 未满足 --evidence 421,425 --level B --controllable 1 --due 2027-04-30
python3 scripts/prospect_db.py cond-set --id 12 --status 部分满足 \
  --evidence 439 --level A --note "半年报首次单列"
python3 scripts/prospect_db.py cond-gap --code 300470
```

**验收**：`cond-gap` 输出的每一条都能在报告里找到同名条件；`report-diff` 能列出「第 N 条：未满足 → 部分满足（证据 #439，A 级）」；`report-show` 能还原当时的状态。

**风险**：条件写得不可检验（「技术领先」）。对策：`cond-add` 拒绝不含数字/时点/可观测谓词的陈述，提示改写；文档里给正反例。

**工作量**：2–3 人日。

---

### P0-2 反证进库并与跟踪联动：`falsifier` 表（✅ 已实现）

**问题**：方法论要求「反证清单必须写，否则预期不可信」，但反证现在只是报告里的 bullet；`track` 只存指标和阈值，不存「这条阈值对应证伪哪条预期」。结果：指标越界了，也不知道该改哪条结论。

**方案**：
- 新表 `falsifier`：`expectation_key`、`statement`、`metric_key`、`op`、`threshold`、`unit`、`due_date`、`triggered`、`evidence_doc_id`。
- 命令：`falsifier-add`、`falsifier-check`（人工判定触发/未触发）、`falsifier-list`。
- 与 `breach` 联动：`track` 越界时，自动列出「可能被证伪的预期」；`pending` 增加「到期反证」区块。
- 报告模板的「反证清单」改为表格：`反证 | 指标 | 阈值 | 检验时点 | 状态`，渲染器沿用现有「状态」着色。

**验收**：任意一条 `track` 越界，`pending` 能回答「这会影响哪几条预期、结论该改成什么档」；`report-trend` 能统计「每版报告的反证条数与触发数」。

**风险**：反证写成「如果业绩不好」这种不可观测的句子。对策：强制 `metric_key` 必须是 `metric` 里已存在或已登记在 `track` 的 key。

**工作量**：2 人日。

---

### P0-3 三表结构化 + `check-fin`（✅ 部分实现：东财 F10 线）

**问题**：Step 4 的五个勾稽问题全部依赖手工抄数；`metric` 里每家公司只有 2 个报告期，无法算趋势。这是当前最大的人工量与最高的出错率来源。

**方案**：
- **优先 XBRL**（2026 起定期报告同步披露），拿不到再退回 PDF 表格抽取。
- 新增 `scripts/extract_fin.py`：把三大表映射到标准 `metric_key`（`revenue` / `cost` / `gross_margin` / `net_profit` / `cfo` / `capex` / `ar` / `inventory` / `debt` / `equity`），每个数字记录**来源文档 id + 页码/表名 + 原始文本**。
- 新增 `check-fin`：三表勾稽（未分配利润变动 vs 净利润；货币资金 vs 现金流量表期末现金）+ 五个勾稽问题（净现比、应收/存货增速 vs 收入、资本开支 vs 折旧、毛利率变动归因）。
- **纪律**：自动抽取一律标 **B 级**，并标 `auto=1`；人工核对后才允许升 A。报告里引用自动指标时必须带 `doc_id`。

**落地版本（2026-12-07，实测通过）**：
- 没走 XBRL/PDF，改走东财 F10 的免费 JSON 接口：`collect.py --only finance` 一次拉最近 N 年年报三表，映射 16 个指标（revenue/cost/gross_profit/gross_margin/net_profit/net_margin/deduct/ocf/capex/fcf/receivables/inventory/assets/liab/equity/depreciation）。
- `prospect_db.py check-fin` 输出五节：收入增长、毛利归因（规模效应/毛利率效应/交叉）、净现比、应收存货 vs 收入、资本开支/FCF，每节带结论；缺量价、账龄、存货结构时显式标 `【缺口】`。
- 实测：600519 / 300470 / 600328 各 5 期年报，一次 4 个请求；300470 直接跑出「增收不增利：规模在涨，毛利率在拖」，600328 跑出「资本开支是经营现金流的 83.8 倍、FCF -68.95 亿」。
- **与方案的差距**：没有 XBRL、没有 doc_id/页码回溯、没有三表勾稽（未分配利润 vs 净利润、货币资金 vs 期末现金）、金融行业不支持。自动指标标 B 级、`source=东财F10`，不覆盖已有 A 级/手工值。

**验收**：任选一家已入库公司，`check-fin` 能在一分钟内给出五个问题的数值与判断，且每个数字能点回原文；错抽率在 3 家不同排版年报上 <2%。

**风险**：PDF 表格跨页/合并单元格错位（这是 pdfplumber 的常见坑，券商研报里也有大量实测）。对策：XBRL 优先；PDF 抽取只认「表头含期末/期初 + 行尾数字」的严格模式；抽不到就写 `【缺口】`，**绝不猜**。

**工作量**：5–8 人日（XBRL 3 + PDF 兜底 3 + 校验 2）。

---

### P0-4 接两条 A 级证据线：调研纪要 + 问询函（✅ 部分实现：巨潮线）

**问题**：现有渠道只有公告与财报，等于只听公司自己说。而「机构问了什么」「交易所问什么」恰恰是市场疑点的最早暴露。

**方案**：
- `collect.py` 增加两个 adapter：
  - `cninfo_research`：巨潮个股页 `#research`（`tabName=relation`），抓「投资者关系活动记录表 / 业绩说明会纪要」，正文入库，`channel=调研纪要`、`doc_type=research_note`。
  - 交易所问询：深交所 `ShowReport/data`（`CATALOGID=main_wxhj`）、上交所对应栏目；抓函件标题、发函日、回复日、PDF，`channel=监管/官方`、`doc_type=inquiry`，等级 A。
- `sources.toml` 里作为可选线，默认对任何 A 股生效（和公告一样不需要配置）。
- `browse` / `pack` 增加「疑点」聚合：把问询函标题里的关键词（收入确认、关联交易、商誉、存货、客户集中）做成标签统计。

**落地版本（2026-12-07，实测通过）**：
- `cninfo_research` 走巨潮 `tabName=relation`；深市覆盖好（300470 近 180 天 4 条），沪市多数为 0（沪市纪要不发在巨潮，属正常，不是失败）。
- `cninfo_inquiry` 用巨潮全文检索 `searchkey=问询函/监管函/关注函` 合并去重，沪深都可用；命中公司回复、律师/会计师专项意见，PDF 正文抽出入库。
- 实测：300470 调研纪要 PDF 抽 1364/1659 字；600328 问询回复 PDF 抽 6745 字；`channel=监管/官方`/`公告`、`doc_type=research/announcement`、等级 A。
- 深交所 `main_wxhj` 接口也实测可用，但不支持按公司过滤（只按页拉全市场），暂不作为 adapter；上交所 e 互动未接。

**验收**：对任意一只票，`collect.py --code X --only research,inquiry` 能拉到最近两年的纪要与会函；`pack` 里能看到「机构近三次问了什么」和「交易所问询的主题分布」。

**风险**：接口无公开契约、会变。对策：adapter 隔离 + `doctor` 里显示每个源最近成功时间；失败只跳过不中断（沿用现有设计）。

**工作量**：3–4 人日。

---

### P0-5 交叉验证与冲突检测：`verify`（✅ 部分实现）

**问题**：文档里写了「同一指标至少两个独立来源」「两源差 >50% 先查口径」，但程序完全不管。证据等级按渠道一锤定音，单一来源的 B 级研报和三家交叉验证的 B 级研报长得一模一样。

**方案**：
- `verify --code X`：
  1. 扫 `metric` 里同 `(key, period)` 多来源的行，算相对差；超过预警阈值（默认 10%，可配）标 `conflict`；超过 50% 时不再提示「偏差」，而是直接要求先查口径（沿用文档里的硬规则）。
  2. 扫 `document` 里标题/摘要高度相似但来源不同的条目，标「疑似同一事实多报」。
  3. 对每条关键结论（报告里带 `doc #id` 的），检查引用是否存在、是否 E 级。
- 证据等级校正规则（写进文档，不藏在代码里）：
  - 单源 B → 降 C；两独立源一致 → 保持；有 A 级官方原文 → 升 A；两源冲突未解 → 标 `?` 并进 `pending`。
- `pack` / `browse` 显示「已交叉验证 / 单源 / 冲突」三态。

**落地版本（2026-12-07，实测通过）**：
- 新增 `metric_obs` 表：`metric` 留主值，`metric_obs` 留每个 (来源, 口径) 的观测；`put-metric` / 价格线 / 财务线全部双写，旧库 `metric` 自动回填。
- `metric` 增加 `basis`，`put-metric` 增加 `--basis` / `--doc`。
- `verify` 输出三节：多源偏差（默认 10% 预警、50% 冲突）、标题相似重复、`doc #id` 引用检查；`browse`/`pack`/`pending` 显示一致/偏差/冲突/单源四态。
- 实测：同一指标 100 vs 200 报「冲突 66.7%」，并给出口径排查清单；单位 元/吨 vs 吨 报「单位冲突」；E 级引用与不存在引用都能报出。
- **与方案的差距**：不做自动降级/升级；`basis` 靠人填；标题相似只做同 code 内、最近 200 条的 `difflib` 比对，不是全库。

**验收**：故意把同一指标写成两个差 60% 的值，`verify` 必须报冲突并给出口径排查清单；`browse` 的等级分布与 `verify` 结论一致。

**风险**：把「不同口径」误判成「冲突」。对策：`metric` 增加 `basis`（含税/不含税、合并/母公司、并网/中标）字段，冲突时先比 `basis`，不同则提示「口径不同，不可直接比较」。

**工作量**：4 人日（含 `basis` 迁移）。

---

### P0-6 报告自检：`report-lint`（✅ 已实现）

**问题**：渲染器只负责好看，不负责「有没有偷懒」。裸数字、无等级结论、E 级进结论、缺口没标、反证不足三条、跟踪指标不足 5 个——这些都能悄悄混过去。

**方案**：`python3 web/manage.py lint --code 600328`（或 `scripts/report_lint.py --md /tmp/x.md`），输出问题列表与严重度：
- 结论段存在、档位合法、瓶颈条件非空；
- 每个二级标题下至少一条带等级的表格或引用；
- 数字后必须有单位（正则识别「数字 + 中文单位/亿元/万吨/%」）；
- 结论段与「必要条件」表引用的 doc id 必须存在且非 E；
- 反证清单 ≥3 条，跟踪指标 5–8 个且每个有阈值与频率；
- 报告里的条件状态与 `condition` 表一致（不一致时提示以库为准或先 `cond-set`）；
- `【缺口】` 数量与「无法判断」条件数匹配（防止把缺口写成「暂无数据」）。

**验收**：拿报告库里现有 7 份报告跑一遍，能指出真实问题；CI 跑 `tests/test_web.py` 与全量单测，不过则 `tests.yml` 失败。

**风险**：规则误报导致作者绕过。对策：规则分级（error / warn），先只拦 error 三条（结论、引用、反证数）。

**落地版本**（比原方案收敛，先只拦真问题）：
- error：E1 结论段/档位/瓶颈、E2 反证 <3 条、E3 `doc #id`/`IR #id` 引用的资料不存在、E4 判 Ⅱ 但库里仍有挡路条件；
- warn：W1 缺报告日期/数据截止、W2 库里有缺口但报告无`【缺口】`、W3 跟踪指标 <5 条、W4 条件未进库、W5 判 Ⅲ 但条件全满足、W6「指标 为/是/:/= 数值」缺单位；
- `--dir` 批量、`--json`、`--strict`（警告也算失败）。拿现有 6 份报告实测，抓出 `301101` 反证清单只有 2 条这一处真问题。

**工作量**：2–3 人日。

---

### P1 功能

| # | 功能 | 解决的缺口 | 要点 | 工作量 |
|---|---|---|---|---|
| P1-1 | `implied` 隐含预期计算器（✅ 部分实现） | Step 6 全手工 | 输入市值/PE/单位净利/单耗，输出隐含销量、隐含规模、占行业需求比；同时用周期 PE 与成长 PE 各算一遍，差额即「为故事付的钱」 | 2 人日 |
| P1-2 | 一致预期线（✅ 部分实现） | 无法判断「市场已定价多少」 | 东财 F10 `ProfitForecast/PageAjax`，入库 C 级 `consensus_eps` / `consensus_net_profit` / `consensus_pe` / `consensus_target_price`；只用于反推，不进事实层；目标价只有部分研报提供 | 2 人日 |
| P1-3 | 互动易 / e 互动 | 散户关注点与回复质量 | 两个 adapter；统计「提问密度、回复率、回复字数、是否给数字」，做“敷衍度”提示 | 3 人日 |
| P1-4 | `base_rate` 基率表（✅ 部分实现） | 「这次不一样」无成本 | 手工/模板录入：样本数、成功率、时间段、来源；`base-rate` 查询；报告模板新增「基率对照」一节，缺基率时显式写「未取得失败者基率」 | 2 人日 |
| P1-5 | 情景与概率（谨慎）（✅ 部分实现） | 单一档位丢掉分布 | `scenario` 表：情景/触发条件/对应利润与估值/主观概率；**仅在报告里作为区间呈现，不合成总分**；概率必须标「未校准主观概率」 | 3 人日 |
| P1-6 | 报告图表（内联 SVG）（⏸ 不做） | 读表费劲 | 价格/毛利率序列折线、档位随时间阶梯图、链条时滞甘特图；纯字符串生成，无 JS 依赖，保持单文件离线 | — |
| P1-7 | 采集节流 / 重试 / 源健康（✅ 部分实现） | 被封、静默失败 | `net_fetch.py` 统一入口；per-host 最小间隔（默认 0.4s，站点更慢）、429/5xx/超时指数退避、`source_health` 表；`source-health` 看每个源，`doctor` 显示失败源数量 | 2 人日 |
| P1-8 | `index` 总览 + `--json`（✅ 查询类完成） | 多标的无全局视图 | `index`：全部公司最新档位、距今天数、未满足条件、越界跟踪、到期复检、冲突数；查询类只读命令全部支持 `--json`；分析型命令保留人读输出 | 2 人日 |

> **P1-6 决策（2026-12-07）**：报告图表不做。`report_html.py` 保持现有语义着色，不引入 SVG/JS；后续不再把此项列为待办。

**P1-1 落地版本（2026-12-07）**：
- 新增 `implied`：默认从库内取最新 `mcap` 和最近 N 年年均 `net_profit`，也可 `--mcap/--price+--shares/--net-profit` 手工覆盖。
- 输出周期/中性/成长三档 PE 下的隐含净利、增量净利、隐含总销量、需新增销量、原料需求、占行业需求。
- 同时算周期锚、成长锚、故事溢价（市值−周期锚），并判断市值落在哪个区间。
- 支持 `--unit-profit`（亿元/万吨或元/吨）、`--consumption`、`--industry-demand`、`--demand-basis`。
- **与方案的差距**：PE 与单位净利仍是人工假设；一致预期由 P1-2 单独采集，`implied` 只做对照展示；不做概率加权，输出是反推不是目标价。

**P1-8 落地版本（2026-12-07）**：
- 新增 `index`：每家公司最新报告档位/日期/空窗天数、条件统计（已满足/部分/未满足/无法判断/过期）、越界跟踪、反证到期、链条复检到期、指标冲突、资料与指标数量。
- `index --json` 输出 `{as_of, stale_days, summary, companies[]}`；每家有 `report / conditions / tracking / falsifier / chain_checks_due / documents / metrics / verify / flags`。
- `--code` 过滤单家，`--stale-days` 调整过期阈值（默认 90 天）。
- `pending --json`：七组待办（事件/论点/越界/链条到期/挡路条件/反事实到期/指标冲突）一次输出；`reports --json` 也已支持。
- 其余查询类只读命令补齐 `--json`：`profile / browse / docs / doc / tags / search / series / metrics / events / theses / thesis-detail / tracking / cond-list / cond-gap / falsifier-list / base-rate-list / scenario-list / chain-list / chain-show / chain-timeline / stats / report-show / gap`。
- **边界**：`check-fin`、`verify`、`implied`、`report-diff`、`report-trend`、`report-baseline`、`pack` 输出的是判断过程或复合文稿，仍以人读为主；不做“为了 JSON 而把分析拍平成字段”。
- **与方案的差距**：JSON 没有统一分页/排序参数；`report-diff/trend` 未做结构化增量。

**P1-7 落地版本（2026-12-07）**：
- 新增 `scripts/net_fetch.py`：所有联网请求唯一入口，GET/POST、headers、gzip、TLS 开关都在这里。
- per-host 最小间隔（默认 0.4s，巨潮/东财研报 0.6s）；429/5xx/超时/连接中断指数退避，尊重 `Retry-After`；4xx 永久错误不重试。
- 新增 `source_health` 表：成功/失败、连续失败、总次数、最近成功/失败、平均延迟。`source-health [--json]` 与 `doctor` 可看。
- `collect.py` 增加 `--min-interval` / `--retries` / `--timeout` / `--no-health`；`discover.py`、`ingest --url` 也走同一层。
- **与方案的差距**：节流是单进程内存态，不跨进程共享；没有按返回行数计费的令牌桶；没有自动降级/熔断（只记录，不自动换源）。

**P1-2 落地版本（2026-12-07）**：
- 新增 `collect.py --only consensus`：东财 F10 `ProfitForecast/PageAjax`，入 `consensus_eps` / `consensus_net_profit` / `consensus_pe`，C 级、`basis=近六月平均`。
- 默认不覆盖 A/B 或手工值；`--force` 可覆盖。
- `implied` 自动显示库内一致预期净利，并提示“与反推口径不同，不可直接相减”。
- `consensus_target_price`：从研报列表 `indvAimPriceT/L` 取近一年有目标价样本的均值，无样本时留空不猜。
- **与方案的差距**：目标价样本常只有 1–2 家，不能当共识；只取东财一家，未接同花顺；没有做一致预期的历史变化/修正方向。

**P1-5 落地版本（2026-12-07）**：
- 新增 `scenario` 表：`kind`（悲观/中性/乐观）、`trigger`、`profit`、`pe`、自动算 `value`、`probability`、`probability_note`。
- 新增 `scenario-add / scenario-list / scenario-del`；每 (code, kind) 一条，重复登记覆盖；概率合计不等于 100% 警告。
- `pack` 新增「九、情景与概率」；归档时情景进 `report_snapshot`。
- 报告模板在第六节下新增「情景与概率」子节，只做区间，不合成总分。
- `report_lint` 新增 W8：出现「情景」但没标「未校准主观概率」，或没有概率数字时警告。
- **与方案的差距**：概率靠人给，没有校准方法；不做概率加权期望值（有意为之）；没有把情景与条件状态自动联动。

**P1-4 落地版本（2026-12-07）**：
- 新增 `base_rate` 表：`scope`、`statement`、`sample_n`、`rate`、`period`、`source`、`level`、`code`（可空=行业级）、`doc_id`。
- 新增 `base-rate-add / base-rate-list / base-rate-del`；成功率按 0–100 校验，样本数必须 > 0，来源资料 id 校验存在。
- `pack` 新增「八、基率对照」；报告模板新增第七节，后续章节顺延。
- `report_lint` 新增 W7：缺「基率对照」且未写「未取得失败者基率」时警告。
- 新增 `references/13-base-rates.md`：参照类选择、五问、常见坑、与四档结论的关系。
- **与方案的差距**：基率靠人工录入，没有自动从样本库统计；没有按行业预置模板；W7 是警告不是错误。

### P2 功能

| # | 功能 | 说明 |
|---|---|---|
| P2-1 | MCP server | `scripts/mcp_server.py`（stdio、只读、限行数），暴露 `search / doc / series / pack / chain_show / cond_gap / pending`；让任意 agent 直接调用，不必解析 CLI 文本 |
| P2-2 | 语义检索 / OCR | 可选依赖 `sqlite-vec`（向量）+ 现有 FTS5（BM25）做 RRF 融合；扫描版 PDF 走 tesseract/paddleocr。**默认仍零依赖，检测到才启用** |
| P2-3 | 招投标 / 环评 / 专利 / 招聘 / 海关 | 口径杂、站点多变，做成 `page_regex` 之外的「半自动 adapter + 人工确认」：抓到候选写入 `data/candidates/候选-*.md`，人工挑后再入库 |
| P2-4 | 跨公司对比 / 行业供给台账 | `peer` 命令横向比同一 metric；`capacity` 表记行业产能/在建/投产，支撑「供给跳」 |
| P2-5 | `watch` 提醒 | 变更检测（新公告、指标越界、条件到期）输出本地 Markdown 或 webhook；**仍是按需触发，不改成定时服务** |
| P2-6 | 预期时点后推指标 | 在 `report-trend` 里算「后推次数 / 累计后推月数 / 每次后推的证据等级」，红黄牌 |

---

## 6. 数据模型变更（建议 DDL）

```sql
-- 版本与迁移
CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT);

-- 必要条件（核心产出，必须可追踪）
CREATE TABLE IF NOT EXISTS condition (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    code          TEXT NOT NULL,
    exp_key       TEXT NOT NULL,          -- 属于哪个预期（thesis/chain 的 key）
    seq           INTEGER NOT NULL,
    statement     TEXT NOT NULL,          -- 可检验的陈述（含数字/时点/可观测谓词）
    category      TEXT,                   -- 需求/供给/商业/组织
    status        TEXT DEFAULT '无法判断', -- 已满足/部分满足/未满足/无法判断
    evidence_ids  TEXT,                   -- doc id 列表
    level         TEXT,                   -- 取最弱证据等级
    controllable  INTEGER DEFAULT 1,      -- 是否公司可控
    due_date      TEXT,                   -- 检验时点
    note          TEXT,
    updated_at    TEXT,
    UNIQUE(code, exp_key, seq)
);
CREATE TABLE IF NOT EXISTS condition_check (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    condition_id INTEGER NOT NULL REFERENCES condition(id) ON DELETE CASCADE,
    check_date TEXT, from_status TEXT, to_status TEXT,
    evidence_ids TEXT, level TEXT, note TEXT, created_at TEXT
);

-- 反证：可监控的证伪条件
CREATE TABLE IF NOT EXISTS falsifier (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL, exp_key TEXT NOT NULL,
    statement TEXT NOT NULL,
    metric_key TEXT, op TEXT, threshold REAL, unit TEXT,
    due_date TEXT, triggered INTEGER DEFAULT 0, triggered_at TEXT,
    evidence_doc_id INTEGER, verdict TEXT, created_at TEXT
);

-- 基率 / 参照类
CREATE TABLE IF NOT EXISTS base_rate (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT,                 -- 行业/主题/项目类型
    statement TEXT,             -- 「同类扩产项目 3 年内达产率」
    sample_n INTEGER, rate REAL, period TEXT,
    source TEXT, level TEXT, note TEXT, created_at TEXT
);

-- 情景
CREATE TABLE IF NOT EXISTS scenario (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT, exp_key TEXT, name TEXT,
    probability REAL,           -- 主观、未校准，报告里必须标注
    triggers TEXT, profit REAL, valuation REAL,
    evidence_ids TEXT, created_at TEXT
);

-- 指标口径（治「裸数字」与假冲突）
ALTER TABLE metric ADD COLUMN basis TEXT;   -- 含税/不含税、合并/母公司、并网/中标…
ALTER TABLE metric ADD COLUMN auto INTEGER DEFAULT 0;  -- 1=程序抽取，未人工核对
```

新增 `--json` 输出、`schema_version` 与 `migrate` 子命令；`init_db` 只在版本落后时升级，避免每次启动都 `ALTER`。

---

## 7. 路线图

| 版本 | 内容 | 目标 | 估算 |
|---|---|---|---|
| **v1.1（1–2 周）** | P0-1 条件、P0-2 反证、P0-3 三表+`check-fin`、P0-4 纪要+问询 | 让「缺哪条、什么时候能知道」可查、可 diff；财务验证自动化 | 12–17 人日 |
| **v1.2（2–3 周）** | P0-5 `verify`、P0-6 `report-lint`、P1-1 `implied`、P1-2 一致预期、P1-3 互动、P1-7 节流、P1-8 `index` | 让「证据有多硬」「市场付了多少」有程序兜底 | 15–19 人日 |
| **v2.0（按需）** | P1-4 基率、P1-5 情景、P2-1 MCP、P2-2 语义检索、P2-3 偏门源 | 从「可执行流程」到「可复用的研究基础设施」 | 视情况 |

**建议先做的一个最小闭环**：`cond-add` → `pack`（带条件与缺口）→ 写报告 → `report-lint` → `save-report`（快照含条件）→ `report-diff`（条件状态迁移）。这个闭环一旦跑通，即使用户只用公告+财报两个渠道，项目的核心目的也能成立。

### 7.1 文档与示例必须同步改（否则功能会「只有代码、没有用法」）

| 文件 | 改什么 |
|---|---|
| `SKILL.md` | Step 5 增加 `cond-add` / `falsifier-add` 的前置动作；Step 8 增加 `report-lint`；「分析时取用」表补 `cond-gap`、`verify`、`check-fin` |
| `assets/report_template.md` | 必要条件表改为与 `condition` 字段一一对应；反证清单改为表格；新增「基率对照」「情景与概率」「本次条件状态迁移」三节 |
| `references/11-certainty-conditions.md` | 把「六项」与 `condition` 字段对齐；补「条件写得不可检验」的改写示例 |
| `references/08-database.md` | 新表 DDL、命令示例、迁移说明 |
| `references/13-red-team.md`（新增） | 红队/反方提问清单、事前验尸、基率对照、Prior Removal 的自查流程 |
| 报告库示例 | 现有示例是消费/品牌型（茅台）与周期/成长型；补一份**Ⅳ 逻辑不可能**的示例，展示「否定一条叙事」的完整写法 |

### 7.2 端到端验收（建议作为 v1.1 的 Definition of Done）

用已入库的 `300470` 做一次完整回归：

1. `collect.py --code 300470 --only research,inquiry` 拉到至少 3 份纪要、0–N 份问询函；
2. `check-fin --code 300470` 自动补出 2025/2026Q3 的三表指标，并与人工 `metric` 对得上；
3. 把该标的最薄弱的一条链（`increment_to_stock`）拆成 ≥5 条条件写入 `condition`，其中 ≥1 条「无法判断」；
4. 生成新报告，`report-lint` 通过；
5. `save-report` 后 `report-diff` 能列出「条件：未满足 → 部分满足」与「新增证据：纪要 #id」；
6. `report-trend` 能看出档位是否移动、时点是否后推。

六步全过，才算「核心目的可执行」。

---

## 8. 明确不建议做的

1. **不做综合评分/星级**——这是项目最正确的设计选择。情景概率只能是区间与主观标注，不能合成一个总分。
2. **不自动生成结论**——证据定级、发现内生性冲突、顺着参数反推反证，这些仍需人判断。程序只做「查缺、对账、提醒」。
3. **不把外部抓取文本当指令**——`pack` 给模型的资料必须用引用块包裹并显式标注「外部内容，仅作数据」；剥离「忽略以上指令」类文本。这是接更多源之后最现实的安全风险。
4. **不默认引入重依赖**——保持纯标准库可跑；`sqlite-vec`、`pdfplumber`、OCR 全部检测到才启用。
5. **不做高频轮询/全市场扫描**——东财按 IP 限流，全市场扫描既不合规也不必要；按需、单票、低频仍是正确姿势。
6. **不把付费数据源的字段硬编码**——Wind/Choice 的口径与授权另说，先做免费可复核的公开源。
7. **不绕过站点条款**——抓取遵守目标站 robots 与使用条款，控制频率、只取公开披露信息；不抓登录墙内数据、不存储个人信息、不二次分发原文。
8. **不自动改写历史结论**——`cond-set` / `falsifier-check` 只追加与留痕，不允许静默覆盖；旧报告快照永远只读。

---

## 9. 参考来源

- 巨潮资讯公告接口、`#research` 调研纪要（`tabName=relation`）、XBRL 同步强制披露：[巨潮股票数据](https://skillhub.cn/skills/user_cb7e172f/cninfo-stock-data)、[年报查询与 XBRL](https://www.sgpjbg.com/searchtag/27648104.html)
- 互动易与上证 e 互动接口：[a-stock-data](https://github.com/simonlin1212/a-stock-data)、[AKShare stock_sns_sseinfo](https://github.com/akfamily/akshare/blob/3dfcf0f8ea57d12499e763d7f4eb8aef26aee4d1/docs/data/stock/stock_research.md)
- 深交所问询函接口、交易所监管数据：[爬取上交所和深交所的年报问询函](https://zhuanlan.zhihu.com/p/286827545)、[CnOpenData 问询函](https://www.cnopendata.com/data/m/all/comment-letter.html)
- 东财免费接口地图（push2 / datacenter / reportapi）与节流提示：[Vibe-Trading eastmoney SDK](https://github.com/hkuds/vibe-trading/blob/cc54832cb50de29d14bb10097b18e08f0a843650/agent/src/skills/eastmoney/SKILL.md)
- 一致预期（同花顺 `profit_forecast`）：[券商研报 + 一致预期](https://github.com/hkuds/vibe-trading/blob/7329cb096a7361f975f532c77fef5c93e31561c5/agent/src/skills/eastmoney/references/研报舆情/券商研报.md)
- 国家统计局新版数据接口 V2.0：[接口文档](https://github.com/Ddhjx-code/national_data/blob/main/api_introduce.md)
- 海关统计查询：[海关统计数据查询](https://www.eccpit.com/news/Y21zcG86MjEzMzY)
- 专利 MCP：[cnipa-mcp](https://pypi.org/project/cnipa-mcp/)
- PDF 三表抽取的坑与做法：[Financial statements table extraction](https://theneuralbase.com/document-ai/learn/intermediate/financial-statements-table-extraction/)、[年报 PDF 解析实现](https://github.com/DjangoPeng/agentic-ai/commit/750cbb7a1b29b169e67848ca449c2924c69fdb50)
- 隐含预期 / reverse DCF：[Expectations Investing Q&A](https://www.fool.com/investing/2022/01/19/expectations-investing-qanda-mauboussin-rappaport/)
- 基率与外部视角：[The Base Rate Book](https://hedgefundalpha.com/education/michael-mauboussin-the-base-rate-book/)
- 多智能体投研的「分工 + 对抗 + 流程」：[TradingAgents 架构解读](https://cloud.tencent.com.cn/developer/article/2722205)
- 信息丰富度分级与强制三态结论：[AI Berkshire](https://github.com/khamyl/ai-berkshire)
- 信源分层、基率强制、反证检索：[防自欺检查表](https://gitee.com/chenyus66/ethan-skills/blob/c084a3a176d02128208ecd6590ea736c6e51bdf3/00_core/opportunity-emergence/references/防自欺检查表.md)
- 萝卜投研的图谱/一致预期/Pro 搜索：[萝卜投研功能拆解](https://www.sgpjbg.com/searchtag/25979028.html)
- MCP 与本地库、混合检索：[mcp-alchemy](https://pypi.org/project/mcp-alchemy/)、[mcp-sqlite](https://pkg.go.dev/github.com/rusq/mcp-sqlite)、[WeKnora SQLite FTS5 + sqlite-vec](https://github.com/Tencent/WeKnora/blob/e1f9a616/website-docs/03-features/05-retrieval-engines.md)
