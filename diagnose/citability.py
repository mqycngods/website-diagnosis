"""段落可引用性评分（确定性简化版）— 五维度加权，中英通用正则。

五维度（满分）：
  答案块质量(30) 自足性(25) 结构可读性(20) 统计密度(15) 独特信号(10)
"""
from __future__ import annotations

import re

from bs4 import BeautifulSoup

from .access import (display_text, document_references, join_blocks, label_text, prepare_body,
                     remove_control, visible_text, without_instructions)
from .config import cfg
from .http_utils import get, is_challenge_page

DIM_MAX = cfg("citability.dim_max", {"answer_block_quality": 30, "self_containment": 25,
                                     "structural_readability": 20, "statistical_density": 15,
                                     "uniqueness_signals": 10})

_CJK = re.compile(r"[一-鿿]")

# 可引用块的最小长度（词）：低于此值的通常是导航项、按钮文案、小标题碎片，
# 它们既不能被独立引用，积累多了还会稀释整页均分。
MIN_BLOCK_WORDS = 20

# 块级容器：决定「这一段文本归谁」。不限 p，div/section/li/td 等堆叠正文同样纳入，
# 否则把正文全部塞进 div 的 SPA / Nuxt 站点会被误判成 0 个可引用段落。
_BLOCK_TAGS = [
    "h1", "h2", "h3", "h4", "h5", "h6",
    "p", "div", "section", "article", "main", "aside", "ul", "ol", "li",
    "dl", "dt", "dd", "table", "thead", "tbody", "tr", "td", "th",
    "blockquote", "pre", "figure", "figcaption", "details", "summary",
]
_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_BLOCK_SET = set(_BLOCK_TAGS)

# 纯 UI 噪音：既不是正文，也不该计入可引用性
_NOISE_TAGS = {"button", "select", "option", "label", "noscript", "svg", "template"}


def _own_text(el, masks=None, *, preserve_blocks=False) -> str:
    """只取挂在 el 名下、不属于任何块级后代的文本。

    每个文本节点只在「最深的块级祖先」处被取一次，因此全页拼起来不重不漏。
    内联子元素（span/a/strong/br…）整棵取，保证一句被 span 拆开的正文仍然完整。
    """
    return visible_text(el, skip_blocks=_BLOCK_SET, masks=masks, preserve_blocks=preserve_blocks)


def _is_link_soup(el) -> bool:
    """链接密度过高的块视为导航/列表入口，不是正文。

    很多站点不把导航放在 <nav> 里（Nuxt/Vue 常直接铺 div），只能按内容特征识别：
    一个块里绝大多数文字都是 <a> 的锚文本，说明它是入口列表而非叙述性段落。
    """
    text = el.get_text(" ", strip=True)
    if not text:
        return False
    link_text = " ".join(a.get_text(" ", strip=True) for a in el.find_all("a"))
    return len(link_text) > 0.6 * len(text)


def _split_long(text: str, limit: int = 400) -> list:
    """把超长容器（整块内嵌的文章全文）按句子切回段落级。

    用 div 承载正文的站点常把一个栏目的多篇内容全塞进同一个容器，切块器若整块
    送去评分，长度带会直接判 0 分，反而不如按句子还原成可引用的段落。
    """
    return [part for part, _ in _passage_parts(text, text, limit)]


def _passage_parts(text, view, limit=400):
    """Use offsets in the original for both scoring and display, even on repeated sentences."""
    # Insert missing spaces at the same offsets in both copies.
    cuts = [0, *(m.start() for m in re.finditer(r"(?<=[.!?])(?=[A-Z0-9])", text)), len(text)]
    text, view = (" ".join(value[a:b] for a, b in zip(cuts, cuts[1:])) for value in (text, view))
    if _wc(text) <= limit:
        return [(text, display_text(view))]

    out = []
    raw = shown = ""
    start = 0
    for boundary in re.finditer(r"\n|(?<=[.!?。！？])\s+|\Z", text):
        piece = text[start:boundary.start()].strip()
        masked = view[start:boundary.start()].strip()
        start = boundary.end()
        if not piece:
            continue
        if raw and _wc(raw + " " + piece) > limit // 2:
            if _wc(raw) >= MIN_BLOCK_WORDS:
                out.append((raw, display_text(shown)))
            raw = shown = ""
        raw = f"{raw} {piece}".strip()
        shown = f"{shown} {masked}".strip()
    if _wc(raw) >= MIN_BLOCK_WORDS:
        out.append((raw, display_text(shown)))
    return out or [(text, display_text(view))]


