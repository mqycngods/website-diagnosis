"""Offline CLI acceptance. Run with an empty output path. All samples are synthetic."""
import json
import runpy
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diagnose import scope
from diagnose.cache import CachedResponse
from diagnose.crawlers import AI_CRAWLERS

out = Path(sys.argv[1]).resolve()
out.mkdir(parents=True, exist_ok=False)
base = "https://example.test/"
article = base + "guides/light"
at = "2026-01-01T12:00:00Z"
requests = []
runs = []
attempts = []


def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "subprocess.Popen", "os.system"):
        attempts.append(event)
        raise RuntimeError(event)


sys.addaudithook(offline)
time.sleep = lambda seconds: None


def save(name, content):
    path = out / name
    path.write_text(content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return path


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def cli(*args, reject=False):
    sys.argv = ["report.py", *map(str, args)]
    try:
        runpy.run_path(str(ROOT / "report.py"), run_name="__main__")
    except SystemExit as exc:
        assert exc.code == (2 if reject else 0), (args, exc)
    else:
        raise AssertionError("CLI did not exit")


def audit(name, *params, reject=False):
    dest = out / name
    cli("audit", *params, "--out", dest, reject=reject)
    runs.append(name)
    if reject:
        assert not (dest / "report.html").exists()
        return
    result = load(dest / "audit.json")
    rows = result["checks"]
    assert len({(r["url"], r.get("sample"), r["key"]) for r in rows}) == len(rows)
    assert all(r["action"] and r["verify"] for r in rows)
    html = (dest / "report.html").read_text(encoding="utf-8")
    assert "访问与正文可读性" in html and "do-not-export" not in html
    assert '<script src="https:' not in html
    return result


def check(result, key, url=None):
    return next(x for x in result["checks"] if x["key"] == key and (not url or x["url"] == url))


def response(url, status, text="", headers=None, ua=None):
    return {"url": url, "status": status, "headers": headers or {}, "text": text,
            "observed_at": at, "ua": ua or "浏览器 UA", "simulated": bool(ua)}


def document(content="正文", extra="", lang="en"):
    return (f'<html lang="{lang}"><head><title>Reading lamps</title>'
            f'<meta name="description" content="Lamp guide">{extra}</head>'
            f'<body><main><h1>Reading lamps</h1>{content}</main></body></html>')


challenge = '<html><head><meta http-equiv="refresh" content="0;url=/.well-known/sgcaptcha/"></head><body></body></html>'.ljust(168)
assert len(challenge.encode()) == 168
denied = [response(base, 202, challenge, {"SG-Captcha": "challenge", "Set-Cookie": "do-not-export"}, ua)
          for ua in [None, *AI_CRAWLERS]]
denied_file = save("challenge.json", denied)
for mode in ("page", "standard", "deep"):
    r = audit("challenge-" + mode, "--mode", mode, "--url", base, "--responses", denied_file)
    assert len(r["checks"]) == 1 and r["score"] is None and len(r["observations"]) == 13
    assert all(o["state"] == "challenge" and o["bytes"] == 168 and o["visible_chars"] == 0
               and o["headers"] == {"sg-captcha": "challenge"} and o["features"]
               for o in r["observations"])

cases = [
    (200, challenge, {}, "challenge"), (403, "", {}, "denied"), (202, "", {}, "unknown"),
    (429, "", {"Retry-After": "8"}, "limited"), (200, document("Hi"), {"Server": "CDN"}, "normal"),
    (302, "", {"Location": base}, "redirect"),
    (200, document('<form><input name="captcha">Verify you are human</form>'), {}, "normal"),
    (200, "<html><head><title>Just a moment</title></head><body></body></html>", {}, "suspected"),
    (200, "", {"cf-mitigated": "challenge"}, "challenge"),
    (200, '<meta http-equiv="refresh" content="0;url=/home">', {}, "redirect"),
]
for i, (status, text, headers, expected) in enumerate(cases):
    sample = save(f"case-{i}.json", [response(base, status, text, headers)])
    result = audit(f"case-{i}", "--url", base, "--responses", sample)
    assert result["observations"][0]["state"] == expected, result
widget = '<form>Verify you are human<input name="email"></form>'
js = '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'
body = "<article><p>" + "Read the independent product guide. " * 26 + "</p></article>"
for i, content in enumerate((widget + body, body + widget, widget.replace("Verify you are human", "Contact us") + body, widget)):
    markup = '<html><head>' + js + '</head><body><main>' + content + '</main></body></html>'
    source = save(f"widget-{i}.json", [response(base, 200, markup)])
    for mode in ("page", "standard", "deep"):
        sample = audit(f"widget-{i}-{mode}", "--url", base, "--mode", mode, "--responses", source)
        assert sample["readable"] == (i < 3)
        assert sample["observations"][0]["state"] == ("normal" if i < 3 else "challenge")
        assert (i == 3 and len(sample["checks"]) == 1) or check(sample, "reading")
for tag in ("div", "main", "article"):
    markup = (f"<html><head><title>Just a moment</title>{js}</head>"
              f"<body><{tag}><p>Verify you are human</p></{tag}></body></html>")
    source = save(f"verify-{tag}.json", [response(base, 200, markup)])
    for mode in ("page", "standard", "deep"):
        sample = audit(f"verify-{tag}-{mode}", "--url", base, "--mode", mode, "--responses", source)
        assert not sample["readable"] and sample["score"] is None
        assert sample["observations"][0]["state"] == "challenge"
        assert [r["key"] for r in sample["checks"]] == ["access"]
mixed = save("mixed.json", [response(base, 200, document()), denied[1], response(base, 200, document(), ua="Bot")])
r = audit("mixed", "--url", base, "--responses", mixed)
assert r["readable"] and len(r["observations"]) == 3 and r["score"] is None
assert check(r, "access") and check(r, "reading")

graph = {"@graph": [{"@type": "Organization", "url": base},
                    {"@type": ["Article"], "url": article, "inLanguage": "en", "headline": "Light"}]}
schema = '<script type="application/ld+json">' + json.dumps(graph) + '</script>'
source = document('<p>Choose a dimmable lamp.</p><span hidden>do-not-export</span>', schema)
one, two = save("article.html", source), save("42.html", source)
a = audit("page", "--request", "只检查这一页", "--html", one, "--intent", "how to choose a lamp")
b = audit("copy", "--mode", "page", "--html", two, "--intent", "how to choose a lamp")
assert a == b and a["mode"] == "page" and check(a, "entity-0")["state"] == "未测"
assert check(a, "intent")["state"] == "待核" and "do-not-export" not in str(a)
for i, extra in enumerate(("", f'<link rel="canonical" href="{article}">')):
    sample = save(f"canonical-{i}.html", document(extra=schema + extra))
    r = audit(f"canonical-{i}", "--url", article, "--html", sample, "--organization-url", base)
    assert check(r, "entity-0")["state"] == check(r, "entity-1")["state"] == "一致"
    assert sum(row["key"] == "GEO-COV-006" for row in r["checks"]) == 1 - i
r = audit("conflict", "--html", one, "--url", base, "--page-type", "Product")
assert check(r, "entity-1")["state"] == check(r, "page-type")["state"] == "待核"
for i, bad in enumerate(('{bad}', '{&quot;@type&quot;:&quot;Article&quot;}')):
    path = save(f"syntax-{i}.html", document(extra=f'<script type="application/ld+json">{bad}</script>'))
    r = audit(f"syntax-{i}", "--html", path)
    assert check(r, "jsonld")["state"] == ("解析失败" if i == 0 else "待核")
r = audit("fragment", "--html", save("fragment.html", "<p>Only a fragment</p>"))
assert not r["readable"] and len(r["checks"]) == 1
audit("no-network", "--url", base, reject=True)
audit("private-input", "--url", "http://127.0.0.1/", "--allow-network", reject=True)
audit("no-expansion", "--mode", "page", "--url", base, "--check-trust", reject=True)
audit("wrong-domain", "--mode", "deep", "--url", base, "--subdomain", "https://other.test/", reject=True)
assert not requests and not attempts

sub = "https://docs.example.test/"
fr = base + "fr"
og = "".join(f'<meta property="og:{k}" content="{v}">' for k, v in
             {"title": "Light", "description": "Guide", "image": base + "lamp.jpg",
              "type": "website", "url": base}.items()) + '<meta name="twitter:card" content="summary">'
head = og + f'<link rel="alternate" hreflang="fr" href="{fr}">'
home = document('<p>' + "A reading lamp provides light for books. " * 72 + '</p>'
                + '<a href="/guides/light">Guide</a><a href="/products/desk">Desk</a>', head)
home = home.replace("</body>", '<footer><a href="/privacy">Privacy</a><a href="/terms">Terms</a></footer></body>')
sitemap = "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in
                              (base, article, article, base + "products/desk", fr)) + "</urlset>"
fixtures = {
    base: (200, home, {}), article: (200, document(extra=schema, lang="fr"), {}),
    base + "products/desk": (301, "", {"Location": "/desk/"}), base + "desk/": (200, document(), {}),
    base + "robots.txt": (200, "User-agent: *\nAllow: /\nSitemap: " + base + "sitemap.xml", {}),
    base + "sitemap.xml": (200, sitemap, {}),
    base + "privacy": (200, document("Privacy"), {}), base + "terms": (404, "", {}),
    sub: (200, document("Docs"), {}), base + "blocked": (202, challenge, {}),
    base + "redirect": (302, "", {"Location": "https://other.test/"}),
    base + "private": (301, "", {"Location": "http://127.0.0.1/"}),
}


def mock(url, headers, timeout):
    requests.append((url, headers["User-Agent"]))
    status, body, response_headers = fixtures.get(url, (404, "", {}))
    obj = CachedResponse(status, response_headers, body, url)
    obj.observed_at = at
    return obj


# Exercise the actual public-address validation without issuing DNS queries.
resolver = scope.socket.getaddrinfo
scope.socket.getaddrinfo = lambda *a, **k: [(2, 1, 6, "", ("127.0.0.1", 443))]
try:
    r = audit("private-resolution", "--url", base, "--mode", "page", "--allow-network")
    assert not r["readable"] and not attempts
finally:
    scope.socket.getaddrinfo = resolver

scope._request = mock
fixtures[base + "blocked?q=do-not-export"] = fixtures[base + "blocked"]
r = audit("blocked-query", "--mode", "page", "--url", base + "blocked?q=do-not-export", "--allow-network")
assert len(requests) == 1 and r["observations"][0]["state"] == "challenge"
assert r["observations"][0]["url"] == base + "blocked"
for path in ("blocked", "redirect", "private"):
    requests.clear()
    r = audit(path, "--mode", "page", "--url", base + path, "--allow-network")
    assert len(requests) == 1 and not r["readable"]
requests.clear()
r = audit("live-page", "--mode", "page", "--url", base, "--allow-network")
assert r["readable"] and len(requests) == 1
requests.clear()
work = out / "legacy"
cache = out / "cache"
cli("collect", base, "--out", work, "--cache-dir", cache)
assert len(requests) == len(set(requests)) and all(url.startswith(base) for url, _ in requests)
assert len(load(work / "bots.json")["probes"]) == len(AI_CRAWLERS)
save("legacy/agent_picks.json", {"articles": [article], "products": [base + "products/desk"]})
prior = list(requests)
cli("fetch-sampled", work)
assert prior == requests
cli("render", work, "--url", base, "--domain", "example.test", "--format", "json", "--output", out / "legacy.json")
cli("render", work, "--url", base, "--domain", "example.test", "--output", out / "legacy.html")
old = load(out / "legacy.json")
requests.clear()
standard = audit("standard", "--request", "诊断官网", "--work", work)
assert not requests and standard["mode"] == "standard" and standard["score"] == old["geo_score"]
assert check(standard, "entity-1-lang", article)["state"] == "待核"
lh = {"finalUrl": base, "fetchTime": at, "configSettings": {"formFactor": "mobile"},
      "categories": {"performance": {"score": 0.81}}, "audits": {
          "largest-contentful-paint": {"numericValue": 1750, "numericUnit": "millisecond"}}}
