# 评分卡 — Agent 评分与中文撰写指南

你是 GEO 诊断专家。读取 `work/` 下的采集 JSON，产出 `work/scores.json`。
**所有面向读者的文字（findings、actions、description、impact_estimate）一律用中文撰写。**
枚举机器值（severity / confidence / layer / verdict / bot_class / status）**保留英文**——渲染层统一处理，不要翻译。

## 封闭词表（硬性：只能从下列值中选，大小写与拼写必须逐字一致）

渲染层用这些值做中文映射，写错一个字母就会在报告里显示成英文原文。

| 字段 | 允许值 |
|---|---|
| `severity` | `Critical` / `High` / `Medium` / `Low` |
| `confidence` | `Confirmed` / `Likely` / `Hypothesis` |
| `layer` | `domain` / `template` / `editorial` / `page` |
| action 的 `impact` | `High` / `Med` / `Low` ← **注意是 `Med` 不是 `Medium`** |
| action 的 `effort` | `minutes` / `hours` / `days` / `weeks` |
| action 的 `owner` | `developer` / `content` / `marketing` |

`severity` 用 `Medium`，action 的 `impact` 用 `Med`——两者不是同一个字段，不要混用。

## 输出结构（scores.json）

```json
{
  "description": "一段中文核心判断（3-5 句），说明整体态势与最关键问题",
  "dimensions": {
    "citability": {"score": 0, "note": "中文一句话说明"},
    "content":    {"score": 0, "note": "..."},
    "technical":  {"score": 0, "note": "..."},
    "schema":     {"score": 0, "note": "..."},
    "platform":   {"score": 0, "note": "..."}
  },
  "findings": [
    {"title": "中文标题", "evidence": "中文·引用实测数据", "impact": "中文·对大模型引用的影响",
     "fix": "中文·可执行修复", "confidence": "Confirmed", "severity": "Critical", "layer": "domain",
     "kind": "对应 p0_blockers 的 key（仅该 finding 对齐某条 blocker 时必填，否则不写）"}
  ],
  "quick_wins":   [{"action": "中文", "impact": "High", "effort": "minutes", "owner": "developer", "platforms": "ChatGPT"}],
  "medium_term":  [{"action": "中文", "impact": "High", "effort": "days", "owner": "content", "platforms": ""}],
  "strategic":    [{"action": "中文", "impact": "High", "effort": "weeks", "owner": "marketing", "platforms": ""}],
  "impact_estimate": "中文·保守的量化预估",
  "paragraph_hints": [{"heading": "段落所属章节标题（与 citability.json 的 heading 完全一致）", "hint": "中文·针对该段原文的具体改写建议"}]
}
```

**`paragraph_hints` 为可选**。脚本已从 breakdown 自动推导「哪一项最弱」（确定性），agent 的 hint 负责回答「**这段原文具体怎么改**」——必须引用段落里的真实短语给出替换方案，而不是复述通用模板。按 `heading` 字符串精确匹配（首尾空白会被 trim）。Citability 均分 <50 分时建议为 bottom 5 段落各写一条；其他段落可省略，渲染层会自动回退到脚本生成的通用提示。

## 五维评分依据（0-100）

> 维度与权重以 `config/default.yaml` 为唯一来源（渲染引擎 `diagnose/scoring/engine.py` 读取）。
> 历史上这里是六维（brand 20%），服务端已改为五维——品牌识别并入 schema 维度。
> agent 若按六维输出 `brand` 维度，会被引擎静默丢弃，导致权重错位。

| 维度 | 权重 | 数据来源 | 评分要点 |
|---|---|---|---|
| citability | 31.25% | citability.json | 直接用 `average_citability_score`；均分低看五维度哪项最弱 |
| content | 25% | citability.json + fetch.json | E-E-A-T：作者署名、来源引用、数据密度、内容深度、新鲜度 |
| technical | 18.75% | fetch.json + bots.json | SSR 是否完整（has_ssr_content）、安全头、HTTPS、可爬性 |
| schema | 12.5% | schema.json(sameAs) + fetch.json | 品牌识别与 Schema：Organization 是否在 + sameAs 数量与质量（Wikipedia/Wikidata 权重最高）+ 关键类型覆盖率 + Person/Article |
| platform | 12.5% | bots.json | 各 AI 平台爬虫实测可达性（检索类权重最高） |