def _iter_blocks(soup):
    for kind, raw, _ in _passage_views(soup):
        yield kind, raw


def _passage_views(soup):
    """按文档顺序产出 (kind, text)，kind 为 'heading' 或 'text'。

    不依赖 <p> 标签：正文写在 div/span 里同样能提取。
    """
    # Use the same control boundaries and setup signals as the access check.
    masks, _ = document_references(soup)
    _, login, local, setup = prepare_body(soup, keep_headings=True)
    for el in soup.find_all(["header", "button", "select", "svg", "textarea", "label"]):
        if el.parent is not None:
            remove_control(el)
    for el in soup.find_all(_BLOCK_TAGS):
        if el.name in _NOISE_TAGS or el.find_parent(_NOISE_TAGS):
            continue
        if el.name in _HEADING_TAGS:
            t = label_text(el, " ")
            if t:
                yield "heading", t, label_text(el, " ", masks=masks) if masks else t
            continue
        t = _own_text(el)
        view = _own_text(el, masks, preserve_blocks=True)
        if login or local or setup:
            view = without_instructions(t, view)
            t = without_instructions(t)
        if not t:
            continue
        # 入口列表（导航、链接墙）不是叙述性正文，不参与可引用性评分
        if len(t) > 60 and _is_link_soup(el) and _wc(t) < 120:
            continue
        yield "text", t, view


def _wc(text: str) -> int:
    """中英文混合的"词数"估计：英文按空格分词，中文按字符计。

    实现统一在 diagnose/text_metrics.py，与 fetch 的 word_count 同一口径，
    避免两套度量并存导致同一页面在不同章节得出相反的"薄/厚"结论。
    """
    from .text_metrics import word_count
    return word_count(text)


def _score_passage(text: str, heading: str = "") -> dict:
    words = text.split()
    wc = _wc(text)
    s = {k: 0 for k in DIM_MAX}

    # 1. 答案块质量
    if re.search(r"\b\w+\s+(?:is|are|means|refers to)\s|是指|指的是|是一种|是一个", text, re.I):
        s["answer_block_quality"] += 15
    first60 = " ".join(words[:60])
    if re.search(r"\d+%|\$\d|\d+\s*(?:million|billion|万|亿)|是|为", first60):
        s["answer_block_quality"] += 15
    if heading and heading.rstrip().endswith(("?", "？")):
        s["answer_block_quality"] += 10
    sentences = re.split(r"[.!?。！？]+", text)
    clear = sum(1 for x in sentences if 4 <= len(x.split()) <= 25)
    if sentences:
        s["answer_block_quality"] += int(clear / len(sentences) * 10)
    if re.search(r"according to|studies? show|research shows|数据显示|研究表明|根据", text, re.I):
        s["answer_block_quality"] += 10
    s["answer_block_quality"] = min(s["answer_block_quality"], 30)

    # 2. 自足性（长度带：英 134-167 / 中 90-120）
    if 90 <= wc <= 167:
        s["self_containment"] += 10
    elif 70 <= wc <= 200:
        s["self_containment"] += 7
    elif wc < 20 or wc > 400:
        s["self_containment"] += 0
    else:
        s["self_containment"] += 4
    pronouns = len(re.findall(r"\b(?:it|they|this|that|these|those|he|she)\b|它|他们|这|那", text, re.I))
    ratio = pronouns / wc if wc else 1
    s["self_containment"] += 8 if ratio < 0.02 else 5 if ratio < 0.04 else 3 if ratio < 0.06 else 0
    proper = len(re.findall(r"\b[A-Z][a-z]+\b", text))
    s["self_containment"] += 7 if proper >= 3 else 4 if proper >= 1 else 0
    s["self_containment"] = min(s["self_containment"], 25)

    # 3. 结构可读性
    if sentences:
        avg = wc / len(sentences)
        s["structural_readability"] += 8 if 8 <= avg <= 22 else 5 if 6 <= avg <= 26 else 2
    if re.search(r"first|second|finally|additionally|首先|其次|最后|此外|另外", text, re.I):
        s["structural_readability"] += 4
    if re.search(r"\d+[\.\)、]\s|步骤|第[一二三四]", text):
        s["structural_readability"] += 4
    if "\n" in text:
        s["structural_readability"] += 4
    s["structural_readability"] = min(s["structural_readability"], 20)

    # 4. 统计密度
    s["statistical_density"] += min(len(re.findall(r"\d+(?:\.\d+)?%", text)) * 3, 6)
    s["statistical_density"] += min(len(re.findall(r"\$[\d,]+|\d+\s*(?:元|万元|亿元)", text)) * 3, 5)
    s["statistical_density"] += min(len(re.findall(r"\b\d+(?:,\d{3})*\s*(?:users|customers|pages|个|家|人)", text, re.I)) * 2, 4)
    if re.search(r"\b20(?:1\d|2[0-6])\b", text):
        s["statistical_density"] += 2
    if re.search(r"Gartner|Forrester|McKinsey|Google|研究|报告|数据", text):
        s["statistical_density"] += 2
    s["statistical_density"] = min(s["statistical_density"], 15)

    # 5. 独特信号
    if re.search(r"our (?:research|study|data)|we found|我们的(?:研究|数据|调查)|我们发现", text, re.I):
        s["uniqueness_signals"] += 5
    if re.search(r"case study|for example|for instance|例如|比如|案例", text, re.I):
        s["uniqueness_signals"] += 3
    s["uniqueness_signals"] = min(s["uniqueness_signals"], 10)

    total = sum(s.values())
    grade = "A" if total >= 80 else "B" if total >= 65 else "C" if total >= 50 else "D" if total >= 35 else "F"
    return {"heading": heading, "content": text, "word_count": wc,
            "total_score": total, "grade": grade, "breakdown": s,
            "preview": " ".join(words[:30])}


