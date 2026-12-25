"""Passive response classification. Never fetch a URL or execute a refresh."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

LABELS = {"challenge": "明确挑战", "suspected": "疑似挑战", "limited": "限流",
          "denied": "普通拒绝", "normal": "正常正文", "unknown": "未测或无法核实",
          "redirect": "普通跳转", "error": "HTTP 异常"}
STOP = {"challenge", "suspected", "limited", "denied"}


def public_url(url):
    try:
        p = urlsplit(url or "")
        if p.scheme in ("https", "http") and p.hostname:
            return f"{p.scheme}://{p.hostname}{p.path or '/'}"
    except ValueError:
        pass
    return ""


def classify(url, status=None, headers=None, text=None, *, ua="浏览器", observed_at=None,
             size=None, simulated=False):
    """Header allowlist. Status/length/CDN or an embedded widget alone cannot prove a challenge."""
    headers = {k.lower(): str(v).strip().lower() for k, v in (headers or {}).items()}
    safe = {k: "challenge" for k in ("sg-captcha", "cf-mitigated")
            if headers.get(k) == "challenge"}
    if headers.get("retry-after", "").isdigit():
        safe["retry-after"] = headers["retry-after"]
    html = text or ""
    doc = BeautifulSoup(html, "lxml")
    # Keep style-hidden challenge text out of both the visible count and the excerpt.
    for tag in doc.select("[style]"):
        if tag.parent and re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", tag["style"], re.I):
            tag.decompose()
    refresh = [m.get("content", "") for m in doc.find_all("meta")
               if m.get("http-equiv", "").lower() == "refresh"]
    points_to_check = any(re.search(r"/(?:\.well-known/sgcaptcha|cdn-cgi/challenge-platform)/",
                                    value, re.I) for value in refresh)
    title = doc.title.get_text(" ", strip=True) if doc.title else ""
    for tag in doc.select("script,style,template,noscript,[hidden],[aria-hidden=true]"):
        tag.decompose()
    visible = doc.body.get_text(" ", strip=True) if doc.body else ""
    # An embedded verification widget may precede or follow a perfectly readable article.
    # Markers within it are not evidence of a page-level interstitial.
    for form in doc.select("form"):
        form.decompose()
    independent = doc.body.get_text(" ", strip=True) if doc.body else ""
    instructions = re.compile(
        r"checking your browser|just a moment|verify (?:you are|that you are) human"
        r"|attention required|请完成安全验证|正在验证您的浏览器|安全验证"
        r"|enable javascript and cookies(?: to continue)?|please wait", re.I)
    hint = instructions.search(title + " " + (independent or visible)[:240])
    # Text survives independently of the element used to wrap a verification prompt.
    remaining = instructions.sub("", independent)
    substantive = bool(re.search(r"\w", remaining)) and (
        len(remaining) >= 120 or any(
            re.search(r"\w", instructions.sub("", tag.get_text(" ", strip=True)))
            for tag in doc.select("p,article,main")))
    script = re.search(r"(?:/cdn-cgi/challenge-platform/|_cf_chl_opt\b|cf-challenge-running)", html, re.I)
    flags = []
    try:
        location = urlsplit(headers.get("location", "")).path
    except ValueError:
        location = ""
    if location.startswith(("/.well-known/sgcaptcha/", "/cdn-cgi/challenge-platform/")):
        flags.append("Location 指向验证路径")
        safe["location"] = "/.well-known/sgcaptcha/" if "sgcaptcha" in location else "/cdn-cgi/challenge-platform/"
    if points_to_check:
        flags.append("meta refresh → 验证路径 " + ("/.well-known/sgcaptcha/"
                     if any("sgcaptcha" in s.lower() for s in refresh) else "/cdn-cgi/challenge-platform/"))
    if hint:
        flags.append(hint.group())
    if script:
        flags.append("挑战脚本标记")
    if (safe.get("sg-captcha") or safe.get("cf-mitigated") or points_to_check
            or "location" in safe or (hint and script and not substantive)):
        state = "challenge"
    elif status == 429 or (status == 503 and "retry-after" in safe):
        state = "limited"
    elif not substantive and (hint or (script and not independent)) and len(independent) < 400:
        state = "suspected"
    elif status in (401, 402, 403, 406, 451):
        state = "denied"
    elif status in (301, 302, 303, 307, 308) or (refresh and not visible):
        state = "redirect"
    elif status and status >= 400:
        state = "error"
    elif visible and status in (200, 203, None):
        state = "normal"
    else:
        state = "unknown"
    return {"url": public_url(url), "observed_at": observed_at, "ua": ua,
            "simulated": simulated, "status": status, "headers": safe,
            "bytes": size if size is not None else (len(html.encode()) if text is not None else None),
            "visible_chars": len(visible) if text is not None else None, "features": flags,
            "state": state, "label": LABELS[state]}
