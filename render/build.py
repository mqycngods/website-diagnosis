"""build_report：work/*.json + agent 的 scores.json → ReportData。

封闭词表（评分等级/置信度/严重度/爬虫类别/verdict/新鲜度）是**固定小集合**，
在这里统一填中文伴生字段；自由文本（findings/actions）由 agent 在评分时
直接用中文写好，这里不翻译。

新增：集成 report_builder 生成客户报告数据层。
"""
from __future__ import annotations

import json
import re
import sys
from datetime import date, datetime
from pathlib import Path
from dataclasses import asdict

from .model import (
    Action, ComponentScore, Finding, ReportData,
    TopPriority, PageRecommendation, PriorityAction, RoadmapPhase, ExecutiveSummary,
)
from diagnose.migrations import normalize_schema as _normalize_schema
from diagnose.scoring.engine import ScoreEngine, score_label as _score_label, compute_baselines

# 封闭词表 → 中文（固定集合，唯一保留的小映射；自由文本不在这里）
ZH_LABEL = {"Excellent": "优秀", "Good": "良好", "Fair": "中等", "Poor": "偏弱", "Critical": "堪忧"}
ZH_SEVERITY = {"Critical": "严重", "High": "高", "Medium": "中", "Low": "低"}
ZH_CONFIDENCE = {"Confirmed": "已确认", "Likely": "较可能", "Hypothesis": "待验证"}
ZH_LAYER = {"domain": "域名层", "template": "模板层", "editorial": "编辑层", "page": "页面层"}
ZH_IMPACT = {"High": "高", "Med": "中", "Low": "低"}
ZH_EFFORT = {"minutes": "分钟", "hours": "数小时", "days": "数天", "weeks": "数周"}
ZH_OWNER = {"developer": "开发", "content": "内容", "marketing": "市场"}
ZH_VERDICT = {"OPEN": "完全开放", "HEALTHY_PUBLISHER": "健康出版方", "PARTIALLY_BLOCKED": "部分受阻",
              "MOSTLY_BLOCKED": "大部分受阻", "BLOCKED": "完全受阻", "INCONCLUSIVE": "无法判定"}
ZH_BOT_CLASS = {"live-retrieval": "实时检索", "search-index": "搜索索引",
                "traditional-search": "传统搜索", "training": "训练", "extension": "扩展生态"}
ZH_FRESHNESS = {"fresh": "新鲜", "aging": "渐旧", "stale": "陈旧", "very-stale": "严重过时",
                "future-dated": "日期异常", "unknown": "无日期"}


def _load(work_dir: Path, name: str) -> dict:
    f = work_dir / name
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        # agent 手写的 JSON（如 scores.json）常见未转义引号。静默降级会丢弃
        # agent 的全部评分/findings/行动计划且页面上看不出来——必须大声报错。
        print(f"[build] ⚠️ {f} 不是合法 JSON（第 {e.lineno} 行第 {e.colno} 列：{e.msg}），"
              f"该文件的内容将被忽略，报告相应章节会显示「未测量」。"
              f"修复：python3 -m json.tool {f}", file=sys.stderr)
        return {}


def _ok(payload) -> bool:
    return isinstance(payload, dict) and "error" not in payload and bool(payload)


_ARTICLE_FAMILY = ("Article", "NewsArticle", "BlogPosting")


def _page_schema_types(page: dict) -> tuple:
    """从单页 structured_data 提取 (可解析类型集合, 损坏类型集合)。

    损坏块是 fetch.py 写入的 __parse_error 占位（带猜测的 @type）。
    """
    present, broken = set(), set()

    def walk(o):
        if isinstance(o, dict):
            t = o.get("@type")
            if o.get("__parse_error"):
                if isinstance(t, str):
                    broken.add(t)
                return
            if isinstance(t, str):
                present.add(t)
            elif isinstance(t, list):
                present.update(x for x in t if isinstance(x, str))
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    if isinstance(page, dict):
        walk(page.get("structured_data"))
    return present, broken


def _compute_page_schema_status(fetch: dict, articles: dict, pages: dict) -> dict:
    """按页面组（首页/关于/联系/产品/文章）分别判定实际检出的 Schema 类型。

    schema.json 的 inventory 是全站合并口径（任一页面检出即 Present），
    「页面 Schema 缺失」视图需要逐组的真实检出，否则首页会错误显示
    只在文章页/产品页出现的 Organization / WebSite / BreadcrumbList。
    """
    found = (pages.get("found") or {}) if isinstance(pages, dict) else {}
    groups = {
        "homepage": [fetch] if _ok(fetch) else [],
        "about": [found["about"]] if isinstance(found.get("about"), dict)
                 and (found["about"].get("status_code") or 0) < 400 else [],
        "contact": [found["contact"]] if isinstance(found.get("contact"), dict)
                   and (found["contact"].get("status_code") or 0) < 400 else [],
        "product": [p for p in (articles.get("product_pages") or []) if isinstance(p, dict)],
        "article": [p for p in (articles.get("pages") or []) if isinstance(p, dict)],
    }
    out = {}
    for key, plist in groups.items():
        present, broken = set(), set()
        for p in plist:
            pr, br = _page_schema_types(p)
            present |= pr
            broken |= br
        broken -= present  # 同组内同类型有可解析块时，以可解析为准
        out[key] = {
            "sampled": bool(plist),
            "present": sorted(present),
            "broken": sorted(broken),
            "article_family_present": bool(present & set(_ARTICLE_FAMILY)),
            "article_family_broken": bool(broken & set(_ARTICLE_FAMILY)),
        }
    return out