psi = save("performance.json", {"lighthouseResult": lh})
deep = audit("deep", "--request", "深度诊断", "--allow-network", "--url", base,
             "--probe-bots", "--cache-dir", cache, "--subdomain", sub, "--check-trust", "--lighthouse", psi)
assert len(requests) == 3 and set(u for u, _ in requests) == {base + "privacy", base + "terms", sub}, requests
assert deep["dimensions"] == standard["dimensions"] and deep["score"] == standard["score"]
assert check(deep, "privacy")["state"] == check(deep, "subdomain")["state"] == "可达"
assert check(deep, "terms")["state"] == "不可达"
assert check(deep, "sitemap")["value"]["去重样本量"] == 4
assert check(deep, "performance")["value"]["分类分数"]["performance"] == 81
assert len(check(deep, "social", base)["value"]["可从 OG 回退"]) == 3
assert check(deep, "social", article)["state"] == "待核"
assert check(deep, "redirects", base + "products/desk")["value"]["最终地址"] == base + "desk/"
requests.clear()
fixtures[sub + "blocked"] = (200, challenge, {})
r = audit("blocked-subdomain", "--mode", "deep", "--allow-network", "--url", base,
          "--cache-dir", cache, "--subdomain", sub + "blocked", "--subdomain", sub + "unused")
assert [url for url, _ in requests] == [sub + "blocked"]
assert r["readable"] and check(r, "access") and r["observations"][-1]["state"] == "challenge"
requests.clear()
for i, markup in enumerate((f'<link rel="alternate" hreflang="en" href="{base}">', "")):
    samples = save(f"languages-{i}.json", [response(base, 200, home), response(fr, 200, document(extra=markup, lang="fr")),
                                        response(sub, 404)])
    other = audit(f"languages-{i}", "--mode", "deep", "--responses", samples, "--url", base,
                  "--subdomain", sub, "--lighthouse", save(f"lh-{i}.json", dict(lh, finalUrl=fr if i else base)))
    assert check(other, "language-fr-" + fr)["state"] == ("待核" if i else "一致")
    assert check(other, "performance")["state"] == ("未测" if i else "观察")
    assert check(other, "subdomain")["state"] == "不可达"
    assert check(other, "privacy")["state"] == "未测"
empty = out / "empty"
empty.mkdir()
assert audit("missing", "--work", empty)["score"] is None
assert not requests and not attempts
offline = audit("deep-cached", "--mode", "deep", "--work", work)
assert check(offline, "performance")["state"] == "未测"
assert all(check(offline, k)["state"] == "未测" for k in ("privacy", "terms", "subdomains"))
assert not requests and not attempts
# Simulate a live transport response without any socket or subprocess access.
for mode in ("standard", "deep"):
    requests.clear()
    blocked = audit("stop-" + mode, "--url", base + "blocked", "--allow-network",
                    "--probe-bots", "--mode", mode)
    assert len(requests) == 1 and blocked["score"] is None
    assert len(blocked["checks"]) == 1 and blocked["observations"][0]["state"] == "challenge"
    target = out / ("stop-" + mode)
    cli("render", target / "work", "--domain", "example.test", "--url", base + "blocked",
        "--output", target / "legacy.html")
    denied_html = (target / "legacy.html").read_text(encoding="utf-8")
    assert "未评分" in denied_html and "缺少 Organization" not in denied_html

requests.clear()
partial = out / "partial"
partial.mkdir()
save("partial/fetch.json", {"url": base, "status_code": 200, "text_content": "A readable page"})
save("partial/schema.json", {"inventory": [{"schema_type": "Article", "impact": "Critical",
                                            "status": "NotSampled"}]})
save("partial/bots.json", {"overall_score": 0, "probes": [{"status": 403, "bot": "Bot", "blocked": True}]})
save("partial/citability.json", {"average_citability_score": 0, "errors": ["timeout"]})
assert audit("partial-audit", "--work", partial)["score"] is None
save("partial/technical.json", {"security_score": 80, "https": True, "security_matrix": []})
measured = audit("only-technical", "--work", partial)
assert measured["score"] == 80 and measured["dimensions"]["platform"] is None
assert measured["legacy_blockers"] == 0
(out / "minimal").mkdir()
save("minimal/technical.json", load(partial / "technical.json"))
save("minimal/fetch.json", {"url": base, "status_code": 200, "word_count": 110})
save("minimal/articles.json", {"pages": [{"status_code": 200}, {"status_code": 200}]})
assert audit("missing-signals", "--work", out / "minimal")["legacy_blockers"] == 0
assert "白名单中放行" not in (out / "only-technical/report.html").read_text(encoding="utf-8")
# The first simulated challenge ends the run even if additional probes were authorized.
def mixed_mock(url, headers, timeout):
    if headers["User-Agent"] == AI_CRAWLERS["GPTBot"]["ua"]:
        requests.append((url, headers["User-Agent"]))
        return CachedResponse(202, {"sg-captcha": "challenge"}, challenge, url)
    return mock(url, headers, timeout)


scope._request = mixed_mock
r = audit("mixed-stop", "--mode", "standard", "--allow-network", "--url", base, "--probe-bots")
assert requests[-1][1] == AI_CRAWLERS["GPTBot"]["ua"]
prior = list(requests)
save("mixed-stop/work/agent_picks.json", {"articles": [base + "another"]})
cli("fetch-sampled", out / "mixed-stop/work", reject=True)
assert requests == prior
assert r["readable"] and r["dimensions"]["platform"] is None and check(r, "access")
assert all(r["dimensions"][k] == v for k, v in standard["dimensions"].items() if k != "platform")
assert not attempts
# Replay the same inputs through the packaged fallback with no template directory.
import render.html as renderer
renderer.TEMPLATES = out / "absent-templates"
assert audit("inline-standard", "--work", work) == standard
assert audit("inline-challenge", "--responses", denied_file, "--url", base) == load(out / "challenge-standard/audit.json")
assert not attempts
# Keep the original replay and exercise scope boundaries with the inline templates too.
scope._request = mock
for suffix in (" to continue.", " to proceed.", " before continuing."):
    prompt = document("<p>Verify you are human" + suffix + "</p>", js)
    prompt = prompt.replace("Reading lamps", "Just a moment")
    fixtures[base] = (200, prompt, {})
    requests.clear()
    r = audit("gate-" + str(len(runs)), "--allow-network", "--url", base, "--probe-bots")
    assert len(requests) == 1 and not r["readable"] and r["score"] is None
    assert [row["key"] for row in r["checks"]] == ["access"]
for tag in ("div", "p"):
    article_text = "Place the reading lamp to your left to avoid glare."
    markup = f"<html><head><title>Just a moment with lamps</title>{js}</head>" \
             f"<body><{tag}>{article_text}</{tag}>{widget}</body></html>"
    assert audit("marker-" + tag, "--html", save(tag + ".html", markup))["readable"]

for i, where in enumerate(("/.well-known/sgcaptcha", "/.well-known/sgcaptcha/", "/.well-known/sgcaptcha/start",
                           "/cdn-cgi/challenge-platform", "/account/login", "/%73ign-in/", "/wp-login.php")):
    requests.clear()
    fixtures[base] = (302, "", {"Location": where})
    r = audit("restricted-" + str(i), "--allow-network", "--url", base)
    assert not r["readable"] and len(requests) == 1
    requests.clear()
    r = audit("direct-" + str(i), "--allow-network", "--mode", "page", "--url", base + where[1:])
    assert not r["readable"] and not requests
fixtures[base] = (200, home, {})
requests.clear()
r = audit("only-home", "--allow-network", "--url", base, "--request", "仅查看官网首页")
assert r["mode"] == "page" and len(requests) == 1
requests.clear()
for i, request in enumerate(("不要联网检查官网", "看看这个", "不要检查整站", "只做标准官网诊断，同时深度检查")):
    audit("ambiguous-" + str(i), "--allow-network", "--url", base, "--request", request, reject=True)
assert not requests
assert audit("negative", "--request", "无需深查，只做标准官网诊断", "--work", work)["mode"] == "standard"
fixtures[base + "privacy"] = (302, "", {"Location": "/account/login"})
r = audit("auth-trust", "--allow-network", "--url", base, "--mode", "deep", "--check-trust")
assert check(r, "privacy")["state"] == "待核" and all("login" not in url for url, _ in requests)

for i, (code, retry) in enumerate(((429, "60"), (503, "Fri, 25 Dec 2026 23:59:59 GMT"))):
    fixtures[base + "privacy"] = (code, "", {"Retry-After": retry})
    requests.clear()
    name = "retry-" + str(i)
    result = audit(name, "--allow-network", "--url", base, "--mode", "deep", "--check-trust")
    assert requests[-1][0] == base + "privacy"
    requests.clear()
    path = out / name / "work"
    ledger = load(path / "access.json")
    assert ledger["stopped"] and ledger["observations"] == result["observations"]
    assert ledger["observations"][-1]["headers"]["retry-after"] == retry
    again = audit(name + "-again", "--mode", "deep", "--work", path)
    assert again["observations"] == result["observations"] and check(again, "privacy") == check(result, "privacy")
    save(name + "/work/agent_picks.json", {"articles": [base + "guides/other"]})
    cli("fetch-sampled", path, reject=True)
    assert not requests
for status in (403, 429, 200):
    requests.clear()
    fixtures[article] = (status, challenge if status == 200 else "", {})
    name = "early-" + str(status)
    r = audit(name, "--url", base, "--allow-network", "--probe-bots")
    assert len(requests) == 2 and not load(out / name / "work/bots.json").get("probes")
    html = (out / name / "report.html").read_text()
    assert "全部可达" not in html and "全站未发布 FAQ" not in html
    assert r["dimensions"]["platform"] is None and check(r, "access")

legacy_bots = load(work / "bots.json")
for i, probe in enumerate((dict(bot="ExampleBot", status=200, text="", blocked=True, similarity=0.0),
                           dict(bot="ExampleBot", status=200, bytes=0, blocked=False, similarity=1.0),
                           dict(bot="ExampleBot", status=200, state="unknown", similarity=1.0),
                           dict(bot="ExampleBot", status=200, similarity=0.0, blocked=True))):
    name = "old-probes-" + str(i)
    (out / name).mkdir()
    for part in ("fetch", "technical"):
        save(name + "/" + part + ".json", load(partial / (part + ".json")))
    save(name + "/bots.json", dict(legacy_bots, overall_score=0, probes=[legacy_bots["probes"][0], probe]))
    save(name + "/scores.json", {"dimensions": {"platform": {"score": 0}}})
    r = audit(name + "-audit", "--work", out / name)
    assert r["score"] == 80 and r["dimensions"]["platform"] is None
    assert "全部可达" not in (out / (name + "-audit") / "report.html").read_text()
for i, url in enumerate((base + "?locale=do-not-export", base + "fr")):
    src = save("variant-" + str(i) + ".json", [response(base, 200, home), response(url, 403)])
    r = audit("variant-" + str(i), "--url", base, "--responses", src)
    assert r["readable"] and check(r, "reading") and check(r, "access") and "do-not-export" not in str(r)
