"""页面级编辑建议。缺项不等于 Google 抓取或收录失败。

通用规则：
- 列表页（H1 为 blog/news/products 等通用词）应有更语义的标题与描述
- 所有页面应有非空 meta_description
- H1 不应为空、不应过于通用
- 每页都应有 canonical / og:title / og:image
"""
from __future__ import annotations

import re

from . import make_issue, register


GENERIC_H1 = {"blog", "news", "products", "articles", "home", "index", "welcome",
              "博客", "新闻", "产品", "文章", "首页"}


def _v(sig):
    return (sig or {}).get("value")


def _is_generic_h1(h1: str) -> bool:
    if not h1:
        return True
    n = h1.strip().lower()
    if n in GENERIC_H1:
        return True
    n_clean = re.sub(r"[|\-–—·].*$", "", n).strip()
    return n_clean in GENERIC_H1


@register("coverage")
def analyze(signals: dict) -> list:
    """分析覆盖完备性。同 kind 的多页问题自动聚合为一条，affected_pages 列出所有页面。

    页面范围：主页 + 文章页 + 产品页 + 功能页（functional_pages）。
    coverage 是页面级卫生规则（H1/meta/canonical/og），对所有页型适用；
    内容质量类规则（argumentation 等）不消费功能页，见各自分析器。
    """
    raw_issues = []
    main = signals.get("main_page") or {}

    # 所有页面：主页 + 文章页 + 产品页 + 功能页
    all_pages = [main] + (signals.get("article_pages") or []) + \
                (signals.get("product_pages") or []) + \
                (signals.get("functional_pages") or [])

    for pg in all_pages:
        if not pg:
            continue
        meta = pg.get("meta") or {}
        entity = pg.get("entity") or {}
        url = _v(meta.get("url")) or ""

        h1_list = _v(meta.get("h1_tags")) or []
        h1 = h1_list[0] if h1_list else ""

        # 规则 1a：H1 完全缺失（原 h1_too_generic 的 `if h1` 前置条件导致空 H1 被静默跳过）
        if not h1:
            raw_issues.append(make_issue(
                category="coverage", kind="h1_missing", severity="Low",
                title="页面缺 H1 标签",
                evidence={
                    "url": {"value": url, "location": "page"},
                    "title": {"value": _v(meta.get("title")), "location": "<title>"},
                },
                impact="核对读者能否从可见主标题和正文识别页面主题。",
                fix="为该页模板补一个语义化 H1（与 title 保持一致的栏目/页面名）。",
                layer="template", page_url=url,
            ))
        # 规则 1b：H1 通用性
        elif _is_generic_h1(h1):
            raw_issues.append(make_issue(
                category="coverage", kind="h1_too_generic", severity="High",
                title=f"H1 过于通用：「{h1}」",
                evidence={
                    "h1": {"value": h1, "location": "HTML <h1>"},
                    "url": {"value": url, "location": "page"},
                },
                impact="通用标题可能缺少区分不同栏目所需的主题信息。",
                fix="把 H1 改为语义化的栏目名称，写清栏目面向的读者和主题。",
                layer="template", page_url=url,
            ))

        # 规则 2：meta_description 缺失
        if not _v(meta.get("meta_description")):
            raw_issues.append(make_issue(
                category="coverage", kind="meta_description_missing", severity="Medium",
                title="页面缺 meta description",
                evidence={
                    "url": {"value": url, "location": "page"},
                    "title": {"value": _v(meta.get("title")), "location": "<title>"},
                },
                impact="搜索摘要可能来自页面正文，需核对标题与正文是否清楚说明用途。",
                fix="为该页面撰写准确简明的 meta description，概括页面核心价值。",
                layer="template", page_url=url,
            ))

        # 规则 4：og:title / og:image 缺失
        if not _v(meta.get("og_title")):
            raw_issues.append(make_issue(
                category="coverage", kind="og_title_missing", severity="Low",
                title="缺 og:title",
                evidence={"url": {"value": url, "location": "page"}},
                impact="部分平台可能采用其他标题，需在实际分享渠道复核。",
                fix='补 <meta property="og:title">。',
                layer="template", page_url=url,
            ))
        if not _v(meta.get("og_image")):
            raw_issues.append(make_issue(
                category="coverage", kind="og_image_missing", severity="Low",
                title="缺 og:image",
                evidence={"url": {"value": url, "location": "page"}},
                impact="部分平台可能使用其他图片，需在实际分享渠道复核。",
                fix="补 1200x630 的 og:image。",
                layer="template", page_url=url,
            ))

        # 规则 5：canonical 缺失
        if not _v(meta.get("canonical")):
            raw_issues.append(make_issue(
                category="coverage", kind="canonical_missing", severity="Medium",
                title="页面缺 canonical 链接",
                evidence={"url": {"value": url, "location": "page"}},
                impact="若存在重复地址，核对重定向、内链和地图是否共同指向首选版本。",
                fix='在 <head> 中加 <link rel="canonical" href="...">。',
                layer="template", page_url=url,
            ))

    # Optional fields and FAQ markup do not determine Search access.
    return _aggregate_by_kind(raw_issues)


def _aggregate_by_kind(issues: list) -> list:
    """把同 kind + 同 severity + 同 title 的多页 issue 聚合为一条。

    - 单页问题：保持原样
    - 多页问题：合并 affected_pages 列表，title 加「(N 个页面)」，
      fix 前加「模板级问题，改一处修复全部」前缀
    """
    groups = {}
    for it in issues:
        key = (it.get("kind"), it.get("severity"), it.get("title"))
        groups.setdefault(key, []).append(it)

    out = []
    for key, items in groups.items():
        if len(items) == 1:
            # 单页问题：保持原样，但补 affected_pages 便于统一渲染
            item = items[0]
            item["affected_pages"] = [item.get("page_url")] if item.get("page_url") else []
            item["page_count"] = 1
            item["is_template_level"] = False
            out.append(item)
            continue

        # 多页问题：聚合
        first = items[0]
        pages = [it.get("page_url") for it in items if it.get("page_url")]
        pages = list(dict.fromkeys(pages))  # 保序去重

        # 合并 evidence：保留首个，但把 pages 列表加进去
        merged_evidence = dict(first.get("evidence") or {})
        merged_evidence["affected_pages"] = {
            "value": pages[:10],  # 最多展示 10 条
            "location": "multiple pages",
        }

        # 标题加计数
        base_title = first.get("title", "")
        new_title = f"{base_title}（{len(pages)} 个页面）"

        # fix 前加「模板级问题」提示（URL 统一转相对路径展示，不硬编码任何站点域名）
        base_fix = first.get("fix", "")
        def _rel(u):
            from urllib.parse import urlparse
            p = urlparse(u)
            return (p.path or "/") if p.scheme else u
        new_fix = (f"【模板级问题】改一处即可修复全部 {len(pages)} 个页面。"
                   f"涉及页面：{', '.join(_rel(p) for p in pages[:5])}"
                   f"{' 等' if len(pages) > 5 else ''}。"
                   f"\n\n{base_fix}")

        aggregated = dict(first)
        aggregated.update({
            "title": new_title,
            "fix": new_fix,
            "evidence": merged_evidence,
            "affected_pages": pages,
            "page_count": len(pages),
            "is_template_level": True,
            "page_url": pages[0] if pages else "",  # 主展示页面取第一个
            # 影响升级：N 个页面都有这个问题，影响面更大
            "impact": first.get("impact", "") + f"（此问题在 {len(pages)} 个页面同时存在，说明是模板级 bug 而非单点问题）",
        })
        out.append(aggregated)

    return out
