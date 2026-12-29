"""抓取页面并提取结构化信息：title/meta/标题/正文/JSON-LD/响应头/SSR 判定。"""
from __future__ import annotations

import json
import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from .http_utils import get, is_challenge_page, DEFAULT_HEADERS

SECURITY_HEADERS = [
    "Strict-Transport-Security", "Content-Security-Policy", "X-Frame-Options",
    "X-Content-Type-Options", "Referrer-Policy", "Permissions-Policy",
]

# 基线 UA 回退链（仅人类浏览器 UA，顺序即重试顺序）。
# 默认 Chrome 在第一位（由 DEFAULT_HEADERS 提供），这里只列回退候选。
# 覆盖被 WAF 按「特定浏览器特征」误伤的场景（如本站：仅 Chrome/131 被 502，
# Safari/Firefox 正常）。
_BASELINE_FALLBACK_UAS = (
    # Safari（macOS）
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Safari/605.1.15",
    # Firefox（Windows）
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:122.0) "
    "Gecko/20100101 Firefox/122.0",
)


def _needs_baseline_ua_fallback(resp) -> bool:
    """判断基线响应是否疑似被 WAF 按 UA 误伤，需要换浏览器 UA 重试。

    触发条件（任一）：
      - HTTP 状态码 ≥400（502/403/503 等服务器/WAF 拒绝）
      - 200 但命中挑战页特征（is_challenge_page）
      - status_code == 0（curl 静默失败 / 连接被拦截）

    不触发：正常 200 且正文有效。回退只在「拿不到人类正常页面」时发生，
    避免对正常站点做无谓的重复请求。
    """
    sc = getattr(resp, "status_code", None)
    if not isinstance(sc, int) or sc == 0:
        return True
    if sc >= 400:
        return True
    if is_challenge_page(getattr(resp, "text", "") or "", sc):
        return True
    return False


