"""CLI orchestration for page, standard and deep reports."""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urldefrag, urljoin, urlsplit

from .access import (LABELS, STOP, TEXT_META, classify, page_tails, public_data, public_url,
                     redact_text, restriction_notice)
from .cache import FileCache
from .search import observations_by_url, preserve_headers, saved_fields, project_fields, valid_address
from .context import date_samples, identity, independent_pages, number_samples, page_key, readable_sample
from .evidence import Evidence
from .fetch import fetch_page
from .scope import Scope, link_id, local_key, target

MODES = {"page": "单页", "standard": "标准", "deep": "深度"}
WORK = ("fetch", "articles", "pages", "robots", "bots", "technical", "schema",
        "citability", "brand", "scores", "issues", "signals", "access")


def arguments(sub):
    parser = sub.add_parser("audit", help="单页、标准或深度诊断，默认离线")
    parser.add_argument("--mode", choices=MODES)
    parser.add_argument("--request", default="", help="自然语言范围，如「只检查单页」")
    parser.add_argument("--url", help="明确的页面 URL")
    parser.add_argument("--html", type=Path, help="本地完整 HTML，自动限定单页")
    parser.add_argument("--work", type=Path, help="已有采集目录")
    parser.add_argument("--search-evidence", type=Path, help="脱敏的逐网址搜索检查记录 JSON")
    parser.add_argument("--responses", type=Path, help="已获准的离线响应对照 JSON")
    parser.add_argument("--out", type=Path, required=True, help="新建的输出目录")
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--allow-network", action="store_true", help="已授权采集公开 URL")
    parser.add_argument("--probe-bots", action="store_true", help="已授权原有站级模拟 UA")
    parser.add_argument("--intent", default="")
    parser.add_argument("--page-type", choices=["Article", "Product", "WebPage", "FAQPage", "Organization"])
    parser.add_argument("--organization-url", default="")
    parser.add_argument("--subdomain", action="append", default=[], help="获准检查的子域完整 URL")
    parser.add_argument("--check-trust", action="store_true", help="核查发现的同主机隐私和条款链接")
    parser.add_argument("--lighthouse", type=Path, help="离线 PageSpeed 或 Lighthouse JSON")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _require(condition, path):
    if not condition:
        raise ValueError(f"采集字段缺失或类型错误：{path}")


def _records(container, key, path):
    values = container.get(key, [])
    _require(isinstance(values, list), f"{path}.{key}")
    for i, row in enumerate(values):
        at = f"{path}.{key}[{i}]"
        _require(isinstance(row, dict) and row, at)
        yield row, at


def _check_url(value, path, *, absolute=False):
    """Check stored URLs before any downstream parser can echo a bad value."""
    _require(valid_address(value, absolute=absolute), path)


def _check_response(row, path, *, hop=False, observation=False):
    """Validate before doing any identity, URL or response classification."""
    _require(isinstance(row, dict) and row, path)
    for key in ("status", "status_code"):
        value = row.get(key)
        if value is not None or (hop and key == "status"):
            _require(type(value) is int and 100 <= value <= 599, f"{path}.{key}")
    for key in ("url", "final_url", "cached_final", "location", "title", "description", "html",
                "text_content", "visible_excerpt", "observed_at", "ua", "canonical", "lang", "text"):
        if row.get(key) is not None or (key == "url" and (hop or observation)):
            _require(isinstance(row.get(key), str) and (key != "url" or row[key].strip()), f"{path}.{key}")
    for key in ("url", "final_url", "cached_final", "canonical", "location"):
        if row.get(key):
            _check_url(row[key], f"{path}.{key}", absolute=key in ("url", "final_url", "cached_final"))
    for key in ("simulated", "query_hidden", "has_query", "identity_pending", "full_document",
                "is_target", "challenge_detected", "truncated_body", "retained_copy"):
        if key in row:
            _require(type(row[key]) is bool, f"{path}.{key}")
    for key in ("bytes", "query_sample", "word_count", "visible_chars", "decoded_chars", "data_nosnippet", "jsonld_blocks"):
        if row.get(key) is not None:
            _require(type(row[key]) is int and row[key] >= int(key == "query_sample"), f"{path}.{key}")
    if observation or "state" in row:
        _require(isinstance(row.get("state"), str) and row["state"] in (*LABELS, "compared"), path + ".state")
    if observation:
        _require(isinstance(row.get("label"), str) and row["label"].strip(), path + ".label")
    headers = row.get("headers", {})
    _require(isinstance(headers, dict), path + ".headers")
    for name, value in headers.items():
        _require(isinstance(value, str) or isinstance(value, list) and all(isinstance(x, str) for x in value),
                 path + ".headers")
        if name.strip().lower() == "location":
            for location in value if isinstance(value, list) else [value]:
                _check_url(location, path + ".headers.Location")
    for key in ("robots_headers", "robots_meta", "archived_meta", "response_meta", "html_meta",
                "titles", "canonicals", "h1_tags", "features",
                "unsupported_nosnippet"):
        values = row.get(key, [])
        _require(isinstance(values, list) and all(isinstance(x, str) for x in values), f"{path}.{key}")

    for i, url in enumerate(row.get("canonicals", [])):
        _check_url(url, f"{path}.canonicals[{i}]")
    # A hop is a terminal row in this format, never another chain.
    if hop:
        _require("redirects" not in row, path + ".redirects")
    else:
        for step, at in _records(row, "redirects", path):
            _check_response(step, at, hop=True)


def _check_page(row, path):
    _check_response(row, path)
    if "url" in row or path == "fetch.json" or path.startswith("articles.json."):
        _require(isinstance(row.get("url"), str) and row["url"].strip(), path + ".url")
    if "access" in row:
        _check_response(row["access"], path + ".access", observation=path == "fetch.json")
    for key in ("heading_structure", "dom_links", "image_context", "images", "internal_links", "external_links"):
        for item, at in _records(row, key, path):
            if key == "heading_structure":
                _require(type(item.get("level")) is int and 1 <= item["level"] <= 6, at + ".level")
                _require(isinstance(item.get("text"), str), at + ".text")
            for field in ("url", "text", "href", "alt", "src", "地址"):
                if item.get(field) is not None:
                    _require(isinstance(item[field], str), f"{at}.{field}")
                    if field in ("url", "href", "src", "地址"):
                        _check_url(item[field], f"{at}.{field}")
    for key in ("meta_tags", "freshness"):
        _require(isinstance(row.get(key, {}), dict), f"{path}.{key}")
    for item in row.get("dom_links", []):
        _require(all(isinstance(item.get(k), str) for k in ("区块", "地址", "锚文本")), path + ".dom_links")
    for link, at in _records(row, "alternates", path):
        _require(all(isinstance(link.get(k), str) for k in ("href", "lang")), at)
        _check_url(link["href"], at + ".href")
    for link, at in _records(row, "trust_links", path):
        _require(all(isinstance(link.get(k), str) for k in ("href", "text")), at)
        _check_url(link["href"], at + ".href")
    for val in row.get("meta_tags", {}).values():
        _require(isinstance(val, str) or val is None, path + ".meta_tags")
    if row.get("structured_data") is not None:
        _require(isinstance(row["structured_data"], (list, dict)), path + ".structured_data")
    if "security_headers" in row:
        security = row["security_headers"]
        _require(isinstance(security, dict) and all(v is None or isinstance(v, str) for v in security.values()),
                 path + ".security_headers")
    if "errors" in row:
        _require(isinstance(row["errors"], list), path + ".errors")
    if row.get("search_prose") is not None:
        _require(type(row["search_prose"]) is bool, path + ".search_prose")