src = save("reverse.json", [response(base, 403), response(article, 200, document())])
r = audit("reverse", "--url", base, "--responses", src)
assert not r["readable"] and r["score"] is None and check(r, "reading", article)
# Distinct readable variants keep separate identities even if their display paths coincide.
query = base + "?view=do-not-export"
qmeta = f'<link rel="canonical" href="{query}">' + schema.replace(article, query)
src = save("variants.json", [response(base, 200, home), response(query, 200, document(extra=qmeta))])
r = audit("variants", "--url", base, "--mode", "deep", "--responses", src)
assert r["readable_pages"] == 2 and "do-not-export" not in str(r)
assert len({row["sample"] for row in r["checks"] if row["key"] == "reading"}) == 2
fixtures[query] = (200, document(extra=qmeta), {})
query_cache = out / "query-cache"
r = audit("query-work", "--allow-network", "--url", query, "--cache-dir", query_cache)
assert r["readable"] and "do-not-export" not in str(r)
for directory in (out / "query-work", query_cache):
    assert all("do-not-export" not in path.read_text() for path in directory.rglob("*.json"))
assert not attempts
# Standalone legacy fetch evidence overrides a stale score, including in the old renderer.
gate_work = out / "legacy-gate"
gate_work.mkdir()
save("legacy-gate/fetch.json", dict(url=base, status_code=200, text_content="Hold on",
                                    headers={"sg-captcha": "challenge"}))
save("legacy-gate/technical.json", {"https": True, "security_score": 80, "security_matrix": []})
r = audit("legacy-gate-audit", "--work", gate_work)
cli("render", gate_work, "--domain", "example.test", "--url", base,
    "--format", "json", "--output", out / "legacy-gate.json")
assert load(out / "legacy-gate.json")["geo_score"] is None and r["score"] is None
assert [c["key"] for c in r["checks"]] == ["access"]

fixtures[base] = (200, document(), {})
for i, text in enumerate(("仅核对官网当前页", "只分析官网这个商品详情页")):
    requests.clear()
    assert audit("narrow-" + str(i), "--url", base, "--allow-network", "--request", text)["mode"] == "page"
    assert len(requests) == 1
requests.clear()
audit("deny-probes", "--url", base, "--allow-network", "--probe-bots",
      "--request", "检查官网，不要使用模拟 UA", reject=True)
assert not requests
assert audit("deny-depth", "--url", base, "--allow-network",
             "--request", "诊断官网，不要开启任何深度模式")["mode"] == "standard"

for mode in ("page", "standard", "deep"):
    requests.clear()
    wall = document("<p>Checking your browser.</p><p>This can take several seconds.</p>", js)
    fixtures[base] = (200, wall.replace("Reading lamps", "Just a moment"), {})
    r = audit("wall-" + mode, "--url", base, "--mode", mode, "--allow-network")
    assert len(requests) == 1 and not r["readable"] and r["score"] is None
requests.clear()
fixtures[base] = (200, document('<a href="/privacy">Privacy</a><a href="/terms">Terms</a>'), {})
fixtures[base + "privacy"] = (200, '<html><head><title>Sign in</title></head><body>'
                             '<h1>Sign in to your account</h1><form><input type="password"></form></body></html>', {})
r = audit("login-form", "--mode", "deep", "--url", base, "--allow-network", "--check-trust")
assert check(r, "privacy")["state"] == "待核" and requests[-1][0] == base + "privacy"

for i, ref in enumerate(("?q=do-not-export", "guide.html?q=do-not-export")):
    name = f"relative-{i}"
    fixtures[base] = (200, document("Which lamp? Use a desk lamp.", f'<link rel="canonical" href="{ref}">'), {})
    r = audit(name, "--url", base, "--allow-network", "--cache-dir", out / name / "cache")
    assert "Which lamp?" in str(r)
    assert all("do-not-export" not in p.read_text() for p in (out / name).rglob("*.json"))

fixtures[base] = (200, document(), {})
first, second = sub + "?section=one", sub + "?section=two"
fixtures[first], fixtures[second] = (200, document(), {}), (404, "", {})
r = audit("two-links", "--url", base, "--mode", "deep", "--allow-network",
          "--subdomain", first, "--subdomain", second)
requests.clear()
for i, (links, expected) in enumerate([([second, first], [404, 200]), ([second], [404]), ([], [200, 404])]):
    r = audit(f"link-replay-{i}", "--work", out / "two-links/work", "--mode", "deep",
              *(arg for link in links for arg in ("--subdomain", link)))
    assert [c["value"]["状态"] for c in r["checks"] if c["key"] == "subdomain"] == expected
    assert not requests and "?section=" not in str(r)

for i, probes in enumerate((legacy_bots["probes"][:1], legacy_bots["probes"][:-1],
                            legacy_bots["probes"][:-1] + legacy_bots["probes"][:1])):
    name = f"partial-batch-{i}"
    (out / name).mkdir()
    for part in work.glob("*.json"):
        if part.name not in ("access.json", "bots.json"):
            save(name + "/" + part.name, load(part))
    save(name + "/bots.json", dict(legacy_bots, probes=probes))
    r = audit(name + "-audit", "--work", out / name)
    assert r["dimensions"]["platform"] is None and r["score"] == 34
assert not attempts
# The same visible text must have the same result, regardless of its container.
for tag in ("main", "section", "article", "div"):
    for i, (heading, copy, form, readable) in enumerate((
        ("Just a moment", "Verify you are human. Select all squares showing bridges.", widget, False),
        ("Sign in", "Enter your account details to proceed.", '<form><input type="password"></form>', False),
        ("Just a moment", "Place the lamp behind your shoulder to reduce glare.", widget, True),
    )):
        fixtures[base] = (200, f"<html><head><title>{heading}</title>{js}</head>"
                          f"<body><{tag}><p>{copy}</p>{form}</{tag}></body></html>", {})
        requests.clear()
        r = audit(f"container-{tag}-{i}", "--url", base, "--allow-network", "--probe-bots")
        assert r["readable"] == readable
        if not readable:
            assert r["score"] is None and len(requests) == 1 and [c["key"] for c in r["checks"]] == ["access"]

fixtures.clear()
fixtures[base] = (200, document("<p>" + "Set your lamp beside the book. " * 80 + "</p>"), {})
for i, request in enumerate(("官网诊断，限当前这个页面", "请检查官网这个产品详情页", "检查范围限定为该页面")):
    requests.clear()
    r = audit(f"target-{i}", "--request", request, "--allow-network", "--url", base)
    assert r["mode"] == "page" and len(requests) == 1
requests.clear()
audit("unknown-limit", "--request", "官网诊断，限部分栏目", "--url", base, "--allow-network", reject=True)
assert not requests

save("legacy-gate/fetch.json", dict(load(gate_work / "fetch.json"), url=base + "?locale=en"))
save("legacy-gate/access.json", {"observations": [
    dict(url=base, state="challenge", label="明确挑战", ua="Browser", simulated=False,
         status=200, headers={"sg-captcha": "challenge"}, features=[])]})
r = audit("legacy-query", "--work", gate_work)
assert r["score"] is None and [c["key"] for c in r["checks"]] == ["access"]

fixtures[base + "robots.txt"] = (200, "User-agent: *\nDisallow: /\n", {})
r = audit("robots-cap", "--url", base, "--allow-network", "--probe-bots")
batch = out / "robots-cap/work"
assert r["dimensions"]["platform"] == 60 and load(batch / "bots.json")["robots_cap_applied"]
assert "封顶" in (out / "robots-cap/report.html").read_text()
requests.clear()
assert audit("robots-replay", "--work", batch)["score"] == r["score"]
(out / "unverified").mkdir()
for part in batch.glob("*.json"):
    if part.name != "robots.json":
        save("unverified/" + part.name, load(part))
assert audit("unverified-cap", "--work", out / "unverified")["dimensions"]["platform"] is None
assert not requests

media = '<meta property="og:video" content="clip.mp4?q=do-not-export">' + (
    '<script type="application/ld+json">' + json.dumps(
        {"@type": "Product", "image": [{"contentUrl": "lamp.jpg?q=do-not-export"}]}) + "</script>")
fixtures[base] = (200, document("Why use a lamp? To see your book.", media), {})
r = audit("media", "--allow-network", "--url", base, "--cache-dir", out / "media/cache")
assert "Why use a lamp?" in str(r)
assert all("do-not-export" not in p.read_text() for p in (out / "media").rglob("*.json"))
assert not attempts
# Keep the grant and response identical while varying layout, language and punctuation.
fixtures.clear()
for i, body in enumerate((
    "<section><p>Verify you are human.</p><p>The destination opens in another window.</p></section>",
    "<div><p>当前页面即将更新</p><p>请完成安全验证</p></div>",
    "<main><h1>Checking your browser</h1><p>A new message will appear here.</p></main>",
    "<article>Verify <em>you are human</em><br>More information follows on the next screen</article>",
)):
    fixtures[base] = (200, f"<html><head><title>Just a moment</title>{js}</head><body>{body}</body></html>", {})
    for mode in ("page", "standard", "deep"):
        requests.clear()
        grants = [] if mode == "page" else ["--probe-bots"]
        r = audit(f"notice-{i}-{mode}", "--url", base, "--mode", mode, "--allow-network", *grants)
        assert [url for url, _ in requests] == [base] and r["stopped"] and not r["readable"]
        assert r["score"] is None and [row["key"] for row in r["checks"]] == ["access"]

for tag in ("aside", "form"):
    for i, copy in enumerate(("Aim the lamp", "Aim the lamp.", "调节阅读灯角度", "调节阅读灯角度。")):
        body = f"<article><p>{copy}</p></article><{tag}>Verify you are human</{tag}>"
        fixtures[base] = (200, f"<html><head><title>Just a moment</title>{js}</head><body>{body}</body></html>", {})
        requests.clear()
        r = audit(f"copy-{tag}-{i}", "--url", base, "--mode", "page", "--allow-network")
        assert len(requests) == 1 and r["readable"] and check(r, "reading")

fixtures[base] = (200, document("A guide to reading lights."), {})
for i, text in enumerate(("请核对官网给定的这条链接", "官网诊断，单链接", "检查指定的官网网址",
                          "这一条 URL，请检查官网", "请诊断该篇文章", "官网检查，这张网页")):
    requests.clear()
    r = audit(f"link-{i}", "--url", base, "--allow-network", "--request", text)
    assert r["mode"] == "page" and [url for url, _ in requests] == [base]
requests.clear()
for i, (text, flags) in enumerate((("官网", []), ("官网诊断，某些栏目", []), ("官网检查指定的这些链接", []),
                                   ("深度检查官网部分目录", []), ("官网诊断，单链接", ["--probe-bots"]),
                                   ("指定官网网址", ["--mode", "standard"]))):
    audit(f"unresolved-{i}", "--url", base, "--allow-network", "--request", text, *flags, reject=True)
assert not requests and not attempts

# A URL narrows a grant. It cannot override a hold elsewhere in the request.
for i, text in enumerate(("仅供参考，检查给定链接", "检查这个页面，等我确认后再访问",
                          "诊断官网，暂停采集", "检查该网址，范围待定")):
    requests.clear()
    audit(f"pending-{i}", "--url", base, "--allow-network", "--request", text, reject=True)
    assert not requests

# Only a complete permission clause can qualify a page request. A later or
# earlier hold, a missing network flag or a probe option must still stop it.
for i, text in enumerate(("检查指定网址，允许现在联网", "现在允许访问，请检查此页面")):
    requests.clear()
    result = audit(f"authorized-page-{i}", "--request", text, "--url", base, "--allow-network")
    assert result["mode"] == "page" and [url for url, _ in requests] == [base]
