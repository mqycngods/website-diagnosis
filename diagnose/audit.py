"""CLI orchestration for page, standard and deep reports."""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlsplit

from .access import LABELS, STOP, classify, public_data, public_url, restriction_notice
from .cache import FileCache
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


def load(work, single=False):
    if not work.is_dir():
        raise ValueError("采集目录不存在")
    from render.build import _load
    data = {name: _load(work, name + ".json") for name in WORK
            if (not single or name in {"fetch", "access", "bots"}) and (work / (name + ".json")).is_file()}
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


def recorded(samples, root, single, allowed):
    pages, observations, ids = {}, [], {}
    if not isinstance(samples, list):
        raise ValueError("响应对照必须是 JSON 数组")
    for raw in samples:
        if (not isinstance(raw, dict) or not isinstance(raw.get("url"), str)
                or not isinstance(raw.get("headers", {}), dict)
                or not isinstance(raw.get("status"), (int, type(None)))
                or not isinstance(raw.get("text"), (str, type(None)))):
            raise ValueError("响应字段类型不正确")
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
        if simulated or (url in pages and readable_sample(pages[url], root)):
            continue
        p = {"url": url}
        if obs["state"] == "normal":
            p = fetch_page(url, html=raw["text"])
        else:
            p["error"] = obs["label"]
        p.update(access=obs, status_code=obs["status"])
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
                       url=public_url(url), status=status, headers=obs.get("headers", {}),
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
    saved[index] = dict(row, is_target=True, headers={**row.get("headers", {}), **direct.get("headers", {})},
                        features=direct.get("features") or row.get("features", []))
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
    if source is not None and not _policy_text_matches(content, source, policy):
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
    if robots.get("exists") is False:
        return (row.get("status") == 404 and row.get("state") == "error" and not content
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
    data = load(args.work, mode == "page") if args.work else {}
    page = data.get("fetch") or {}
    root = args.url or page.get("url") or ""
    if root:
        target(root)
    if args.organization_url:
        target(args.organization_url)
    if args.url and page.get("url") and page["url"] != args.url:
        raise ValueError("输入 URL 与原采集地址不符")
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
        candidate = build_report_from_dict(public_data(clean), domain=urlsplit(root).hostname,
                                           url=public_url(root), samples=public_data(samples))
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