def _check_work(data):
    for name, value in data.items():
        _require(isinstance(value, dict), name + ".json")
    if "fetch" in data:
        _check_page(data["fetch"], "fetch.json")
    for key in ("pages", "product_pages"):
        articles = data.get("articles", {})
        samples = []
        for row, path in _records(articles, key, "articles.json"):
            # Legacy status-only counters describe no page. Keep them
            # out of sampling and scoring, without inventing an address.
            if row.keys() <= {"status", "status_code"}:
                _check_response(row, path)
                continue
            _check_page(row, path)
            samples.append(row)
        if key in articles:
            articles[key] = samples
    found = data.get("pages", {}).get("found", {})
    _require(isinstance(found, dict), "pages.json.found")
    for i, row in enumerate(found.values()):
        _check_page(row, f"pages.json.found[{i}]")
    for row, path in _records(data.get("access", {}), "observations", "access.json"):
        _check_response(row, path, observation=True)
    for row, path in _records(data.get("access", {}), "supplemental", "access.json"):
        _require(isinstance(row.get("key"), str), path + ".key")
        if row["key"] == "subdomain":
            for key in ("url", "title", "state", "action", "verify"):
                _require(isinstance(row.get(key), str), f"{path}.{key}")
            _check_url(row["url"], path + ".url", absolute=True)
            _require("value" in row, path + ".value")
    for item, path in _records(data.get("schema", {}), "inventory", "schema.json"):
        _require(isinstance(item.get("status", ""), str), path + ".status")
    for row, path in _records(data.get("bots", {}), "probes", "bots.json"):
        _check_response(row, path)
        if "bot" in row:
            _require(isinstance(row["bot"], str), path + ".bot")
    if "baseline" in data.get("bots", {}):
        baseline = data["bots"]["baseline"]
        _require(isinstance(baseline, dict), "bots.json.baseline")
        if baseline:
            _check_response(baseline, "bots.json.baseline")
        if baseline.get("length") is not None:
            _require(type(baseline["length"]) is int and baseline["length"] >= 0, "bots.json.baseline.length")
    robots = data.get("robots", {})
    if robots:
        _check_response(robots, "robots.json")
        if robots.get("content") is not None:
            _require(isinstance(robots["content"], str), "robots.json.content")
        _require(isinstance(robots.get("sitemap", {}), dict), "robots.json.sitemap")
        urls = robots.get("sitemap", {}).get("sample_urls", [])
        _require(isinstance(urls, list) and all(isinstance(u, str) for u in urls),
                 "robots.json.sitemap.sample_urls")
        for i, url in enumerate(urls):
            _check_url(url, f"robots.json.sitemap.sample_urls[{i}]", absolute=True)
    dims = data.get("scores", {}).get("dimensions", {})
    _require(isinstance(dims, dict) or isinstance(dims, list) and all(isinstance(d, dict) for d in dims),
             "scores.json.dimensions")
    signals = data.get("signals", {})
    for key in ("site", "main_page"):
        _require(isinstance(signals.get(key, {}), dict), f"signals.json.{key}")
    _require(isinstance(signals.get("site", {}).get("functional", {}), dict),
             "signals.json.site.functional")
    for i, row in enumerate(signals.get("site", {}).get("functional", {}).values()):
        _require(isinstance(row, dict), f"signals.json.site.functional[{i}]")
        if "url" in row:
            _check_url(row["url"], f"signals.json.site.functional[{i}].url", absolute=True)
    for key in ("article_pages", "product_pages", "functional_pages"):
        for row, path in _records(signals, key, "signals.json"):
            for field in ("meta", "content"):
                _require(isinstance(row.get(field, {}), dict), f"{path}.{field}")
            if "url" in row:
                _check_url(row["url"], path + ".url", absolute=True)
            tags = row.get("meta", {}).get("h1_tags", {})
            _require(isinstance(tags, dict), path + ".meta.h1_tags")
            values = tags.get("value", [])
            _require(isinstance(values, list) and all(isinstance(v, str) for v in values),
                     path + ".meta.h1_tags.value")


def load(work, single=False):
    if not work.is_dir():
        raise ValueError("采集目录不存在")
    data = {}
    for name in WORK:
        path = work / (name + ".json")
        if (single and name not in {"fetch", "access", "bots", "robots"}) or not path.is_file():
            continue
        try:
            data[name] = read(path)
        except (ValueError, RecursionError):
            raise ValueError(f"采集文件无法解析：{name}.json") from None
    _check_work(data)
    # Old supplemental selections could restart numbering after a retained
    # page. The display path and two numbers cannot prove distinct queries.
    if not single and not data.get("access", {}).get("match_batch"):
        retained = [data.get("fetch"), *(data.get("pages", {}).get("found") or {}).values()]
        uncertain = {public_url(p.get("url")) for p in retained if isinstance(p, dict)
                     and p.get("has_query") is not False and not isinstance(identity(p)[1], str)}
        for group in ("pages", "product_pages"):
            for row in data.get("articles", {}).get(group) or []:
                if (isinstance(row, dict) and type(identity(row)[1]) is int
                        and public_url(row.get("url")) in uncertain):
                    row["identity_pending"] = True
    return data


# A site word can qualify a single link. It cannot by itself grant a crawl.
_PAGE_OBJECT = re.compile(
    r"首页|主页|单篇|单页|(?:single|this|given|specified)\s+(?:page|link|url)\b|home\s?page|"
    r"(?:这|该|本|此|那|当前|指定|给出|给定|提供|单|一|1)的?(?:一|1)?"
    r"(?:个|篇|张|条|则|份|项)?的?(?:官网|网站)?(?:产品|商品|文章|新闻|博客|服务|分类|详情|落地|网)*"
    r"(?:页面?|文章|链接|网址|地址|URL)", re.I)
_SITE = r"(?:官网|网站|站点|全站|整站)"
_ACTION = r"(?:诊断|检查|检测|分析|核对|查看|查)"
_LEVEL = r"(?:标准|深度)"
_SITE_REQUEST = re.compile(
    r"请?(?:只|仅|仅限|限于)?对?(?:做|进行)?(?:"
    rf"{_SITE}(?:做|进行)?{_LEVEL}?{_ACTION}|{_LEVEL}?{_ACTION}{_SITE}|"
    rf"{_LEVEL}{_SITE}?{_ACTION}?|{_SITE}{_LEVEL}|全站|整站|深查{_SITE}?|"
    r"(?:standard |deep )?(?:website|site) audit|(?:standard|deep)(?: audit)?)", re.I)


def _site_authorized(clauses):
    """All affirmative clauses must be understood before broadening network scope."""
    requested = False
    for clause in clauses:
        if re.search(r"[\u3400-\u9fff]", clause):
            clause = re.sub(r"\s+", "", clause)
        if _SITE_REQUEST.fullmatch(clause):
            requested = True
        elif clause and not re.fullmatch(r"(?:允许|可|可以)(?:使用)?(?:模拟UA|爬虫探针)", clause, re.I):
            return False
    return requested


# A reference to a single resource is not permission to act on it. Require
# every remaining clause to describe the operation, its object or a grant.
_PAGE_WORDS = re.compile(
    rf"{_ACTION}|官网|网站|站点|范围|指定|给定|给出|提供|对应|内容|当前|本次|此处|"
    r"只需(?:要)?|仅需(?:要)?|单独|限定|限于|进行|仅|只|请|对|做|看|限|为|至|的|"
    r"已确认|可以|允许|授权|立即|联网|访问|采集|单个|"
    r"\b(?:please|audit|check|inspect|this|the|only|review|online)\b|\s+", re.I)


# A time word has no authority on its own. Recognize it only inside a
# complete grant, after mode_for has checked denials and selected one page.
_PAGE_GRANT = re.compile(
    r"(?:(?:允许|授权|可以)(?:现在|立即)|(?:现在|立即)(?:允许|授权|可以))"
    r"(?:联网|访问|采集)")


def _page_authorized(clauses):
    for clause in clauses:
        if re.search(r"[\u3400-\u9fff]", clause):
            clause = re.sub(r"\s+", "", clause)
        if _PAGE_GRANT.fullmatch(clause):
            continue  # Remaining clauses still have to pass.
        if _PAGE_WORDS.sub("", _PAGE_OBJECT.sub(" ", clause)):
            return False
    return True


