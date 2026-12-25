# site-diagnosis-zh — 中文官网 GEO 诊断报告生成器

输入一个 URL，输出一份带图表的单文件**中文** HTML 诊断报告。自包含、零 API key、可在 Claude Code / Codex / 任意能跑 Python 的 agent 环境使用。

## 选择检查范围

`audit` 默认按标准模式运行。已有采集目录直接复用，输出写进新的空目录。三种模式都生成独立的中文 `report.html` 和可追溯的 `audit.json`。

| 使用场景 | 输入和范围 |
| --- | --- |
| 只检查这一页 | `--mode page` 只核指定页面。输入完整 HTML 时自动使用单页。没有真实地址时不比较 URL，正文片段不检查模板缺项。 |
| 诊断官网 | `--mode standard` 复用原有技术、爬虫、结构化数据和内容评分。已有 `scores.json` 仍可参与原有维度评分。 |
| 深度诊断 | `--mode deep` 增加地图样本分布、重定向链、语言回链、分享预览、信任页、授权子域及可选的离线性能结果。 |

```bash
python report.py audit --request '只检查这一页' --html page.html --url https://example.test/guides/light --intent '如何挑选阅读灯' --page-type Article --out check-page
python report.py audit --work work --out check-site
python report.py audit --request '深度诊断' --work work --lighthouse lighthouse.json --out check-deep
python report.py audit --mode page --url https://example.test/ --responses samples.json --out check-access
```

`--request` 只选择范围，不能授权联网。“只检查官网首页”限定为单页，“不要深度检查，只做标准官网诊断”选择标准。“官网检查，限此一个页面”“请检查官网给定的这条链接”和“官网诊断，单链接”都只请求指定地址，最多一次。联网时，站级请求要写明检查对象和操作，例如“诊断官网”或“深度检查官网”。系统先检查整条请求。只写“官网”、范围不明确、链接仅供参考、要求暂停采集或等待确认时，即使带上单页地址和 `--allow-network` 也会在首次请求前退出。省略 `--request` 和 `--mode` 仍使用标准模式。自然语言禁止模拟 UA 时，即使传入 `--probe-bots` 也会在采集前拒绝。联网范围不明确时，请分别指定目标和模式。URL、搜索意图和组织官网分别使用 `--url`、`--intent`、`--organization-url`。逐项核对 slug、标题、正文和 Schema，语义、实体身份及事实冲突由人确认。站点地图按 URL 去重，页型由路径估计，数量不代表收录量。卡片的回退值只表示存在候选标签。

### 已有响应

`--responses` 读取同一批已脱敏的响应数组。每个 URL 只使用首个非模拟样本解析页面，保留模拟 UA 对照。使用完整静态 HTML。可选的 `bytes` 应填实测字节数，缺失时按所给文本的 UTF-8 长度计算。样本时间缺失时保持未知。

```json
[
  {"url":"https://example.test/","observed_at":"2026-01-01T12:00:00Z","ua":"Browser","status":202,"headers":{"sg-captcha":"challenge"},"text":"<meta http-equiv='refresh' content='0;url=/.well-known/sgcaptcha/'>"},
  {"url":"https://example.test/","ua":"ExampleBot","simulated":true,"status":429,"headers":{"retry-after":"60"}}
]
```

先判读响应再提取正文。验证跳转、专用响应头、验证指令和独立正文要一起看。验证或登录操作说明不计作正文。可见字符数、验证判读和节选共用静态文本提取规则。行内标签不自动插入空格，连续的普通空白按一个空格处理。段落、换行和表单保留分隔，节选按块换行。单独的 `aria-hidden="true"` 只影响无障碍树，视觉上可见的文字仍计入正文和可引用段落。设置了 `visibility:hidden` 或 `opacity:0` 的块仍占据布局，移除文字后保留块的分隔。可引用段落也沿用这个边界。透明行内片段、带 `hidden` 的子树和 `display:none` 不会在词中插入空格。

静态提取排除带 `hidden` 属性或内联样式明确隐藏的子树。原生 `<input type="hidden">` 不占位，类型名按 ASCII 忽略大小写。它不会切断两侧的词或提示句，字段值不参与判读。可见输入框仍会分隔流程提示。常见的隐藏声明包括 `display:none`、`visibility:hidden` 和 `opacity:0`。按属性名和字面值检查内联声明。自定义属性、注释或字符串里提到的隐藏声明不生效。同一属性多次声明时，在能识别的值中优先采用带 `!important` 的声明，优先级相同则采用最后一条。外部样式表、变量替换、继承覆盖和脚本改变的显示状态需在浏览器中核实。

内联透明度设在表单、祖先或内部文字容器上时，透明文字均不参与可见字符计数、正文节选或段落评分。表单中不可见但仍占位的验证指令只提供辅助信号。先核对页面可见的等待或浏览器设置提示，再提取表单内的独立正文。直接写在表单里的提示和由行内标签拆开的提示也参与判读。按钮、字段标签和选项不充当单独的流程提示，输入值不作为验证依据。有验证信号和可识别的可见流程提示，且没有独立正文时，报告会标记疑似挑战并停采。单独的透明提示或普通计时步骤不会触发这项判断。

