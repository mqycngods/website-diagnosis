"""解析 robots.txt 的 AI 爬虫声明策略 + sitemap 可达性。"""
from __future__ import annotations

from urllib.parse import urlparse

from .crawlers import AI_CRAWLERS
from .http_utils import get
from .sitemap import parse_sitemap_urls as _parse_sitemap_urls


def _analyze_sitemap(base_url: str, robots_sitemaps: list, timeout: int = 10) -> dict:
    """sitemap 可达性 + 内容分析。

    返回 {declared_in_robots, declared_urls, reachable, url_count, latest_lastmod, path_hints, error}
    """
    result = {
        "declared_in_robots": bool(robots_sitemaps),
        "declared_urls": robots_sitemaps or [],
        "reachable": False,
        "url_count": 0,
        "latest_lastmod": None,
        "path_hints": {},
        "error": None,
    }

    # 优先用 robots.txt 声明的 sitemap URL，否则回退到默认路径
    candidates = list(robots_sitemaps) if robots_sitemaps else []
    parsed = urlparse(base_url)
    root = f"{parsed.scheme}://{parsed.netloc}"
    candidates.extend([f"{root}/sitemap.xml", f"{root}/sitemap_index.xml"])

    urls = []
    used_url = None
    for sm_url in candidates:
        try:
            r = get(sm_url, timeout=timeout)
            if r.status_code == 200 and r.text.strip():
                urls = _parse_sitemap_urls(sm_url, timeout=timeout)
                if urls:
                    used_url = sm_url
                    break
        except Exception:
            continue

    if not urls:
        result["error"] = "sitemap 不可达或无内容"
        return result

    result["reachable"] = True
    result["used_url"] = used_url
    result["url_count"] = len(urls)
    result["sample_urls"] = [item["url"] for item in urls]

    # 最新 lastmod
    lastmods = [u["lastmod"] for u in urls if u.get("lastmod")]
    if lastmods:
        result["latest_lastmod"] = max(lastmods)

    # 路径分布（取每 URL 的第一级路径段）
    from collections import Counter
    paths = Counter()
    for u in urls:
        p = urlparse(u["url"]).path.strip("/").split("/")
        if p and p[0]:
            paths[p[0]] += 1
    result["path_hints"] = dict(paths.most_common(10))

    return result


def groups(text):
    """Combine repeated groups. Only Allow and Disallow terminate a UA list."""
    rules = {}
    agents = []
    has_directive = False
    for line in text.lstrip("\ufeff").splitlines():
        key, colon, value = line.partition("#")[0].partition(":")
        key, value = key.strip().casefold(), value.strip()
        if not colon or (not value and key == "user-agent"):
            continue
        if key == "user-agent":
            if has_directive:
                agents = []
                has_directive = False
            agent = value.split("/", 1)[0].strip().casefold()
            agent = agent.rstrip("*") if agent != "*" else agent
            agents.append(agent)
            rules.setdefault(agent, [])
        elif agents and key in ("allow", "disallow"):
            has_directive = True
            if value.startswith("/"):
                for agent in agents:
                    rules[agent].append((key, value))
    return rules


def encoded(path):
    from urllib.parse import quote
    import re
    def escape(match):
        ch = chr(int(match[1], 16))
        return ch if ch.isascii() and (ch.isalnum() or ch in "-._~") else "%"+match[1].upper()
    return re.sub(r"%([0-9a-fA-F]{2})", escape, quote(path, safe="/:?@!$&'()*+,;=%~"))