def mode_for(args):
    text = args.request.strip()
    negative = r"(?:不要|不用|无需|不必|禁止|别|不|勿|严禁|no\b|without\b|do not\b|don't\b)"
    deep = r"(?:深度|深查|deep\b)"
    denied = []
    positive = []
    for clause in re.split(r"[，,。；;！!\n]", text):
        match = re.search(negative, clause, re.I)
        if match:
            denied.append(clause[match.start():])
            clause = clause[:match.start()]
        positive.append(clause.strip())
    text = "，".join(positive)
    if args.allow_network:
        limits = (
            (args.probe_bots, r"模拟|UA\b|爬虫|探针|bot|user.agent"),
            (args.subdomain, r"子域|子站|subdomain"),
            (args.check_trust, r"信任|条款|隐私|privacy|terms"),
            (args.mode == "deep" or re.search(deep, text, re.I), deep),
        )
        capability = (r"(?:深度|深查|模拟|UA|爬虫|探针|探测|子域|子站|信任页|条款|隐私|"
                      r"deep|bots?|user.agent|subdomain|privacy|terms)")
        for clause in denied:
            if any(enabled and re.search(pattern, clause, re.I) for enabled, pattern in limits):
                raise ValueError("采集选项与明确限制冲突，未开始采集")
            # Only a known capability can be declined independently. Do not
            # discard unresolved instructions after a negated capability.
            if not re.fullmatch(negative + r"(?:\s|做|开启|使用|任何|检查|模式|诊断|查)*"
                                + capability + r"(?:\s|检查|模式|诊断|" + capability + r")*", clause, re.I):
                raise ValueError("请求限制或未明确授权采集范围")
        if re.search(r"离线|offline", args.request, re.I):
            raise ValueError("请求限制联网，未开始采集")
    compact = re.sub(r"\s+", "", text)
    single = _PAGE_OBJECT.search(compact) or _PAGE_OBJECT.search(text)
    if args.allow_network and args.request:
        authorized = _page_authorized(positive) if single else _site_authorized(positive)
        if not authorized:
            raise ValueError("请求中有待确认或不明确的范围，未开始采集")
    if args.html or single:
        mode = "page"
    elif re.search(deep, text, re.I):
        if re.search(r"标准|standard\b|(?:仅|只)(?:做|查|检查|诊断)?(?:官网|站点|整站)", text, re.I):
            raise ValueError("标准和深度范围冲突")
        mode = "deep"
    else:
        mode = "standard"
    if args.mode and (args.html or args.request) and mode != args.mode:
        raise ValueError("模式与输入范围冲突，请明确单一范围")
    mode = args.mode or mode
    if mode != "deep" and (args.subdomain or args.check_trust or args.lighthouse):
        raise ValueError("子域、信任页和性能仅限深度模式")
    if args.allow_network and (args.html or args.work or args.responses):
        raise ValueError("离线输入不能与联网采集混用")
    if args.probe_bots and (not args.allow_network or mode == "page"):
        raise ValueError("模拟 UA 需要单独授权站级采集")
    if args.work and args.responses:
        raise ValueError("采集目录与离线对照请分开复核，避免混入不同批次")
    if args.html and (args.work or args.responses):
        raise ValueError("本地 HTML 单独使用")
    return mode


class _Recorded(dict):
    """Keep the scoring representative separate from the chronological log."""

    def __init__(self):
        super().__init__()
        self.samples = []


class _Visit(dict):
    """Authorized redirect exceptions are never loaded from serialized page data."""


def recorded(samples, root, single, allowed):
    from .search import observed_meta, valid_chain
    pages, observations, ids = _Recorded(), [], {}
    if not isinstance(samples, list):
        raise ValueError("响应对照必须是 JSON 数组")
    for index, raw in enumerate(samples):
        if (not isinstance(raw, dict) or not isinstance(raw.get("url"), str)
                or not isinstance(raw.get("simulated", False), bool)
                or not isinstance(raw.get("headers", {}), dict)
                or (raw.get("status") is not None and
                    (type(raw["status"]) is not int or not 100 <= raw["status"] <= 599))
                or not isinstance(raw.get("text"), (str, type(None)))):
            raise ValueError("响应字段类型不正确")
        _check_response(raw, f"responses[{index}]")
        url = raw["url"]
        if not public_url(url) or (single and page_key(url) != page_key(root)):
            continue
        if urlsplit(url).hostname != urlsplit(root).hostname and url not in allowed:
            continue
        simulated = raw.get("simulated", False)
        obs = classify(url, raw.get("status"), raw.get("headers"), raw.get("text"),
                       ua=raw.get("ua", "浏览器 UA"), observed_at=raw.get("observed_at"),
                       size=raw.get("bytes"), simulated=simulated)
        obs["is_target"] = page_key(url) == page_key(root)
        obs["sample"] = ids.setdefault(page_key(url), len(ids) + 1)
        observations.append(obs)
        if obs["is_target"]:
            url = root
        if simulated:
            continue
        hops = raw.get("redirects", [])
        if not isinstance(hops, list) or not valid_chain(url, hops, allowed):
            raise ValueError("跳转链不完整、矛盾或超出授权范围")
        endpoint = hops[-1]["url"] if hops else url
        final = raw.get("final_url", endpoint)
        if (not isinstance(final, str) or not public_url(final)
                or (target(final).hostname != target(root).hostname and final not in allowed)
                or (hops and (final != endpoint or raw.get("status") != hops[-1]["status"]))):
            raise ValueError("终点地址或状态与跳转记录不符")
        p = _Visit(url=url)
        if obs["state"] == "normal":
            p.update(fetch_page(endpoint, html=raw["text"]))
            p["url"] = url
        else:
            p["error"] = obs["label"]
            if rules := observed_meta(raw.get("text")):
                p.update(robots_meta=rules, full_document=False)
        if raw.get("truncated_body") or raw.get("full_document") is False:
            p["full_document"] = False
        if raw.get("query_hidden"):
            p["query_hidden"] = True
        if hops or "final_url" in raw:
            p["final_url"] = final
            if not hops and final != url:
                p["error"] = "缺少完整跳转链，终点待核"
        if hops:
            p.allowed_hops = tuple(allowed)
            p["redirects"] = []
            for hop in hops:
                step = {k: hop[k] for k in ("url", "status", "query_hidden") if k in hop}
                preserve_headers(step, hop)
                p["redirects"].append(step)
        preserve_headers(p, raw)
        p.update(access=obs, status_code=obs["status"])
        pages.samples.append(p)
        if url not in pages or not readable_sample(pages[url], root):
            pages[url] = p
    return pages, observations


def usable(page):
    text = (page or {}).get("text_content")
    return bool(page and (text is None or isinstance(text, str) and text.strip())
                and not (page.get("error") or page.get("challenge_detected")
                or page.get("truncated_body") or page.get("full_document") is False)
                and page.get("status_code") in (None, 200, 203)
                and (page.get("access") or {}).get("state", "normal") == "normal"
                and (page.get("full_document") or page.get("text_content") or page.get("word_count")))