表单有时包住整篇文章。检查时保留其中可见的文章、章节和段落，排除字段、选项和按钮等控件。可见字符数描述页面文字，正文节选和引用另行过滤控件与已识别的操作提示。独立短文在控件前后都可保留，末尾可以省略句号。遇到验证或登录时，按句区分浏览器设置、账号操作、跳转说明和独立内容。同段出现的烘焙步骤或家居说明仍保留在节选中。即使标题普通且没有挑战脚本，验证控件外只剩可识别的浏览器设置说明或等待提示时，也会标为疑似挑战并停采。有独立动作的计时步骤可保留。遇到验证流程说明时，过短的残余文字不足以恢复检查。整页验证提示旁只有跳转说明或含义不明的短句时，暂停采集和评分。静态 HTML 无法确认的布局需人工核对。旧记录即使去掉了查询参数，入口自身的明确验证响应头仍会阻止评分。单独的状态码、CDN 标记、短页或局部表单不能证明整页被拦。遇到挑战、疑似挑战、拒绝或限流就停止请求。无法核实入口页时暂停站点评分，单独检查同批已提供的可读内页。未测项目不扣分。模拟请求不能证明平台爬虫实际受阻。按时间、路径和出口查站方日志，获准后同条件复测。

### 核对报告

站级报告的前置判定和行动清单共用阻塞记录。点击横幅可查看每项证据和建议。确定阻塞列在 P0 下，疑似项单列复核，已有对应行动时可继续查看附录。首页响应、正文词数或结构化数据记录不完整时，前置条件标为待核，同时保留已有的确定或疑似阻塞。缺少结构化数据字段与检查后返回空列表含义不同，只有后者能证明该次提取结果为零。手机上的可引用性五维图按行显示完整名称和均值，段落预览可直接换行阅读。

### 联网与隐私

单页请求可写“检查指定网址，允许现在联网”，仍须传入 `--allow-network` 和指定的 `--url`。单独的时间词不代表授权。请求中同时要求等待确认或暂缓时，命令在访问前退出。

- 默认离线。站点获准后才可运行 `python report.py audit --mode standard --url "$URL" --allow-network --out check-live`。单页不跟随跳转。站级只访问同主机的公开地址，逐跳核对协议、主机和公网解析，最多五跳。每个采集范围最多 64 次请求，单个响应最多 5 MB。可用 `--cache-dir` 复用同一批缓存。缓存不自动过期。
- `--probe-bots` 仅用于另获授权的原有站级 UA 模拟。深度模式使用 `--check-trust` 核对发现的同主机隐私和服务条款链接，使用可重复的 `--subdomain https://docs.example.test/` 逐个指定下级主机的页面。离线输入只读已有证据。禁止猜测子域、跟随验证页或访问带凭据的 URL。
- `--lighthouse` 只导入已获准的 Lighthouse 或 PageSpeed JSON，核对测量地址、设备和时间。本工具不向性能服务传网址，不发起付费请求。缺数据、失败响应或地址不同均为未测。
- 先按原始 URL 区分样本，再在响应对照中去掉查询和片段。离线响应按地址编号，允许同路径的不同样本分别显示。输出前按字段递归处理链接、规范地址、JSON-LD 媒体地址和分享卡片，去掉绝对地址、相对地址和纯查询引用中的参数。带参数的请求和检测到参数链接的原始 HTML 仅在进程内复用。正文保留原文，不能把报告或缓存当作已完全脱敏的文件。只展示允许的关键响应头。原始工作目录、缓存、页面摘录与报告仍可能包含敏感内容，分享前须逐项审查。
- 初始请求和每次跳转前都核对目标。跳到验证或登录路径时不再跟随，隐私页跳到登录地址或直接显示登录表单且没有独立正文时，标为待核并停止后续请求。站级采集将深度阶段的观测和停止状态保存在 `work/access.json`。遇限流可查看 Retry-After 的秒数或 HTTP 日期，同批补采不会继续发请求。
- 模拟 UA 未测、空响应或对照不完整时，平台维度留空，不据此判断全部可达。历史采集须有成功基线、每个 UA 唯一且有效的对照、正确分类和一致的汇总，才可复用平台分数。先核对入口和基线的解码长度，以及 robots.txt 留存文本与其响应记录的长度。即使缺少 `access.json`，也会排除这些明确冲突。存在该文件时，还要逐条核对入口、模拟请求目标和 robots.txt 的实际响应。记录缺失或冲突时，平台分留空。模拟基线按入口响应解码后的字符数核对。robots.txt 的传输字节数、解码字符数、可见字符数及脱敏后长度分别核对，声明与观测冲突时不判全禁。旧记录缺少解码长度时，只核对留存数据能证明的矛盾。相同长度无法证明正文完全一致。复核封顶分时，先按同批 robots.txt 声明重算，再核对记录。指令名与爬虫名不区分大小写，路径保留大小写。解析时忽略行内注释，有允许例外的规则组不按全禁处理。声明全禁的爬虫即使模拟请求可达，平台分也最多为 60。缺少封顶依据时平台维度留空。样本中未检出 FAQPage 标记不能证明网站没有问答页。
- 子域检查按完整地址配对。工作目录只记录批次随机值和地址摘要，报告按样本编号区分。同一批次可换序或选取部分地址回放，不传清单时保留全部已测子域。旧记录无法与指定地址可靠匹配时显示未测。容易猜测的参数仍有泄露风险，请将工作目录留在本地。
- 旧记录只有一项维度得分时，报告列出该维度和分数，不给整站评级。JSON 保留原数值字段 `score` 和 `geo_score` 供兼容。读取整站分数请用 `site_score`，单维时该字段为 `null`，`score_scope` 为 `dimension`。已有阻塞证据仍可单独复核。
- 安全响应头只统计明确的布尔状态。有响应头值时，必须是字符串，空串表示缺失，非空表示已配置。状态与值冲突、值格式异常或重复记录相互矛盾时，单列待核。旧记录只有布尔状态时仍可使用。`llms.txt` 和 `llms-full.txt` 只接受布尔值，字符串、数字和空值均显示未测量。
- 首页日期保留在 `fetch.freshness`。`date_evidence` 分列首页状态、抽样记录和选用日期。优先显示首页的有效日期。需要引用样本时，优先选取距检查时天数最少且分级一致的一页，标明网址及来源。天数与分级冲突时保留日期和来源，天数待核，不按回放时间重新计算。
- 文章和产品样本只计同主机返回 200 或 203 的可读页面。响应头、HTML 或留存正文表明遇到验证、限流或拒绝时，排除该样本。截断或明确空白的正文也不计入。缺少 HTML 的旧记录可依据留存文字或大于零的词数核对。每个地址在去掉查询参数前只算一次，首页副本不重复计入。若不同查询对应相同显示路径，报告用编号区分。至少三页有明确提取结果且均未检出日期，才可能提示日期疑似阻塞。
- 附加证据不写入旧发现或分数。保留五维权重，未采样的 Schema 不进入关键类型分母，受限的模拟对照不纳入可达性评分。新旧分数比较须同时核对已测维度。
- 旧命令 `collect` 仍包含站级采集和模拟 UA，执行前需确认两项权限。站外品牌查询改为显式 `--allow-brand-lookup`。补采前确认目标与当前样本属于同一站点，遇到验证停止。下方为旧流程。