requests.clear()
for i, (text, flags) in enumerate((
    ("检查指定网址，允许现在联网，暂缓采集", ["--allow-network"]),
    ("等确认后再访问，现在允许联网，检查此页面", ["--allow-network"]),
    ("检查指定网址，不允许现在联网", ["--allow-network"]),
    ("检查指定网址，现在", ["--allow-network"]),
    ("允许现在联网，检查指定网址", []),
    ("检查指定网址，允许现在联网", ["--allow-network", "--probe-bots"]),
)):
    audit(f"withheld-page-{i}", "--request", text, "--url", base, *flags, reject=True)
    assert not requests and not attempts

for i, (title, control) in enumerate((
    ("Just a moment", "<aside>Verify you are human</aside>"),
    ("Sign in", '<form><input type="password"></form>'),
)):
    for j, copy in enumerate(("Your browser needs cookies enabled.", "Adjust the shade")):
        for k, blocks in enumerate(((control, copy), (copy, control))):
            body = "".join(f"<section>{block}</section>" for block in blocks)
            fixtures[base] = (200, f"<html><head><title>{title}</title>{js}</head>"
                              f"<body><main>{body}</main></body></html>", {})
            requests.clear()
            result = audit(f"order-{i}-{j}-{k}", "--url", base, "--allow-network", "--probe-bots")
            if j:
                assert result["readable"] and check(result, "intent")["value"]["可见正文节选"] == copy
            else:
                assert len(requests) == 1 and result["stopped"] and result["score"] is None

fixtures[base] = (200, document("A guide to reading lights."), {})
for i, rules in enumerate(("User-agent: *\nDisallow: /  # whole site",
                           "User-Agent: gptbot\nUser-agent: Example\nDisallow: /",
                           "User-agent: *\nDisallow: # empty",
                           "User-agent: *\nDisallow: /\nAllow: /Guide/")):
    fixtures[base + "robots.txt"] = (200, rules, {})
    name = f"declaration-{i}"
    result = audit(name, "--url", base, "--allow-network", "--probe-bots")
    assert result["dimensions"]["platform"] == (60 if i < 2 else 100)
    folder = out / name / "work"
    requests.clear()
    assert audit(name + "-replay", "--work", folder)["dimensions"] == result["dimensions"]
    ledger = load(folder / "access.json")
    if i % 2:
        next(x for x in ledger["observations"] if x["simulated"])["url"] = article
    else:
        next(x for x in ledger["observations"] if x["url"] == base + "robots.txt").update(
            status=404, state="error", bytes=0)
    save(name + "/work/access.json", ledger)
    assert audit(name + "-conflict", "--work", folder)["dimensions"]["platform"] is None
    assert not requests and not attempts

# Keep verification evidence even when the document title looks ordinary.
for control in ("form", "aside"):
    for i, (copy, excerpt) in enumerate((
        ("Your browser requires cookies to proceed.", None),
        ("Switch cookies on to proceed. This can take a minute.", None),
        ("This may take several seconds.", None),
        ("Wait two minutes before mixing.", "Wait two minutes before mixing."),
        ("It can take a minute. Turn the lamp off.", "Turn the lamp off."),
        ("Open the new window to air the room.", "Open the new window to air the room."),
        ("Allow cookies to continue. Chill the cookies overnight.", "Chill the cookies overnight."),
    )):
        html = (f"<html><head><title>Instructions</title></head><body><main><p>{copy}</p>"
                f"<{control}>Verify you are human</{control}></main></body></html>")
        fixtures[base] = (200, html, {})
        requests.clear()
        result = audit(f"widget-note-{control}-{i}", "--url", base, "--allow-network", "--probe-bots")
        if excerpt:
            assert result["readable"] and check(result, "intent")["value"]["可见正文节选"] == excerpt
        else:
            assert len(requests) == 1 and result["stopped"] and result["score"] is None
            assert result["observations"][0]["features"] and len(result["checks"]) == 1

# The baseline counts decoded characters. Wire bytes and visible characters
# are distinct measurements and cannot be substituted for that length.
fixtures[base] = (200, document("柔和的灯光。" * 40), {})
fixtures[base + "robots.txt"] = (200, "User-agent: *\nDisallow: / # 站点策略\n", {})
result = audit("decoded", "--url", base, "--allow-network", "--probe-bots")
folder = out / "decoded/work"
assert result["dimensions"]["platform"] == 60
requests.clear()
assert audit("decoded-replay", "--work", folder)["score"] == result["score"]
for name in ("bots", "access"):
    original = load(folder / (name + ".json"))
    changed = load(folder / (name + ".json"))
    if name == "bots":
        changed["baseline"]["length"] -= 1
    else:
        policy = next(o for o in changed["observations"] if o["url"] == base + "robots.txt")
        policy["bytes"] -= 2
    save("decoded/work/" + name + ".json", changed)
    assert audit("inconsistent-" + name, "--work", folder)["dimensions"]["platform"] is None
    save("decoded/work/" + name + ".json", original)
assert not requests and not attempts
# The policy and baseline still carry measurements without a separate ledger.
ledger = folder / "access.json"
ledger.rename(folder / "omitted.json")
assert audit("local-evidence", "--work", folder)["dimensions"]["platform"] == 60
for name in ("bots", "robots"):
    path = folder / (name + ".json")
    original = load(path)
    changed = load(path)
    if name == "bots":
        changed["baseline"]["length"] += 1
    else:
        changed["content"] = changed["content"].rstrip()
    save(path, changed)
    report = audit("local-conflict-" + name, "--work", folder)
    assert report["dimensions"]["platform"] is None
    assert report["legacy_blockers"] == result["legacy_blockers"] - int(name == "robots")
    save(path, original)
(folder / "omitted.json").rename(ledger)
assert not requests and not attempts
# Equivalent inline markup must not introduce a word, a space before a
# punctuation mark, or a new independent paragraph after a control.
for i, (plain, marked, expected) in enumerate((
    ("This may take a few seconds.", "This may take <strong>a few seconds</strong>.", None),
    ("Please turn cookies on to continue.", "Please turn co<em>oki</em>es on to continue.", None),
    ("Bake the cookies for ten minutes.", "Ba<b>ke</b> the <em>cookies </em>for ten <span>minutes.</span>",
     "Bake the cookies for ten minutes."),
    ("Tilt the lamp .", "Ti<span hidden>skip</span>lt <b>the</b> <i>lamp</i> .", "Tilt the lamp ."),
    ("调节台灯的角度。", "调节<strong>台<em>灯</em></strong>的角度。", "调节台灯的角度。"),
    ("Tilt the lamp<br>Move it.", "Tilt the <b>lamp</b><br>Move <span>it</span>.", "Tilt the lamp\nMove it."),
)):
    for v, copy in enumerate((plain, marked)):
        prompt = "Ver<span>ify</span> you are human" if v else "Verify you are human"
        body = f"<form>{prompt}</form><p>{copy}</p>"
        fixtures[base] = (200, f"<html><head><title>Guide</title></head><body>{body}</body></html>", {})
        requests.clear()
        result = audit(f"inline-{i}-{v}", "--url", base, "--allow-network", "--probe-bots")
        obs = result["observations"][0]
        assert obs["visible_chars"] == len("Verify you are human " + plain.replace("<br>", " "))
        if expected:
            assert result["readable"] and check(result, "intent")["value"]["可见正文节选"] == expected
        else:
            assert result["stopped"] and len(requests) == 1 and result["score"] is None
            assert [c["key"] for c in result["checks"]] == ["access"]
        signature = (obs["state"], result["score"], result["legacy_blockers"], requests.copy())
        if not v:
            reference = signature
        else:
            assert signature == reference
assert not attempts

# ARIA alone does not alter what a sighted reader sees. Test both a gate
# and an independent passage, including the separate citation preview.
passage = ("Turn the lamp toward the book and place it behind your left shoulder "
           "to keep the light on the page while reading at night.")
for mark, note, body in (
    ("plain", "a few seconds", f"<p>{passage}</p>"),
    ("aria", '<span aria-hidden="true">a few seconds</span>', f'<p aria-hidden="true">{passage}</p>'),
    ("hidden", 'a few <span aria-hidden="false" hidden>extra</span>seconds',
     f'<p>{passage}<span style="display:none">extra</span></p>'),
):
    for category, content in (("notice", f"<p>This may take {note}.</p>"), ("passage", body)):
        fixtures[base] = (200, "<html><head><title>Guide</title></head><body><main>"
                          + content + "<form>Verify you are human</form></main></body></html>", {})
        requests.clear()
        name = f"visibility-{mark}-{category}"
        result = audit(name, "--url", base, "--allow-network", "--mode", "deep", "--probe-bots")
        expected = passage if category == "passage" else "This may take a few seconds."
        assert result["observations"][0]["visible_chars"] == len(expected + " Verify you are human")
        if category == "notice":
            assert len(requests) == 1 and result["stopped"] and result["score"] is None
            assert [c["key"] for c in result["checks"]] == ["access"]
        else:
            assert result["readable"] and check(result, "intent")["value"]["可见正文节选"] == passage
            assert load(out / name / "work/citability.json")["all_blocks"][0]["preview"] == passage
assert not attempts

# Only effective inline declarations hide text. The same visible gate must
# stop before any site checks, regardless of comments or custom properties.
for i, style in enumerate(("--display:none", "/*display:none*/", '--hint:";display:none;"',
                           "display:none;display:inline", "display:no/**/ne")):
    copy = f"""This may take <span style='{style}'>a few seconds</span>."""
    hidden = f'<section style="DISPLAY: /*unavailable*/ none"><p>{passage}</p></section>'
    fixtures[base] = (200, "<html><head><title>Guide</title></head><body><main>"
                      f"<p>{copy}</p>{hidden}<form>Verify you are human</form></main></body></html>", {})
    requests.clear()
    result = audit(f"inline-style-{i}", "--url", base, "--allow-network", "--probe-bots")
    assert result["observations"][0]["visible_chars"] == len("This may take a few seconds. Verify you are human")
    assert len(requests) == 1 and result["stopped"] and result["score"] is None
    assert [c["key"] for c in result["checks"]] == ["access"]

# A removed visible control separates words, but a hidden subtree does not.
for tag in ("aside", "form"):
    for i, space in enumerate(("", " ")):
        gap = f"<{tag}>Verify you are human</{tag}>" + space
        body = passage.replace("behind your", "be<em>hind</em>" + gap + "your")
        body = body.replace("lamp", f'la<{tag} style="display:/**/none">skip</{tag}>mp')
        name = f"control-{tag}-{i}"
        fixtures[base] = (200, f"<html><head><title>Guide</title></head><body><main>{body}</main></body></html>", {})
        requests.clear()
        result = audit(name, "--url", base, "--allow-network")
        blocks = load(out / name / "work/citability.json")["all_blocks"]
        assert [(b["content"], b["word_count"]) for b in blocks] == [(passage, 24)]
        assert check(result, "intent")["value"]["可见正文节选"].replace("\n", " ") == passage
assert not attempts