def score_citability(url: str, timeout: int = 30) -> dict:
    result = {"url": url, "average_citability_score": 0.0, "total_blocks_analyzed": 0,
              "grade_distribution": {"A": 0, "B": 0, "C": 0, "D": 0, "F": 0},
              "top_5_citable": [], "bottom_5_citable": [], "all_blocks": [], "errors": []}
    try:
        resp = get(url, timeout=timeout)
    except Exception as e:
        result["errors"].append(f"抓取失败：{e}")
        return result

    # 拿到的是 WAF 质询页时不能当作「页面没有正文」——否则会把限流误报成内容缺陷
    from .scope import active_scope
    if active_scope.get() is None and is_challenge_page(resp.text, resp.status_code):
        result["errors"].append(
            f"抓到 WAF 质询页（HTTP {resp.status_code}），本次未测量，请重跑")
        return result

    soup = BeautifulSoup(resp.text, "lxml")
    scored, paragraphs = [], []
    heading = shown_heading = "引言"

    def flush():
        content = " ".join(raw for raw, _ in paragraphs)
        if _wc(content) < MIN_BLOCK_WORDS:
            return
        view = join_blocks(shown for _, shown in paragraphs)
        for part, shown in _passage_parts(content, view):
            # All decisions and scores use the original text, never a placeholder.
            row = _score_passage(part, heading)
            preview = re.match(r"(?:\S+\s*){0,30}", shown).group().rstrip()
            row.update(heading=shown_heading, content=shown, preview=preview)
            scored.append(row)

    for kind, text, shown in _passage_views(soup):
        if kind == "heading":
            flush()
            heading, shown_heading = text, shown
            paragraphs.clear()
        elif _wc(text) >= 5:
            paragraphs.append((text, shown))
    flush()
    if not scored:
        result["errors"].append(f"未找到 {MIN_BLOCK_WORDS} 词以上的内容段落")
        return result

    for b in scored:
        result["grade_distribution"][b["grade"]] += 1
    result["all_blocks"] = scored
    result["total_blocks_analyzed"] = len(scored)
    result["average_citability_score"] = round(
        sum(b["total_score"] for b in scored) / len(scored), 1)
    by_score = sorted(scored, key=lambda x: x["total_score"], reverse=True)
    result["top_5_citable"] = by_score[:5]
    result["bottom_5_citable"] = by_score[-5:][::-1]
    return result