### 离线验收

运行 `python -IB scripts/audit_e2e.py audit-fixtures`。输出目录须不存在。脚本生成合成输入、三种报告和 `summary.json`，拦截外部连接、DNS 和子进程。可用 `python report.py audit --mode deep --url https://example.test/ --responses audit-fixtures/challenge.json --out replay` 复查验证页。

## 快速开始

```bash
pip install -r requirements.txt

# 1. 确定性采集
python report.py collect https://example.com --out work/

# 2. agent 评分与中文撰写（由跑本 skill 的 agent 完成，读 prompts/score.md）
#    → 产出 work/scores.json（中文 findings/actions）

# 3. 渲染中文报告
python report.py render work/ --domain example.com --url https://example.com --output 报告.html
```

第 2 步可跳过——没有 `scores.json` 时，渲染器会用确定性数据生成兜底发现，照样产出报告（评分维度会减少）。

## 架构

```
report.py collect  ──► diagnose/  ──► work/*.json   （确定性，任何机器一致）
                                            │
agent 读 score.md ──► work/scores.json        （agent 即 LLM，中文原生撰写）
                                            │
report.py render   ──► render/    ──► 中文 HTML / Markdown / JSON
```

- **diagnose/**：诊断引擎（不产出 HTML）——fetch / robots / bots / citability / schema_check 采集，signals/ 纯事实信号，analyzers/ checks 规则引擎（GEO-XXX-NNN 规则 ID），scoring/ 确定性 baseline + agent override，recommendations/ 行动与 Roadmap 派生，models.py 统一数据模型，cache.py HTTP 缓存，config.py 统一配置
- **render/**：ReportData 组装 + 图表预计算 + Jinja2 / Markdown / JSON 渲染
- **templates/**：中文报告模板（暖纸风格，edgelight 式排版）
- **prompts/**：给 agent 的评分卡（score.md）与汉化契约（translate_zh.md）
- **config/**：default.yaml（权重/阈值/超时集中管理）
- **tests/ + fixtures/**：pytest 回归测试与真实案例 fixtures

## 关键设计

- **零 LLM 依赖**：跑本 skill 的 agent 就是 LLM，不调外部 API。
- **中文原生**：findings/actions 由 agent 评分时直接用中文写，不做"英→中"翻译。
- **确定性采集**：抓页面、解析 robots、爬虫 UA 重放、段落评分——同一 URL 结果一致。
- **降级渲染**：某步失败对应章节显示"未测量"，不产假数据、不阻断。

## 依赖

requests · beautifulsoup4 · lxml · jinja2 · pyyaml（命令行报告内联本地图表资源）

## 测试

```bash
python3 -m pytest tests/
```