def old_observations(page, bots):
    url = page.get("url")
    obs = page.get("access")
    if not obs or page.get("headers") or page.get("html"):
        direct = classify(url, page.get("status_code"), page.get("headers"),
                          page.get("html"), size=page.get("bytes"),
                          observed_at=page.get("observed_at"))
        if not obs or direct["state"] in STOP:
            obs = direct
    # The old collector sometimes kept only the title and extracted text.
    text = page.get("text_content")
    status = page.get("status_code") if page.get("status_code") is not None else obs.get("status")
    if obs["state"] not in STOP and status in (None, 200, 203):
        notice = restriction_notice(text, page.get("title"), extracted=True)
        if notice:
            state, feature = notice
            # Preserve wire measurements if available. Never size synthetic HTML.
            obs = dict(obs, state=state, label=LABELS[state], features=[feature],
                       url=public_url(url), status=status,
                       ua=obs.get("ua", "浏览器"), simulated=False,
                       visible_chars=len(" ".join(text.split())))
    if obs["state"] not in STOP and (page.get("challenge_detected") or page.get("truncated_body")):
        obs = dict(obs, state="suspected", label="疑似挑战或响应不完整")
    result = [dict(obs, is_target=True)]
    baseline = bots.get("baseline") or {}
    for probe in bots.get("probes") or []:
        item = classify(url, probe.get("status"), probe.get("headers"), probe.get("text"),
                        ua=probe.get("bot"), simulated=True, size=probe.get("bytes"),
                        observed_at=probe.get("observed_at"))
        item["is_target"] = True
        similarity = probe.get("similarity")
        # Older collectors kept the comparison but not the response text. Explicit
        # empty bodies and inconclusive measurements must never inherit that score.
        if probe.get("state") == "unknown" or item["bytes"] == 0:
            if item["state"] not in STOP:
                item.update(state="unknown", label="未测或无法核实")
        elif (item["state"] == "unknown" and "text" not in probe and item["status"] == 200
              and baseline.get("status") == 200 and (baseline.get("length") or 0) > 0
              and type(similarity) in (int, float) and 0 < similarity <= 1):
            item.update(state="compared", label="历史正文对照", features=[f"相似度 {similarity}"])
        if probe.get("block_reason") == "challenge_page" and item["state"] != "challenge":
            item.update(state="suspected", label="疑似挑战")
        result.append(item)
    return result


def batch_observations(page, data):
    """Prefer direct entry evidence over an old ledger with redacted URLs."""
    saved = data.get("access", {}).get("observations")
    if not saved:
        return old_observations(page, {} if "access" in data else data.get("bots", {}))
    # Old fetch files may have headers but lack a per-response access record.
    # Do not infer identity from a display path shared by different queries.
    if not (page.get("headers") or page.get("html") or page.get("text_content") or page.get("challenge_detected")
            or (page.get("access") or {}).get("state") in STOP):
        return saved
    direct = old_observations(page, {})[0]
    if direct.get("simulated") or direct["state"] not in STOP:
        return saved
    matches = [i for i, o in enumerate(saved)
               if not o.get("simulated") and o.get("is_target") is not False
               and o.get("url") == direct["url"] and o["state"] == direct["state"]]
    if len(matches) != 1:
        # Do not report a stale "normal" target alongside its refusal.
        return [direct, *(o for o in saved if not (o.get("is_target") and not o.get("simulated")
                                                   and o.get("state") == "normal"))]
    index = matches[0]
    saved = list(saved)
    row = saved[index]
    saved[index] = dict(row, is_target=True, features=direct.get("features") or row.get("features", []))
    if "headers" in row or "headers" in direct:
        saved[index]["headers"] = {**row.get("headers", {}), **direct.get("headers", {})}
    return saved


def _same_target(data, bots):
    """Require a matching browser baseline and probes when a ledger exists."""
    url = data["fetch"].get("url")
    if bots.get("url") and bots["url"] != url:
        return False
    # The fetch record and probe baseline are independently retained, even
    # when an older export or a partial work directory has no separate ledger.
    entry = data["fetch"].get("access") or {}
    length = (bots.get("baseline") or {}).get("length")
    if "decoded_chars" in entry:
        if type(entry["decoded_chars"]) is not int or entry["decoded_chars"] != length:
            return False
    elif "visible_chars" in entry:
        # Visible text gives a lower bound, not the full HTML length.
        visible = entry["visible_chars"]
        if type(length) is not int or type(visible) is not int or length < visible:
            return False
    if "access" not in data:
        return True
    rows = data["access"].get("observations") or []
    display = public_url(url)
    if not display or not bots.get("url"):
        return False

    # is_target is set before redaction. Equal display paths alone cannot
    # establish that two requests used the same query.
    baseline = [o for o in rows if o.get("simulated") is False and o.get("is_target") is True]
    if (len(baseline) != 1 or baseline[0] != entry or entry.get("status") != 200
            or not ("decoded_chars" in entry or "visible_chars" in entry)):
        return False
    for row in rows:
        if row.get("simulated") or row is baseline[0]:
            if (row.get("url") != display or row.get("is_target") is not True
                    or row.get("state") != "normal" or type(row.get("bytes")) is not int
                    or row["bytes"] <= 0):
                return False
    return True


def _policy_text_matches(content, source, policy):
    """Check available same-unit lengths before looking for a separate ledger."""
    if not isinstance(source, dict) or not isinstance(content, str) or not content:
        return False
    public = len(public_data(content, "content"))
    if "public_chars" in source and public != source["public_chars"]:
        return False
    decoded = source.get("decoded_chars")
    if decoded is not None and len(content) != decoded:
        # Already redacted text is comparable only to its public length.
        return (type(decoded) is int and source.get("public_chars") == len(content)
                and len(content) < decoded)
    if "visible_chars" in source:
        return source["visible_chars"] == classify(policy, 200, text=content)["visible_chars"]
    return True


def _policy_observed(data, robots):
    """Conflicting robots evidence cannot support a score or a blocker."""
    from .robots import parse_declarations
    content = robots.get("content")
    statuses = robots.get("ai_crawler_status")
    if robots.get("exists"):
        if not isinstance(statuses, dict):
            return False
        if content and (not isinstance(content, str) or parse_declarations(content)[0] != statuses):
            return False
    policy = urljoin(public_url(data["fetch"].get("url")), "/robots.txt")
    source = robots.get("response")
    # Missing robots files have a measured response but no policy text.
    # Compare the response metrics with their own ledger, never with a body
    # that represents an error document rather than crawler instructions.
    missing = robots.get("exists") is False and robots.get("status") in (404, 410)
    if robots.get("status") is not None and (
            robots.get("url") != policy or not (missing or
            (robots.get("status") == 200 and robots.get("exists") is True))):
        return False
    if missing and (content or not isinstance(statuses, dict)
                    or set(statuses.values()) != {"NO_ROBOTS_TXT"}):
        return False
    if source is not None and not missing and not _policy_text_matches(content, source, policy):
        return False
    if "access" not in data:
        return True
    rows = data["access"].get("observations") or []
    declarations = [o for o in rows if o.get("url") == policy and o.get("simulated") is False]
    if len(declarations) != 1 or robots.get("url") != policy:
        return False
    row = declarations[0]
    if row.get("ua") != (data["fetch"].get("access") or {}).get("ua"):
        return False
    if robots.get("status") not in (None, row.get("status")):
        return False
    if robots.get("exists") is False:
        if source is not None and (not isinstance(source, dict) or any(
                type(row.get(k)) is not int or source.get(k) != row[k]
                for k in ("bytes", "visible_chars", "decoded_chars"))):
            return False
        return (row.get("status") in (404, 410) and row.get("state") == "error" and not content
                and isinstance(statuses, dict) and set(statuses.values()) == {"NO_ROBOTS_TXT"})
    if (robots.get("exists") is not True or row.get("status") != 200
            or row.get("state") != "normal" or type(row.get("bytes")) is not int
            or row["bytes"] <= 0 or not content):
        return False
    if source is not None:
        return ("public_chars" in source and all(
            type(row.get(key)) is int and source.get(key) == row[key]
            for key in ("bytes", "visible_chars", "decoded_chars")))
    if "decoded_chars" in row:
        return False
    # For older records, compare the retained text using the same visibility
    # rules as collection. Do not assume a particular wire encoding.
    return row.get("visible_chars") == classify(policy, 200, text=content)["visible_chars"]