def fetch_page(url: str, timeout: int = 30, *, html=None) -> dict:
    from .cache import CachedResponse
    from .scope import active_scope
    scope = active_scope.get()
    result = {
        "url": url, "status_code": None, "title": None, "description": None,
        "canonical": None, "meta_tags": {}, "h1_tags": [], "heading_structure": [],
        "word_count": 0, "text_content": "", "internal_links": [], "external_links": [],
        "images": [], "structured_data": [], "security_headers": {},
        "freshness": {}, "has_ssr_content": True, "challenge_detected": False,
        "truncated_body": False, "errors": [],
    }
    if html is None and urlparse(url).scheme not in ("http", "https"):
        result["errors"].append(f"不支持的协议：{url}")
        return result

    try:
        resp = (get(url, timeout=timeout) if html is None
                else CachedResponse(None, {}, html, url))
        # 基线 UA 回退：默认 Chrome UA 被某些 WAF（如 SiteGround Anti-Bot）按
        # 「过时浏览器特征」误伤返回 502/403 时，依次换 Safari / Firefox 重试，
        # 取第一个拿到正常正文的响应作为基线。注意：只回退到「其他人类浏览器
        # UA」，绝不回退到 AI 爬虫 UA——基线必须是人类读者看到的正常页面，
        # 否则 bots.py 的相似度比对会被污染（被拦页面当基线 → 被拦探针误判放行）。
        # 仅当调用方未显式指定 UA 时才回退（fetch_page 即此场景）；bots.py 的
        # 探针显式传了各自 UA，不进本函数，不受影响。
        if scope is None and html is None and _needs_baseline_ua_fallback(resp):
            for ua in _BASELINE_FALLBACK_UAS:
                if ua == DEFAULT_HEADERS["User-Agent"]:
                    continue
                retry = get(url, timeout=timeout, headers={"User-Agent": ua})
                if not _needs_baseline_ua_fallback(retry):
                    result["errors"].append(
                        f"默认 UA 被拦截（HTTP {resp.status_code}），"
                        f"基线改用回退 UA 抓取成功：{ua[:60]}...")
                    resp = retry
                    break
        from .search import document_base, headers_for_search, observed_meta
        if html is None:
            result["robots_headers"] = headers_for_search(resp.headers)
        if scope or html is not None:
            from .access import classify
            obs = getattr(resp, "access", None) or classify(
                url, resp.status_code, resp.headers, resp.text, ua="本地 HTML" if html is not None else "浏览器 UA")
            result["access"] = obs
            if obs["state"] != "normal":
                if rules := observed_meta(resp.text):
                    result.update(robots_meta=rules, full_document=False)
                result["error"] = obs["label"]
                result["status_code"] = resp.status_code
                return result
        elif is_challenge_page(resp.text, resp.status_code):
            result["challenge_detected"] = True
        result["status_code"] = resp.status_code
        result["security_headers"] = {h: resp.headers.get(h) for h in SECURITY_HEADERS}

        final = getattr(resp, "url", None) or url
        if scope and not 200 <= resp.status_code < 300:
            result["error"] = f"HTTP {resp.status_code}"
            return result
        soup = BeautifulSoup(resp.text, "lxml")
        from .access import (TEXT_META, display_text, document_references, label_text,
                             public_url, redact_text, visible_text)
        from .search import field_masks, page_data
        masks, tails = document_references(soup)
        masks = field_masks(soup.body, masks=masks, tails=tails)
        result.update(page_data(soup, final))
        if result["visible_products"] and soup.find(["s", "strike", "del"]):
            alternate = BeautifulSoup(resp.text, "html.parser")
            corroborated = page_data(alternate, final)["visible_products"]
            result["visible_products"] = [v for v in result["visible_products"] if v in corroborated]
        result.update(_page_evidence(soup, resp.text, final, masks, tails))
        if (scope or html is not None) and not result["full_document"]:
            result["error"] = "未取得完整 HTML"
            return result

        title = soup.find("title")
        if title:
            result["title"] = label_text(title, masks=masks)

        for meta in soup.find_all("meta"):
            name = meta.get("name", meta.get("property", ""))
            content = meta.get("content", "")
            if name and content:
                if name.lower() in TEXT_META:
                    content = redact_text(content, tails)
                result["meta_tags"][name.lower()] = content
                if name.lower() == "description":
                    result["description"] = content

        document_url = document_base(soup, final)
        result["canonical"] = next(iter(result["canonicals"]), None)

        for level in range(1, 7):
            for h in soup.find_all(f"h{level}"):
                text = label_text(h, masks=masks)
                result["heading_structure"].append({"level": level, "text": text})
                if level == 1:
                    result["h1_tags"].append(text)

        # JSON-LD 需在 decompose 前提取
        for script in soup.find_all("script", type="application/ld+json"):
            raw = script.string or script.get_text() or ""
            raw_stripped = raw.strip()
            if not raw_stripped:
                continue

            # 尝试从原始文本猜测 @type（即便 JSON 不合法，也保留类型线索）
            type_guess_m = re.search(r'"@type"\s*:\s*"([^"]+)"', raw_stripped)
            guessed_type = type_guess_m.group(1) if type_guess_m else "Unknown"

            # 第 1 步：尝试直接解析
            try:
                data = json.loads(raw_stripped)
                _validate_jsonld_content(data, result, url)
                result["structured_data"].append(data)
                continue
            except (json.JSONDecodeError, TypeError) as e1:
                first_err = e1

            # 第 2 步：尝试修复 HTML 实体编码后重试
            try:
                fixed = (raw_stripped
                         .replace("&lt;", "<").replace("&gt;", ">")
                         .replace("&quot;", '"').replace("&amp;", "&")
                         .replace("&#39;", "'").replace("&apos;", "'"))
                data = json.loads(fixed)
                result["errors"].append({
                    "kind": "jsonld_html_entities",
                    "schema_type": guessed_type,
                    "auto_fixed": True,
                    "page_url": url,
                    "msg": f"{guessed_type} JSON-LD 含 HTML 实体编码，已自动修复后解析",
                    "raw_preview": raw_stripped[:300],
                })
                _validate_jsonld_content(data, result, url)
                result["structured_data"].append(data)
                continue
            except (json.JSONDecodeError, TypeError):
                pass

            # 第 3 步：尝试修复字符串内未转义换行符
            try:
                def _escape_str_newlines(m):
                    s = m.group(0)
                    return s.replace("\r", "\\r").replace("\n", "\\n")
                fixed = re.sub(r'"(?:[^"\\]|\\.)*"', _escape_str_newlines,
                               raw_stripped, flags=re.S)
                data = json.loads(fixed)
                result["errors"].append({
                    "kind": "jsonld_unescaped_newline",
                    "schema_type": guessed_type,
                    "auto_fixed": True,
                    "page_url": url,
                    "msg": f"{guessed_type} JSON-LD 字符串内含未转义换行符，已自动修复",
                    "raw_preview": raw_stripped[:300],
                })
                _validate_jsonld_content(data, result, url)
                result["structured_data"].append(data)
                continue
            except (json.JSONDecodeError, TypeError):
                pass

            # 第 4 步：尝试清除 JSON-LD 中非法的 JS 注释（// 与 /* */）
            try:
                text_no_multiline = re.sub(r'/\*.*?\*/', '', raw_stripped, flags=re.DOTALL)
                lines = []
                for line in text_no_multiline.splitlines():
                    stripped_line = line.strip()
                    if stripped_line.startswith('//'):
                        continue
                    line = re.sub(r'\s+//.*$', '', line)
                    lines.append(line)
                cleaned_comments = '\n'.join(lines)
                data = json.loads(cleaned_comments)
                result["errors"].append({
                    "kind": "jsonld_comments",
                    "schema_type": guessed_type,
                    "auto_fixed": True,
                    "page_url": url,
                    "msg": f"{guessed_type} JSON-LD 内嵌非法 JavaScript 注释（//），已自动清洗注释后成功解析",
                    "raw_preview": raw_stripped[:300],
                })
                _validate_jsonld_content(data, result, url)
                result["structured_data"].append(data)
                continue
            except (json.JSONDecodeError, TypeError):
                pass

            # 真的修不好——塞占位让 schema_check 知道「存在但损坏」
            # 记录 block 索引以便下游明确受影响的 Block 位置
            script_idx = len(result["structured_data"])
            result["errors"].append({
                "kind": "invalid_jsonld",
                "schema_type": guessed_type,
                "auto_fixed": False,
                "page_url": url,
                "script_index": script_idx,
                "error": str(first_err),
                "raw_preview": raw_stripped[:500],
                "raw_length": len(raw_stripped),
            })
            result["structured_data"].append({
                "@type": guessed_type,
                "__parse_error": True,
                "__error": str(first_err),
                "__page_url": url,
                "__script_index": script_idx,
                "__raw_preview": raw_stripped[:500],
            })

        # 内容新鲜度（依赖 structured_data + soup + 响应头）
        from .freshness import extract_freshness
        result["freshness"] = extract_freshness(
            result["structured_data"], soup, dict(resp.headers))

        # SSR 判定：框架根节点 + 正文词数（在 decompose 前测）
        js_roots = soup.find_all(id=re.compile(r"(app|root|__next|__nuxt)", re.I))
        root_text_len = [len(r.get_text(strip=True)) for r in js_roots]

        for el in soup.find_all(["script", "style"]):
            el.decompose()
        for el in soup.find_all(["nav", "footer", "header"]):
            el.replace_with(Tag(name="br"))
        text = visible_text(soup, preserve_blocks=True)
        result["text_content"] = text
        if masks:
            from .signals.content_signals import text_measurements
            view = visible_text(soup, masks=masks, preserve_blocks=True)
            result["text_content"] = display_text(view)
            result["text_measurements"] = text_measurements(text, view)
        # 中英文混合口径（中文按字符计）——直接 .split() 会让中文首页的
        # word_count 恒为 1，薄内容判定与 ≥800 词类分析阈值对中文站全部失效。
        from .text_metrics import word_count as _word_count
        result["word_count"] = _word_count(text)

        # Compare canonical origins, retaining the original URL for authorised
        # sampling. The public path cannot substitute for a query-bearing link.
        origin = urlparse(public_url(final))[:2]
        for a in soup.find_all("a", href=True):
            href = urljoin(document_url, a["href"])
            parsed = urlparse(href)
            if parsed.scheme not in ("http", "https") or parsed.username is not None:
                continue
            link = {"url": href, "text": label_text(a, masks=masks)}
            if origin[1] and urlparse(public_url(href))[:2] == origin:
                if parsed.query:
                    link["has_query"] = True
                result["internal_links"].append(link)
            else:
                result["external_links"].append(link)

        for img in soup.find_all("img"):
            result["images"].append({
                "src": img.get("src", ""), "alt": masks.get(id(img), img.get("alt", "")),
                "width": img.get("width"), "height": img.get("height"),
            })

        # 截断检测（2026-11 修）：<head> 完整（meta/JSON-LD 都在）但 <body> 完全缺失
        # 时，说明 HTTP 响应被对端（典型：Cloudflare 速率限制）截断到 <head> 末尾。
        # 此时 word_count 会等于 title 词数（典型 5-10），h1/internal_links/images 全空，
        # 但 has_ssr_content 的判定逻辑不会触发（因 js_roots 为空）——必须显式标记，
        # 否则下游会误判为「站点正文就这么少」。
        body_el = soup.find("body")
        body_missing = (body_el is None) or (not body_el.get_text(strip=True))
        head_rich = bool(result["meta_tags"]) and bool(result["structured_data"])
        if body_missing and head_rich and result["status_code"] == 200:
            result["errors"].append(
                f"响应疑似被截断：<head> 完整（{len(result['meta_tags'])} 个 meta + "
                f"{len(result['structured_data'])} 块 JSON-LD），但 <body> 完全缺失。"
                "可能原因：Cloudflare 速率限制截断响应、对端返回空 body 壳。"
                "建议串行重试（间隔 3-5s），不要并发。"
            )
            result["truncated_body"] = True

        if js_roots:
            for i, tl in enumerate(root_text_len):
                if tl < 50 and result["word_count"] < 200:
                    result["has_ssr_content"] = False
                    result["errors"].append("疑似纯客户端渲染：无服务端正文")

    except Exception as e:  # 网络/解析异常统一收容
        result["errors"].append(f"抓取失败：{e}")
        # 顶层 error 是 P0 判定（diagnose/blockers.py compute_p0_blockers）读取
        # 「抓取通道被切断」的唯一信号；只写 errors 列表会让 fetch_failed 永不
        # 触发，报告出现「可进行 GEO 优化」+ 低分堪忧的自相矛盾（2026-11 修）。
        result["error"] = f"抓取失败：{e}"
    else:
        # 非异常但完全没拿到响应（status_code 仍是 None）同样算抓取失败
        if html is None and result.get("status_code") is None and result.get("errors"):
            result["error"] = result["errors"][-1]
        # status_code == 0 且无错误记录：curl 静默失败（SSL 证书错误 / DNS 解析
        # 失败 / 连接被重置），fetch_failed 永不触发——补一条 error 让 P0 判定
        # 能识别「抓取通道被切断」（hlatgd.com 案例：SSL 证书不匹配，curl 返回
        # status_code=0、无错误文本、无正文，报告横幅却写「可进行 GEO 优化」）。
        elif result.get("status_code") == 0 and not result.get("error") \
                and not result.get("errors"):
            result["error"] = "抓取失败：未获取有效响应（status_code=0），疑似 SSL 证书错误或连接被拦截"
            result["errors"].append(result["error"])
    finally:
        if scope:
            key = (url, DEFAULT_HEADERS["User-Agent"])
            trail = result["redirects"] = scope.paths.get(key, [])
            if trail:
                if "robots_headers" in trail[-1]:
                    result["robots_headers"] = trail[-1]["robots_headers"]
                obs = scope.last_response.get(key)
                if obs:
                    result["access"] = obs
                    result["status_code"] = obs["status"]
                    result["challenge_detected"] = obs["state"] == "challenge"
            scope.identify(result)
    return result