def permission(robots, url, agent="Googlebot"):
    """Evaluate one origin, path and query. Never infer an actual fetch from policy."""
    from urllib.parse import urlsplit
    import re
    try:
        target = urlsplit(url)
        source = urlsplit(robots.get("url") or "")
        _ = source.port, target.port
    except (ValueError,TypeError,AttributeError):
        return "unknown"
    def origin(x):
        return x.scheme, x.hostname, x.port or (443 if x.scheme == "https" else 80)
    if (not target.hostname or source.path != "/robots.txt" or origin(source) != origin(target)
            or source.username is not None or source.query or source.fragment):
        return "unknown"
    status = robots.get("status", 200 if robots.get("exists") else None)
    if isinstance(status, int) and 400 <= status < 500 and status != 429:
        return "allowed"
    if status != 200 or not isinstance(robots.get("content"), str):
        return "unknown"
    rules = groups(robots["content"].encode()[:512000].decode("utf8","ignore"))
    candidates = rules.get(agent.casefold(), rules.get("*", []))
    path = encoded((target.path or "/") + ("?" + target.query if target.query else ""))
    best = (-1, True)
    for kind, raw in candidates:
        pattern = encoded(raw.removesuffix("$"))
        # Match consecutive literal pieces without exponential wildcard backtracking.
        parts = pattern.split("*")
        pos = 0
        for i, part in enumerate(parts):
            if i==len(parts)-1 and raw.endswith("$"):
                at = len(path)-len(part) if path.endswith(part) else -1
            else:
                at = path.find(part, pos)
            if at < pos or (not i and at):
                break
            pos = at + len(part)
        else:
            best = max(best, (len(re.sub(r"%[0-9A-F]{2}", "x", pattern.replace("*",""))), kind=="allow"))
    return "allowed" if best[1] else "blocked"


def parse_declarations(content):
    """Parse stored or fresh declarations without fetching sitemap URLs."""
    statuses, sitemaps = {}, []
    agent_rules = groups(content)
    for line in content.splitlines():
        field, sep, value = line.partition("#")[0].partition(":")
        if sep and field.strip().casefold() == "sitemap" and value.strip():
            sitemaps.append(value.strip())

    for crawler in AI_CRAWLERS:
        name = crawler.casefold()
        named = name in agent_rules
        rules = agent_rules.get(name, agent_rules.get("*"))
        if rules is None:
            statuses[crawler] = "NOT_MENTIONED"
            continue
        # Paths are case-sensitive. An Allow exception prevents a claim of
        # blanket denial. This summary does not predict access to each URL.
        allow = {path for field, path in rules if field == "allow"}
        deny = {path for field, path in rules if field == "disallow"} - allow
        if deny.intersection({"/", "/*"}) and not allow:
            statuses[crawler] = "BLOCKED" if named else "BLOCKED_BY_WILDCARD"
        elif deny:
            statuses[crawler] = "PARTIALLY_BLOCKED"
        else:
            statuses[crawler] = "ALLOWED" if named else "ALLOWED_BY_DEFAULT"
    return statuses, sitemaps


def fetch_robots(url: str, timeout: int = 15) -> dict:
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    result = dict(url=robots_url, exists=False, status=None, content="", sitemaps=[], errors=[],
                  ai_crawler_status={c:"UNKNOWN" for c in AI_CRAWLERS})
    try:
        resp = get(robots_url, timeout=timeout)
        status = result["status"] = resp.status_code
        if status == 200:
            content = resp.text.encode()[:512000].decode("utf8","ignore")
            result.update(exists=True, content=content)
            result["ai_crawler_status"], result["sitemaps"] = parse_declarations(content)
        elif status in (404,410):
            result["ai_crawler_status"] = {c:"NO_ROBOTS_TXT" for c in AI_CRAWLERS}
        else:
            result["errors"].append(f"robots.txt 返回 {status}")
            return result
        observation = getattr(resp, "access", None)
        if observation:
            # Keep same-unit measurements before query redaction or serialization.
            from .access import public_data
            result["response"] = {key: observation[key] for key in ("bytes", "visible_chars", "decoded_chars")}
            result["response"]["public_chars"] = len(public_data(result["content"], "content"))

        result["sitemap"] = _analyze_sitemap(url,result["sitemaps"],timeout=timeout)
    except Exception as exc:
        result["errors"].append(f"读取 robots.txt 失败：{exc}")
        result["sitemap"] = {"declared_in_robots": False, "reachable": False, "error": str(exc)}
    return result