# An invisible control is never copy. A verification form corroborates a
# visible setup note only when there is no independent passage.
for i, (tag, text, expected) in enumerate((
    ("form", "This may take a few seconds.", None),
    ("form", "Please enable cookies to continue.", None),
    ("form", "Wait ten seconds before stirring the batter.", "Wait ten seconds before stirring the batter."),
    ("form", "This may take a few seconds. Tilt the lamp.", "Tilt the lamp."),
    ("p", "This may take a few seconds.", "This may take a few seconds."),
)):
    control = f'<{tag} style="opacity:0!important">Ver<b>ify</b> you are human</{tag}>'
    fixtures[base] = (200, "<html><head><title>Guide</title></head><body><main>"
                      f"{control}<p>{text}</p></main></body></html>", {})
    requests.clear()
    result = audit(f"transparent-{i}", "--url", base, "--allow-network", "--probe-bots")
    assert result["observations"][0]["visible_chars"] == len(text)
    if expected:
        assert result["readable"] and check(result, "intent")["value"]["可见正文节选"] == expected
    else:
        assert result["stopped"] and result["score"] is None and len(requests) == 1
        assert [entry["key"] for entry in result["checks"]] == ["access"]
assert not attempts

fixtures.clear()

# Transparency hides ink while a block still separates the text on either side.
# A form label can also be transparent inside an otherwise visible form.
label = "Ver<b>ify</b> you are human"
for kind, control in (
    ("ancestor", f'<div style="opacity:0"><form>{label}</form></div>'),
    ("form", f'<form style="opacity:0">{label}</form>'),
    ("child", f'<form><span style="opacity:0">{label}</span></form>'),
    ("nested", f'<form><em><b style="opacity:0">{label}</b></em></form>'),
):
    for i, gap in enumerate((control, control + " ")):
        for category, left, right in (
            ("gate", "This may take a few seconds.", "It may take a few seconds."),
            ("steps", "Place the reading lamp just behind your left shoulder.",
             "Turn the shade toward the book to avoid glare while reading."),
        ):
            name = f"layout-{kind}-{i}-{category}"
            body = left.replace("lamp", 'la<span style="opacity:0">skip</span>mp') + gap + right
            fixtures[base] = (200, f"<html><head><title>Guide</title></head><body><main>{body}</main></body></html>", {})
            requests.clear()
            result = audit(name, "--url", base, "--allow-network", "--mode", "deep", "--probe-bots")
            text = left + " " + right
            assert result["observations"][0]["visible_chars"] == len(text)
            if category == "gate":
                assert result["stopped"] and result["score"] is None and len(requests) == 1
                assert [entry["key"] for entry in result["checks"]] == ["access"]
            else:
                assert result["readable"] and result["score"] == 36
                assert check(result, "intent")["value"]["可见正文节选"].replace("\n", " ") == text
                blocks = load(out / name / "work/citability.json")["all_blocks"]
                assert [(b["content"], b["word_count"], b["total_score"]) for b in blocks] == [(text, 20, 27)]
assert not attempts

# The site banner and action list must show the same evidence, including
# inferred items that are not immediate repairs. Exercise the embedded template.
from bs4 import BeautifulSoup

schema_tag = '<script type="application/ld+json">{"@type":"Organization","name":"Example"}</script>'
for name, copies, markup, confirmed, pending in (
    ("mixed", 1, "", 1, 1), ("confirmed", 5, "", 1, 0),
    ("review", 1, schema_tag, 0, 1), ("clear", 5, schema_tag, 0, 0),
):
    fixtures[base] = (200, document("<p>" + passage * copies + "</p>", markup), {})
    requests.clear()
    dest = "blockers-" + name
    result = audit(dest, "--url", base, "--allow-network")
    work = out / dest / "work"
    requests.clear()
    cli("render", work, "--url", base, "--domain", "example.test", "--format", "json",
        "--output", out / dest / "source.json")
    raw = load(out / dest / "source.json")
    assert not requests and result["score"] == raw["geo_score"]
    rows = raw["p0_blockers"]
    assert sum(b["confidence"] == "deterministic" for b in rows) == confirmed
    assert sum(b["confidence"] == "inferred" for b in rows) == pending
    dom = BeautifulSoup((out / dest / "report.html").read_text(encoding="utf-8"), "lxml")
    tier = dom.select_one("#p0-tier")
    assert tier and len(tier.select("[data-blocker]")) == len(rows)
    assert bool(dom.select_one('#p0-gate a[href="#p0-tier"]')) == bool(rows)
    for source in rows:
        item = tier.find(attrs={"data-blocker": source["key"]})
        assert item["data-confidence"] == source["confidence"] and source["evidence"] in item.get_text()
        assert ("复核" if source["confidence"] == "inferred" else "修复") in item.get_text()
assert not attempts
# A form can contain an independent document. Moving the article through
# the closing form tag must not change access, excerpts or passage scores.
fixtures.clear()
wait = "<p>This may take a few seconds.</p>"
step1 = "Place the reading lamp just behind your left shoulder."
step2 = "Turn the shade toward the book to avoid glare while reading."
copy = f"<article><h2>Reading light</h2><p>{step1}</p><p>{step2}</p></article>"
verify = '<span style="opacity:0">Verify you are human</span>'
for name, body in (
    ("outside", f"{wait}<form>{verify}</form>{copy}"),
    ("inside", f"{wait}<form>{verify}<section>{copy}</section></form>"),
    ("ordinary", f"<form><label>Name</label>{copy}</form>"),
    ("control", f"<form>Verify you are human{copy}</form>"),
    ("hidden-block", f'{step1}<form style="visibility:hidden">{label}</form>{step2}'),
):
    fixtures[base] = (200, f"<html><head><title>Guide</title></head><body><main>{body}</main></body></html>", {})
    requests.clear()
    result = audit("document-" + name, "--url", base, "--allow-network", "--mode", "deep", "--probe-bots")
    assert result["score"] == 36 and len(requests) == 19
    expected = step1 + " " + step2
    assert " ".join(check(result, "intent")["value"]["可见正文节选"].split()) == expected
    blocks = load(out / ("document-" + name) / "work/citability.json")["all_blocks"]
    assert [(b["content"], b["word_count"], b["total_score"]) for b in blocks] == [(expected, 20, 27)]
for name, body in (
    ("hidden-copy", f"{wait}<form>{verify}<section hidden>{copy}</section></form>"),
    ("fields", f"<form>{verify}{wait}<label>Submit your request here</label><textarea>Name</textarea></form>"),
    ("hidden-block", f'{wait}<form style="visibility:hidden">{label}</form>It may take a few seconds.'),
):
    fixtures[base] = (200, f"<html><body><main>{body}</main></body></html>", {})
    requests.clear()
    result = audit("verify-" + name, "--url", base, "--allow-network", "--mode", "deep", "--probe-bots")
    assert len(requests) == 1 and result["score"] is None and result["stopped"]
    assert [row["key"] for row in result["checks"]] == ["access"]
assert not attempts

# Read flow notes before selecting independent paragraphs. Neither the
# wrapper of a note nor an unrelated field value should decide access.
lamp_text = step1 + " " + step2
delay = "This may take a few seconds."
for name, content, stop in (
    ("direct", verify + delay, True),
    ("wrapped", f"<div>{delay}</div>{verify}<label>Name</label>", True),
    ("split", verify + "<span>This may <b>ta<i>ke</i></b> a few seconds.</span>", True),
    ("setup", '<span style="visibility:hidden">Verify you are human</span>'
              '<div>Please enable co<em>okies</em> to continue.</div>', True),
    ("field-note", f"{verify}<textarea>{delay}</textarea>", False),
    ("button-note", f"{verify}<button>{delay}</button>", False),
    ("field-value", f"<textarea>Verify you are human</textarea><p>{delay}</p>", False),
    ("no-control", f"<span>{delay}</span>", False),
    ("article", f"{verify}<div>{delay}</div>{copy}", False),
    ("step", f"{verify}<p>Wait ten seconds before stirring the batter.</p>", False),
):
    fixtures[base] = (200, f"<html><head><title>Guide</title></head><body><main><form>{content}</form></main></body></html>", {})
    requests.clear()
    key = "form-note-" + name
    result = audit(key, "--url", base, "--allow-network", "--mode", "deep", "--probe-bots")
    if stop:
        assert len(requests) == 1 and result["stopped"] and result["score"] is None
        assert [row["key"] for row in result["checks"]] == ["access"] and not result["legacy_blockers"]
    else:
        assert result["readable"] and result["observations"][0]["state"] == "normal"
        if name in ("article", "step"):
            text = " ".join(check(result, "intent")["value"]["可见正文节选"].split())
            assert text == (lamp_text if name == "article" else "Wait ten seconds before stirring the batter.")
        if name == "article":
            blocks = load(out / key / "work/citability.json")["all_blocks"]
            assert [(b["content"], b["word_count"], b["total_score"]) for b in blocks] == [(lamp_text, 20, 27)]
            assert result["score"] == 36
assert not attempts

# A native hidden input has no box. It cannot interrupt a sentence or
# supply the missing verification signal, even before controls are removed.
hidden_input = '<input type="hidden" value="unused">'
split_note = f"This may {hidden_input}take a few seconds."
for name, content, stop in (
    ("delay", verify + split_note, True),
    ("reverse", split_note + verify.replace("opacity:0", "visibility:hidden"), True),
    ("word", verify + f'This may ta<input type="HiDdEn">{hidden_input}ke a few seconds.', True),
    ("signal", verify.replace("Verify", "Ver" + hidden_input + "ify") + delay, True),
    ("visible", verify + "This may <input>take a few seconds.", False),
    ("value", f'<input type="hidden" value="Verify you are human">{delay}', False),
    ("note-value", f'{verify}<input type="hidden" value="{delay}">', False),
    ("article", verify + split_note + copy.replace("behind", "be" + hidden_input + "hind"), False),
):
    fixtures[base] = (200, f"<html><head><title>Guide</title></head><body><main><form>{content}</form></main></body></html>", {})
    requests.clear()
    key = "input-" + name
    result = audit(key, "--url", base, "--allow-network", "--mode", "deep", "--probe-bots")
    if stop:
        assert len(requests) == 1 and result["stopped"] and result["score"] is None
        assert result["observations"][0]["visible_chars"] == len(delay)
        assert [row["key"] for row in result["checks"]] == ["access"] and not result["legacy_blockers"]
    elif name == "note-value":
        assert result["observations"][0]["state"] == "unknown" and not result["stopped"]
        assert result["observations"][0]["visible_chars"] == 0 and result["score"] is None
    else:
        assert result["readable"] and result["observations"][0]["state"] == "normal"
        if name == "article":
            assert " ".join(check(result, "intent")["value"]["可见正文节选"].split()) == lamp_text
            blocks = load(out / key / "work/citability.json")["all_blocks"]
            assert [(b["content"], b["word_count"], b["total_score"]) for b in blocks] == [(lamp_text, 20, 27)]
            assert result["score"] == 36
assert not attempts