def _format_analyzer_evidence(it: dict) -> str:
    """把 issue 转化为通顺的中文自然语言段落，而不是机械拼接字段值。"""
    kind = it.get("kind", "")
    ev = it.get("evidence") or {}
    pages = it.get("affected_pages") or []
    pc = it.get("page_count", len(pages) or 1)

    # 1. 作者冲突
    if "author_mismatch" in kind:
        schema_auth = (ev.get("schema_author") or {}).get("value", "")
        bios = (ev.get("bio_authors_found") or {}).get("value", [])
        return (f"在抽样的 {pc} 篇博客文章中，Article 结构化数据统一将作者标注为「{schema_auth}」；"
                f"但正文末尾的 About the Author 区域却分别介绍了 {len(bios)} 位不同的人员（{', '.join(bios)}）。"
                f"读者看到的作者背景与搜索引擎抓取到的作者实体完全脱节。")

    # 2. 主页缺 Organization
    if kind == "homepage_missing_organization":
        return ("虽然在部分文章页与产品页检测到了 Organization 声明，"
                "但官方首页的源代码中没有任何 Organization 结构化数据。"
                "首页是品牌的核心锚点，主页缺位会导致模型对品牌实体的识别依赖于深层子页。")

    # 3. sameAs 缺失
    if kind == "organization_no_sameas":
        return ("全站现有的 Organization 结构化数据中，sameAs 字段完全为空；"
                "未声明任何指向 Wikipedia、Wikidata、LinkedIn、Crunchbase、YouTube 官方频道的权威链接，"
                "导致 AI 搜索引擎无法建立实体对齐。")

    # 4. Organization 缺关键事实
    if kind == "organization_missing_facts":
        missing = (ev.get("missing_fields") or {}).get("value", [])
        return (f"Organization 结构化数据中缺少关键基础字段（{', '.join(missing)}）；"
                "未包含创立年份、总部地址或客服联系方式，无法为知识图谱提供完整的企业属性。")

    # 5. Product.brand 缺 @type
    if kind == "product_brand_no_type":
        products = (ev.get("products") or {}).get("value", [])
        return (f"抽样的 {pc} 个核心产品页（包括 {', '.join(products[:3])}）中，"
                "Product 结构化数据的 brand 字段仅以纯文本输出品牌名，缺少 \"@type\": \"Brand\" 声明，"
                "导致购物类 AI（如 Perplexity / ChatGPT Shopping）无法将产品与品牌实体绑定。")

    # 6. Person 缺 sameAs
    if kind == "person_no_sameas":
        name = (ev.get("person") or {}).get("value", "")
        return (f"全站 {pc} 处引用的作者「{name}」Person 结构化数据中均无 sameAs 链接；"
                "缺少指向作者真实 LinkedIn 档案或专业主页的锚点，无法向搜索引擎证明其在相关领域的专业背景。")

    # 7. Article.description 为空
    if kind == "article_description_empty":
        return (f"抽样的 {pc} 篇博客文章中，Article 结构化数据的 description 字段均为空字符串；"
                "虽然部分页面包含 HTML meta description，但结构化数据未同步，"
                "导致 Google AIO 与 Perplexity 引用文章时无法直接提取摘要，只能降级抓取正文片段。")

    # 8. 绝对化表述
    if kind == "high_absolute_density":
        terms = (ev.get("absolute_terms") or {}).get("value", [])
        words = (ev.get("word_count") or {}).get("value", 0)
        return (f"正文共 {words} 词，出现了 {len(terms)} 处绝对化表述（如 {', '.join(terms[:4])}）；"
                "在没有提供第三方测试数据与明确对比维度的情况下，绝对化断言容易被大模型归类为营销宣发话术，从而降低可信度。")

    # 9. 权威外链分析（通用：列实际检测到的引用域名，不预设行业媒体名单）
    if "authority_external_links" in kind:
        count = (ev.get("authority_links_count") or {}).get("value", 0)
        words = (ev.get("word_count") or {}).get("value", 0)
        auth_links = (ev.get("authority_links") or {}).get("value", [])

        domains = []
        for l in auth_links:
            host = re.sub(r"^www\.", "", (l or "").split("//")[-1].split("/")[0])
            if host and host not in domains:
                domains.append(host)
        links_desc = "、".join(f"{d}（{l}）" for d, l in
                               zip(domains, auth_links)[:5]) if domains else "若干第三方来源"
        return (f"正文共 {words} 词，检测到 {count} 条指向独立第三方来源的外链：{links_desc}。"
                "外链数量与锚文本质量是否充分，需结合本站所属行业由评分 agent 进一步研判。")

    # 兜底：通用自然语言
    title = it.get("title", "")
    return f"经页面扫描确认：{title}。影响范围涉及 {pc} 个页面。"