def complete_batch(bots, measured, robots, page_url):
    from .bots import summarize
    from .crawlers import AI_CRAWLERS
    probes = bots.get("probes") or []
    baseline = bots.get("baseline") or {}
    if (bots.get("error") or baseline.get("status") != 200
            or type(baseline.get("length")) is not int or baseline["length"] <= 0
            or len(probes) != len(AI_CRAWLERS) or len(measured) != len(probes)):
        return False
    seen = {o.get("ua"): o for o in measured}
    if set(seen) != set(AI_CRAWLERS) or {p.get("bot") for p in probes} != set(AI_CRAWLERS):
        return False
    for p in probes:
        name = p["bot"]
        o = seen[name]
        if (p.get("class") != AI_CRAWLERS[name]["class"] or type(p.get("blocked")) is not bool
                or p.get("block_reason") not in (None, "content_stripped")
                or bool(p.get("block_reason")) != p["blocked"]
                or p.get("state", "normal") not in ("normal", "compared")
                or p.get("bytes") == 0 or ("text" in p and not (p["text"] or "").strip())
                or p.get("status") not in (200, 203) or o.get("status") != p["status"]
                or type(p.get("similarity")) not in (int, float) or not 0 < p["similarity"] <= 1
                or o["state"] not in ("normal", "compared") or o.get("bytes") == 0):
            return False
    # Compare like with like. Collection applies the robots cap after scoring.
    # A stored flag or an arbitrary lower score alone is never evidence.
    from .pipeline import _apply_robots_cap
    expected = _apply_robots_cap(summarize(probes), robots)
    capped = expected.get("robots_cap_applied", False)
    if bots.get("robots_cap_applied", False) is not capped:
        return False
    if capped:
        if (not page_url or bots.get("url") != page_url
                or robots.get("url") != urljoin(page_url, "/robots.txt")
                or not (robots.get("content") or "").strip()):
            return False
    for key in ("overall_score", "class_scores", "verdict"):
        if bots.get(key) != expected[key]:
            return False
    if capped:
        bots["robots_cap_reason"] = expected["robots_cap_reason"]
    return True


def site_data(data, observations):
    """Keep measured scores intact. Don't feed inconclusive probes into scoring or P0."""
    from copy import deepcopy
    clean = deepcopy(data)
    bots = clean.get("bots") or {}
    measured = [o for o in observations if o.get("simulated") and o["state"] != "redirect"]
    robots = clean.get("robots") or {}
    policy_ok = _policy_observed(clean, robots)
    if not policy_ok:
        clean["robots"] = {"error": "缺少一致的 robots.txt 观测", "sitemap": robots.get("sitemap", {})}
    if (not policy_ok or not _same_target(clean, bots)
            or not complete_batch(bots, measured, robots, clean["fetch"].get("url"))):
        clean["bots"] = {"error": "缺少可核实的完整模拟访问对照", "probes": []}
        dims = clean.get("scores", {}).get("dimensions")
        if isinstance(dims, dict):
            dims.pop("platform", None)
        elif isinstance(dims, list):
            dims[:] = [d for d in dims if d.get("name") not in
                       ("爬虫可达性", "平台就绪", "AI 可达性", "platform")]
    cit = clean.get("citability") or {}
    if cit and (cit.get("average_citability_score") is None or
                (cit.get("errors") and not cit.get("total_blocks_analyzed"))):
        clean["citability"] = {"error": "缺少可用正文"}
    inventory = clean.get("schema", {}).get("inventory") or []
    if not any(i.get("status") in ("Present", "Missing", "Broken") for i in inventory) or clean["schema"].get("error"):
        clean["schema"] = {}
    clean.setdefault("robots", {}).setdefault("ai_crawler_status", {})
    return clean


def deep_checks(e, args, page, data, pages, captured, scope):
    root = page["url"]
    sitemap = data.get("robots", {}).get("sitemap") or {}
    e.distribution(root, sitemap)
    try:
        performance = read(args.lighthouse) if args.lighthouse else {}
    except (OSError, ValueError):
        performance = {}
    e.performance(page.get("final_url") or root, performance)
    for p in pages.values():
        checks = e.for_page(p)
        checks.languages(p, pages)
        chain = p.get("redirects")
        checks.add(p["url"], "redirects", "重定向链与最终地址", "观察" if chain else "未测",
                   {"链": chain, "最终地址": p.get("final_url") if chain else None},
                   "核对协议、主机、尾斜线和语言落点。", "复查每跳状态和 Location，超出范围即停。")

    ledger = data.get("access", {})
    saved = ledger.get("supplemental", [])
    key = local_key(args.work, ledger) if args.subdomain else None
    ids = ledger.get("link_ids", {})

    def reach(destination, kind, label, permitted):
        number = None
        if kind == "subdomain":
            if scope:
                number = len(scope.link_ids) + 1
                scope.link_ids[str(number)] = link_id(scope.match_key, destination)
            elif key:
                identity = link_id(key, destination)
                matches = [r for r in saved if r["key"] == kind
                           and ids.get(str(r.get("sample"))) == identity]
                if len(matches) == 1:
                    row = matches[0]
                    e.add(destination, kind, label, row["state"], row["value"], row["action"],
                          row["verify"], sample=row["sample"])
                    return
        elif not scope:
            for row in saved:
                if row["key"] == kind and row["url"] == public_url(destination):
                    e.add(destination, kind, label, row["state"], row["value"], row["action"], row["verify"])
                    return
        sample = captured.get(destination) or pages.get(page_key(destination))
        if not sample and permitted and scope and not scope.stopped:
            local = scope if kind != "subdomain" else Scope(destination, scope.cache, single=True)
            with local.activate():
                sample = fetch_page(destination)
            if local is not scope:
                for obs in local.observations.values():
                    obs["is_target"] = False
                    obs["sample"] = number
                scope.observations.update(local.observations)
                scope.stopped.update(local.stopped)
        sample = sample or {}
        status = sample.get("status_code")
        state = ("不可达" if status in (404, 410) else "可达" if status == 200 and usable(sample)
                 and not (sample.get("redirects") and urlsplit(sample.get("final_url", "")).path == "/"
                          and urlsplit(destination).path != "/") else "待核" if sample else "未测")
        e.add(destination, kind, label, state,
              {"来源": public_url(root), "状态": status, "最终地址": public_url(sample.get("final_url")),
               "访问": sample.get("access"), "标题": sample.get("title"), "链": sample.get("redirects")},
              "对照已批准清单核对链接和实际内容。", "用同一地址核对最终响应和正文，排除软 404。",
              sample=number)

    prior_subdomains = [r for r in saved if r["key"] == "subdomain"]
    if not args.subdomain and prior_subdomains:
        for index, row in enumerate(prior_subdomains, 1):
            e.add(row["url"], row["key"], row["title"], row["state"], row["value"],
                  row["action"], row["verify"], sample=row.get("sample", index))
    elif not args.subdomain:
        e.add(root, "subdomains", "授权子域", "未测", [], "先取得明确清单。", "只核对清单内地址。")
    for item in dict.fromkeys(args.subdomain):
        reach(item, "subdomain", "授权子域", True)
    links = page.get("trust_links") or []
    labels = {urljoin(root, a["href"]): a["text"] for a in links}
    candidates = list(labels)
    candidates.extend(sitemap.get("sample_urls") or [])
    candidates.extend(a.get("url") for a in page.get("internal_links") or [] if isinstance(a, dict))
    for kind, label, pattern in (("privacy", "隐私政策", r"privacy|隐私|隱私"),
                                 ("terms", "服务条款", r"terms|条款|條款")):
        found = next((s for s in candidates if public_url(s) and urlsplit(s).hostname == urlsplit(root).hostname
                      and re.search(pattern, urlsplit(s).path + " " + labels.get(s, ""), re.I)), None)
        if found:
            reach(found, kind, label, args.check_trust)
        else:
            e.add(root, kind, label, "未测", "样本中未定位", "确认页脚或其他链接。", "取得实际链接再复核。")