# An existing blocker is evidence of that issue, not of complete coverage.
for name, evidence, assessed, keys in (
    ("partial", {"word_count": 6}, False, {"thin_content"}),
    ("no-count", {"structured_data": []}, False, {"homepage_zero_jsonld"}),
    ("known", {"word_count": 6, "structured_data": [{"@type": "Organization"}]}, True, {"thin_content"}),
    ("both", {"word_count": 6, "structured_data": []}, True, {"thin_content", "homepage_zero_jsonld"}),
):
    work = out / ("coverage-" + name)
    work.mkdir()
    save(work / "fetch.json", dict(url=base, status_code=200, text_content="A short sample of original text.", **evidence))
    save(work / "technical.json", dict(https=True, security_score=80, security_matrix=[]))
    requests.clear()
    result = audit("check-" + name, "--work", work)
    cli("render", work, "--url", base, "--domain", "example.test", "--format", "json", "--output", work / "result.json")
    raw = load(work / "result.json")
    assert not requests and result["score"] == raw["geo_score"] == 80
    assert raw["p0_assessed"] is assessed and {b["key"] for b in raw["p0_blockers"]} == keys
    note = raw["executive_summary"]["p0_blocking_note"]
    dom = BeautifulSoup((out / ("check-" + name) / "report.html").read_text(encoding="utf-8"), "lxml")
    assert note in dom.select_one("#p0-gate").text and ("待核" in note) != assessed
    assert all(b["evidence"] in dom.select_one("#p0-tier").text for b in raw["p0_blockers"])
    # The numeric score remains compatible without implying a site grade.
    assert result["site_score"] is None and raw["score_scope"] == "dimension"
    assert not raw["label"] and not raw["executive_summary"]["label_zh"]
    assert not raw["chart_visibility"]["gauge"] and not dom.select_one("#chart-gauge")
    assert "仅有技术基础" in dom.select_one("#geo-score").text and "可进行 GEO 优化" not in note
    assert "全缺" not in dom.select_one("#technical").text and "日期未测" in dom.select_one("#technical").text
assert not attempts

no_date = dict(date_published=None, date_modified=None, best_date=None, age_days=None, tier="unknown", source=None)
dated = dict(no_date, best_date="2026-01-01", age_days=7, tier="fresh", source="time_tag")
headers = load(out / "document-inside/work/technical.json")["security_matrix"]
enabled = [dict(h, present=True, value="example") for h in headers]
for name, matrix, freshness, count, date_state in (
    ("unknown", None, {}, 0, "unmeasured"),
    ("bad", [None, {"present": "false"}], {"tier": "unknown"}, 0, "unmeasured"),
    ("subset", [enabled[0], headers[1]], no_date, 2, "absent"),
    ("all-absent", headers, no_date, 6, "absent"),
    ("all-present", enabled, dated, 6, "dated"),
    ("mixed", enabled[:2] + headers[2:], dated, 6, "dated"),
):
    work = out / ("signals-" + name)
    work.mkdir()
    save(work / "fetch.json", dict(url=base, status_code=200, text_content="A short example.", freshness=freshness))
    save(work / "technical.json", dict(https=True, security_score=80, security_matrix=matrix))
    requests.clear()
    a = audit("evidence-" + name, "--work", work)
    for fmt in ("json", "html", "markdown"):
        cli("render", work, "--url", base, "--domain", "example.test", "--format", fmt, "--output", work / fmt)
    report = load(work / "json")
    assert not requests and report["geo_score"] == a["score"] == 80 and a["site_score"] is None
    assert report["technical"]["headers_measured"] == count and report["date_state"] == date_state
    assert ("内容无机器可读日期" in str(report["findings"])) == (date_state == "absent")
    for path in (work / "html", out / ("evidence-" + name) / "report.html"):
        dom = BeautifulSoup(path.read_text(encoding="utf-8"), "lxml")
        tech = dom.select_one("#technical")
        assert len(tech.select("tbody tr")) == count and ("全缺" in tech.text) == (name == "all-absent")
        assert ("未检测到机器可读日期" in tech.text) == (date_state == "absent")
    assert "GEO 总分" not in (work / "markdown").read_text(encoding="utf-8")
assert not attempts


# Compare the same local evidence through audit and the legacy render entry.
def replay_evidence(name, home, tech, **samples):
    work = out / ("inputs-" + name)
    work.mkdir()
    save(work / "fetch.json", dict(url=base, status_code=200, text_content="A short example.", **home))
    save(work / "technical.json", dict(https=True, security_score=80, **tech))
    save(work / "articles.json", samples)
    requests.clear()
    result = audit(name, "--work", work)
    for fmt in ("json", "html", "markdown"):
        cli("render", work, "--url", base, "--domain", "example.test", "--format", fmt, "--output", work / fmt)
    report = load(work / "json")
    html = (work / "html").read_text(encoding="utf-8")
    assert html == (out / name / "report.html").read_text(encoding="utf-8")
    assert report["audit"] == result and result["score"] == 80 and result["site_score"] is None
    assert not requests and not attempts
    return report, BeautifulSoup(html, "lxml").select_one("#technical").text, (work / "markdown").read_text(encoding="utf-8")


sample = dict(url=base + "products/lamp", status_code=200, text_content="An article.", freshness=dated)
for group in ("pages", "product_pages"):
    for observed in (True, False):
        home = {"freshness": no_date} if observed else {}
        r, html, md = replay_evidence(f"sample-{group}-{observed}", home, {}, **{group: [sample]})
        assert r["date_state"] == "dated" and r["date_evidence"]["homepage_state"] == ("absent" if observed else "unmeasured")
        assert not r["fetch"].get("freshness", {}).get("best_date")
        assert "内容无机器可读日期" not in str(r) + md
        assert all(sample["url"] in text and "time_tag" in text and dated["best_date"] in text for text in (html, md))
for key, fields in [("failed", {"status_code": 404}), ("challenge", {"challenge_detected": True})]:
    r, html, md = replay_evidence("exclude-" + key, {}, {}, pages=[dict(sample, **fields)])
    assert r["date_state"] == "unmeasured" and "time_tag" not in html + md

for name, first, measured in (
    ("conflict", dict(headers[0], value="max-age=31536000"), 5),
    ("invalid", dict(headers[0], value=False), 5),
    ("legacy", dict(header=headers[0]["header"], present=False), 6),
):
    r, html, md = replay_evidence("matrix-" + name, {}, {"security_matrix": [first] + headers[1:]})
    assert r["technical"]["headers_measured"] == measured and ("全缺" in html) == (measured == 6)
    assert ("HSTS 缺失" in md) == (measured == 6)
for name, pair, expected in (
    ("native", (True, False), ("已发布", "缺失")),
    ("strings", ("false", "unknown"), ("未测量", "未测量")),
    ("numbers", (1, 0), ("未测量", "未测量")),
):
    llms = dict(zip(("llms_txt", "llms_full_txt"), pair))
    r, html, md = replay_evidence("resources-" + name, {}, {"llms": llms})
    for key, path, label in zip(llms, ("/llms.txt", "/llms-full.txt"), expected):
        assert r["technical"]["llms"][key] is (llms[key] if name == "native" else None)
        assert all(path + " " + label in text for text in (html, md))

# Replay the same dated page with one changed source of access evidence.
for name, change, readable in (
    ("header", {"headers": {"sg-captcha": "challenge"}}, False),
    ("stored", {"access": {"state": "normal", "headers": {"cf-mitigated": "challenge"}}}, False),
    ("copy", {"text_content": "Verify you are human. This may take a few seconds."}, False),
    ("html", {"html": "<main>Verify you are human</main>"}, False),
    ("empty", {"text_content": "  ", "full_document": True}, False),
    ("older", {"status_code": 203}, True),
):
    r, html, md = replay_evidence("readable-" + name, {}, {}, product_pages=[dict(sample, **change)])
    assert r["audit"]["readable_pages"] == 1 + readable
    assert len(r["date_evidence"]["samples"]) == int(readable)
    assert all(("time_tag" in t) == readable for t in (html, md))

undated = dict(sample, freshness=no_date)
for name, other, distinct in (
    ("repeat", undated, False),
    ("entry", dict(undated, url=base), False),
    ("query", dict(undated, url=sample["url"] + "?option=blue"), True),
    ("another", dict(undated, url=article), True),
):
    r, html, md = replay_evidence("unique-" + name, {"freshness": no_date}, {},
                                  pages=[undated], product_pages=[other])
    assert r["audit"]["readable_pages"] == 2 + distinct
    assert len(r["date_evidence"]["samples"]) == 1 + distinct
    assert any(b["key"] == "no_machine_readable_date" for b in r["p0_blockers"]) == distinct
    assert "option=blue" not in str(r) + html + md

uncertain = dict(sample, freshness=dict(dated, age_days=-55))
r, html, md = replay_evidence("age-conflict", {}, {}, pages=[uncertain])
assert r["date_evidence"]["selected"]["age_days"] is None
assert all("待核" in t and "time_tag" in t and dated["best_date"] in t and "-55" not in t for t in (html, md))
r, html, md = replay_evidence("age-reliable", {}, {}, pages=[uncertain], product_pages=[dict(sample, url=article)])
assert r["date_evidence"]["selected"]["sampled_from"] == article

# A successful HTTP status can carry a complete refusal. Exercise transport,
# persistence, replay and the old renderer, including explicit probe permission.
for state, body in (
    ("denied", "<h1>Access DENIED!</h1>You do not have permission to access this page."),
    ("limited", "429 Too Many <b>Requests</b>. Rate limit exceeded. Please try again later."),
):
    fixtures[base] = (200, "<html><body>" + body + "</body></html>", {})
    for mode in ("page", "standard", "deep"):
        requests.clear()
        name = "notice-" + state + "-" + mode
        flags = ["--probe-bots"] if mode == "deep" else []
        result = audit(name, "--mode", mode, "--url", base, "--allow-network", *flags)
        assert len(requests) == 1 and result["stopped"] and not result["readable"]
        obs = result["observations"][0]
        assert obs["state"] == state and obs["status"] == 200 and obs["features"] and not obs["simulated"]
        assert [row["key"] for row in result["checks"]] == ["access"] and result["score"] is None
        if mode != "page":
            requests.clear()
            folder = out / name / "work"
            replay = audit(name + "-replay", "--mode", mode, "--work", folder)
            assert replay == result
            cli("render", folder, "--url", base, "--domain", "example.test", "--format", "json",
                "--output", out / name / "legacy.json")
            assert load(out / name / "legacy.json")["audit"]["stopped"] and not requests
for i, content in enumerate(("Access denied", "How to fix 429 Too Many Requests. Check your server logs.",
                             "Access Denied. You do not have permission to access this page. "
                             "<article>Check the permissions on your document before sharing it.</article>")):
    source = save(f"guide-{i}.json", [response(base, 200, document(content))])
    assert audit(f"guide-{i}", "--url", base, "--responses", source)["readable"]

for name, url, distinct in (
    ("case", sample["url"].replace("example.test", "EXAMPLE.TEST:443") + "#more", False),
    ("port", sample["url"].replace("example.test", "example.test:8443"), True),
    ("path", sample["url"] + "/", True),
    ("http", sample["url"].replace("https:", "http:"), True),
):
    r, _, _ = replay_evidence("address-" + name, {"freshness": no_date}, {},
                              pages=[undated], product_pages=[dict(undated, url=url)])
    assert r["audit"]["readable_pages"] == 2 + distinct
    assert any(b["key"] == "no_machine_readable_date" for b in r["p0_blockers"]) == distinct

# Two raw links share their public path. No request should ever target an
# address obtained by stripping a query during storage or sampling.
path = base + "guides/lighting"
left, right = (path + "?edition=do-not-export-" + suffix for suffix in ("a", "b"))
fixtures[base] = (200, document(f'<a href="{left}">Guide</a><a href="{right}">Guide</a>'), {})
fixtures[left] = (200, document("Indirect light reduces glare."), {})
fixtures[right] = (200, document("Point the lamp at the page."), {})
requests.clear()
live = audit("editions", "--url", base, "--allow-network")
assert [u for u, _ in requests if u.startswith(path)] == [left, right]
work = out / "editions/work"
for stage in ("collected", "supplemented"):
    if stage == "supplemented":
        picks = save(work / "agent_picks.json", {"articles": [left, right], "products": [left]})
        raw = picks.read_bytes()
        cli("fetch-sampled", work)
        assert picks.read_bytes() == raw and all(u != path for u, _ in requests)
    requests.clear()
    replay = audit(stage, "--work", work)
    assert replay["readable_pages"] == live["readable_pages"] == 3
    assert {row["sample"] for row in replay["checks"] if row["key"] == "reading" and row["url"] == path} == {1, 2}
    cli("render", work, "--url", base, "--domain", "example.test", "--format", "json", "--output", out / (stage + ".json"))
    r = load(out / (stage + ".json"))
    assert r["audit"] == replay and {s["sample"] for s in r["date_evidence"]["samples"]} == {1, 2}
    assert any(b["key"] == "no_machine_readable_date" for b in r["p0_blockers"])
    assert not requests and not attempts and "do-not-export" not in str(r)
    assert all("do-not-export" not in f.read_text() for f in work.glob("*.json") if f.name != "agent_picks.json")