def _page_evidence(soup, raw, final, masks, tails):
    """Keep SEO evidence separate from legacy text and scoring inputs."""
    from copy import deepcopy
    body = deepcopy(soup.body) if soup.body else None
    from .access import label_text, visible_excerpt
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    links = []
    for a in soup.find_all("a", href=True):
        label = label_text(a, " ")
        if re.search(r"privac|terms|legal|隐私|条款|服務條款|隱私", a["href"] + " " + label, re.I):
            links.append({"href": a["href"], "text": label_text(a, " ", masks=masks)})
    return {
        "final_url": final,
        "full_document": all(re.search(fr"<{tag}\b", raw, re.I) for tag in ("html", "head", "body")),
        "lang": (soup.html or {}).get("lang", ""),
        "alternates": [{"lang": a["hreflang"], "href": a.get("href", "")}
                       for a in soup.select('link[rel~=alternate][hreflang]')],
        "trust_links": links[:40],
        "visible_excerpt": visible_excerpt(body, title, tails=tails),
        "jsonld_blocks": len(soup.select('script[type="application/ld+json"]')),
    }


def _validate_jsonld_content(data, result, page_url=None):
    """JSON-LD 内容级校验：即便语法合法，也检查字段质量。

    发现的问题写入 result["errors"]，但不阻断数据流。
    """
    if not isinstance(data, dict):
        return
    schema_type = data.get("@type", "Unknown")

    # description 字段质量
    desc = data.get("description")
    if isinstance(desc, str):
        if re.search(r"&(lt|gt|quot|amp|nbsp|#39|apos);", desc):
            result["errors"].append({
                "kind": "jsonld_html_entities_in_field",
                "schema_type": schema_type,
                "field": "description",
                "page_url": page_url,
                "msg": f"{schema_type}.description 含 HTML 实体编码（如 &lt; &quot;），应为纯文本",
                "sample": desc[:200],
            })
        if re.search(r"<(div|p|h\d|ul|li|span|br|table)\b", desc, re.I):
            result["errors"].append({
                "kind": "jsonld_html_tags_in_field",
                "schema_type": schema_type,
                "field": "description",
                "page_url": page_url,
                "msg": f"{schema_type}.description 含 HTML 标签，应为纯文本",
                "sample": desc[:200],
            })
        if len(desc) > 5000:
            result["errors"].append({
                "kind": "jsonld_description_too_long",
                "schema_type": schema_type,
                "field": "description",
                "page_url": page_url,
                "msg": f"{schema_type}.description 长度 {len(desc)} 字符，建议 ≤300",
            })

    # Product 类型关键字段检查
    if schema_type == "Product":
        brand = data.get("brand")
        if isinstance(brand, dict) and "@type" not in brand:
            result["errors"].append({
                "kind": "jsonld_missing_field",
                "schema_type": "Product",
                "field": "brand.@type",
                "page_url": page_url,
                "msg": 'Product.brand 缺 @type（应为 "Brand"）',
            })
        if data.get("aggregateRating") and not data.get("review"):
            result["errors"].append({
                "kind": "jsonld_missing_field",
                "schema_type": "Product",
                "field": "review",
                "page_url": page_url,
                "msg": "Product 有 aggregateRating 但无 review 数组，建议补 1-3 条具体用户评价",
            })


def extract_sameas(structured_data) -> list:
    """从 JSON-LD 提取所有 sameAs 链接（去重）。"""
    links = []

    def walk(node):
        if isinstance(node, dict):
            sa = node.get("sameAs")
            if isinstance(sa, str):
                links.append(sa)
            elif isinstance(sa, list):
                links.extend(s for s in sa if isinstance(s, str))
            for v in node.values():
                if isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(structured_data or [])
    seen, out = set(), []
    for l in links:
        if l not in seen:
            seen.add(l)
            out.append(l)
    return out