def run(args, collect):
    mode = mode_for(args)
    from .search import load_evidence
    args.search_records = load_evidence(getattr(args, "search_evidence", None))
    data = load(args.work, mode == "page") if args.work else {}
    page = data.get("fetch") or {}
    root = args.url or page.get("url") or ""
    if root:
        target(root)
    if args.organization_url:
        target(args.organization_url)
    if args.url and page.get("url") and page["url"] != args.url:
        raise ValueError("输入 URL 与原采集地址 fetch.json.url 不符")
    if not root and (args.responses or not (args.html or args.work)):
        raise ValueError("请提供页面 URL 或离线材料")
    if len(args.subdomain) > 12:
        raise ValueError("单次子域清单上限为 12")
    args.subdomain = [urldefrag(item).url for item in args.subdomain]
    for item in args.subdomain:
        if not root or not target(item).hostname.endswith("." + target(root).hostname):
            raise ValueError("只接受明确的下级子域 URL")
    if args.out.exists() and any(args.out.iterdir()):
        raise ValueError("请使用空输出目录，避免混入其他样本")
    args.out.mkdir(parents=True, exist_ok=True)
    captured, observations, scope = {}, [], None
    if args.html:
        page = fetch_page(root, html=args.html.read_text(encoding="utf-8"))
    elif args.allow_network:
        if mode == "page":
            with Scope(root, FileCache(args.cache_dir) if args.cache_dir else None, single=True).activate():
                page = fetch_page(root)
        else:
            work = args.out / "work"
            scope = collect(root, work, args.cache_dir, probe=args.probe_bots)
            data = dict(scope.outputs, access=read(work / "access.json"))
            page = data["fetch"]
    if args.responses:
        captured, observations = recorded(read(args.responses), root, mode == "page", args.subdomain)
        page = captured.get(root, page)
    if not observations:
        observations = batch_observations(page, data)
    if not page and root:
        page = {"url": root}
    if mode == "page":
        observations = [o for o in observations if o.get("is_target", o["url"] == public_url(root))]
    if not (args.html or args.responses or args.allow_network or args.work):
        raise ValueError("未授权联网，请提供离线材料或明确授权")
    from render.audit import render
    result, report = assemble(args, mode, page, data, observations, captured, scope)
    if scope:
        scope.persist(args.out / "work", checks=result["checks"])
    render(args.out, result, report)
    return result


def _evidence_view(page):
    """Protect display text before Evidence truncates it. Preserve raw link identities."""
    tails = page_tails(page)
    if not tails:
        return page
    view = page.copy()
    for key in ("title", "description", "visible_excerpt"):
        if isinstance(page.get(key), str):
            view[key] = redact_text(page[key], tails)
    for key in ("h1_tags", "heading_structure"):
        if key in page:
            view[key] = public_data(page[key], tails=tails)
    meta = page.get("meta_tags")
    if isinstance(meta, dict):
        view["meta_tags"] = {k: redact_text(v, tails) if k in TEXT_META and isinstance(v, str) else v
                             for k, v in meta.items()}
    return view


def _signal_values(record):
    """Read comparable values, ignoring diagnostics such as location and raw."""
    return {(group, key): item["value"]
            for group, section in record.items() if isinstance(section, dict)
            for key, item in section.items() if isinstance(item, dict) and item.get("value") is not None
            and key != "url"}


def _sample_projection(page, defaults):
    from .signals.gatherer import gather_page

    # Replay the actual collector contract. Body measurements can predate redaction
    # or truncation, so neither those nor missing-field defaults identify a sample.
    source = dict(page, text_content="", text_measurements=None)
    try:
        values = _signal_values(gather_page(source))
    except (AttributeError, TypeError, ValueError):
        # Incomplete legacy records need not be valid inputs to today's collectors.
        return {}
    # all_names includes bylines from the omitted body, even when some of the
    # names came from metadata. Its recomputed value cannot contradict a sample.
    values.pop(("author", "all_names"), None)

    def comparable(key, value):
        group, field = key
        if value != defaults.get(key):
            return True
        # Keep an explicitly collected empty list (images, headings, etc.) as
        # negative evidence. Missing and null fields convey no such information.
        if group == "content":
            if field == "links":
                return isinstance(page.get("external_links"), list)
            return isinstance(value, list) and page.get(field) == value
        if group != "meta":
            return False
        if page.get(field) is not None and page[field] == value:
            return True
        # An available meta tag map also records absence of individual tags.
        return (isinstance(page.get("meta_tags"), dict)
                and (field == "meta_description" or field.startswith(("og_", "twitter_"))))

    return {key: value for key, value in values.items() if comparable(key, value)}


def _ordinal(record):
    number = record.get("query_sample")
    return number if type(number) is int and number > 0 else None


def _unique_support(matches):
    """Require one record covering all positively matched fields, never a tie."""
    required = set().union(*matches.values())
    owners = [key for key, fields in matches.items() if fields == required]
    return owners[0] if required and len(owners) == 1 else None


def _supported_copy(saved, values, defaults, *, mismatch, first_h1):
    """Without a reliable identity, verify the fields copied from the response.

    A shared title cannot account for an image lost from the saved response.
    Ignore derived measurements and collector defaults. An empty list cannot
    corroborate a different ordinal if even its collection is uncertain.
    """
    copied = {k for k in defaults if k[0] == "meta" and isinstance(defaults[k], (str, list))}
    copied.update({("content", "images"), ("content", "heading_structure"), ("content", "links")})
    for key in copied & saved.keys():
        value = saved[key]
        if key in values or (key == ("content", "links") and value == defaults[key]):
            continue
        if not value and not (mismatch and isinstance(value, list)):
            continue
        # A separately verified first heading can account for the same H1,
        # but cannot vouch for other headings or other missing fields.
        if first_h1:
            if key == ("meta", "h1_tags") and value == first_h1:
                continue
            if key == ("content", "heading_structure") and value == [{"level": 1, "text": first_h1[0]}]:
                continue
        return False
    # Status, counts and missing-field defaults alone cannot overrule a
    # different number. Only matched, retained source values count here.
    return not mismatch or any(
        isinstance(values[k], (str, list, dict)) and values[k] and values[k] != defaults.get(k)
        for k in values.keys() & saved.keys())


class _HeadingSlot(NamedTuple):
    signal: dict
    index: int


def _detail_copies(values):
    """Comparable direct copies, each with its own serialization boundary."""
    for key, value in values.items():
        if not value:
            continue
        if key == ("content", "links") and isinstance(value, dict):
            # Replay the collector's classification. Neither a domain nor a
            # display URL can establish the source of the stripped anchor.
            for category, items in value.items():
                if not isinstance(items, list):
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    url, text = item.get("url"), item.get("text")
                    if isinstance(url, str) and url and isinstance(text, str) and text:
                        yield (key, category, url, text), item
        elif key == ("meta", "h1_tags") and isinstance(value, list):
            for index, heading in enumerate(value):
                if isinstance(heading, str) and heading.strip():
                    # Only the original text identifies a copy. The index
                    # locates its destination, even for repeated headings.
                    yield (key, "item", heading), index
        elif key in (("content", "images"), ("content", "heading_structure")):
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        yield (key, json.dumps(item, sort_keys=True)), item
        elif key[0] != "content":
            # Bind scalar values at the signal wrapper, never by string id.
            yield (key, json.dumps(value, sort_keys=True)), None


def _partial_sources(projected, signals, pending, taken):
    """A verified field cannot vouch for other fields on an incomplete row."""
    owners = {}
    for i, fields in enumerate(projected):
        for proof, _ in _detail_copies(fields):
            owners.setdefault(proof, set()).add(i)
    # A partial heading repeated by competing detail rows is not uniquely bound.
    headings = Counter(proof for saved in pending.values()
                       for proof, item in _detail_copies(saved) if isinstance(item, int))
    for j, saved in pending.items():
        for proof, item in _detail_copies(saved):
            if isinstance(item, int) and headings[proof] != 1:
                continue
            matches = owners.get(proof, ())
            if len(matches) != 1:
                continue
            owner, = matches
            if owner in taken:
                continue
            if isinstance(item, int):
                item = _HeadingSlot(signals[j], item)
            elif item is None:
                group, name = proof[0]
                item = signals[j][group][name]
            yield item, owner


