# stock_business_prospect_skill

一个用来回答**「这家公司将来会不会真的走到那一步」**的技能。不做评分评级，只做三件事：把资料搜集齐、标出证据有多硬、检验「预期 → 必要条件 → 是否齐备」这条链断在哪一环。

配套一个纯标准库的本地 SQLite 资料库，所有结论都能追到原文。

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
  collect.py                按需采集：公告、定期报告 PDF、行情价格
  discover.py               多渠道发现：公告全文检索、搜索引擎、公众号、RSS
  report_html.py            报告渲染：Markdown 源 → 单文件 HTML（深色封面/结论卡/表格着色/目录）
data/
  sources.toml              采集配置（公司段全部可选，只给代码也能跑）
  prospect.db               本地资料库（不入库，自己攒）
report/
  src/*.md                  写作源（Markdown）
  *.html                    交付文件（渲染产物，样式的唯一实现）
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
assets/report_template.md   报告模板（只管章节骨架，样式在渲染器里）
examples/                   完整示例（贵州茅台 600519，含渲染好的 HTML）
```

## 快速开始

```bash
cd scripts

# 1. 建库 + 建档
python3 prospect_db.py init
python3 prospect_db.py company --code 600328 --name 中盐化工

# 2. 按需采集（公告全文 / 定期报告 PDF / 期货价格）
python3 collect.py --code 600328 --dry-run     # 先看会拉什么
python3 collect.py --code 600328

# 3. 多渠道补料（先体检哪个渠道今天通）
python3 discover.py --engine-check
python3 discover.py --code 600328 --engine so,cninfo_ft

# 4. 随手存：链接 / 文件 / 截图文字
python3 prospect_db.py ingest --code 600328 --url "https://mp.weixin.qq.com/s/xxx"
python3 prospect_db.py ingest --code 600328 --path ~/Downloads/某研报.pdf --type research

# 5. 看存量、看缺什么
python3 prospect_db.py browse --code 600328    # 渠道分布 + 证据等级分布
python3 prospect_db.py pack --code 600328      # 抽成素材包，写报告前先读这个
python3 prospect_db.py gap --code 600328       # 空窗体检：上次跑到今天，该补什么

# 6. 链条诊断
python3 prospect_db.py chain-show --code 600328   # 缺哪跳、最弱跳、总时滞、内生性冲突

# 7. 写报告：先写 Markdown 源，再渲染成 HTML
python3 report_html.py --md ../report/src/600328-中盐化工-商业前景.md   # → ../report/600328-….html

# 8. 报告归档与多版比对
python3 prospect_db.py save-report --code 600328 --path ../report/600328-中盐化工-商业前景.html --verdict Ⅲ --changed-why "半年报低于预期"
python3 prospect_db.py report-trend --code 600328  # 多版轨迹：档位是否反复横跳、论点是否始终未变

# 9. 环境自检 / 备份恢复
python3 prospect_db.py doctor
python3 prospect_db.py export --code 600328 --out /tmp/600328.json
python3 prospect_db.py import --in /tmp/600328.json
```

> 所有命令均可把 `python3 prospect_db.py` 换成 `python3 scripts/prospect_db.py`，前提是当前目录为技能根目录。若从其他目录运行，请先 `cd <技能目录>` 或使用绝对路径。

## 报告长什么样

交付物是**单文件 HTML**（`report/<代码>-<简称>-商业前景.html`），不是 Markdown：断网能看、能转发、能直接打印成 PDF，样式不依赖任何外部资源。

排版是渲染器根据内容语义自动给的，不需要手写 HTML：

- 深色封面（公司名 + 代码 + 报告日期/数据截止/判断目的），结论档位做成贴在封面下沿的卡片，**结论与瓶颈条件永远在第一屏**；
- 表格里 A/B/C/D/E 证据等级、已满足/未满足条件状态、Ⅰ/Ⅱ/Ⅲ/Ⅳ 档位自动上色成药丸——一眼能看出"哪条是 A 级、哪条没满足"；
- 左侧目录随滚动高亮；窄屏自动收成单列，宽表横向滚动；
- `【缺口】` 自动标红：**看不见缺口，就会把缺口当成结论**。

Markdown 源保留在 `report/src/`，是为了改稿和 diff；样式只在 `scripts/report_html.py` 里实现一次。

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
python3 -m unittest discover -s tests -v
```

## 依赖

- Python 3.11+（使用标准库 `tomllib` 读取采集配置；低版本会退回空配置）
- 标准库即可运行；抽取 PDF 正文需要系统有 `pdftotext`（poppler-utils），没有则跳过 PDF 正文、保留原件路径

## 注意

- 默认库固定在技能目录 `data/prospect.db`。如果技能安装在只读目录，请先 `python3 scripts/prospect_db.py doctor` 检查，或用 `--db` / `STOCK_PROSPECT_DB` 指向可写位置。
- `data/prospect.db` 与 `data/pdf/` 不入版本库：体积大，且多为第三方公告原文。clone 后是空库，按需自己采。
- 搜索引擎是弱依赖，同一 IP 连续请求会被拦。设计上「接口优先（巨潮/东财）、搜索兜底、手投永远可用」，任一渠道失效不中断整轮。
- 网络抓取默认校验 TLS 证书；只有显式 `--insecure` 才关闭校验，仅用于排障。
- 本项目是研究工具，不构成投资建议。