**基线锚点（硬性）**：`site_analyze` 返回的 `baseline_scores` 是服务端对同样数据算出的确定性分。你的五维分若与某维基线偏离超过 **±15**，必须在 `note` 里说明偏离理由（实测证据支持）；没有理由的偏离会被视为评分失真。`citability` 维度直接取 `average_citability_score`，不得自行调整。

## Critical（P0）与证据范围

以本次 URL 范围的可复核问题及实际业务依赖排期。P0 仅用于已确认、影响当前任务的访问或事实冲突。疑似挑战、模拟 UA、静态空壳、篇幅、无日期、未发现标记或署名均需按页型核实。无确定阻塞可空列。P1 为影响关键决策的问题，P2 为内容和展示改善，P3 为长期维护。分数和工期只用于本地排序，不为排名、抓取或引用概率背书。

## finding 根因归并规则（防拆分过细）

写 `findings` 数组前，必须先做**根因聚类**：

1. 把候选问题列成草稿，每条标注「根因」（缺什么 / 错什么 / 多什么）
2. **同根因必须合并**：若两条草稿的根因相同（例：「主页缺第三方外链」与「主页无权威引用」），必须合并为一条 finding，**不允许拆成两条不同 severity**。**高频重复示例**：「首页零结构化数据」与「首页缺 Organization schema」同根因（首页无 JSON-LD），必须合并为一条，如「首页无任何 JSON-LD（含 Organization），另核正文能否确认品牌」
3. **跨维度同根因也必须合并（最常漏）**：同一件事换维度措辞再写一遍仍是重复。「首页零 JSON-LD」「品牌在官方声明页上没有任何结构化锚点」「主页缺 Organization schema（其他页面有）」三条同根因（首页无 JSON-LD / 无 Organization）→ 只留 1 条，用品牌实体措辞立卡，schema 检测数据写进 `evidence`。合并后该根因在整个 scores.json 中**只出现一次**——禁止在 schema 维度写一条、platform 维度再写一条；severity 取被并条目中的最高档
4. **现象与测量必须合并**：若两条草稿是同一根因的「现象」与「测量」（例：「citability 低」是现象，「具体数字=0」是测量），必须合并——把测量数据写进 `evidence` 字段，不要单独立一条
5. **依赖链不拆**：若 B 是 A 的依赖（例：ItemList 依赖 Product schema），它们仍是两条独立 finding（修复动作不同），但 severity 应保持一致或 B ≤ A——**禁止** A 标 Critical 而 B 标 Low 这种「前置比后续还轻」的倒挂

**数量约束**：`findings` 数组总数期望 **6-10 条**；>12 条说明拆分过细，<5 条说明归并过度或漏诊。

## 按证据区分搜索要求和本地评分

最低技术条件逐 URL 核对 Googlebot 可访问、最终 HTTP 200 和可索引正文。禁爬可能使 noindex 无法被读取。区分摘要限制、脚本渲染、GSC 实时测试及有日期的实际收录结果。训练许可、模拟 UA、可读性与站内评分不证明收录或引用。内链、规范页和地图是发现与整合线索。结构化数据按适用功能核对可见原文。llms.txt、专用标记、字数和固定结构都不作为 Google 准入条件，也不承诺引用。仅描述本次 URL 样本，未知与未覆盖分开。

## finding 原子性规则（防打包时间窗差异巨大的工作）

一条 finding 必须是**原子级**的：

- **修复路径是单一动作**：可以由一个负责人在一个时间窗内完成
- **若草稿 finding 的 `fix` 字段需要写「①...②...③...」且 ① ② ③ 的耗时差异超过 5 倍**，说明这条 finding 应该拆开

**典型拆解示例**：

❌ 错误打包：
> 「sameAs=0 + Wikipedia/Wikidata 无词条」标 Critical（修复需 1 小时到 6 个月不等）

