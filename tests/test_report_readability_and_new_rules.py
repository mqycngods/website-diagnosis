"""回归测试：报告语义高亮安全性、轻量 SVG 渲染与 5 条新增确定性规则。"""
from __future__ import annotations

from diagnose.analyzers import consistency, coverage, entity_graph
from diagnose.signals import gatherer
from render.html import _highlight_text, render_html_string
from render.model import ComponentScore, Finding, ReportData


def test_highlight_preserves_urls_and_escapes_html():
    raw = (
        "抓取产品页（https://example.com/en/h-pd-68.html?price=1.00&id=204）发现 "
        "$1.00 USD InStock、HTTP 204、33.4/100、HTTP 200 与 <title> 和 Organization。"
    )
    out = _highlight_text(raw)
    # URL 属性与文本不被拆碎
    assert 'href="https://example.com/en/h-pd-68.html?price=1.00&amp;id=204"' in out
    assert "<span" not in out.split('href="', 1)[1].split('"', 1)[0]
    # 原始尖括号被安全转义后再高亮
    assert "<title>" not in out
    assert '&lt;title&gt;' in out
    # 四类语义高亮均命中
    assert 'class="hl-alert"' in out
    assert 'class="hl-metric"' in out
    assert 'class="hl-ok"' in out
    assert 'class="hl-code"' in out


def test_new_rules_duplicate_meta_placeholder_og_price_and_webpage():
    def _page(url, title, desc, og_img="", product_price=None, wp_url="https://example.com/"):
        sd = [{
            "@context": "https://schema.org",
            "@graph": [
                {"@type": "Organization", "@id": "https://example.com/#org", "name": "Acme"},
                {"@type": "WebPage", "url": wp_url, "name": "Hardcoded"},
            ],
        }]
        if product_price is not None:
            sd.append({
                "@context": "https://schema.org",
                "@type": "Product",
                "name": "Part",
                "offers": {"@type": "Offer", "price": product_price, "priceCurrency": "USD"},
            })
        return {
            "url": url,
            "status_code": 200,
            "title": title,
            "meta_tags": {"description": desc, "og:image": og_img},
            "canonical": url,
            "h1_tags": ["Heading"],
            "word_count": 200,
            "text_content": "Sample body text.",
            "structured_data": sd,
        }

    main = _page("https://example.com/en/", "Same Title", "Same Desc", og_img="https://cdn.test/no-pic.jpg")
    articles = {
        "pages": [
            _page("https://example.com/en/a1", "Same Title", "Same Desc"),
            _page("https://example.com/en/a2", "Same Title", "Same Desc"),
        ],
        "product_pages": [
            _page("https://example.com/en/p1", "P1", "Same Desc", product_price=1.0),
            _page("https://example.com/en/p2", "P2", "Same Desc", product_price=1.0),
        ],
    }
    signals = gatherer.gather_all(main, articles)

    con_ids = {i["id"] for i in consistency.analyze(signals)}
    cov_ids = {i["id"] for i in coverage.analyze(signals)}
    ent_ids = {i["id"] for i in entity_graph.analyze(signals)}

    assert "GEO-CON-005" in con_ids
    assert "GEO-CON-006" in con_ids
    assert "GEO-COV-009" in cov_ids
    assert "GEO-ENT-009" in ent_ids
    assert "GEO-ENT-010" in ent_ids


def test_render_uses_lightweight_svg_and_top3_cards():
    report = ReportData(
        domain="example.com",
        url="https://example.com/",
        audit_date="2026-12-31",
        geo_score=52,
        label="Poor",
        label_zh="偏弱",
        description="整体得分 52/100，Organization 缺 sameAs，出现 $1.00 占位低价。",
        components=[
            ComponentScore("citability", "内容引用度", 35, 0.3125, True, "均分 35/100"),
            ComponentScore("content", "内容质量", 40, 0.25, True, "词数偏少"),
            ComponentScore("technical", "技术基础", 80, 0.1875, True, "HTTPS 已启用"),
            ComponentScore("schema", "品牌识别与 Schema", 50, 0.125, True, "缺 sameAs"),
            ComponentScore("platform", "爬虫可达性", 90, 0.125, True, "HTTP 200"),
        ],
        findings=[
            Finding(
                title="产品页输出 $1.00 虚假占位价",
                evidence="实测 3 个产品页均输出 $1.00 USD InStock",
                impact="存在严重价格事实冲突",
                fix="清除 $1.00 占位价并改用询盘入口",
                severity="Critical",
                severity_zh="严重",
                confidence="Confirmed",
                confidence_zh="已确认",
                layer="template",
                layer_zh="模板级",
            ),
        ],
    )
    html = render_html_string(report, offline=True)
    assert "cdn.jsdelivr.net/npm/echarts" not in html
    assert 'id="exec-top-findings"' in html
    assert 'class="hl-alert"' in html
    assert len(html.encode("utf-8")) < 200 * 1024