def _blocker_list(raw) -> list:
    """保留原始阻塞清单，未测状态由 p0_assessed 单独表示。"""
    return raw if isinstance(raw, list) else []


def _technical_evidence(technical):
    """Use only explicit observations of recognized headers. Counts alone are not rows."""
    from diagnose.technical import HEADERS

    if not _ok(technical):
        return {"error": technical["error"]} if isinstance(technical, dict) and "error" in technical else {}
    expected = [label for _, label, _ in HEADERS]
    matrix = technical.get("security_matrix")
    measured = {}
    conflicts = set()
    for row in matrix if isinstance(matrix, list) else []:
        if not isinstance(row, dict):
            continue
        name = row.get("header")
        if name not in expected:
            continue
        present = row.get("present")
        if type(present) is not bool:
            continue
        # Older records have no value. Current collection stores a string and
        # derives presence from its truth value, so both fields must agree.
        if "value" in row and (not isinstance(row["value"], str) or bool(row["value"]) != present):
            conflicts.add(name)
        if name in measured and measured[name]["present"] != present:
            conflicts.add(name)
        measured[name] = row
    raw = technical.get("llms")
    llms = {key: raw[key] if isinstance(raw, dict) and type(raw.get(key)) is bool else None
            for key in ("llms_txt", "llms_full_txt")}
    rows = [measured[name] for name in expected if name in measured and name not in conflicts]
    return dict(technical, security_matrix=rows, headers_measured=len(rows), llms=llms,
                headers_pending=[name for name in expected if name in conflicts],
                headers_present=sum(row["present"] for row in rows) if rows else None,
                headers_total=len(expected))


def _dated_page(page):
    """Drop placeholders before both article selection and the multi-page date check."""
    from diagnose.freshness import _parse_date

    if not isinstance(page, dict) or "freshness" not in page:
        return page
    page = page.copy()
    fr = page.pop("freshness")
    if not _ok(fr):
        return page
    # extract_freshness emits a complete record even when it finds no usable date.
    if fr.get("tier") == "unknown":
        fields = ("date_published", "date_modified", "best_date", "age_days", "source")
        if all(k in fr and fr[k] is None for k in fields):
            page["freshness"] = fr.copy()
    elif isinstance(fr.get("best_date"), str) and _parse_date(fr["best_date"]):
        if type(fr.get("age_days")) is int and isinstance(fr.get("tier", ""), str):
            page["freshness"] = fr.copy()
    return page


def _coverage_note(fetch, blocker_error):
    """Check availability separately from the result of each blocker rule."""
    missing = []
    record = fetch if _ok(fetch) else {}
    status = record.get("status_code")
    count = record.get("word_count")
    data = record.get("structured_data")
    if type(status) is not int or not 200 <= status < 400:
        missing.append("首页响应")
    if type(count) is not int or count < 0:
        missing.append("正文词数")
    # [] is a measured absence. A missing/non-list field or an invalid block
    # is not evidence of a completed check. JSON-LD may contain an array.
    if not isinstance(data, list) or not all(isinstance(block, (dict, list)) for block in data):
        missing.append("结构化数据记录")
    if missing:
        return "前置条件待核。请补齐或核对" + "、".join(missing) + "后重新检查。"
    if blocker_error:
        return "前置条件待核。请核对首页记录并重新运行阻塞检查。"
    return ""


def _issues_to_findings(issues: dict) -> list:
    """把分析器产出的 issues 字典转成 findings 列表，输出通顺的分析性中文证据。"""
    if not isinstance(issues, dict):
        return []
    findings = []
    for analyzer_name, items in issues.items():
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict) or not it.get("title"):
                continue

            # 使用自然语言格式化器生成证据
            ev_str = _format_analyzer_evidence(it)

            findings.append({
                "title": it.get("title", ""),
                "evidence": ev_str,
                "impact": it.get("impact", ""),
                "fix": it.get("fix", ""),
                "severity": it.get("severity", "Medium"),
                "confidence": it.get("confidence", "Confirmed"),
                "layer": it.get("layer", "page"),
                "_source": f"analyzer:{analyzer_name}",
                "_category": it.get("category", analyzer_name),
                "_kind": it.get("kind", ""),
            })
    return findings


def build_report(work_dir: Path, domain: str, url: str,
                 audit_date: str = None) -> ReportData:
    """CLI 入口：从 work_dir 读 11 个 JSON，转 dict 后走 build_report_from_dict。"""
    data = {
        "fetch": _load(work_dir, "fetch.json"),
        "robots": _load(work_dir, "robots.json"),
        "bots": _load(work_dir, "bots.json"),
        "citability": _load(work_dir, "citability.json"),
        "schema": _load(work_dir, "schema.json"),
        "brand": _load(work_dir, "brand.json"),
        "technical": _load(work_dir, "technical.json"),
        "scores": _load(work_dir, "scores.json"),   # agent 产出（可缺）
        "articles": _load(work_dir, "articles.json"),
        "pages": _load(work_dir, "pages.json"),
        "signals": _load(work_dir, "signals.json"),
        "issues": _load(work_dir, "issues.json"),
    }
    return build_report_from_dict(data, domain=domain, url=url, audit_date=audit_date)