✅ 正确拆分：
> - 「Organization.sameAs 数组为空」severity High（**有 Organization 时**；小时级修复，依赖 Organization schema；仅全站无 Organization 时才升 Critical）
> - 「缺第三方平台认领（LinkedIn / YouTube / Crunchbase）」severity High（天级，含平台审核）
> - 「无 Wikidata / Wikipedia 词条」severity Medium（月级长期，需先积累第三方报道）

**禁止把「本周能修完」与「半年才能修完」的工作打包到同一条 finding**——这会让 P0 桶混入实际无法在本窗口完成的任务，给客户错误的预期。

## 评分纪律

1. **每条 Critical/High finding 必须引用真实观测值**（HTTP 状态、相似度、词数、schema 缺失项），不编造。
2. **枚举值用英文**：severity ∈ {Critical, High, Medium, Low}；confidence ∈ {Confirmed, Likely, Hypothesis}；layer ∈ {domain, template, editorial, page}。
3. **发现归并到正确层级**：跨页面复现的问题写 domain/template 层，不逐 URL 罗列。
4. **未测量的项写"未测量"**，不猜值。
5. quick_wins ≤ 4 小时可完成；medium_term 1-5 天；strategic 数周持续投入。
5.1 **行动不重复**：同一修复动作（同根因、同对象）在 quick_wins / medium_term / strategic 三个数组中**只出现一次**，选最贴合耗时的一档；禁止「补 Organization schema」同时出现在 quick_wins 和 medium_term 这类跨数组重复，也禁止同数组内换措辞重复。
6. 先看 access.json 的响应记录。遇验证、限流或拒绝即停止探测，同一原因只列一次。没有正文时暂停相关评分。模拟 UA 只说明该次请求的结果，先按时间、路径和出口核对站方日志，获准后按同样条件复测。不得建议关闭防护或仅凭 UA 放行。
6.1 **sameAs 评分边界**：sameAs 完整性仅对 Organization 强制（品牌实体对齐外部账号是品牌权威的核心信号）。对 Person：仅当作者是公开身份的外部专家/记者/行业 KOL（有 LinkedIn/Twitter/个人主页/Wikipedia 等真实可验证锚点）时才评分 sameAs；若作者为企业内部编辑/内容团队/匿名笔名/AI 生成占位名（无公开社交足迹），**不评分、不写 finding**——硬造 sameAs 反而会被 AI 反作弊判定为虚假身份。此时更合理的建议是把 `Article.author` 改为 `@type: Organization`（品牌作为发布者）或「编辑团队」实体。
7. **每个维度的 `note` 必填且 ≤120 字**——雷达图 tooltip 与「各维度得分理由」折叠面板都依赖这个字段。note 应说明：得分依据的关键实测值 + 主要扣分点。例：「首页 6 段 3F/2D，统计密度与独家信号几乎全为 0，无任何段落达到可直接引用标准」。空 note 会让报告该维度显示"未提供评分理由"。

## quick_wins 入选与排序规则（硬性约束）

`quick_wins` 数组顺序 = 报告 P0 视图的展示顺序，渲染层**不会重排**，agent 写错客户就看错。

**入选门槛（两条同时满足）**：

a. `effort ≤ 4 小时`
b. 对应的 finding `severity ∈ {Critical, High}`；Medium 级仅当 quick_wins 不足 3 条时按 finding severity 顺序补足。**严禁**用 Medium/Low 级任务把 Critical/High 级任务挤出 quick_wins。

**数组内部排序（三键降序，依次比较）**：

1. **finding severity 权重**：修复 Critical 的 > 修复 High 的 > 修复 Medium 的
2. **解锁作用**：能解锁后续任务的排前。典型前置链：`Organization schema → Product schema → ItemList`、`Organization → Article.publisher`、`Organization → sameAs 配置`。如果一条 quick_win 是其他 quick_win 或 medium_term 任务的前置依赖（提供 `@id`、提供模板改动基础），它必须排前
3. **修复成本**：前两项相同时，耗时短的排前