# A request reference is not independent copy. Show the observed status even
# when the words on the page describe a different HTTP status.
for name, text, state in (
    ("reference", "Access denied. You do not currently have permission to access this URL. Reference ID: a4b2.", "denied"),
    ("retry", "Please try again later. HTTP 429 Too many requests. Rate limit exceeded. Request ID: a4b2.", "limited"),
    ("heading", "<h1>Access denied</h1>Access denied. You do not have permission to access this page.", "denied"),
    ("steps", "Turn the lamp on. Too many requests. Rate limit exceeded.", "normal"),
):
    fixtures[base] = (200, "<html><body>" + text + "</body></html>", {})
    requests.clear()
    result = audit(name, "--url", base, "--allow-network", "--mode", "deep", "--probe-bots")
    assert result["observations"][0]["state"] == state
    if state != "normal":
        assert len(requests) == 1 and result["score"] is None
        md = out / name / "legacy.md"
        requests.clear()
        cli("render", out / name / "work", "--url", base, "--domain", "example.test",
            "--format", "markdown", "--output", md)
        assert "HTTP 200" in md.read_text() and "a4b2" not in md.read_text() and not requests

# A later selection cannot turn a redacted display path back into a request.
fixtures[article] = (200, document("A lamp guide."), {})
fixtures[base] = (200, document(), {})
audit("replace", "--url", base, "--allow-network")
work = out / "replace/work"
for links in ([left], [article], [right], [article]):
    save(work / "agent_picks.json", {"articles": links})
    cli("fetch-sampled", work)
save(work / "agent_picks.json", {"articles": [right], "products": [path.replace("example.test", "EXAMPLE.TEST:443") + "#part"]})
snapshot = {f: f.read_bytes() for f in work.iterdir()}
requests.clear()
cli("fetch-sampled", work, reject=True)
assert not requests and snapshot == {f: f.read_bytes() for f in work.iterdir()}

# Equal content does not prove equal identity. A retained entry and a new
# selection of that entry count once even if the response changed.
for name, choice, count in (("retained", left, 2), ("different", right, 3)):
    fixtures[left] = fixtures[right] = (200, document("The same paragraph."), {})
    audit(name, "--url", left, "--allow-network")
    work = out / name / "work"
    fixtures[left] = (200, document("Updated text."), {})
    save(work / "agent_picks.json", {"articles": [article, choice], "products": [choice]})
    cli("fetch-sampled", work)
    requests.clear()
    replay = audit(name + "-replay", "--work", work)
    assert not requests and replay["readable_pages"] == count
    assert sum(row["key"] == "reading" for row in replay["checks"]) == count
    assert "do-not-export" not in str(replay)

# An auxiliary reference must be masked even in an otherwise readable article.
for name, copy, state in (
    ("permission", "Access denied. You currently do not have permission to access this page.", "denied"),
    ("retry-later", "Too many requests. Rate limit exceeded. Please retry later.", "limited"),
    ("segmented", "Access denied. You do not have permission to access this URL. Request ID: #a7b:8c.9d-1.", "denied"),
    ("quoted", "How to fix the error. Too many requests. Rate limit exceeded. Reference ID: #a7b:8c.", "normal"),
):
    fixtures[base] = (200, "<html><body>" + copy + "</body></html>", {})
    requests.clear()
    result = audit(name, "--url", base, "--allow-network", "--mode", "deep", "--probe-bots")
    assert result["observations"][0]["state"] == state
    if state != "normal":
        assert len(requests) == 1 and result["score"] is None
    assert all("a7b" not in f.read_text() for f in (out / name).rglob("*") if f.is_file())

# A link can disappear before its target has ever been requested.
fixtures[base] = (200, document(), {})
fixtures[article] = (200, document(f'<a href="{left}">Lamp</a>'), {})
other = base + "guides/other"
fixtures[other] = (200, document("An independent guide."), {})
audit("links-only", "--url", base, "--allow-network")
work = out / "links-only/work"
for group, url in (("products", article), ("articles", other)):
    save(work / "agent_picks.json", {group: [url]})
    cli("fetch-sampled", work)
    save(work / "agent_picks.json", {"articles": [right], "products": [path + "#details"]})
    snapshot = {f: f.read_bytes() for f in work.iterdir()}
    requests.clear()
    cli("fetch-sampled", work, reject=True)
    assert not requests and snapshot == {f: f.read_bytes() for f in work.iterdir()}

# A copied batch cannot pair with the entry, but its own distinct addresses
# remain evidence. A missing observation cannot supply a third measured date.
fixtures[left] = fixtures[right] = (200, document("The same lamp."), {})
audit("entry-query", "--url", left, "--allow-network")
for label, choices, count, risk in (
    ("two-editions", [left, right], 3, True), ("reverse-editions", [right, left], 3, True),
    ("same-edition", [right, right], 2, False), ("missing-date", [left, right], 3, False),
    ("restricted-edition", [left, right], 2, False),
):
    work = out / (label + "-work")
    work.mkdir()
    for f in (out / "entry-query/work").glob("*.json"):
        (work / f.name).write_bytes(f.read_bytes())
    save(work / "agent_picks.json", {"articles": choices, "products": [other]})
    cli("fetch-sampled", work)
    pages = load(work / "articles.json")
    if label == "missing-date":
        pages["pages"][0].pop("freshness")
    if label == "restricted-edition":
        pages["pages"][0]["access"]["state"] = "denied"
    save(work / "articles.json", pages)
    requests.clear()
    replay = audit(label, "--work", work)
    cli("render", work, "--url", base, "--domain", "example.test", "--format", "json", "--output", work / "report.json")
    r = load(work / "report.json")
    assert replay == r["audit"] and replay["readable_pages"] == count and not requests
    assert any(b["key"] == "no_machine_readable_date" for b in r["p0_blockers"]) == risk

# Compare the stored age with this response's timestamp, never today's date.
for name, stamp, age, tier, conflict in (
    ("midnight", "2026-01-09T00:00:00Z", 7, "fresh", True),
    ("offset", "2026-01-09T07:59:59+08:00", 7, "fresh", False),
    ("untimed", None, 7, "fresh", False),
    ("near-cutoff", "2026-04-01T00:00:00Z", 89, "fresh", True),
    ("cutoff", "2026-04-01T00:00:00Z", 90, "aging", False),
):
    item = dict(sample, access={"observed_at": stamp}, freshness=dict(dated, age_days=age, tier=tier))
    r, html, md = replay_evidence("observed-" + name, {}, {}, pages=[item])
    selected = r["date_evidence"]["selected"]
    assert selected["age_days"] == (None if conflict else age)
    assert r["chart_visibility"]["freshness"] != conflict
    if conflict:
        assert selected["recorded_age_days"] == age and selected["tier"] is None
        assert all("天数待核" in text and "time_tag" in text for text in (html, md))

# A source can disappear before its linked article is selected. Canonicalize
# the origin for discovery without turning other origins into internal links.
for name, origin in (("upper", "https://EXAMPLE.TEST"), ("port", "https://example.test:443")):
    source = base + "guides/start"
    restricted = path + "#part"
    links = [origin, "http://example.test", "https://example.test:8443",
             "https://docs.example.test", "https://other.test"]
    fixtures[source] = (200, document("".join(
        f'<a href="{host}/guides/lighting?edition=do-not-export#part">Guide</a>' for host in links)), {})
    fixtures[base] = (200, document(), {})
    audit("origin-" + name, "--url", base, "--allow-network")
    work = out / ("origin-" + name) / "work"
    for url in (source, other):
        save(work / "agent_picks.json", {"articles": [url]})
        cli("fetch-sampled", work)
        if url == source:
            row = load(work / "articles.json")["pages"][0]
            assert len(row["internal_links"]) == 1 and row["internal_links"][0]["has_query"]
            assert len(row["external_links"]) == 4
        assert load(work / "access.json")["hidden_paths"] == [path]
        save(work / "agent_picks.json", {"articles": [left], "products": [restricted]})
        snapshot = {f: f.read_bytes() for f in work.iterdir()}
        requests.clear()
        cli("fetch-sampled", work, reject=True)
        assert not requests and snapshot == {f: f.read_bytes() for f in work.iterdir()}

# A cache hit must replay an intact response. A reference-bearing article
# can be readable while remaining ineligible for persistent caching.
serial = str(17 ** 6)
for name, text, private in (
    ("direction", "To find the Request ID open the settings menu and select the support tab.", False),
    ("sentence", "The request ID is printed on the back of the lamp. Keep your receipt for support.", False),
    ("regular", "The reference number appears on your receipt.", False),
    ("numeric", "Save the receipt. Request Number " + serial, True),
    ("segments", "Keep the package. Reference ID: #AB-" + serial + ":Z.", True),
    ("markup", "More information. Req<span>uest</span> ID: #" + serial, True),
    ("inline-digits", "Keep the box. Request ID: #AB-<b>" + serial + "</b>.", True),
    ("heading", "<h2>Request <b>ID</b>: #" + serial + "</h2><p>Keep the receipt for support.</p>", True),
    ("anchor", '<a href="/service">Request <b>ID</b>: #' + serial + '</a> For help, call us.', True),
    ("notice", "Access denied. You do not have permission to access this URL. Request ID: #" + serial, True),
):
    folder = out / ("ref-" + name)
    cache = folder / "cache"
    fixtures[base] = (200, "<html><head><title>Lamps</title></head><body><main>" + text + "</main></body></html>", {})
    requests.clear()
    live = audit("ref-" + name, "--url", base, "--allow-network", "--cache-dir", cache)
    assert sum(u == base for u, ua in requests) == 1
    assert any(load(f)["url"] == base for f in cache.glob("*.json")) != private
    if name == "notice":
        assert len(requests) == 1 and live["stopped"] and live["score"] is None
    else:
        assert live["readable"]
        excerpt = check(live, "intent")["value"]["可见正文节选"]
        assert ("[redacted]" in excerpt) if private else (excerpt == text)
    requests.clear()
    for fmt in ("json", "markdown", "html"):
        cli("render", folder / "work", "--url", base, "--domain", "example.test", "--format", fmt,
            "--output", folder / ("legacy." + fmt))
    assert not requests and load(folder / "legacy.json")["audit"] == live
    assert all(serial not in f.read_text() for f in folder.rglob("*") if f.is_file())
    again = audit("again-" + name, "--url", base, "--allow-network", "--cache-dir", cache)
    assert again == live and sum(u == base for u, ua in requests) == int(private)

# Mark only the identifier in its original context. A heading, an anchor
# or a passage may be extracted independently of its preceding label.
copy = (" Keep the lamp on a stable table and tilt the shade slightly away from your face. "
        "Adjust the brightness until the printed page is comfortable to read.")
