"""Page and site observations. These never create scoring inputs."""
from __future__ import annotations

import math
import re
from collections import Counter
from urllib.parse import unquote, urljoin, urlsplit

from .access import excerpt_prefix, public_url
from .context import page_key
from .sampling import ARTICLE_PATH, PRODUCT_PATH

ARTICLE = {"Article", "BlogPosting", "NewsArticle"}
PAGE = ARTICLE | {"WebPage", "Product", "FAQPage", "AboutPage", "ContactPage"}


def nodes(value):
    if isinstance(value, list):
        for item in value:
            yield from nodes(item)
    elif isinstance(value, dict) and not value.get("__parse_error"):
        if "@type" in value:
            yield value
        yield from nodes(value.get("@graph"))


def types(node):
    raw = node.get("@type")
    return {s.rsplit("/", 1)[-1] for s in (raw if isinstance(raw, list) else [raw])
            if isinstance(s, str)}


def same_language(one, two):
    a, b = one.lower().replace("_", "-"), two.lower().replace("_", "-")
    return a == b or a.startswith(b + "-") or b.startswith(a + "-")


class Evidence:
    def __init__(self, rows=None, sample=None):
        self.rows = {} if rows is None else rows
        self.sample = sample

    def for_page(self, page):
        """Bind the sample before inserting checks that share a display URL."""
        number = page.get("sample_number") or (page.get("access") or {}).get("sample")
        return Evidence(self.rows, number)

    def add(self, url, key, title, state, value, action, verify, *, sample=None):
        if sample is None:
            sample = self.sample
        identity = (url, key, sample)
        if identity not in self.rows:
            self.rows[identity] = dict(url=public_url(url), key=key, title=title, state=state,
                                       value=value, action=action, verify=verify)
            if sample is not None:
                self.rows[identity]["sample"] = sample

    def page(self, p, *, intent="", expected="", organization="", single=False, deep=False):
        url = p.get("final_url") or p.get("url") or ""
        visible = p.get("visible_excerpt")
        meta = p.get("meta_tags") or {}
        content = {"搜索意图": intent or None, "slug": unquote(urlsplit(url).path.rstrip("/").split("/")[-1]) if url else None,
                   "标题": p.get("title"), "H1": p.get("h1_tags"), "可见正文节选": excerpt_prefix(visible or "", 260),
                   "描述": p.get("description") or meta.get("description"), "canonical": p.get("canonical")}
        if intent:
            content["字面包含目标短语"] = {
                field: intent.casefold() in value.replace("-", " ").casefold() if value else None
                for field, value in (("slug", content["slug"]), ("标题", p.get("title")), ("静态正文节选", visible))
            }
        self.add(url, "intent", "搜索意图与页面内容", "待核" if intent else "未测", content,
                 "字面匹配不能判断语义。逐项核对网址、标题承诺和正文答案，缺目标时先确认搜索意图。",
                 "用同一问题阅读首屏及全文，人工确认是否解决问题。")
        if single:
            from .analyzers.coverage import analyze
            from .signals.meta_signals import gather
            from .analyzers.consistency import analyze as consistency
            signals = {"main_page": {"meta": gather(p)}}
            for issue in analyze(signals) + consistency(signals):
                source = {"GEO-COV-002": "meta_tags", "GEO-COV-004": "meta_tags",
                          "GEO-COV-005": "meta_tags", "GEO-COV-006": "canonical",
                          "GEO-COV-007": "h1_tags"}.get(issue["id"])
                if source and source not in p:
                    continue
                self.add(url, issue["id"], issue["title"], "观察", issue["evidence"],
                         issue["fix"], "复查发布后 HTML 中对应字段。")
        headings = p.get("heading_structure") or []
        missing_alt = ([i for i in p["image_context"] if i["用途"] in ("缺属性","链接图片待核")]
                       if "image_context" in p else [i.get("src") for i in p.get("images") or [] if not i.get("alt")])
        self.add(url, "reading", "静态正文与可读性", "待核" if missing_alt or not visible else "观察",
                 {"标题层级": headings[:12], "静态词数": p.get("word_count"),
                  "空替代文本的图片": missing_alt[:5],
                  "内链数": sum(bool(i["地址"]) for i in p["dom_links"]) if url and "dom_links" in p else None,
                  "服务端正文线索": p.get("has_ssr_content")},
                 "对照标题顺序和段落，区分装饰图与承载信息的图片。",
                 "关闭脚本后逐段核对，再与浏览器渲染结果比较。")
        if "title" in p and not p["title"]:
            self.add(url, "title", "未发现页面标题", "观察", p["title"], "为整页补写具体标题。", "复查 head 中的 title。")
        if url and p.get("canonical") and urljoin(url, p["canonical"]) != url:
            self.add(url, "canonical", "规范地址与样本不同", "待核", p["canonical"],
                     "确认参数、尾斜线和语言版本是否有意合并。", "核对最终地址和发布模板。")
        self.schema(p, url, expected, organization)
        if deep:
            self.cards(url, meta if "meta_tags" in p else None)

    def schema(self, p, url, expected, organization):
        blocks = p.get("structured_data")
        entities = list(nodes(blocks))
        errors = [e for e in p.get("errors") or [] if isinstance(e, dict)
                  and (e.get("kind") == "invalid_jsonld" or e.get("auto_fixed"))]
        bad = any(e.get("kind") == "invalid_jsonld" for e in errors)
        declared = sorted({t for n in entities for t in types(n)})
        if bad:
            state = "解析失败"
        elif errors or (blocks and not entities) or (p.get("jsonld_blocks") and not blocks):
            state = "待核"
        else:
            state = "观察" if blocks is not None else "未测"
        self.add(url, "jsonld", "JSON-LD 解析与页型", state,
                 {"指定页型": expected or None, "声明类型": declared, "解析记录": errors,
                  "块数": len(blocks) if blocks is not None else None},
                 "核对原始脚本语法和发布模板，自动修复只用于读取。",
                 "重新解析原始 HTML，逐块检查类型和错误位置。")
        if expected and entities and not (set(declared) & (ARTICLE if expected == "Article" else {expected})):
            self.add(url, "page-type", "声明与指定页型不同", "待核", [expected, declared],
                     "核对主实体与页面用途。", "在最终模板复查主实体类型。")
        for index, entity in enumerate(entities):
            kinds = types(entity)
            is_org = "Organization" in kinds
            if not is_org and not kinds & PAGE:
                continue
            key = f"entity-{index}"
            language = entity.get("inLanguage")
            lang = p.get("lang")
            if language and not is_org:
                values = language if isinstance(language, list) else [language]
                match = lang and any(isinstance(v, str) and same_language(lang, v) for v in values)
                self.add(url, key + "-lang", "页面与结构化语言", "一致" if match else "待核" if lang else "未测",
                         {"html.lang": lang, "inLanguage": language, "类型": sorted(kinds)},
                         "确认本地化版本和区域标记。", "比对正文语言、html.lang 和 inLanguage。")
            target = organization if is_org else url
            raw = entity.get("url") or entity.get("mainEntityOfPage") or entity.get("@id")
            if isinstance(raw, dict):
                raw = raw.get("@id")
            resolved = urljoin(url, raw).split("#")[0] if isinstance(raw, str) and raw else None
            if is_org and not entity.get("url"):
                # A fragment identifies an organization node, not its official homepage.
                resolved = None
            state = "未测" if not target or not resolved else "一致" if resolved == target else "待核"
            self.add(url, key, "组织官网地址" if is_org else "页面实体地址", state,
                     {"类型": sorted(kinds), "声明地址": raw, "对照地址": target or None,
                      "名称": entity.get("headline") or entity.get("name"), "H1": p.get("h1_tags"),
                      "正文节选": excerpt_prefix(p.get("visible_excerpt") or "", 150)},
                     "核实实体身份和引用关系。组织官网需独立确认。", "比对发布页与原始 JSON-LD，事实差异交人工核实。")

    def cards(self, url, meta):
        measured = meta is not None
        meta = meta or {}
        fields = ("title", "description", "image")
        og = {k: meta.get("og:" + k) for k in (*fields, "type", "url")}
        twitter = {k: meta.get("twitter:" + k) for k in (*fields, "card")}
        fallback = [k for k in fields if not twitter[k] and og[k]]
        missing = [k for k in fields if not twitter[k] and not og[k]]
        # Existing coverage owns missing og:title/image. This row is a single preview, never a finding.
        valid_type = twitter["card"] in ("summary", "summary_large_image")
        invalid_urls = [key for key in ("og:image", "og:url", "twitter:image")
                        if meta.get(key) and not public_url(meta[key])]
        state = "待核" if missing or invalid_urls or not all(og.values()) or not valid_type else "完整"
        self.add(url, "social", "分享卡片与回退", state if measured else "未测",
                 {"OG": og, "Twitter": twitter, "可从 OG 回退": fallback, "缺少可用值": missing, "待核地址": invalid_urls},
                 "确认卡片类型和图文来源，优先补两套标签均缺失的值。",
                 "核对最终 HTML，并用获准的预览工具确认实际展示。")

    def distribution(self, url, sitemap):
        urls = list(dict.fromkeys(u for u in sitemap.get("sample_urls") or [] if public_url(u)))
        directories, kinds = Counter(), Counter()
        for item in urls:
            path = urlsplit(item).path
            directories[path.strip("/").split("/")[0] or "/"] += 1
            kinds["文章候选" if ARTICLE_PATH.search(path) else "产品候选" if PRODUCT_PATH.search(path)
                  else "首页" if path in ("", "/") else "其他"] += 1
        self.add(sitemap.get("used_url") or url, "sitemap", "站点地图抽样分布", "观察" if urls else "未测",
                 {"去重样本量": len(urls) if urls else None,
                  "目录": dict(directories) or sitemap.get("path_hints"), "路径推测页型": dict(kinds),
                  "示例": [public_url(u) for u in urls[:5]]},
                 "核对缺少的目录和语言版本。地图样本量不能说明收录量。",
                 "逐项核对原始 loc 和站长工具中的索引结果。")

    def languages(self, p, pages):
        url = p.get("final_url") or p.get("url")
        alternates = p.get("alternates") or []
        if not alternates:
            self.add(url, "language", "语言版本关系", "未测", p.get("alternates"),
                     "确认是否有其他语言版本。", "复查已有语言样本。")
        for link in alternates:
            destination = urljoin(url, link["href"])
            other = pages.get(page_key(destination)) or {}
            reverse = other.get("alternates")
            back = [l["lang"] for l in reverse or [] if urljoin(destination, l["href"]) == url]
            lang = link["lang"]
            match = (lang == "x-default" or (other.get("lang") and same_language(lang, other["lang"])))
            valid = bool(link["href"] and match and any(p.get("lang") and same_language(p["lang"], b) for b in back))
            self.add(url, "language-" + lang + "-" + public_url(destination), "语言版本与回链",
                     "未测" if reverse is None else "一致" if valid else "待核",
                     {"目标": public_url(destination), "声明": lang, "目标语言": other.get("lang"), "回链": back},
                     "核对语言代码、目标和反向链接。", "在两个已获准的页面上对照 hreflang。")

    def performance(self, url, data):
        data = data if isinstance(data, dict) else {}
        result = data.get("lighthouseResult", data)
        valid = isinstance(result, dict) and not result.get("runtimeError") and not data.get("error")
        result = result if valid else {}
        measured = result.get("finalUrl") or result.get("requestedUrl")
        valid = bool(url and measured == url)
        categories = {}
        metrics = {}
        if valid:
            categories_raw = result.get("categories")
            audits = result.get("audits")
            for key, value in (categories_raw if isinstance(categories_raw, dict) else {}).items():
                score = value.get("score") if isinstance(value, dict) else None
                if type(score) in (float, int) and 0 <= score <= 1:
                    categories[key] = round(score * 100, 2)
            for key in ("first-contentful-paint", "largest-contentful-paint", "total-blocking-time",
                        "cumulative-layout-shift", "speed-index"):
                audit = audits.get(key) if isinstance(audits, dict) else None
                if not isinstance(audit, dict):
                    continue
                n = audit.get("numericValue")
                if type(n) in (float, int) and math.isfinite(n) and n >= 0:
                    metrics[key] = [n, audit.get("numericUnit")]
        self.add(url, "performance", "PageSpeed / Lighthouse 实验室结果",
                 "观察" if categories or metrics else "未测",
                 {"测量地址": public_url(measured), "时间": result.get("fetchTime"),
                  "设备": result["configSettings"].get("formFactor")
                  if isinstance(result.get("configSettings"), dict) else None,
                  "分类分数": categories, "实验室指标": metrics,
                  "来源": "PageSpeed" if "lighthouseResult" in data else "Lighthouse" if data else None},
                 "仅导入获准且地址匹配的离线结果。", "同一设备和网络条件复测，勿推断真实用户表现。")