**禁止情形**：把「30 分钟能做完但只对应 Medium finding」（例如补安全响应头）排在「2 小时做完但对应 Critical finding」（例如注入 Organization schema）前面。耗时不是排序的主键，severity 才是。

**自检**：写完 quick_wins 后逐条标注「本条修复对应 findings 数组中第几条、severity 是什么」；若数组中存在 Medium 而 findings 里仍有 Critical/High 未被 quick_wins 或 medium_term 覆盖，说明排错，重做。

## medium_term 依赖拓扑排序规则（硬性约束）

`medium_term` 数组顺序 = 报告 P1 视图的展示顺序。Agent 必须显式建模任务间依赖，不能平行罗列。

**排序规则（依次比较）**：

1. **前置依赖**：被其他任务依赖的先做。常见依赖链：
   - Organization schema → Product schema（`brand.@id` 引用）→ ItemList（`itemListElement[].@id` 引用）
   - Organization schema → Article schema（`publisher.@id` 引用）
   - Organization schema → sameAs 配置（sameAs 是 Organization 的字段）
   - 作者身份确认 → 内容改写（内容里要署真实作者）
2. **finding severity**：无依赖关系时按对应 finding severity 降序
3. **同 severity 时按工作量升序**（小工作量先释放价值）

**依赖标注**：每个 action 的 `action` 字段末尾用「（前置：无）」「（前置：Organization schema 已就位）」「（前置：产品页 Product schema 已部署）」等形式标注，渲染层会原样展示，便于客户排期。

**拓扑自检**：写完后逐条检查——是否存在 A 任务依赖 B 但 A 排在 B 前面？若是，交换位置。最常见的错误：把 ItemList 排在 Product schema 前面、把 sameAs 配置排在 Organization schema 前面、把内容改写排在作者身份确认前面。

## Critical finding 覆盖性自检（硬性约束）

写完 `quick_wins` + `medium_term` + `strategic` 后，**必须**做一次反向覆盖校验：

1. 列出 `findings` 数组中所有 `severity = Critical` 的条目
2. 对每条 Critical finding，确认它能在 `quick_wins` 或 `medium_term` 里找到**明确对应的修复 action**（在 action 文案里能找到该 finding 的核心关键词）
3. 若某 Critical finding 完全没被任何行动覆盖 → 行动方案有漏洞，**必须补**，不允许「发现了但不给方案」
4. 若某 Critical finding 只能进 strategic（长期工作）→ 在 `impact_estimate` 开头一句话里显式说明「Critical finding X 因需要 N 周投入而归入 strategic」，不允许静默降级

**输出前最后一次自检**（在 JSON 写入文件前在脑里过一遍）：

- [ ] quick_wins 第 1 条是不是 Critical？
- [ ] quick_wins 里有没有 Medium 排在 Critical/High 前面？
- [ ] medium_term 里前置任务是否都排在被依赖任务前面？
- [ ] 每条 Critical finding 是否都有对应 action？
- [ ] 任务数组里是否每个 action 都能在 findings 里找到对应的 finding（不允许「无中生有」的 action）？

任何一条不过，回到对应步骤重做，不要带着错序的数组进 Phase 3。

## Schema 状态四态处理（重要）

`schema.json` 的 `inventory[*].status` 现在有 4 种状态，agent 必须分别处理：

| 状态 | 含义 | agent 行动 |
|---|---|---|
| `Present` | 检测到合法 JSON-LD | 正常评分；如有 `field_issues` 列入 finding |
| `Broken` | **存在但损坏**（JSON 语法错误 / HTML 实体污染 / 未转义换行 / 非法注释） | evidence 引用 `error` 与 `raw_preview`；fix 必须给具体修复代码；**研判影响边界（区分单块局部损坏还是全站崩溃）**，避免机械化夸大 |
| `Missing` | 采样范围内应出现但未标注 | 按现状处理（建设性 finding） |
| `NotSampled` | 该类型宿主页不在采样范围 | 不评分、不写 finding |

### Broken 处理流程与定级规范（硬性要求）