for name, fragment, field in (
    ("service", 'Request ID: <a href="/service">#' + serial + '</a>', "internal_links"),
    ("trust", 'Reference Number: <a href="/privacy">#AB-' + serial + ':Z</a>', "trust_links"),
    ("external", 'Re<i>quest</i> Number<b>:</b> <a href="https://other.test/">#<em>' + serial +
     '</em> Help</a>', "external_links"),
    ("blocks", '<div>Request ID:</div><h2>#' + serial + '</h2>', "heading_structure"),
    ("nested", '<p>Reference <b>ID</b>:</p><h2><span>#AB-</span>' + serial[:4] +
     '<b>' + serial[4:] + '</b>:Z Service</h2>', "heading_structure"),
    ("measured", '<p>Request ID:</p><h2>#' + serial + ' units</h2>', "heading_structure"),
    ("plain", '<p>Request Number</p><h2>' + serial + '</h2>', "heading_structure"),
    ("passage", '<h2>Request ID:</h2><p>#' + serial + copy + '</p>', "citability"),
):
    folder = out / ("context-" + name)
    cache = folder / "cache"
    fixtures[base] = (200, document(fragment + '<p>' + copy + '</p><h3>Model LT-700</h3>'), {})
    requests.clear()
    live = audit(folder.name, "--url", base, "--allow-network", "--cache-dir", cache)
    assert live["readable"] and not live["stopped"] and sum(u == base for u, _ in requests) == 1
    work = folder / "work"
    page = load(work / "fetch.json")
    assert page["heading_structure"][-1]["text"] == "Model LT-700"
    if name == "measured":
        numbers = load(work / "signals.json")["main_page"]["content"]["numbers"]["value"]
        assert numbers["count"] == 1 and "[redacted]" in numbers["examples"][0]
    if field == "citability":
        assert "[redacted]" in load(work / "citability.json")["all_blocks"][0]["content"]
    else:
        item = page[field][1 if field == "heading_structure" else 0]
        assert "[redacted]" in item["text"]
        if field == "trust_links":
            assert item["href"] == "/privacy"
        if name == "external":
            assert item["url"] == "https://other.test/" and "Help" in item["text"]
    assert not any(load(f)["url"] == base for f in cache.glob("*.json"))
    requests.clear()
    replay = audit("reuse-" + name, "--work", work)
    for fmt in ("json", "markdown", "html"):
        cli("render", work, "--url", base, "--domain", "example.test", "--format", fmt,
            "--output", folder / ("legacy." + fmt))
    assert not requests and replay == live == load(folder / "legacy.json")["audit"]
    assert all(serial not in f.read_text() for f in folder.rglob("*") if f.is_file())
    assert audit("repeat-" + name, "--url", base, "--allow-network", "--cache-dir", cache) == live
    assert sum(u == base for u, _ in requests) == 1

fixtures[base] = (200, document('<h2>Model #' + serial + '</h2><a href="/service">' + serial +
                                '</a><p>Find the Request ID in settings.</p>'), {})
model = audit("ordinary-number", "--url", base, "--allow-network")
assert serial in check(model, "intent")["value"]["可见正文节选"]
assert load(out / "ordinary-number/work/fetch.json")["internal_links"][0]["text"] == serial

# Preserve a real block boundary until the final serialization, even when
# several paragraphs contribute to a single quotation.
for label, text, private in (
    ("mixed", '<p>Request ID: #TX-</p><h2>M' + serial + '</h2>', True),
    ("break", 'Request ID: #TX-<br><a href="/service">L' + serial + ' Support</a>', True),
    ("more", '<p>Re<i>quest</i> ID</p><div>:#TX-</div><div>B2:</div>'
     '<a href="/privacy">Q' + serial + ' Policy</a>', True),
    ("period", '<p>Request ID: #TX.</p><h2>' + serial + '</h2>', True),
    ("continuous", '<p>Request ID A' + serial + '</p>', True),
    ("year", '<h2>How to find the request ID</h2><p>2031 maintenance schedule</p>', False),
    ("article", '<p>Here is how to find a reference number</p><p>' + serial + copy + '</p>', False),
    ("version", '<p>How to find the request ID<br>MX-' + serial + copy + '</p>', False),
    ("next", '<p>Request ID: #TX.</p><p>2031 maintenance schedule</p>', True),
    ("following", '<p>Request ID: #TX-</p><p>Read this chapter first.</p>', True),
):
    folder = out / ("boundary-" + label)
    cache = folder / "cache"
    fixtures[base] = (200, document(text + '<p>' + copy + '</p>'), {})
    live = audit(folder.name, "--url", base, "--allow-network", "--cache-dir", cache)
    assert live["readable"] and not live["stopped"]
    assert any(load(f)["url"] == base for f in cache.glob("*.json")) != private
    work = folder / "work"
    page = load(work / "fetch.json")
    if label in ("year", "next", "following"):
        expected = "Read this chapter first." if label == "following" else "2031 maintenance schedule"
        assert all(expected in page[key] for key in ("text_content", "visible_excerpt"))
    if label in ("article", "version"):
        block = load(work / "citability.json")["all_blocks"][0]
        assert all(serial in value for value in (page["text_content"], page["visible_excerpt"],
                                                 block["content"], block["preview"]))
    if label in ("break", "more"):
        link = page["internal_links"][0]
        assert "[redacted]" in link["text"] and link["text"].endswith(("Support", "Policy"))
    requests.clear()
    assert audit("reload-" + label, "--work", work) == live
    for fmt in ("html", "json", "markdown"):
        cli("render", work, "--url", base, "--domain", "example.test", "--format", fmt,
            "--output", folder / ("legacy." + fmt))
    assert not requests and load(folder / "legacy.json")["audit"] == live
    if private:
        assert all(serial not in f.read_text() for f in folder.rglob("*") if f.is_file())

for mode in ("page", "standard", "deep"):
    requests.clear()
    notice = ("<p>Access denied. You do not have permission to access this page.</p>"
              "<div>Reference Number: #TX-</div><h2>M" + serial + "</h2>")
    fixtures[base] = (200, "<html><body>" + notice + "</body></html>", {})
    flags = ["--probe-bots"] if mode == "deep" else []
    live = audit("notice-" + mode, "--url", base, "--allow-network", "--mode", mode, *flags)
    assert len(requests) == 1 and live["stopped"] and live["score"] is None
    assert live["observations"][0]["state"] == "denied" and live["observations"][0]["status"] == 200
    assert [row["key"] for row in live["checks"]] == ["access"]

# An isolated field label can introduce a value in the next block.
# A sentence that happens to end in the same words cannot.
for name, fragment, expected, private in (
    ("definition", "<dl><dt>Req<i>uest</i> ID</dt><dd>" + serial + "</dd></dl>", serial, True),
    ("table", "<table><tr><th>Reference Number</th><td>Q" + serial + "</td></tr></table>", serial, True),
    ("rows", "<table><tr><td>REQUEST ID</td></tr><tr><td>" + serial + "</td></tr></table>", serial, True),
    ("split", "<div> Ref<b>erence</b> I<span>D</span> </div>\n <a href='/service'>"
     "A-" + serial[:3] + "<b>" + serial[3:] + "</b></a>", serial, True),
    ("short", "<div>Request ID</div><p>" + serial[:2] + "</p>", serial[:2], True),
    ("tutorial", "<h2>Find the <em>Request ID</em></h2><p>" + serial + "</p>", serial, False),
    ("manual", "<p>Where to find your reference number</p><div>MX-" + serial + "</div>", serial, False),
    ("date", "<h2>How to locate the Request ID</h2><p>2030-11-08</p>", "2030-11-08", False),
    ("body", "<h2>Reference ID</h2><p>2030 service instructions for owners.</p>", "2030 service", False),
):
    folder = out / ("field-" + name)
    cache = folder / "cache"
    fixtures[base] = (200, document(fragment + "<p>" + copy + "</p>"), {})
    requests.clear()
    live = audit(folder.name, "--url", base, "--allow-network", "--cache-dir", cache)
    assert live["readable"] and sum(url == base for url, _ in requests) == 1
    work = folder / "work"
    page = load(work / "fetch.json")
    for value in (page["text_content"], page["visible_excerpt"], check(live, "intent")["value"]["可见正文节选"]):
        assert (expected in value) != private
        assert ("[redacted]" in value) == private
    if name == "split":
        assert page["internal_links"][0] == {"url": base + "service", "text": "[redacted]"}
    assert any(load(f)["url"] == base for f in cache.glob("*.json")) != private
    snapshot = {f: f.read_bytes() for f in work.iterdir()}
    requests.clear()
    assert audit("read-field-" + name, "--work", work) == live
    for fmt in ("json", "markdown", "html"):
        cli("render", work, "--url", base, "--domain", "example.test", "--format", fmt,
            "--output", folder / ("legacy." + fmt))
    assert not requests and snapshot == {f: f.read_bytes() for f in work.iterdir()}
    assert load(folder / "legacy.json")["audit"] == live
    if private and expected == serial:
        assert all(serial not in f.read_text() for f in folder.rglob("*") if f.is_file())
    assert audit("again-field-" + name, "--url", base, "--allow-network", "--cache-dir", cache) == live
    assert sum(url == base for url, _ in requests) == int(private)

# A line break within an identifier must not change the access decision.
# A period ending the field belongs to the sentence, not to the value.
for name, fragment in (
    ("segment", "<p>Request ID: #TX-</p><h2>B." + serial + "</h2>"),
    ("inline", "Request ID: #TX-<br>B.<i>R</i>" + serial),
    ("padded", "<p>Reference ID: # \t TX.</p><div>" + serial + "</div>"),
    ("field", "<dl><dt>Request Number</dt><dd>B" + serial + ".</dd></dl>"),
    ("cell", "<table><tr><th>Reference ID</th><td>Q.S" + serial + ".</td></tr></table>"),
    ("anchor", '<p>Request ID: #TX-</p><a href="/service">Q.Y' + serial + '.</a>'),
    ("nested", "<p>Request ID: #TX:</p><h2>M.Q." + serial + ".</h2>"),
):
    for quoted in (False, True):
        folder = out / ("wrap-" + name + ("-article" if quoted else "-only"))
        cache = folder / "cache"
        notice = "<p>Access denied. You do not have permission to access this page.</p>"
        body = notice + fragment + ("<p>" + copy + "</p>" if quoted else "")
        fixtures[base] = (200, "<html><head><title>Service</title></head><body>" + body + "</body></html>", {})
        requests.clear()
        live = audit(folder.name, "--url", base, "--allow-network", "--cache-dir", cache)
        work = folder / "work"
        assert not any(load(f)["url"] == base for f in cache.glob("*.json"))
        if quoted:
            assert live["readable"] and not live["stopped"]
            page = load(work / "fetch.json")
            if name in ("field", "cell", "anchor", "nested"):
                assert "[redacted]." in page["visible_excerpt"]
            if name == "anchor":
                assert page["internal_links"][0] == {"url": base + "service", "text": "[redacted]."}
        else:
            assert len(requests) == 1 and live["stopped"] and live["score"] is None
            assert live["observations"][0]["state"] == "denied"
            assert [z["key"] for z in live["checks"]] == ["access"]
        requests.clear()
        assert audit("reuse-" + folder.name, "--work", work) == live
        assert not requests and all(serial not in f.read_text() for f in folder.rglob("*") if f.is_file())

save("summary.json", {"runs": runs, "external_attempts": attempts, "score": deep["score"],
                      "dimensions": deep["dimensions"], "legacy_findings": deep["legacy_findings"],
                      "legacy_blockers": deep["legacy_blockers"]})
print(f"{len(runs)} audit cases passed; zero external requests")
