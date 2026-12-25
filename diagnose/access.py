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


# A relative reference can be a bare file or just a query. Signals wrap the
# original field under "value", and evidence rows identify it with "key".
_URL_FIELD = re.compile(
    r"(?:^|[:_])(?:urls?|href|src|image|canonical|location|sameAs|mainEntityOfPage|@id)$"
    r"|地址$|空替代文本的图片|^(?:sampled|sampled_products|链接)$", re.I)
_URL_IN_TEXT = re.compile(r"""((?:https?://|/)[^\s"'<>()?]*)\?[^\s"'<>()]*""", re.I)


def public_data(value, field=""):
    """Redact structured references at serialization, after all comparisons."""
    if isinstance(value, dict):
        source = value.get("key") or field
        return {key: public_data(item, source if key == "value" else key)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [public_data(item, field) for item in value]
    if not isinstance(value, str) or "?" not in value:
        return value
    if _URL_FIELD.search(str(field)):
        return value.partition("?")[0] or "（当前地址，已隐藏查询参数）"
    if field in ("raw", "raw_preview", "__raw_preview", "html"):
        return "（含查询参数的原始片段已省略）"
    return _URL_IN_TEXT.sub(r"\1", value)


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
    # Count independent copy outside the verification region. Banners and forms
    # can sit beside a genuine article; a heading alone cannot establish that.
    for tag in doc.select("h1,h2,h3,h4,h5,h6,button,label,[role=dialog],"
                          "[id*=challenge i],[class*=challenge i],[id*=captcha i],[class*=captcha i]"):
        tag.decompose()
    interstitial = re.compile(
        r"\b(?:seconds?|moments?|waiting|redirect(?:ing|ed)?|verification|security check|"
        r"security of|connection|checking|processing|processed|stay on|automatically|captcha|"
        r"sign in|log in|login|credentials|authenticate|authentication)\b"
        r"|稍候|稍等|等待|安全检查|验证|登录|跳转", re.I)
    script = re.search(r"(?:/cdn-cgi/challenge-platform/|_cf_chl_opt\b|cf-challenge-running)", html, re.I)
    # A page-level instruction and its surrounding instructions form one region.
    # Short ancillary copy in the same region isn't an independent document.
    gate = (script and instructions.search(independent)) or (
        login and re.search(r"sign[ -]?in|log[ -]?in|登录", title + " " + independent, re.I))
    substantive = False
    if doc.body and (hint or script or login):
        visited = set()
        for node in doc.body.strings:
            block = node.find_parent(["p", "article", "section", "div", "main", "body"])
            if block is None or id(block) in visited:
                continue
            visited.add(id(block))
            text_block = block.get_text(" ", strip=True)
            if gate and (instructions.search(text_block) or
                         (not node.find_parent(["article", "section"]) and len(text_block) < 160)):
                continue
            for sentence in re.split(r"(?<=[.!?。！？])\s*", text_block):
                if instructions.search(sentence) or interstitial.search(sentence):
                    continue
                if len(re.findall(r"[^\W\d_]+", sentence)) >= 4 or len(re.findall(r"[\u3400-\u9fff]", sentence)) >= 6:
                    substantive = True
                    break
            if substantive:
                break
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
    elif not substantive and (hint or script):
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