def _match_group(pages, signals, defaults, *, first_h1):
    """Pair one group of responses at the same original URL, without reusing a row."""
    projected = [_sample_projection(page, defaults) for page in pages]
    page_numbers = Counter(map(_ordinal, pages))
    signal_numbers = Counter(map(_ordinal, signals))
    query = bool(urlsplit(pages[0]["url"]).query)
    candidates = []
    contradicted = set()
    sole_candidates = set()
    for signal in signals:
        saved = _signal_values(signal)
        number = _ordinal(signal)
        matches = {}
        identity = None
        for i, values in enumerate(projected):
            numbered = number is not None and number == _ordinal(pages[i])
            shared = values.keys() & saved.keys()
            if any(values[k] != saved[k] for k in shared):
                if numbered and page_numbers[number] == 1:
                    contradicted.add(i)
                continue
            if ((numbered and page_numbers[number] == signal_numbers[number] == 1)
                    or (number is None and query and len(pages) == len(signals) == 1)):
                identity = i
            matches[i] = {k for k in shared if values[k] != defaults.get(k)}
        if len(matches) == 1:
            sole_candidates.update(matches)
        candidates.append((number, identity, matches, saved))

    # A sibling may rule out its own ordinal. In that case a uniquely stronger
    # projection for that response takes precedence over the displaced ordinal.
    claims = {}
    for j, (_, identity, matches, _) in enumerate(candidates):
        owner = _unique_support(matches)
        # Even without a peer ordinal, a peer compatible with only this one
        # response challenges an ordinal pointing away from stronger evidence.
        if identity is not None and (owner is None or
                                     (owner not in contradicted and identity not in sole_candidates)):
            owner = identity
        if owner is None:
            continue
        claims.setdefault(owner, {})[j] = matches[owner]

    # Keep incomplete contenders in the comparison. Discarding one early
    # would make an indistinguishable sibling win by elimination.
    winners = {}
    for owner, contenders in claims.items():
        anchored = [j for j in contenders if candidates[j][1] == owner]
        winner = anchored[0] if len(anchored) == 1 else _unique_support(contenders)
        if winner is not None:
            winners[owner] = winner

    # Only a reciprocal, unique assignment can explain a displaced ordinal
    # with missing evidence. Unrelated pairs cannot license a substitution.
    displaced = {(_ordinal(pages[i]), candidates[j][0]) for i, j in winners.items()
                 if i in contradicted and signal_numbers[_ordinal(pages[i])] == 1}
    pending = {j: saved for j, (_, _, _, saved) in enumerate(candidates)}
    taken = set()
    for owner, winner in winners.items():
        number, identity, _, saved = candidates[winner]
        source = _ordinal(pages[owner])
        mismatch = number is not None and source not in (None, number)
        swapped = (mismatch and (number, source) in displaced
                   and page_numbers[source] == signal_numbers[source] == 1)
        if owner != identity and not swapped and not _supported_copy(
                saved, projected[owner], defaults, mismatch=mismatch, first_h1=first_h1):
            continue
        pending.pop(winner)
        taken.add(owner)
        yield signals[winner], pages[owner], True

    # Do not reuse a complete pair or use a partial copy as page identity.
    if pending and len(taken) < len(pages):
        for part, owner in _partial_sources(projected, signals, pending, taken):
            yield part, pages[owner], False


def _signal_sources(pages, signals, *, first_h1=None):
    """Restrict matching to a sample type and exact original address."""
    from .signals.gatherer import gather_page

    if not pages or not signals:
        return
    defaults = _signal_values(gather_page({}))
    groups = {}
    for signal in signals:
        url = signal.get("url") if isinstance(signal, dict) else None
        if isinstance(url, str) and public_url(url):
            groups.setdefault(url, []).append(signal)
    for url, group in groups.items():
        retained = [p for p in pages if isinstance(p, dict) and "error" not in p and p.get("url") == url]
        if retained:
            yield from _match_group(retained, group, defaults, first_h1=first_h1)


def _first_h1(record):
    """Keep missing headings distinct from a collected empty list."""
    tags = record.get("h1_tags")
    if isinstance(tags, list):
        return tags[:1]
    headings = record.get("heading_structure")
    if isinstance(headings, list):
        return [h.get("text") for h in headings if isinstance(h, dict) and h.get("level") == 1][:1]
    return None


class _SummaryHeading(NamedTuple):
    value: str


def _matches_summary_heading(slot, page, summary):
    """The collector copies h1_tags[0]. A later match cannot justify this field."""
    detail = slot.signal
    numbers = {_ordinal(record) for record in (page, detail, summary)}
    if len(numbers - {None}) > 1:
        return False
    values = _signal_values(detail)
    first = values[("meta", "h1_tags")][0]
    structure = _first_h1({"heading_structure": values.get(("content", "heading_structure"))})
    return first == summary.get("h1") and (not structure or structure == [first])


def _functional_rows(kind, page, summary, details):
    """Corroborate the copied first H1 without borrowing identity from a sibling."""
    if not isinstance(page, dict):
        return
    url = page.get("url")
    if not isinstance(url, str) or not public_url(url):
        return

    def identified(record):
        number = _ordinal(record)
        if number is not None and _ordinal(page) is not None:
            return number == _ordinal(page)
        return bool(urlsplit(url).query)

    if (not isinstance(summary, dict) or summary.get("url") != url
            or summary.get("page_type", kind) != kind
            or (_ordinal(summary) and _ordinal(page) and _ordinal(summary) != _ordinal(page))):
        summary = None

    # The summary includes failed responses, while gather_all skips their details.
    expected = _first_h1(page)
    if expected is None and summary and identified(summary) and "h1" in summary:
        expected = [summary["h1"]] if summary["h1"] is not None else []
    group = [s for s in details if isinstance(s, dict) and s.get("page_type") == kind]
    promoted = 0
    for signal, _, complete in _signal_sources([page], group, first_h1=expected):
        if not complete:
            # A slot already proves the original text on this type and exact URL.
            # Require a unique, compatible first slot, independent of row order.
            if (summary and isinstance(signal, _HeadingSlot) and signal.index == 0
                    and page.get("page_type", kind) == kind
                    and _matches_summary_heading(signal, page, summary)):
                promoted += 1
            yield signal
            continue
        values = _signal_values(signal)
        actual = _first_h1({"h1_tags": values.get(("meta", "h1_tags")),
                            "heading_structure": values.get(("content", "heading_structure"))})
        if actual is not None:
            if expected is None and identified(signal):
                expected = actual
            if actual and actual != expected:
                continue
        yield signal

    if summary:
        if "h1" in summary and expected is not None:
            if summary["h1"] == (expected or [None])[0]:
                yield summary
            elif promoted == 1:
                yield _SummaryHeading(summary["h1"])
        elif identified(summary) or (summary.get("note") and summary["note"] == page.get("note")):
            yield summary


