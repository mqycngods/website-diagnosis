"""Passive response classification. Never fetch a URL or execute a refresh."""
from __future__ import annotations

import re
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup

LABELS = {"challenge": "明确挑战", "suspected": "疑似挑战", "limited": "限流",
          "denied": "普通拒绝", "normal": "正常正文", "unknown": "未测或无法核实",
          "redirect": "普通跳转", "error": "HTTP 异常"}
STOP = {"challenge", "suspected", "limited", "denied"}


def restricted_path(url):
    """Treat direct links, redirects and refresh destinations identically."""
    try:
        path = urlsplit(url or "").path
    except ValueError:
        return None
    path = re.sub(r"/+", "/", unquote(path).replace("\\", "/")).lower()
    for prefix in ("/.well-known/sgcaptcha", "/cdn-cgi/challenge-platform"):
        if re.search(re.escape(prefix) + r"(?:/|;|$)", path):
            return prefix + "/"
    if re.search(r"(?:^|/)(?:log[-_]?in|sign[-_]?in|wp-login|auth|oauth2?|sso)(?:[.;/]|$)", path):
        return "login"
    return None


def retry_after(value):
    if re.fullmatch(r"[0-9]+", value):
        return value
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is not None:
            return format_datetime(date, usegmt=True)
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def public_url(url):
    try:
        p = urlsplit(url or "")
        if p.scheme in ("https", "http") and p.hostname:
            return f"{p.scheme}://{p.hostname}{p.path or '/'}"
    except ValueError:
        pass
    return ""


def public_data(value):
    """Remove URL parameters from nested display fields after matching samples."""
    if isinstance(value, dict):
        return {key: public_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [public_data(item) for item in value]
    if isinstance(value, str) and "?" in value:
        return re.sub(r"""((?:https?://|/)[^\s"'<>()?]*)\?[^\s"'<>()]*""", r"\1", value, flags=re.I)
    return value


def classify(url, status=None, headers=None, text=None, *, ua="浏览器", observed_at=None,
             size=None, simulated=False):
    """Header allowlist. Status/length/CDN or an embedded widget alone cannot prove a challenge."""
    headers = {k.lower(): str(v).strip().lower() for k, v in (headers or {}).items()}
    safe = {k: "challenge" for k in ("sg-captcha", "cf-mitigated")
            if headers.get(k) == "challenge"}
    retry = retry_after(headers.get("retry-after", ""))
    if retry:
        safe["retry-after"] = retry
    html = text or ""
    doc = BeautifulSoup(html, "lxml")
    # Keep style-hidden challenge text out of both the visible count and the excerpt.
    for tag in doc.select("[style]"):
        if tag.parent and re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", tag["style"], re.I):
            tag.decompose()
    refresh = [m.get("content", "") for m in doc.find_all("meta")
               if m.get("http-equiv", "").lower() == "refresh"]
    destinations = [restricted_path(re.split(r";\s*(?:url\s*=\s*)?", value, maxsplit=1,
                                              flags=re.I)[-1].strip(" '\"")) for value in refresh]
    points_to_check = next((path for path in destinations if path and path != "login"), None)
    login = bool(doc.select_one('input[type="password"]'))
    title = doc.title.get_text(" ", strip=True) if doc.title else ""
    for tag in doc.select("script,style,template,noscript,[hidden],[aria-hidden=true]"):
        tag.decompose()
    visible = doc.body.get_text(" ", strip=True) if doc.body else ""
    # An embedded verification widget may precede or follow a perfectly readable article.
    # Markers within it are not evidence of a page-level interstitial.
    for widget in doc.select("form, nav, footer, [role=navigation], .g-recaptcha, .h-captcha, .cf-turnstile"):
        widget.decompose()
    independent = doc.body.get_text(" ", strip=True) if doc.body else ""
    instructions = re.compile(
        r"checking your browser|just a moment|(?:please\s+)?verify (?:that )?you are (?:a )?human"
        r"(?:\s+(?:to (?:continue|proceed)|before (?:continuing|proceeding)))?"
        r"|attention required|请完成安全验证|正在验证您的浏览器|安全验证"
        r"|enable javascript and cookies(?: to continue)?|please wait", re.I)
    hint = instructions.search(title + " " + (independent or visible))
    # Require independent text, not punctuation, a button or the rest of a prompt.
    # A paragraph and a generic container with the same text must agree.
    sentences = re.split(r"(?<=[.!?。！？])\s*", independent)
    remaining = " ".join(s for s in sentences if not instructions.search(s))
    remaining = re.sub(r"\b(?:continue|verify|retry|submit|proceed|please|waiting|captcha)\b",
                       "", remaining, flags=re.I)
    substantive = (len(re.findall(r"[^\W\d_]+", remaining)) >= 4
                   or len(re.findall(r"[\u3400-\u9fff]", remaining)) >= 6)
    script = re.search(r"(?:/cdn-cgi/challenge-platform/|_cf_chl_opt\b|cf-challenge-running)", html, re.I)
    flags = []
    location = restricted_path(headers.get("location"))
    if location and location != "login":
        flags.append("Location 指向验证路径")
        safe["location"] = location
    if points_to_check:
        flags.append("meta refresh → 验证路径 " + points_to_check)
    if hint:
        flags.append(hint.group())
    if script:
        flags.append("挑战脚本标记")
    if (safe.get("sg-captcha") or safe.get("cf-mitigated") or points_to_check
            or "location" in safe or (hint and script and not substantive)):
        state = "challenge"
    elif status == 429 or (status == 503 and "retry-after" in safe):
        state = "limited"
    elif location == "login" or "login" in destinations or (login and not substantive):
        flags.append("登录限制")
        state = "denied"
    elif not substantive and (hint or (script and not independent)):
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
