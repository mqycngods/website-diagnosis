"""Passive response classification. Never fetch a URL or execute a refresh."""
from __future__ import annotations

import re
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup, NavigableString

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
    r"urls?$|(?:^|[:_])(?:href|src|image|video|audio|player|stream|canonical|location|"
    r"sameAs|mainEntityOfPage|@id|thumbnail|logo|target|download|embed)$"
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


_ACCESS_COPY = re.compile(
    r"\b(?:seconds?|moments?|waiting|redirect(?:ing|ed)?|verification|security check|"
    r"security of|connection|checking|processing|processed|stay on|automatically|captcha|"
    r"sign[ -]?in|log[ -]?in|credentials|authenticate|authentication|puzzle|challenge|"
    r"one[ -]time code|account details|password|passcode|not a robot|prove you are human)\b"
    r"|\b(?:enter|provide|type|use|confirm|submit|reset|forgot|fill in)\b.*"
    r"\b(?:email|e-mail|account|passcode|code|user ?name|details|access|identity|continue)\b"
    r"|\b(?:select|choose|click|tap|press|drag|solve|complete|check|follow)\b.*"
    r"\b(?:all|each|images?|squares?|tiles?|button|box|slider|confirm|steps?|continue|proceed)\b"
    r"|稍候|稍等|等待|安全检查|验证|登录|跳转|人机|验证码|密码|拼图"
    r"|(?:选择|点击|按住|拖动|完成|填写|输入).*(?:图片|按钮|确认|继续|邮箱|账号|帐号|滑块)", re.I)


_INSTRUCTIONS = re.compile(
    r"checking your browser|just a moment|(?:please\s+)?verify (?:that )?you are (?:a )?human"
    r"(?:\s+(?:to (?:continue|proceed)|before (?:continuing|proceeding)))?"
    r"|attention required|请完成安全验证|正在验证您的浏览器|安全验证"
    r"|enable javascript and cookies(?: to continue)?|please wait", re.I)


def _separate_controls(body, *, restricted):
    """Remove bounded UI regions and remember whether they contain an access step."""
    if not body:
        return False
    # Local controls have a boundary. A prompt in the ordinary document flow
    # does not: the following paragraph may describe any step of the same gate.
    local = False
    for region in body.select("form, aside, [role=dialog], [role=complementary], "
                              "[id*=challenge i], [class*=challenge i], [id*=captcha i], "
                              "[class*=captcha i], .cf-turnstile"):
        if region.parent is None:
            continue
        if (region.select_one('input[type="password"]')
                or _INSTRUCTIONS.search(region.get_text(" ", strip=True))):
            local = True
            if restricted:
                # With a gate title or login, plain notes following the control
                # belong to its flow until a separate content region starts.
                for sibling in list(region.next_siblings):
                    if sibling.name and (sibling.name in {"article", "main", "h1", "h2"}
                                         or sibling.select_one("p,article,main,section,li,[role=main]")):
                        break
                    sibling.extract()
        region.decompose()
    return local


def _copy_blocks(body):
    """Keep inline spans together, but never join adjacent paragraphs."""
    containers = {"h1", "h2", "h3", "h4", "h5", "h6",
                  "p", "div", "section", "article", "main", "li", "blockquote", "td", "dd", "dt", "pre"}
    parts = []
    parent = None
    for node in body.descendants:
        if node.name == "br":
            if parts:
                yield " ".join(parts)
                parts.clear()
        elif type(node) is NavigableString and node.strip():  # exclude comments
            block = node.find_parent(containers)
            if parts and block is not parent:
                yield " ".join(parts)
                parts.clear()
            parent = block
            parts.append(" ".join(node.split()))
    if parts:
        yield " ".join(parts)


def visible_excerpt(body, title):
    """Use the same control boundaries on a private copy, leaving legacy metrics intact."""
    if not body:
        return ""
    login = bool(body.select_one('input[type="password"]'))
    _separate_controls(body, restricted=login or bool(_INSTRUCTIONS.search(title)))
    main = body.find("main") or body.find("article") or body
    return "\n".join(_copy_blocks(main))[:1200]


def _independent_copy(body, *, gate, local, login):
    # A page-level prompt with no isolated control makes adjacent explanations
    # ambiguous, regardless of their wording, length or punctuation.
    if not body or (gate and not local):
        return False
    for tag in body.select("h1,h2,h3,h4,h5,h6,button,label"):
        tag.decompose()
    found = False
    for block in _copy_blocks(body):
        access_copy = _ACCESS_COPY.search(block)
        if _INSTRUCTIONS.search(block) or (login and access_copy):
            return False
        if not access_copy and (len(re.findall(r"[^\W\d_]+", block)) >= 3
                                or len(re.findall(r"[\u3400-\u9fff]", block)) >= 6):
            found = True
    return found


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
    title = doc.title.get_text(" ", strip=True) if doc.title else ""
    for tag in doc.select("script,style,template,noscript,[hidden],[aria-hidden=true]"):
        tag.decompose()
    login = bool(doc.select_one('input[type="password"]'))
    visible = doc.body.get_text(" ", strip=True) if doc.body else ""
    # An embedded verification widget may precede or follow a perfectly readable article.
    # Markers within it are not evidence of a page-level interstitial.
    for widget in doc.select("nav, footer, [role=navigation]"):
        widget.decompose()
    script = re.search(r"(?:/cdn-cgi/challenge-platform/|_cf_chl_opt\b|cf-challenge-running)", html, re.I)
    local = _separate_controls(doc.body, restricted=login or bool(_INSTRUCTIONS.search(title)))
    remaining = doc.body.get_text(" ", strip=True) if doc.body else ""
    hint = _INSTRUCTIONS.search(title + " " + (remaining or visible))
    substantive = False
    if hint or script or login:
        substantive = _independent_copy(doc.body, gate=bool(hint), local=local, login=login)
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
