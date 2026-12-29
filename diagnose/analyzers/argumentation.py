"""论证质量分析：内容是否有具体数字、外部权威引用、平衡的对比。

脚本只做「表面信号」采集（数字计数 / 绝对化词 / 权威外链计数），
深度语义判断交给 agent 在 Phase 2 用 LLM 完成。
"""
from __future__ import annotations

from . import make_issue, register


def _v(sig):
    return (sig or {}).get("value")


@register("argumentation")
def analyze(signals: dict) -> list:
    issues = []
    main = signals.get("main_page") or {}
    content = main.get("content") or {}
    meta = main.get("meta") or {}
    url = _v(meta.get("url")) or ""

    # ─── 规则 1：绝对化表述密度 ──────────────────────────────────
    abs_terms = _v(content.get("absolute_terms")) or []
    word_count = _v(content.get("word_count")) or 0

    if abs_terms and word_count > 0:
        # 每 500 词超过 1.5 个绝对化词 = 高密度（阈值从 2 降到 1.5，对营销型首页更敏感）
        density = len(abs_terms) / max(word_count / 500, 1)
        if density >= 1.5:
            issues.append(make_issue(
                category="argumentation",
                kind="high_absolute_density",
                severity="Medium",
                title=f"正文绝对化表述密度高（{len(abs_terms)} 处 / {word_count} 词）",
                evidence={
                    "absolute_terms": {"value": [t["term"] for t in abs_terms[:10]],
                                       "location": "text_content"},
                    "word_count": {"value": word_count, "location": "page"},
                },
                impact="绝对化表述缺乏适用边界，读者难以核实比较依据。",
                fix="把绝对化表述收窄为「在 X 场景下」「对 Y 需求而言」等具体限定语；或为每个绝对化结论补充可验证的对比维度（如「价格对比」「规格对比」）。",
                layer="editorial",
                page_url=url,
            ))

    # ─── 规则 2：独立第三方证据外链数量（通用，不依赖行业白名单） ─
    links = _v(content.get("links")) or {}
    citation_count = links.get("citation_count", 0)
    citations = links.get("citations", [])

    if citation_count == 0 and word_count > 800:
        issues.append(make_issue(
            category="argumentation",
            kind="no_authority_external_links",
            severity="High",
            title=f"正文 {word_count} 词但无任何指向独立第三方来源/评测的外链",
            evidence={
                "word_count": {"value": word_count, "location": "page"},
                "citation_count": {"value": 0, "location": "external_links"},
                "same_brand_count": {"value": links.get("same_brand_count", 0),
                                     "location": "external_links"},
                "utility_count": {"value": links.get("utility_count", 0),
                                  "location": "external_links"},
            },
            impact="样本未见独立外部资料，需核实文中有哪些论断需要旁证。",
            fix="为核心论点补充 3-5 条指向独立第三方来源的链接：行业权威媒体 / 专业评测机构 / 学术标准与认证机构 / 百科资料。每条链接应支撑一个具体事实或测试结论，避免单纯放置无意义链接。",
            layer="editorial",
            page_url=url,
        ))
    elif citation_count < 3 and word_count > 800:
        issues.append(make_issue(
            category="argumentation",
            kind="few_authority_external_links",
            severity="Medium",
            title=f"正文 {word_count} 词仅 {citation_count} 条独立第三方外链，偏少",
            evidence={
                "word_count": {"value": word_count, "location": "page"},
                "citation_count": {"value": citation_count, "location": "external_links"},
                "citations": {"value": [c["url"] for c in citations[:5]],
                              "location": "external_links"},
                "citation_domains": {"value": links.get("citation_domains", []),
                                    "location": "external_links"},
            },
            impact="按论断补充必要的独立证据，不按外链数量判断可信度。",
            fix="在需要旁证的论断旁标明独立来源及对应段落。",
            layer="editorial",
            page_url=url,
        ))

    # ─── 规则 3：数字密度低 ──────────────────────────────────────
    numbers = _v(content.get("numbers")) or {}
    num_count = numbers.get("count", 0)

    if word_count > 800 and num_count < 3:
        issues.append(make_issue(
            category="argumentation",
            kind="low_numeric_density",
            severity="Medium",
            title=f"正文 {word_count} 词但具体数字仅 {num_count} 个",
            evidence={
                "word_count": {"value": word_count, "location": "page"},
                "numbers_count": {"value": num_count, "location": "text_content"},
                "examples": {"value": numbers.get("examples", []), "location": "text_content"},
            },
            impact="若正文比较规格或价格，需检查是否给出读者能核对的数值和条件。",
            fix="按已核实的规格表或测试记录补充相关数据、单位及适用范围。",
            layer="editorial",
            page_url=url,
        ))

    return issues