def build_report_from_dict(data: dict, domain: str, url: str,
                           audit_date: str = None) -> ReportData:
    """平台工具入口：直接接收 dict（各键对应原 work/*.json 内容）。

    与 build_report 完全等价，只是数据来源从文件换成内存对象——
    供方案 E 的 render 工具在无法访问文件系统的平台沙箱里使用。
    缺失的键以 {} 处理（等价于文件不存在）。
    """
    fetch = data.get("fetch") or {}
    robots = data.get("robots") or {}
    bots = data.get("bots") or {}
    citability = data.get("citability") or {}
    schema = data.get("schema") or {}
    technical = data.get("technical") or {}
    scores = data.get("scores") or {}   # agent 产出（可缺）
    articles = data.get("articles") or {}
    signals = data.get("signals") or {}
    issues = data.get("issues") or {}

    # 旧版 schema.json → 三态新格式（Article 家族归并 / Product NotSampled / 电商权重）
    schema = _normalize_schema(schema, fetch)
    # 逐页 Schema 检出：「页面 Schema 缺失」视图按页面组判定 Present/Missing/Broken，
    # 不能用 inventory 的全站合并口径（否则首页会错误显示只在子页出现的类型）
    if _ok(schema):
        schema = dict(schema)
        schema["page_groups_status"] = _compute_page_schema_status(
            fetch, articles, data.get("pages") or {})

    # 旧 citability.json 的 preview 尾部带采集端硬加的 "..."——剥掉，截断交给 CSS
    if _ok(citability):
        # agent 段落级改写提示：heading → hint（可选；无 agent hint 时自动回退到规则生成优化建议）
        agent_hints = {}
        if _ok(scores):
            for ph in scores.get("paragraph_hints") or []:
                if isinstance(ph, dict) and ph.get("heading") and ph.get("hint"):
                    agent_hints[str(ph["heading"]).strip()] = str(ph["hint"]).strip()

        # 五维度最弱项对应的通用改写策略（兜底机制）
        DIMENSION_HINTS = {
            "answer_block_quality": "【首句优化】段落开头补 1 句直接回答该主题的自包含定义或结论句，避免空泛过渡词。",
            "self_containment": "【自包含性】减少对上下文代词的依赖，明确写出主语、产品型号与适用场景，使整段可被单独摘取。",
            "structural_readability": "【结构化排版】长段落拆解为 3-4 条要点列表（bullet points）或对比表格，提升扫描与抓取效率。",
            "statistical_density": "【数据补全】段落内补充 2-3 个具体数字（如规格参数、续航、视角、测试数值、价格），增强客观性。",
            "uniqueness_signals": "【独家信号】补充官方测试数据、一手研发背景、用户案例或独家功能对比，提升内容不可替代性。",
        }

        for key in ("top_5_citable", "bottom_5_citable", "all_blocks"):
            for b in citability.get(key) or []:
                if isinstance(b, dict) and isinstance(b.get("preview"), str):
                    b["preview"] = re.sub(r"\.{3}$|…$", "", b["preview"]).rstrip()
                if isinstance(b, dict):
                    heading = (b.get("heading") or "").strip()
                    if heading and heading in agent_hints:
                        b["agent_hint"] = agent_hints[heading]
                    else:
                        # 兜底：根据 breakdown 找出得分率最低的维度，自动生成方向建议
                        bd = b.get("breakdown") or {}
                        if bd:
                            # 满分权重：answer(30), self(25), struct(20), stat(15), uniq(10)
                            MAX_WEIGHTS = {"answer_block_quality": 30, "self_containment": 25,
                                           "structural_readability": 20, "statistical_density": 15,
                                           "uniqueness_signals": 10}
                            # 计算各维度得分率 (score / max_score)
                            ratios = {k: bd.get(k, 0) / MAX_WEIGHTS.get(k, 1) for k in MAX_WEIGHTS}
                            weakest = min(ratios.items(), key=lambda x: x[1])[0]
                            b["agent_hint"] = DIMENSION_HINTS.get(weakest, "补充具体数字与事实，提高段落自包含性。")

    from diagnose.context import date_samples, derive_site_freshness
    technical = _technical_evidence(technical)
    fetch = _dated_page(fetch)
    samples = [_dated_page(page) for page in date_samples(articles, url)]
    dates = derive_site_freshness(fetch, samples)
    date_state = dates["state"]

    # P0 阻塞判定：render 路径同样现算一遍（规则同源），这样没有 analyze
    # 阶段 p0_blockers 的旧数据也能得到确定性口径——横幅的「疑似阻塞」提示
    # 与「P0 清单」是否出现必须来自同一份结果。
    blockers = data.get("p0_blockers")
    blocker_error = False
    if not isinstance(blockers, list):
        try:
            from diagnose.blockers import compute_p0_blockers
            blockers = compute_p0_blockers(
                fetch=fetch, bots=bots, schema=schema, issues=issues,
                articles={"pages": samples}, robots=data.get("robots"))
        except Exception as e:  # 判定失败不阻断渲染，退回 findings 口径
            print(f"[build] ⚠️ P0 阻塞判定失败：{e}", file=sys.stderr)
            blockers = []
            blocker_error = True

    # 六维得分：ScoreEngine 统一处理（agent override 优先，确定性 baseline 兜底）
    baselines = compute_baselines(
        citability=citability, bots=bots, technical=technical, schema=schema)
    engine = ScoreEngine()
    cards = engine.score(baselines, agent_scores=scores if _ok(scores) else None)
    comp = [ComponentScore(key=c.key, name=c.name, score=c.score, weight=c.weight,
                           measured=c.measured, note=c.note) for c in cards]
    geo = engine.geo_score(cards)
    measured = [c for c in comp if c.measured]
    scope = "site" if len(measured) > 1 else "dimension" if measured else "unmeasured"
    label = _score_label(geo) if scope == "site" else ""
    score_note = ""
    if scope != "site":
        score_note = (f"仅有{measured[0].name}一项得分，其他维度未测，无法评定整站表现。"
                      if measured else "没有可核实的维度得分，无法评定整站表现。")

    # findings：来自 agent scores.json（中文） + 分析器产出的 issues（新）
    findings = []
    # P0 口径校准：blockers.py 的规则是唯一裁判。上游（agent scores.json /
    # 分析器）可以写 Critical，但只有 P0 白名单内的问题能以「P0 立即修复」
    # 出现在行动清单——否则「可进行 GEO 优化」横幅会与红色 P0 清单自相矛盾。
    from diagnose.blockers import cap_severity_p0 as _cap_p0

    def _finding_kind(f: dict) -> str:
        """把 finding 映射到 blocker key，用于与 compute_p0_blockers 的结果对账。

        这里只做「映射」，不做「放行判定」：最终能否保留 Critical 由
        cap_severity_p0(..., blockers) 对照实际命中的 blocker key 决定，
        所以标题误猜、agent 自报 kind 都不会再制造横幅/清单矛盾。
        """
        t = (f.get("title") or "").lower()
        if "sameas" in t:
            return "organization_no_sameas"
        if "作者署名" in t and ("冲突" in t or "不一致" in t):
            return "author_mismatch_template"
        if re.search(r"无\s*ssr|服务端渲染|空壳|仅.*js|依赖\s*js|js\s*渲染|客户端渲染|csr|javascript\s*渲染|服务端\s*返回|服务端\s*无\s*正文|正文\s*完全\s*依赖", t):
            return "no_ssr"
        if "robots" in t and re.search(r"disallow|全站|全禁|全部|通配|所有爬虫|声明.*禁", t):
            return "robots_disallow_all"
        if re.search(r"爬虫|gptbot|claudebot|ai bot|机器人", t) and \
                re.search(r"拦|禁|block|拒|403|disallow", t):
            return "retrieval_bots_blocked"
        if re.search(r"抓取失败|无法访问|不可达|连接超时|dns", t):
            return "fetch_failed"
        if "structured_data" in t or "json-ld" in t or "结构化数据" in t:
            return "homepage_zero_jsonld"
        return ""

    # 1. agent 的 findings（权重最高）
    # kind 优先级：blocker key 精确匹配 > agent 自报 kind > 标题映射。
    # agent 自报 kind 只在其确实命中 blockers 时才有效（cap_severity_p0 负责）。
    agent_titles = set()
    agent_findings_raw = scores.get("findings", []) if _ok(scores) else []
    if not isinstance(agent_findings_raw, list):
        agent_findings_raw = []
    for f in agent_findings_raw:
        if not isinstance(f, dict):
            continue
        t = f.get("title", "")
        agent_titles.add(t)
        kind = f.get("kind") or _finding_kind(f)
        findings.append(Finding(
            title=t, evidence=f.get("evidence", ""),
            impact=f.get("impact", ""), fix=f.get("fix", ""),
            confidence=f.get("confidence", "Confirmed"),
            severity=_cap_p0(f.get("severity", "Medium"), kind, blockers),
            layer=f.get("layer", ""),
            kind=kind,
        ))

    # 2. 通用分析器的 issues（去重：若 agent 已经写了同根因条目，跳过）
    # 概念抽取：把同义措辞归一到同一概念桶（organization/实体/@id → entity，
    # 结构化数据/JSON-LD/schema → schema …），再按「分析器主概念是否已被
    # agent 覆盖 + 极性一致」判重。字面相似度对跨措辞重复（如「主页缺
    # Organization schema」vs「首页无任何结构化数据…品牌实体没有稳定 @id」）
    # 无效，概念级判重才能拦住。
    _CONCEPTS: list[tuple[str, str]] = [
        ("faq", r"faq"),
        ("og", r"og:|open ?graph"),
        ("canonical", r"canonical"),
        ("h1", r"\bh1\b"),
        ("sameas", r"sameas"),
        ("description", r"description"),
        ("author", r"author|作者"),
        ("sitemap", r"sitemap"),
        ("robots", r"robots"),
        ("llms", r"llms"),
        ("entity", r"organization|实体|@id"),
        ("schema", r"schema|json-?ld|结构化"),
        ("citability", r"可引用|citability"),
        # 外部引用/权威来源：agent 写「全站零外部引用」、analyzer 写「主页未链向
        # 任何权威外部平台」——同根因（缺第三方背书外链），此前无桶可归导致
        # 判重失效、同一根因在主清单与补充发现里重复出现（2026-11-19）。
        ("external_refs", r"外链|外部引用|第三方|权威|external|引用.*来源|来源.*引用|媒体|报道|背书"),
    ]

    def _concepts(text: str) -> set[str]:
        low = (text or "").lower()
        return {name for name, pat in _CONCEPTS if re.search(pat, low)}

    def _primary_concept(text: str) -> str | None:
        low = (text or "").lower()
        for name, pat in _CONCEPTS:
            if re.search(pat, low):
                return name
        return None

    _NEG = re.compile(r"缺|无|未|没|为零|为空|不足|missing|零")
    _POS = re.compile(r"过于通用|重复|冲突|多套|多余|错误|不一致|矛盾|抄用")

    def _polarity(text: str) -> str | None:
        t = text or ""
        if _POS.search(t):
            return "pos"
        if _NEG.search(t):
            return "neg"
        return None

    # 服务端补充发现已停用（2026-11-19）：analyzer 的确定性检测结果与 agent
    # 的 findings 判重不稳，经常出现「同一根因换措辞」重复——概念级判重
    # （_CONCEPTS/_polarity）对「全站无机器可读日期」vs「全站无任何机器可读
    # 日期」这类只差一个词的标题都拦不住，导致附录同时出现 agent 写的条目
    # 和 analyzer 补充项。analyzer 数据已通过 signals_summary / issues 字段
    # 完整透出给 agent，由 agent 统一撰写即可；此循环不再把 analyzer 结果
    # 注入 findings。

    if not findings:
        # 兜底 findings 与 agent findings 走同一把 P0 尺子：否则「拦训练类
        # 爬虫」会被硬编码成 Critical，在横幅写「可动工」时冒出 P0 卡。
        # 即便没有 agent scores，blockers 也已在上方由实测数据算好。
        findings = [f for f in _fallback_findings(citability, bots, schema, fetch, date_state)]
        for f in findings:
            kind = _finding_kind({"title": f.title})
            f.severity = _cap_p0(f.severity, kind, blockers)
            if f.severity == "Critical":
                f.kind = kind

    # 封闭词表中文伴生
    def fz(f: Finding):
        f.severity_zh = ZH_SEVERITY.get(f.severity, f.severity)
        f.confidence_zh = ZH_CONFIDENCE.get(f.confidence, f.confidence)
        f.layer_zh = ZH_LAYER.get(f.layer, f.layer)
    for f in findings:
        fz(f)

    def az(a: Action):
        a.impact_zh = ZH_IMPACT.get(a.impact, a.impact)
        a.effort_zh = ZH_EFFORT.get(a.effort, a.effort)
        a.owner_zh = ZH_OWNER.get(a.owner, a.owner)
        return a

    def _mk_actions(raw: list) -> list:
        """把 agent 写的 action dict 转成 Action，未知键与非 dict 项逐条丢弃。

        旧实现直接 Action(**a)：agent 多写一个键（如 title/priority）就抛
        TypeError，整份报告降级成空壳——一条脏数据不该毁掉整份报告。
        """
        out = []
        allowed = set(Action.__dataclass_fields__)
        for a in raw or []:
            if not isinstance(a, dict):
                continue
            clean = {k: v for k, v in a.items() if k in allowed}
            if not str(clean.get("action") or "").strip():
                continue
            try:
                out.append(az(Action(**clean)))
            except TypeError:
                continue
        return out

    quick = _mk_actions(scores.get("quick_wins", []) if _ok(scores) else [])
    medium = _mk_actions(scores.get("medium_term", []) if _ok(scores) else [])
    strat = _mk_actions(scores.get("strategic", []) if _ok(scores) else [])

    def _dedupe_actions(lists: list[list[Action]]) -> None:
        """跨数组按动作文本去重（就地）：LLM 常把同根因动作写进多个数组。

        key = 动作文本归一化（去空白/标点、小写）前 60 字；空文本不去重。
        quick_wins → medium_term → strategic 顺序保留首次出现。
        """
        seen: set[str] = set()
        for lst in lists:
            kept: list[Action] = []
            for a in lst:
                key = re.sub(r"[\s\-—·,，。、:：;；()（）\[\]【】\"'\"'“”]+", "", (a.action or "").lower())[:60]
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                kept.append(a)
            lst[:] = kept

    _dedupe_actions([quick, medium, strat])

    # verdict / bot_class 中文伴生（注入到 bots dict 供模板）
    if _ok(bots):
        bots["verdict_zh"] = ZH_VERDICT.get(bots.get("verdict", ""), bots.get("verdict", ""))
        for p in bots.get("probes", []):
            p["bot_class_zh"] = ZH_BOT_CLASS.get(p.get("class", ""), p.get("class", ""))

    def _format_date(raw):
        """ISO/RFC 等原始日期串 → YYYY-MM-DD；无法解析时原样返回。"""
        if not raw:
            return raw
        s = str(raw).strip()
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).strftime("%Y-%m-%d")
        except ValueError:
            pass
        m = re.match(r"^.{0,30}?\b(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})\b", s)  # RFC 1123/850
        if m:
            try:
                return datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%d %B %Y").strftime("%Y-%m-%d")
            except ValueError:
                try:
                    return datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%d %b %Y").strftime("%Y-%m-%d")
                except ValueError:
                    pass
        return s

    # Keep the entry page observation separate from the selected sample.
    for fr in (fetch.get("freshness"), dates["selected"]):
        if fr:
            tier = fr.get("tier")
            if tier:
                fr["tier_zh"] = ZH_FRESHNESS.get(tier, tier)
            if fr.get("best_date"):
                fr["best_date"] = _format_date(fr["best_date"])

    # ── 构建客户报告数据层 ──────────────────────────────────
    # 准备 diagnostics 字典
    diagnostics = {
        "scores": scores,
        "citability": citability,
        "bots": bots,
        "robots": robots,
        "schema": schema,
        "fetch": fetch,
        "brand": {},
        "technical": technical,
        "geo_score": geo,
        "label": label,
        "label_zh": ZH_LABEL.get(label, label),
        "components": [asdict(c) for c in comp],
        "findings": [asdict(f) for f in findings],
        # 行动清单只消费 agent 来源的 findings：analyzer 补充项已单列于附录，
        # 若也进行动清单，报告会多出执行清单（agent 写的 md）里没有的条目。
        "action_findings": [asdict(f) for f in findings if f.source != "analyzer"],
        "quick_wins": [asdict(a) for a in quick],
        "medium_term": [asdict(a) for a in medium],
        "strategic": [asdict(a) for a in strat],
        # P0 阻塞判定（规则同源）：analyze 阶段确定性算出；None 表示旧数据，走 Critical 兜底
        "p0_blockers": blockers,
    }

    # 调用 RecommendationEngine 生成客户报告数据
    try:
        from diagnose.recommendations.engine import build_client_report_data
        client_data = build_client_report_data(
            domain=domain,
            url=url,
            audit_date=audit_date or date.today().isoformat(),
            diagnostics=diagnostics,
        )
        executive_summary = client_data.executive_summary
        page_recommendations = client_data.page_recommendations
        priority_actions = client_data.priority_actions
        roadmap = client_data.roadmap
        chart_visibility = client_data.chart_visibility

        # 封闭词表中文伴生：top_priorities / priority_actions 的 impact/effort/owner
        for tp in getattr(executive_summary, "top_priorities", []) or []:
            tp.impact_zh = ZH_IMPACT.get(tp.impact, tp.impact)
            tp.effort_zh = ZH_EFFORT.get(tp.effort, tp.effort)
            tp.owner_zh = ZH_OWNER.get(tp.owner, tp.owner)
        for pa in priority_actions:
            pa.impact_zh = ZH_IMPACT.get(pa.impact, pa.impact)
            pa.effort_zh = ZH_EFFORT.get(pa.effort, pa.effort)
            pa.owner_zh = ZH_OWNER.get(pa.owner, pa.owner)

        # 把 priority_action 生成的 code_example 注入到对应 finding，供附录展示
        for pa in priority_actions:
            if pa.finding_index >= 0 and pa.finding_index < len(findings) and pa.code_example:
                findings[pa.finding_index].code_example = pa.code_example

        # 给每个 finding 注入负责人：优先从 priority_action 反查，缺失时按 layer 推断
        _LAYER_TO_OWNER = {"domain": "developer", "template": "developer",
                           "editorial": "content", "page": "content"}
        pa_owner_by_finding = {pa.finding_index: pa.owner for pa in priority_actions
                               if pa.finding_index >= 0}
        for idx, f in enumerate(findings):
            owner = pa_owner_by_finding.get(idx) or _LAYER_TO_OWNER.get(f.layer, "developer")
            f.owner_zh = ZH_OWNER.get(owner, owner)
    except Exception as e:
        # report_builder 失败时降级：使用基础数据
        print(f"[build] ⚠️ report_builder 失败：{e}，使用降级数据", file=sys.stderr)
        # 降级路径同样给出 P0 前置修改判定，保证报告/清单总结区不空。
        # blockers 已在上面现算过（规则同源），直接复用。
        from diagnose.blockers import p0_blocking_note as _p0_note
        p0_note = _p0_note(_blocker_list(blockers))
        executive_summary = ExecutiveSummary(
            geo_score=geo, label=label, label_zh=ZH_LABEL.get(label, label),
            overall_assessment=scores.get("description", "") if _ok(scores) else "",
            p0_blocking_note=p0_note,
        )
        page_recommendations = []
        priority_actions = []
        roadmap = []
        chart_visibility = {}

    chart_visibility["freshness"] = date_state == "dated"
    coverage_note = _coverage_note(fetch, blocker_error)
    if not blockers:
        executive_summary.p0_blocking_note = coverage_note or "本次已检查的项目中未发现确定阻塞。未测项目仍需核对。"
    elif score_note:
        # Preserve the blocker evidence without implying readiness for a site-wide assessment.
        confirmed = [b["title"] for b in blockers if b.get("confidence") == "deterministic"]
        pending = [b["title"] for b in blockers if b.get("confidence") != "deterministic"]
        notes = [coverage_note] if coverage_note else []
        if confirmed:
            notes.append(f"已确认 {len(confirmed)} 项 P0 级阻塞，请先修复{'、'.join(confirmed)}。")
        if pending:
            notes.append(f"已有 {len(pending)} 项疑似阻塞（{'、'.join(pending)}），请逐项复核。")
        executive_summary.p0_blocking_note = " ".join(notes)
    elif coverage_note:
        if any(b.get("confidence") == "deterministic" for b in blockers):
            # Preserve the established repair priority, including any pending items.
            executive_summary.p0_blocking_note += " " + coverage_note
        else:
            titles = "、".join(b["title"] for b in blockers)
            executive_summary.p0_blocking_note = (
                f"{coverage_note} 已有 {len(blockers)} 项疑似阻塞（{titles}），请逐项复核。"
            )

    if score_note:
        chart_visibility["gauge"] = False
        executive_summary.overall_assessment = score_note
        executive_summary.recommended_next_step = "核对已记录的证据，在授权范围内补充未测维度。"

    # ── 构建最终 ReportData ──────────────────────────────────
    report = ReportData(
        domain=domain, url=url,
        audit_date=audit_date or date.today().isoformat(),
        geo_score=geo, label=label, label_zh=ZH_LABEL.get(label, label),
        description=score_note or (scores.get("description", "") if _ok(scores) else ""),
        score_scope=scope, score_note=score_note, date_state=date_state, date_evidence=dates,
        components=comp,
        citability=citability, bots=bots, robots=robots, schema=schema, fetch=fetch,
        brand={}, technical=technical, scores=scores,
        findings=findings, quick_wins=quick, medium_term=medium, strategic=strat,
        impact_estimate=scores.get("impact_estimate", "") if _ok(scores) else "",
        # 客户报告新增字段
        executive_summary=executive_summary,
        page_recommendations=page_recommendations,
        priority_actions=priority_actions,
        roadmap=roadmap,
        chart_visibility=chart_visibility,
        p0_blockers=_blocker_list(blockers), p0_assessed=not coverage_note,
        p0_coverage_note=coverage_note,
    )

    return report