def _report_view(clean):
    """Bind each projection to its own response before serializing the report copy."""
    articles = clean.get("articles") or {}
    signals = clean.get("signals") or {}
    found = (clean.get("pages") or {}).get("found") or {}
    sources = {}
    headings = {}

    def bind(page, *derived, group=None):
        if not isinstance(page, dict):
            return
        if id(page) not in sources:
            sources[id(page)] = saved_fields(page)
        for record in derived:
            if isinstance(record, _HeadingSlot):
                slots = headings.setdefault(group, {}).setdefault(id(record.signal), {})
                slots[record.index] = sources[id(page)]
            elif isinstance(record, (dict, list)):
                sources[id(record)] = sources[id(page)]

    bind(clean["fetch"], clean.get("citability"), signals.get("main_page"), articles.get("internal_links"))
    for group, key in (("pages", "article_pages"), ("product_pages", "product_pages")):
        pages = articles.get(group) or []
        for page in pages:
            bind(page)
        for signal, page, _ in _signal_sources(pages, signals.get(key) or []):
            bind(page, signal, group=key)

    # The functional summary includes failed responses. The signal list skips them.
    summary = (signals.get("site") or {}).get("functional") or {}
    details = signals.get("functional_pages") or []
    promoted = {}
    for kind, page in found.items():
        bind(page)
        for record in _functional_rows(kind, page, summary.get(kind), details):
            if isinstance(record, _SummaryHeading):
                # A reordered H1 does not identify the rest of the summary.
                promoted[kind] = public_data(project_fields(record.value, sources[id(page)]), "h1")
            else:
                bind(page, record, group="functional_pages")

    # Let public_data separate any aliased lists. Apply each proven
    # heading only to its own row in the serialization copy.
    view = public_data(project_fields(clean, sources=sources))
    for kind, value in promoted.items():
        view["signals"]["site"]["functional"][kind]["h1"] = value
    for group, rows in headings.items():
        for signal, output in zip(signals[group], view["signals"][group]):
            for index, tails in rows.get(id(signal), {}).items():
                original = signal["meta"]["h1_tags"]["value"][index]
                output["meta"]["h1_tags"]["value"][index] = public_data(project_fields(original, tails))
    return view


def _entry_headers(page, data):
    """Bind a stored observation only to a unique, direct, query-free target."""
    url = page.get("url")
    status = page.get("status_code")
    if (page is not data.get("fetch") or page.get("has_query") is not False
            or not url or urlsplit(url).query or status is None or page.get("redirects")
            or page.get("final_url", url) != url):
        return {}
    evidence = []
    rows = data.get("access", {}).get("observations", [])
    targets = [r for r in rows if r.get("is_target") is True and not r.get("simulated")]
    if len(targets) == 1:
        evidence.extend(targets)
    if page.get("access"):
        evidence.append(page["access"])
    uncertain = ("query_hidden", "has_query", "query_sample", "identity_pending", "simulated", "redirects")
    if any(page.get(k) for k in uncertain):
        return {}
    return {0: [r for r in evidence
                if r.get("url") == url and r.get("final_url", url) == url
                and r.get("is_target") is not False and r.get("status") == status
                and r.get("status_code", status) == status and not any(r.get(k) for k in uncertain)]}


def assemble(args, mode, page, data, observations, captured, scope):
    from render.build import build_report_from_dict
    root = page.get("url") or args.url or ""
    e = Evidence()
    report = None
    site = mode != "page"
    # Page identity comes from the original sample. A display URL has no query
    # string and cannot identify the response that supplied this page.
    entry_blocked = any(
        o["state"] in STOP and not o.get("simulated")
        and o.get("is_target", o.get("url") == root)
        for o in observations
    )
    valid = usable(page) and not entry_blocked
    entry = identity(page)
    pages = {entry: page} if valid else {}
    if site:
        samples = date_samples(data.get("articles"), root, page.get("query_sample"))
        pages.update((identity(p), p) for p in samples)
        others = (data.get("pages", {}).get("found") or {}).values()
        for sample in [*others, *captured.values()]:
            if readable_sample(sample, root) and identity(sample) != entry:
                pages.setdefault(identity(sample), sample)
        numbered = number_samples([p for k, p in pages.items() if k != entry], root, page.get("query_sample"))
        pages.update((identity(p), p) for p in numbered)
        samples = [pages[identity(p)] for p in samples]
        pages = {identity(p): p for p in independent_pages(list(pages.values()))}
    pages = {key: _evidence_view(sample) for key, sample in pages.items()}
    for key, sample in pages.items():
        e.for_page(sample).page(
            sample, intent=args.intent if key == entry else "", expected=args.page_type if key == entry else "",
            organization=args.organization_url, single=not site or not data or not valid, deep=mode == "deep")
    if valid and mode == "deep" and root:
        deep_checks(e, args, page, data, pages, captured, scope)
        if scope:
            observations = list(scope.observations.values())
    if valid and site and data and root and page is data.get("fetch"):
        clean = site_data(data, observations)
        sample_view = public_data(samples, sources={id(p): page_tails(p) for p in samples})
        candidate = build_report_from_dict(_report_view(clean), domain=urlsplit(root).hostname,
                                           url=public_url(root), samples=sample_view)
        if any(c.measured for c in candidate.components):
            report = candidate
    limited = any(o["state"] in STOP for o in observations)
    if limited or not valid:
        e.add(root, "access", "响应与正文可读性", "待核",
              "仅部分样本有正文" if valid else "入口页不可核实，仅检查已有可读样本，暂停站点评分" if pages
              else "未取得可核实整页，暂停页面检查和评分",
              "按采集时间、路径和测试出口核对站方访问日志及防护事件。" if limited else "请补充完整页面或已获授权的响应。",
              "获准后在同一出口、同一地址和相同 UA 下复测，核对状态与正文。" if limited else "核对原始 HTML 是否包含完整页面结构和可见正文。")
    counts = Counter(o["label"] for o in observations)
    summary = "，".join(f"{label} {n} 条" for label, n in counts.items()) or "未测"
    if page.get("full_document") is False:
        summary = "仅有片段或页面结构不完整，无法核对模板字段。" + summary
    result = {"summary": summary, "mode": mode, "label": MODES[mode], "url": public_url(root),
              "readable": valid, "readable_pages": len(pages), "observations": observations,
              "stopped": bool(limited or (scope and scope.stopped) or data.get("access", {}).get("stopped")),
              "checks": sorted(e.rows.values(), key=lambda row: row["key"] != "access"), "score": report.geo_score if report else None,
              "score_scope": report.score_scope if report else "unmeasured",
              "site_score": report.site_score if report else None,
              "score_note": report.score_note if report else "",
              "dimensions": {c.key: c.score if c.measured else None for c in report.components} if report else {},
              "legacy_findings": len(report.findings) if report else None,
              "legacy_blockers": len(report.p0_blockers) if report else None}
    # Search retains failures and repeated observations. Scoring still uses
    # independent readable samples only. Never match on the redacted path.
    extra = getattr(args, "search_records", {})
    robots = extra.get("robots", data.get("robots") or {})
    visits = list(captured.samples) if isinstance(captured, _Recorded) else list(captured.values())
    if not any(p is page for p in visits):
        visits.insert(0, page)
    if site:
        articles = data.get("articles") or {}
        for sample in [*(articles.get("pages") or []), *(articles.get("product_pages") or []),
                       *((data.get("pages") or {}).get("found") or {}).values()]:
            if (isinstance(sample, dict) and public_url(sample.get("url"))
                    and urlsplit(sample["url"]).hostname == urlsplit(root).hostname
                    and sample is not page and not sample.get("retained_copy")):
                visits.append(sample)
    order = dict.fromkeys([entry, *pages])
    ranks = {key: i for i, key in enumerate(order)}
    visits.sort(key=lambda p: ranks.get(identity(p), len(ranks)))
    projected = []
    for visit in visits:
        view = project_fields(visit, saved_fields(visit))
        if isinstance(visit, _Visit) and hasattr(visit, "allowed_hops"):
            view = _Visit(view)
            view.allowed_hops = visit.allowed_hops
        projected.append(view)
    support = _entry_headers(page, data) if visits[0] is page else {}
    result["search"] = observations_by_url(projected, robots, extra, usable, supplements=support)
    return public_data(result), report


def legacy(work, url, domain):
    from argparse import Namespace
    data = load(work)
    page = data.get("fetch") or {}
    if page.get("url") and urlsplit(page["url"]).hostname != urlsplit(url).hostname:
        raise ValueError("渲染地址与采集样本不匹配")
    observations = batch_observations(page, data)
    args = Namespace(url=url, intent="", page_type=None, organization_url="")
    result, report = assemble(args, "standard", page, data, observations, {}, None)
    if report:
        report.domain = domain
    return result, report
