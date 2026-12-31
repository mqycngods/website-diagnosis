"""Jinja2 渲染入口 — ReportData → 单文件中文 HTML。

模板加载双模式：
  1. 本地开发：FileSystemLoader 读 templates/ 目录（改模板即时生效）
  2. 平台部署：templates/ 无法上传时，从 render/inline_templates.py 的
     TEMPLATES dict 加载（由 scripts/inline_templates.py 预生成）
优先用文件系统（开发友好），目录不存在时自动回退内联。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from jinja2 import Environment, DictLoader, FileSystemLoader, select_autoescape

from .charts import compute_charts

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"


def _make_env() -> Environment:
    if TEMPLATES.is_dir():
        loader = FileSystemLoader(str(TEMPLATES))
    else:
        # 平台部署：templates/ 不在，用内联模板
        from .inline_templates import TEMPLATES as INLINE
        loader = DictLoader(INLINE)
    env = Environment(
        loader=loader,
        autoescape=select_autoescape(("html", "j2")),
        trim_blocks=True, lstrip_blocks=True,
    )
    env.filters["autolink"] = _autolink_urls
    env.filters["highlight"] = _highlight_text
    return env


# 语义高亮规则（仅作用于 <a> 标签之外的纯文本段，避免切碎 URL 与 HTML 属性）
_HL_RULES = (
    # 1. 高危异常 / 假价 / 缺失 / 错误状态码 / 占位文件（浅红底深红加粗）
    (re.compile(
        r"(?:\$\s*1(?:\.00?)?(?:\s*USD(?:\s*InStock)?)?"
        r"|HTTP\s*(?:204|206|401|403|404|429|500|502|503)(?:\s+No Content)?"
        r"|no[-_]?pic\.jpg"
        r"|0A\s*/\s*0B\s*/\s*0C(?:\s*/\s*\d+D\s*/\s*\d+F)?"
        r"|100%\s*(?:完全相同|重复|一致)"
        r"|虚假占位价|占位低价|模板硬编码|硬编码指向|间歇性\s*HTTP\s*204|强制返回\s*gzip|事实冲突|严重污染|双重污染)"
    ), "hl-alert"),
    # 2. 正向达标信号（浅绿底墨绿加粗）
    (re.compile(
        r"(?:HTTP\s*200(?:\s+OK)?|(?<![A-Za-z0-9/])HTTPS(?![A-Za-z0-9/])|Allow:\s*/"
        r"|IATF\s*16949|ISO\s*(?:9001|14001|45001)|相似度\s*1\.000)"
    ), "hl-ok"),
    # 3. 关键量化指标 / 分数 / 周期 / 工程参数（暖橙底深橙加粗）
    (re.compile(
        r"(?:\b\d+(?:\.\d+)?\s*/\s*100\b"
        r"|\b\d+\s*/\s*\d+(?:\s*(?:安全头|安全响应头))?"
        r"|\b\d+(?:[–—-]\d+)?\s*(?:%|°C|MPa|mm|px|词|字节|个月|天|小时|分钟|年)"
        r"|\b\d{1,3}(?:,\d{3})+\s*字节"
        r"|(?:逾|超过|约|共)\s*\d+(?:\.\d+)?\s*(?:个|篇|块|条|页|%|个月))"
    ), "hl-metric"),
    # 4. 技术标识符 / Schema 实体 / 标签 / 关键文件（浅暖灰等宽微胶囊）
    (re.compile(
        r"(?:&lt;/?(?:title|h1|h2|meta(?:\s+[^&;]{1,36})?|link|table)&gt;"
        r"|(?<![A-Za-z0-9._/-])(?:"
        r"Organization|WebSite|WebPage|NewsArticle|BlogPosting|Product|Offer|Person|Service|FAQPage"
        r"|JSON-LD|sameAs|foundingDate|articleSection|mainEntityOfPage|inLanguage|worksFor"
        r"|robots\.txt|llms(?:-full)?\.txt|sitemap\.xml|og:image|og:title|og:url|canonical|hreflang"
        r"|Accept-Encoding(?::\s*identity)?|Vary(?::\s*Accept-Encoding)?|Permissions-Policy|Referrer-Policy"
        r"|GPTBot|OAI-SearchBot|ChatGPT-User|ClaudeBot|PerplexityBot|GoogleBot|BingBot|Amazonbot"
        r")(?![A-Za-z0-9_-]))"
    ), "hl-code"),
)


def _highlight_segment(seg: str) -> str:
    """对单段已 HTML 转义的纯文本应用语义高亮，按优先级单次扫描不嵌套。"""
    if not seg:
        return seg
    tokens = []
    pos = 0
    n = len(seg)
    while pos < n:
        best = None
        best_cls = None
        for rx, cls in _HL_RULES:
            m = rx.search(seg, pos)
            if m and (best is None or m.start() < best.start()):
                best = m
                best_cls = cls
        if best is None:
            tokens.append(seg[pos:])
            break
        if best.start() > pos:
            tokens.append(seg[pos:best.start()])
        tokens.append(f'<span class="{best_cls}">{best.group(0)}</span>')
        pos = best.end()
    return "".join(tokens)


def _highlight_text(text: str) -> str:
    """先做安全转义与自动链接，再对链接外部纯文本做语义高亮。"""
    if not text or not isinstance(text, str):
        return text
    linked = _autolink_urls(text)
    parts = re.split(r"(<a\b[^>]*>.*?</a>)", linked, flags=re.S)
    return "".join(
        part if part.startswith("<a ") else _highlight_segment(part)
        for part in parts
    )


def _autolink_urls(text: str) -> str:
    """把文本中的独立 URL 转换为 <a href="..." target="_blank"> 链接。

    严格匹配，清洗末尾附带的括号、句号等中英文标点，防止 URL 错乱。
    先做 HTML 转义，再提取 URL 替换为 <a>——防止 finding 文本里含
    <script>/<head>/<details> 等关键字时被浏览器当真实标签解析，破坏文档结构。
    """
    if not text or not isinstance(text, str):
        return text

    import html as _html
    # 先转义：< > & " ' 全部变为实体，URL 里的 : / ? & = # 不受影响（& 变 &amp; 仍可被正则命中）
    escaped = _html.escape(text, quote=False)

    url_pattern = re.compile(r'(https?://[^\s<>"\'()（）「」『』、，。；！？]+)')

    def replace_match(m):
        raw_url = m.group(1)
        # 清除结尾处因括号或标点多抓的字符
        clean_url = re.sub(r'[\)）\>、，。；！？\.,;!]+$', '', raw_url)
        trailing = raw_url[len(clean_url):]
        # href 属性里的 & 要还原为 &amp;（_html.escape 已把 & 转为 &amp;），href 属性值保持转义态合法
        return f'<a href="{clean_url}" target="_blank" rel="noopener noreferrer" style="color:var(--accent,#1a73e8);text-decoration:underline;text-underline-offset:2px;word-break:break-all">{clean_url}</a>{trailing}'

    return url_pattern.sub(replace_match, escaped)


def render_html_string(report, offline: bool = False) -> str:
    """渲染为 HTML 字符串（不写文件）— 平台工具/无文件系统环境用。"""
    report.chart_data = compute_charts(report)

    env = _make_env()

    def _safe(o):
        return json.dumps(o, ensure_ascii=False, default=str).replace("</", "<\\/")

    # 图表已切换为轻量纯内联 SVG 渲染，不再嵌入 1 MB+ 全量 ECharts
    echarts_js = ""

    template = env.get_template("base.html.j2")
    return template.render(
        report=report,
        report_json=_safe(report.to_dict()),
        chart_json=_safe(report.chart_data),
        offline=offline, echarts_js=echarts_js,
        generated_at=datetime.now().isoformat(timespec="seconds"),
    )


def render_html(report, output_path, offline: bool = False) -> Path:
    html = render_html_string(report, offline=offline)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out