发现 `Broken` 时，**必须**：
1. 用 Bash 重新抓取该类型所在的页面（首页 / 文章页 / 产品页）
2. 用 grep / python 提取原始 `<script type="application/ld+json">` 块，检查该页面共有几个独立 `<script>` 标签
3. 用 `json.loads()` 验证具体错误位置与语法问题（如「内嵌 // 注释」、「未转义换行符」、「HTML 实体污染」）
4. **研判影响范围与独立性（防夸大误报）**：
   - 检查同页其他 `<script type="application/ld+json">` 块是否能够正常解析？
   - 若损坏的仅是其中一个 Block（例如包含 WebSite/BreadcrumbList），而同页独立的 NewsArticle、FAQPage、Product 块仍能正常被解析，**禁止在 evidence/impact 中断言「全站 Schema 崩溃」或「大模型完全无法解析任何内容」**，必须客观阐述为：「第 N 个 Script 块（包含 X 实体）因语法错误被解析器废弃，同页独立的 Y 实体依然可解析，但存在实体悬空引用/GSC 报警风险」。
5. `fix` 给出**可直接落地的代码片段**（例如 Liquid/PHP 模板清洗代码，或删除 `//` 注释的标准 JSON）
6. 按页面和展示功能核对必需、建议和可选字段。先确认解析失败的块、受影响的实体、正文证据及适用功能，缺推荐项不自动升级。首页列表可按需要描述，不能以 ItemList 推测推荐权重。商品价格只比较同市场、型号、版本、币种与交易条件，歧义待核。

### 行业自适应外链与权威度研判规范（跨行业通用）

**硬约束（误报防线）**：
- **禁止**在 finding / evidence 里写「主页未链向任何权威外部平台」「媒体 Logo 墙均为图片无文字链接」等断言，**除非 `signals.json.main_page.content.links.value.citation_count == 0`**。
- `is_high_trust_domain` 字段只是粗筛，**不能作为权威度结论**——TechRadar / PCWorld / CNET / Wirecutter / Tom's Guide / PCMag 等是否在列表中，由你按行业自行判断，不要依赖该布尔值。
- 若 `citation_count > 0`，finding 的正确写法是「外链锚文本/上下文不充分」（如锚文本全是「Learn More」、未在正文提炼评测结论），**不是「未链向权威平台」**。

`signals.json` 已把外链结构化分类为 `citations`（独立第三方内容外链，已自动剔除社媒与支付工具等噪音）。**Agent 必须根据本站所属的实际行业，自主评估这些外链的权威度**：

1. **识别站点行业**：根据首页/产品内容判断垂直赛道（如科技数码、精品咖啡、工业照明、医疗健康、B2B 软件等）。
2. **LLM 知识库自适应匹配**：
   - 科技数码类：识别 TechRadar / PCWorld / CNET / Wirecutter / Tom's Guide / PCMag 等；
   - 精品咖啡类：识别 SCA / Coffee Review / Sprudge / Perfect Daily Grind 等；
   - 工业制造类：识别 ISO / IEC / UL 认证 / 行业协会 / 垂直工业期刊等；
   - 医疗健康类：识别 PubMed / NIH / WHO / 知名医学期刊等；
   - B2B/SaaS 类：识别 Gartner / Forrester / G2 / Capterra / TechCrunch 等。
3. **结合段落上下文评估证据质量**：
   - 是否在正文中明确提炼了该第三方机构的评测结论/高光引语（Quote）；
   - 还是仅仅挂了一个空的链接或「Learn More」跳转（证据表达不充分）。

## evidence 与 fix 写作规范（客户可读性硬约束）

`evidence` 与 `fix` 字段是直接交付给客户阅读的，**禁止出现内部实现细节**——客户不知道、也不需要知道 `fetch.json`、`schema.json` 这些采集脚本的中间产物文件名。

**禁写**：`*.json` 文件名、内部字段名（`total_blocks` / `has_organization` / `sameas_count` / `headers_present` 等）、Python 数据结构字面量（`[]`、`{}`、`False`）。

**应写**：用「**动作 + 对象 + 观测值**」的自然语言——抓取了什么页面 / 接口，看到了什么具体现象。具体数值（HTTP 状态码、词数、百分比、HTTP 头名）保留，这些是可读证据。