def _fallback_findings(citability, bots, schema, fetch, date_state) -> list:
    """无 agent scores.json 时，由确定性数据生成中文兜底 findings。"""
    out = []
    if _ok(bots):
        for p in bots.get("probes", []):
            if p.get("blocked") and p.get("bot") in ("GPTBot", "ClaudeBot", "PerplexityBot", "OAI-SearchBot"):
                out.append(Finding(
                    title=f"模拟 {p['bot']} 访问异常",
                    evidence=f"模拟 UA 返回 HTTP {p.get('status')}（{p.get('block_reason')}）",
                    impact="该次模拟请求未取得预期内容，平台实际访问情况待核。",
                    fix="按时间和路径核对站方日志及防护事件，获准后在同一出口以相同 UA 复测。",
                    confidence="Likely", severity="High", layer="domain",
                ))
    if _ok(fetch) and not fetch.get("has_ssr_content", True):
        out.append(Finding(
            title="AI 爬虫看到的是空页面（无 SSR 内容）",
            evidence="服务端 HTML 几乎不含正文，内容依赖 JavaScript 执行后生成。",
            impact="多数 AI 爬虫不执行 JS，收到的是无可引用内容的空壳。",
            fix="为可索引路由启用服务端渲染（SSR）或静态预渲染。",
            confidence="Confirmed", severity="Critical", layer="template",
        ))
    if _ok(schema) and not schema.get("has_organization"):
        out.append(Finding(
            title="缺少 Organization 实体 Schema",
            evidence="未检测到 Organization / LocalBusiness JSON-LD。",
            impact="AI 系统无法把你的站点识别为可验证的实体，难以建立实体图谱。",
            fix="添加含 name/url/logo/sameAs 的 Organization JSON-LD。",
            confidence="Confirmed", severity="High", layer="template",
        ))
    if _ok(schema) and schema.get("sameas_count", 0) < 3:
        out.append(Finding(
            title=f"sameAs 实体链接不足（当前 {schema.get('sameas_count', 0)} 条）",
            evidence=f"Organization schema 的 sameAs 仅 {schema.get('sameas_count', 0)} 条，少于建立实体图谱所需的 3-5 条。",
            impact="AI 无法确认各平台资料属于同一实体，品牌权威难以累积。",
            fix="补齐企业官方社交主页、行业目录、企业信息库等 sameAs 链接。",
            confidence="Confirmed", severity="High", layer="domain",
        ))
    # A template finding maps to the homepage. Sample-only absences cannot justify it.
    if date_state == "absent" and fetch.get("freshness"):
        out.append(Finding(
            title="已测内容无机器可读日期",
            evidence="在有提取记录的页面中未检测到 dateModified / <time datetime> / Last-Modified。",
            impact="读者和检索系统难以核实这些页面的更新时间。",
            fix="核对已测页面的实际发布日期或更新时间，再补充适用的日期标记。",
            confidence="Confirmed", severity="Medium", layer="template",
        ))
    sev = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}
    out.sort(key=lambda f: sev.get(f.severity, 4))
    return out