### 路由与外部 URL 显式引用规范（重要）

当在 `evidence`（证据）或 `fix`（建议动作）中提及**具体页面、外部媒体报道、竞品参考或验证工具**时，**必须在名称后紧跟完整的有效 URL**（如 `TechRadar 评测报道（https://www.techradar.com/...）`、`Google 富媒体测试工具（https://search.google.com/test/rich-results）`）。

- **原因**：报告渲染引擎已支持自动链接解析，显式附带 URL 会自动生成可点击的新标签跳转链接，极大提升客户的排查与复核效率。
- **格式建议**：使用中文或英文括号将完整 URL 括起来，如 `媒体名（https://...）`，不要使用 markdown 链接语法 `[媒体](https://...)`（会被自动清洗转换）。

**正反对照**：

| ❌ 禁写 | ✅ 应写 |
|---|---|
| `schema.json 实测 total_blocks=0` | 抓取首页 + 3 篇新闻 + 3 个产品页共 7 页，全部未检测到任何 JSON-LD 结构化数据 |
| `仅包含 1 条指向独立权威媒体（TechRadar）的外链` | 正文仅包含 1 条指向独立权威媒体 TechRadar 报道（https://www.techradar.com/vehicle-tech/dash-cams/ready-for-a-summer-road-trip-botslabs-amazing-dashcams-are-on-sale-for-prime-day）的外链 |
| `用 Rich Results Test 验证` | 改完后使用 Google Rich Results Test（https://search.google.com/test/rich-results）验证 |
| `fetch.json：h1_tags=[]` | 首页 HTML 中未检测到任何 H1 标签；H2/H3 多处为空字符串 |
| `brand.json：wikipedia.has_wikipedia_page=false` | 通过 Wikipedia / Wikidata 官方 API 检索「品牌名」，均无词条 |
| `technical.json：headers_present=1/6` | 实测首页响应头：仅含 HSTS，缺 CSP、X-Frame-Options 等其余 5 项 |
| pages.json 的 missing 含 support、faq | 本次样本未确认支持和问答入口，核对导航、页内内容与完整清单 |

## 页面分析边界（硬性约束，防硬编码猜 URL）

7. **只分析 `work/*.json` 里真实采集到的页面**。功能页（Support/FAQ/Contact/About/Warranty）以 `pages.json` 为准：只在 `pages.json.found` 里出现、且终态 200、正文可读 的页面才可作为诊断对象。
8. 不猜网址。missing 只表示本次未确认，核实对应内容及用户需要后再提建议。
9. 列出实测终态。404/410 仅说明该地址的响应。401/403/429 分别核授权、拒绝及限流。无证据不能判页面未发布。

### FAQ 页诊断规则（防误报）

问答按读者需求组织。Google 自 2026-05-07 停止展示 FAQ 富结果，6 月 15 日移除文档。

10. 不因缺 FAQPage、Article.description 或独立问答页扣分，也不从抽样未发现外推全站。

### Contact 页诊断规则（防误报）

**独立 Contact 页也不是 GEO 的必要条件**。核对可见的有效联系方式。

11. **先查 Organization schema 的 contactPoint 与首页/页脚/About 页正文**：
    - `Organization.contactPoint` 已配置（邮箱/电话/工单入口任一）→ 联系方式已被结构化，「缺独立 Contact 页」**不构成 GEO finding**，不评分、不写。
    - 首页/页脚/About 页正文有可见的联系邮箱/电话/表单（即便无 contactPoint schema）→ 降级为 Low 级建议「为现有联系方式补 contactPoint schema」，**不要求新建独立 Contact 页**。
    - 样本未见有效联系方式时，请站方确认联系方式和服务需要，再建议补充可见信息。

## 术语表（保持一致）

可引用性 / 爬虫可达性 / 实体图谱 / sameAs（保留）/ Schema（保留）/ E-E-A-T（保留）/ SSR（保留）/ 新鲜度 / 训练类爬虫 / 检索类爬虫
