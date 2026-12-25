"""Passive response classification. Never fetch a URL or execute a refresh."""
from __future__ import annotations

import re
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup, NavigableString, Tag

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
            host = f"[{p.hostname}]" if ":" in p.hostname else p.hostname
            if p.port not in (None, 443 if p.scheme == "https" else 80):
                host += f":{p.port}"
            return f"{p.scheme}://{host}{p.path or '/'}"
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


# Redact labelled references independently of the page classification. An
# article quoting an error can still be readable and contain a request ID.
_REFERENCE = re.compile(
    r"\b((?:reference|request)\s+(?:id|number))\b"
    # A sentence ending in the label cannot claim the next block.
    # Leave padding after a hash available to the marked-prefix rule.
    r"(?:\s*[:#][\s:#]*?|[^\S\r\n]+(?=[\w.:-]*\d))"
    r"(?P<value>"
    # A full stop may end a sentence. Across blocks, accept only a marked
    # alphabetic prefix and a separate, long numeric line as a dotted ID.
    r"(?<=#)[^\S\r\n]*[a-z]+\.[^\S\r\n]*\r?\n\s*\d{6,}(?=\.?[^\S\r\n]*(?:\r?\n|\Z))"
    # A wrapped continuation needs a digit, possibly after another segment.
    # Stop before a new sentence instead of accepting an arbitrary next word.
    r"|\w+(?:[.:-]\w+|(?:\s+[-:]\s*|[-:]\s+)"
    # A dot may join consecutive segments but cannot introduce a new line.
    r"(?=(?:[a-z_]+(?:\.|\s*[-:]\s*))*[a-z_]*\d)\w+)*"
    r")", re.I)


_FIELD_LABEL = re.compile(
    r"^[^\S\r\n]*(?:reference|request)[^\S\r\n]+(?:id|number)[^\S\r\n]*\r?\n"
    # Sentence punctuation can follow the field without belonging to it.
    r"(?=\s*(?=[\w.:-]*\d)\w+(?:[.:-]\w+)*\.?[^\S\r\n]*\r?$)", re.I | re.M)


def _reference_text(text):
    """Treat an isolated label and an isolated digit-bearing token as a field.

    Only use real block boundaries. Replacing one newline in the matching
    view preserves the original node offsets, including split inline words.
    """
    return _FIELD_LABEL.sub(lambda match: match[0][:-1] + ":", text)


def join_blocks(blocks):
    """Keep boundaries that a later serialization could mistake for an ID."""
    text = "\n".join(blocks)
    flat = text.replace("\n", " ")
    return text if _REFERENCE.search(flat) else flat


def reference_nodes(root):
    """Map visible reference spans back to text nodes before extracting fields.

    Inline nodes concatenate, while blocks contribute a newline. Retain offsets
    within each node so unrelated occurrences of the same digits stay intact.
    """
    nodes, parts, offset = [], [], 0
    for run in _text_runs(root):
        for node in run:
            nodes.append((offset, node))
            parts.append(node.replace("\n", " ").replace("\r", " "))
            offset += len(node)
        parts.append("\n")
        offset += 1

    masked = {}
    index = 0
    for match in _REFERENCE.finditer(_reference_text("".join(parts))):
        start, end = match.span("value")
        while index < len(nodes):
            pos, node = nodes[index]
            if pos >= end:
                break
            left, right = max(0, start - pos), min(len(node), end - pos)
            if left < right:
                text = masked.get(id(node), node)
                # Keep a parallel, length-preserving view for passage slicing.
                replacement = re.sub(r"\S", lambda _: "\0", text[left:right])
                masked[id(node)] = text[:left] + replacement + text[right:]
            if pos + len(node) >= end:
                break
            index += 1
    return masked


def display_text(text):
    return re.sub(r"\x00+", "[redacted]", text)


def label_text(tag, separator="", *, masks=None):
    """Preserve inline boundaries in labelled references until serialization."""
    if tag.find(_BLOCKS):
        # A link or heading can itself span multiple lines.
        lines = list(_copy_blocks(tag, masks=masks))
        if len(lines) > 1 and _REFERENCE.search(" ".join(lines)):
            return display_text(join_blocks(lines))
    if masks:
        parts = [masks.get(id(node), node) for node in tag.strings]
        if any("\0" in part for part in parts):
            return display_text("".join(parts).strip())
    joined = tag.get_text().strip()
    if _REFERENCE.search(joined):
        return joined
    return tag.get_text(separator, strip=True)


def contains_reference(text):
    """Check raw markup and joined inline text without changing the response."""
    if _REFERENCE.search(_reference_text(text)):
        return True
    if not ("<" in text or "&" in text):
        return False
    doc = BeautifulSoup(text, "lxml")
    return bool(reference_nodes(doc.body) or _REFERENCE.search(doc.get_text("\n")))


def public_data(value, field=""):
    """Redact structured references at serialization, after all comparisons."""
    if isinstance(value, dict):
        source = value.get("key") or field
        return {key: public_data(item, source if key == "value" else key)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [public_data(item, field) for item in value]
    if not isinstance(value, str):
        return value
    if field in ("raw", "raw_preview", "__raw_preview", "html") and contains_reference(value):
        return "（含请求或参考编号的原始片段已省略）"
    value = _REFERENCE.sub(r"\1 [redacted]", _reference_text(value))
    if "?" not in value:
        return value
    if _URL_FIELD.search(str(field)):
        return value.partition("?")[0] or "（当前地址，已隐藏查询参数）"
    if field in ("raw", "raw_preview", "__raw_preview", "html"):
        return "（含查询参数的原始片段已省略）"
    return _URL_IN_TEXT.sub(r"\1", value)


_ACCESS_COPY = re.compile(
    r"\b(?:waiting|redirect(?:ing|ed)?|verification|security check|"
    r"security of|connection|checking|processing|processed|stay on|automatically|captcha|"
    r"sign[ -]?in|log[ -]?in|credentials|authenticate|authentication|puzzle|challenge|"
    r"one[ -]time code|account details|password|passcode|not a robot|prove you are human)\b"
    r"|\b(?:enter|provide|type|use|confirm|submit|reset|forgot|fill in)\b.*"
    r"\b(?:email|e-mail|account|passcode|code|user ?name|details|access|identity|continue)\b"
    r"|\b(?:select|choose|click|tap|press|drag|solve|complete|check|follow)\b.*"
    r"\b(?:all|each|images?|squares?|tiles?|button|box|slider|confirm|steps?|continue|proceed)\b"
    r"|稍候|稍等|安全检查|验证|登录|跳转|人机|验证码|密码|拼图"
    r"|(?:选择|点击|按住|拖动|完成|填写|输入).*(?:图片|按钮|确认|继续|邮箱|账号|帐号|滑块)", re.I)


_INSTRUCTIONS = re.compile(
    r"checking your browser|just a moment|(?:please\s+)?verify (?:that )?you are (?:a )?human"
    r"(?:\s+(?:to (?:continue|proceed)|before (?:continuing|proceeding)))?"
    r"|attention required|请完成安全验证|正在验证您的浏览器|安全验证"
    r"|enable javascript and cookies(?: to continue)?"
    r"|please wait(?![^.!?]*\b(?:before|then)\s+(?!(?:continu|proceed|retry|reload|access)))", re.I)


# Look for an operation and its object in the same sentence. A noun like
# "cookies" or "window" on its own is not evidence of a browser instruction.
_FLOW_NOTE = re.compile(
    r"\b(?:turn|switch)\s+(?:(?:the|your|browser|third[ -]party)\s+)*"
    r"(?:cookies?|javascript)\s+on(?=\s+(?:to|in|before|and|for|then)\b|[.,!;:]|$)"
    r"|\b(?:enable|accept|turn on|switch on|unblock|requires?|activate)\b.*"
    r"\b(?:cookies?|javascript|browser settings?)\b"
    r"|\b(?:allow|needs?)\s+(?:(?:all|the|your|browser|third[ -]party)\s+)*"
    r"(?:cookies?|javascript)\b(?!\s+to\s+(?!(?:continue|proceed|access|verify|use|view|load|open|be)\b))"
    r"|\b(?:cookies?|javascript)\b.*\b(?:enabled|disabled|allowed|required|(?:turned|switched) on|blocked)\b"
    r"|\b(?:destination|page|link|window|tab|screen|next step|next stage)\b.*"
    r"\b(?:opens?|appears?|loads?|shortly|continue|proceed)\b"
    r"|\b(?:open|launch|appear|load)\w* in (?:a |an )?(?:new|another|separate) (?:tab|window)\b"
    r"|\b(?:welcome back|your (?:session|account)|access (?:the |your )?account|"
    r"(?:this|our) (?:site|website|service|process)|will (?:open|appear|be taken))\b"
    r"|(?:开启|启用|允许|接受|打开|需要).*(?:浏览器|Cookie|JavaScript)"
    r"|(?:浏览器|Cookie|JavaScript).*(?:开启|启用|允许|接受|设置|打开)"
    r"|(?:窗口|标签页|目标页).*(?:将|显示|打开|加载)|(?:打开|显示|加载).*(?:窗口|标签页|目标页)"
    r"|欢迎回来|您的(?:账号|账户|会话)|下一步|这里会|本站|即将", re.I)


# An estimated wait for an unspecified process is not an independent step.
# Match the subject and action, not just a unit of time. A timed instruction
# with its own next action (e.g. "before mixing") stays in the excerpt.
_WAIT_NOTE = re.compile(
    r"^(?:(?:this|it|that)(?:\s+(?:step|process|check))?\s+"
    r"(?:(?:may|might|can|could|will|should)\s+)?(?:(?:only|just|normally|usually|typically)\s+)?"
    r"(?:takes?|lasts?|needs?|requires?)\s+"
    r"|(?:please\s+)?(?:wait|allow|give us|hold on)(?:\s+for)?\s+)?"
    r"(?:(?:a|an|one|two|three|five|ten|few|several|couple of|just|only|another|more|"
    r"up to|about|around|approximately|[0-9.-]+)\s+)*"
    r"(?:milliseconds?|seconds?|secs?|minutes?|mins?|moments?|while)"
    r"(?:\s+(?:to (?:complete|finish|continue|proceed|load)|longer|more|remaining|left))?"
    r"(?:,?\s+please|\s+before (?:continuing|proceeding|retrying)"
    r"|\s+while (?:we|your (?:request|browser|connection))\b.*)?[.!…]*$"
    r"|^(?:请)?等待(?:几|数|约|[一二三四五六七八九十百0-9])+(?:毫秒|秒钟?|分钟?)[。！…]*$"
    r"|^(?:这|此|该|可能|大约|请|需|预计).*(?:需要|耗时|用时|等候|稍候|等待|约|需)"
    r".*(?:毫秒|秒钟?|分钟?|片刻)[。！…]*$", re.I)


def _flow_sentence(sentence):
    return (_ACCESS_COPY.search(sentence) or _INSTRUCTIONS.search(sentence)
            or _FLOW_NOTE.search(sentence) or _WAIT_NOTE.search(sentence.strip()))


def _sentences(block):
    return re.split(r"(?<=[.!?])(?=\s)|(?<=[。！？])", block)


def without_instructions(block, view=None):
    """Filter complete sentences, keeping independent steps in the same block."""
    if view is None:
        view = block
    kept, start = [], 0
    for sentence in _sentences(block):
        end = start + len(sentence)
        if not _flow_sentence(sentence):
            kept.append(view[start:end])
        start = end
    return "".join(kept).strip()


# Field values do not identify a verification control. A button or label
# can identify one, but its caption is not a separate instruction.
_FIELD_VALUES = frozenset(("input", "select", "textarea", "option", "output"))
_CONTROLS = _FIELD_VALUES | {"button", "label", "legend"}


def _is_control(tag):
    return tag.name in _CONTROLS or tag.get("role") == "button"


def _keep_form_copy(form, keep_headings):
    """A document may be wrapped in a form. Keep the outermost prose blocks once."""
    for field in form.find_all(_is_control):
        if field.parent is not None:
            remove_control(field)
    # A heading supplies citation context, but cannot establish independent copy.
    if not keep_headings:
        for heading in form.select("h1,h2,h3,h4,h5,h6"):
            remove_control(heading)
    blocks = form.select("article, main, section, [role=article], [role=main], p, blockquote")
    for block in blocks:
        # Extracting a section also moves its descendants.
        if block.find_parent("form") is form:
            form.insert_before(block.extract())
    remove_control(form)


def _separate_controls(body, keep_headings):
    """Isolate a control by its DOM boundary, never by the order of siblings."""
    if not body:
        return False
    for region in body.select("nav, footer, [role=navigation]"):
        region.replace_with(Tag(name="br"))
    local = False
    for region in body.select("form, aside, [role=dialog], [role=complementary], "
                              "[id*=challenge i], [class*=challenge i], [id*=captcha i], "
                              "[class*=captcha i], .cf-turnstile"):
        if region.parent is None:
            continue
        if (region.select_one('input[type="password"]')
                or _INSTRUCTIONS.search(visible_text(region, skip_blocks=_FIELD_VALUES))):
            local = True
        if region.name == "form":
            _keep_form_copy(region, keep_headings)
        else:
            remove_control(region)
    return local


_BLOCKS = frozenset("""
    address article aside blockquote body br caption dd div dl dt fieldset figcaption
    figure footer form h1 h2 h3 h4 h5 h6 header hr li main nav ol p pre section table
    td th tr ul
""".split())


# Only inspect literal declarations on the element. Quoted strings and
# nested values may contain semicolons or text that resembles a property.
_CSS_PART = re.compile(
    r"""/\*.*?(?:\*/|\Z)|"(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])*'?|\\.|[^/"'\\(){}\[\];]+|.""",
    re.S)
_CSS_CLOSE = {"(": ")", "[": "]", "{": "}"}
_DISPLAY = frozenset("""
    none contents inline block inline-block flow flow-root list-item flex inline-flex
    grid inline-grid table inline-table table-row table-cell table-caption table-column
    table-header-group table-footer-group table-row-group table-column-group ruby
    ruby-base ruby-text ruby-base-container ruby-text-container -webkit-box -webkit-inline-box
""".split())


def _declarations(style):
    parts, closing = [], []
    for token in _CSS_PART.finditer(style):
        value = token.group()
        if value in _CSS_CLOSE:
            closing.append(_CSS_CLOSE[value])
        elif closing:
            if value == closing[-1]:
                closing.pop()
        elif value == ";":
            yield "".join(parts)
            parts.clear()
            continue
        # A comment separates tokens: "no/**/ne" is not the keyword "none".
        parts.append(" " if value.startswith("/*") else value)
    yield "".join(parts)


def _style_layout(style):
    """Resolve supported display, visibility and opacity values independently."""
    rules = {}
    for declaration in _declarations(style):
        name, _, raw = declaration.partition(":")
        name = name.strip().lower()
        if name not in ("display", "visibility", "opacity"):
            continue
        value, bang, suffix = raw.lower().partition("!")
        if bang and suffix.strip() != "important":
            continue
        value = " ".join(value.split())
        if value in ("initial", "unset", "revert", "inherit", "revert-layer"):
            hidden = False
        elif name == "display" and value in _DISPLAY:
            hidden = value == "none"
        elif name == "visibility" and value in ("visible", "hidden", "collapse"):
            hidden = value != "visible"
        elif name == "opacity" and re.fullmatch(r"[+-]?(?:[0-9]*\.)?[0-9]+(?:e[+-]?[0-9]+)?%?", value):
            hidden = float(value.rstrip("%")) <= 0
        else:
            continue
        if bang or name not in rules or not rules[name][0]:
            rules[name] = (bool(bang), hidden, value)
    # A transparent element can still identify a form, but a non-rendered
    # subtree cannot. Prefer the stronger reason if both are present.
    reason = next((key for key in ("display", "visibility", "opacity")
                   if key in rules and rules[key][1]), None)
    return reason, rules["display"][2] if "display" in rules else None


# Both hide the ink, not the element’s place in the flow. A hidden attribute
# or display:none instead removes the entire subtree from the layout.
_IN_LAYOUT = {None, "opacity", "visibility"}


def _layout(tag):
    """Return the exclusion reason and whether a text boundary survives."""
    if tag.name in {"script", "style", "noscript", "template"} or tag.has_attr("hidden"):
        return "hidden", False
    # A native hidden input has no box, even when scanning a form before
    # pruning its controls. It cannot break an inline word or sentence.
    if tag.name == "input" and re.fullmatch("hidden", tag.get("type", ""), re.ASCII | re.I):
        return "hidden", False
    reason, display = _style_layout(tag["style"]) if tag.has_attr("style") else (None, None)
    block = tag.name in _BLOCKS
    if display in _DISPLAY:
        block = not display.startswith(("inline", "-webkit-inline", "ruby")) and display != "contents"
    return reason, block and reason in _IN_LAYOUT


def _separates_text(tag):
    """An inline wrapper can contain a block. Only inspect rendered descendants."""
    stack = [tag]
    while stack:
        node = stack.pop()
        reason, block = _layout(node)
        if block:
            return True
        if reason in _IN_LAYOUT:
            stack.extend(child for child in node.contents if isinstance(child, Tag))
    return False


def remove_control(tag):
    """Discard the label, retaining the same boundary as visible_text."""
    if _separates_text(tag):
        tag.replace_with(Tag(name="br"))
    else:
        tag.decompose()


def remove_hidden(root):
    """Keep a transparent block's layout without retaining its text."""
    for tag in root.find_all(True):
        if tag.parent is not None and _layout(tag)[0]:
            remove_control(tag)


def _text_runs(root, skip_blocks=(), *, include_transparent=False, skip_controls=False):
    """Join source text first. Only block boundaries interrupt an inline run."""
    parts = []
    stack = [None, root] if root else []
    while stack:
        node = stack.pop()
        if type(node) is NavigableString:  # exclude comments and script data
            parts.append(node)
            continue
        if node is not None:
            if not isinstance(node, Tag):
                continue
            reason, boundary = _layout(node)
            if reason and not (include_transparent and reason in _IN_LAYOUT):
                if _separates_text(node):
                    stack.append(None)
                continue
            # Keep a boundary at omitted controls and separate citation blocks.
            omitted = node.name in skip_blocks or (skip_controls and _is_control(node))
            if node is root or not omitted:
                if boundary:
                    stack.append(None)  # flush on exit as well as entry
                stack.extend(reversed(node.contents))
                if not boundary:
                    continue
        if parts:
            yield parts
            parts = []


def _copy_blocks(root, skip_blocks=(), *, masks=None, **options):
    for run in _text_runs(root, skip_blocks, **options):
        text = "".join(masks.get(id(node), node) for node in run) if masks else "".join(run)
        block = re.sub(r"[ \t\n\r\f]+", " ", text).strip(" ")
        if block:
            yield block


def visible_text(root, *, skip_blocks=(), masks=None, preserve_blocks=False):
    blocks = _copy_blocks(root, skip_blocks, masks=masks)
    return join_blocks(blocks) if preserve_blocks else " ".join(blocks)


def _content_blocks(body, *, local, gate, login, masks=None):
    """Use the same paragraph and sentence boundaries for admission and evidence."""
    if not body:
        return
    # A local control alone can coexist with short copy. A separate flow
    # instruction raises the evidence requirement, just like a gate title.
    restricted = gate or login or (local and any(
        _flow_sentence(s) for b in _copy_blocks(body) for s in _sentences(b)))
    if restricted:
        for tag in body.select("h1,h2,h3,h4,h5,h6,button,label"):
            tag.replace_with(Tag(name="br"))
    main = body.find("main") or body.find("article") or body
    views = _copy_blocks(main, masks=masks) if masks else None
    for block in _copy_blocks(main):
        view = next(views) if views else block
        if local or gate or login:
            view = without_instructions(block, view)
            block = without_instructions(block)
        if restricted and (len(re.findall(r"[^\W\d_]+", block)) < 3
                           and len(re.findall(r"[\u3400-\u9fff]", block)) < 6):
            continue
        if block:
            yield view


def _transparent_verification(body):
    """Read only a form signal. Never return invisible copy as evidence text."""
    for form in body.find_all("form"):
        reasons = {_layout(node)[0] for node in (form, *form.parents)}
        if reasons - _IN_LAYOUT:
            continue
        # The label may also be transparent inside a visible form. Recover
        # only labels that still occupy layout, never hidden or display:none content.
        label = " ".join(_copy_blocks(form, _FIELD_VALUES, include_transparent=True))
        if _INSTRUCTIONS.search(label) and (
                any(reasons) or label != visible_text(form, skip_blocks=_FIELD_VALUES)):
            return True
    return False


def prepare_body(root, *, keep_headings=False):
    """Retain a non-text signal before pruning the document or body copy."""
    transparent = bool(root and _transparent_verification(root))
    if root:
        remove_hidden(root)
    body = root.body if isinstance(root, BeautifulSoup) else root
    if not body:
        return "", False, False, False
    login = bool(body.select_one('input[type="password"]'))
    visible = visible_text(body, preserve_blocks=True)
    # A note may be direct form text or split across inline nodes. Look for
    # it before narrowing the form to independent prose, excluding captions
    # and field values. The note alone cannot establish a verification gate.
    setup = transparent and any(
        _WAIT_NOTE.fullmatch(s.strip()) or _FLOW_NOTE.search(s)
        for block in _copy_blocks(body, skip_controls=True) for s in _sentences(block))
    local = _separate_controls(body, keep_headings)
    return visible, login, local, setup


def visible_excerpt(body, title):
    """Filter controls only on a private copy of the body."""
    masks = reference_nodes(body)
    _, login, local, setup = prepare_body(body)
    gate = bool(_INSTRUCTIONS.search(title) or _INSTRUCTIONS.search(visible_text(body)))
    blocks = _content_blocks(body, local=local or setup, gate=gate, login=login, masks=masks)
    return display_text("\n".join(blocks))[:1200]


def _independent_copy(body, *, gate, local, login):
    # Unbounded prompts leave adjacent notes ambiguous. A local widget alone
    # does not impose a minimum article length on an otherwise ordinary page.
    if not body or (gate and not local):
        return False
    return any(_content_blocks(body, gate=gate, login=login, local=local))


NOTICE_REASONS = {"denied": "页面明确提示拒绝访问且无权查看",
                  "limited": "页面明确提示请求过多且已超限"}


# Consume only known notice clauses. Unmatched prose (including a tutorial
# quoting the complete message) prevents a page-level refusal classification.
_NOTICE_PART = re.compile(
    r"(?P<deny>(?:http )?(?:403 )?access denied)"
    r"|(?P<permission>you (?:currently )?(?:do not|don t) (?:currently )?have permission "
    r"to access this (?:page|resource|site|url))"
    r"|(?P<limit>(?:http )?(?:429 )?too many requests)"
    r"|(?P<quota>rate limit exceeded|you have exceeded (?:the |your )?rate limit)"
    r"|(?P<retry>(?:please )?(?:try again|retry) (?:later|in \d+ (?:seconds?|minutes?)))"
    r"|(?P<reference>(?:reference|request) (?:id|number) \w+)"
)


def restriction_notice(text, title="", *, extracted=False):
    """Require both the notice and its explanation, in either order."""
    def words(value):
        if not isinstance(value, str):
            return ""
        # Keep an opaque reference as one token. Never return it as evidence.
        value = _REFERENCE.sub(r"\1 id", _reference_text(value.casefold()))
        return " ".join(re.findall(r"\w+", value))

    body, heading = words(text), words(title)
    if not body:
        return None
    forms = [body, heading + " " + body]
    if extracted and heading and body.startswith(heading + " "):
        forms.append(body[len(heading) + 1:])
    for copy in forms:
        parts = set()
        pos = 0
        while pos < len(copy):
            match = _NOTICE_PART.match(copy, pos)
            if not match or copy[match.end():match.end() + 1] not in ("", " "):
                break
            parts.add(match.lastgroup)
            pos = match.end() + 1
        else:
            parts.difference_update(("reference", "retry"))
            if parts == {"deny", "permission"}:
                return "denied", NOTICE_REASONS["denied"]
            if parts == {"limit", "quota"}:
                return "limited", NOTICE_REASONS["limited"]
    return None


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
    refresh = [m.get("content", "") for m in doc.find_all("meta")
               if m.get("http-equiv", "").lower() == "refresh"]
    destinations = [restricted_path(re.split(r";\s*(?:url\s*=\s*)?", value, maxsplit=1,
                                              flags=re.I)[-1].strip(" '\"")) for value in refresh]
    points_to_check = next((path for path in destinations if path and path != "login"), None)
    title = doc.title.get_text(" ", strip=True) if doc.title else ""
    visible, login, local, setup = prepare_body(doc)
    # An embedded verification widget may precede or follow a perfectly readable article.
    # Markers within it are not evidence of a page-level interstitial.
    script = re.search(r"(?:/cdn-cgi/challenge-platform/|_cf_chl_opt\b|cf-challenge-running)", html, re.I)
    remaining = visible_text(doc.body)
    gate = _INSTRUCTIONS.search(title + " " + remaining)
    # Keep the control signal even when a separate setup note remains visible.
    hint = gate or (local and _INSTRUCTIONS.search(visible))
    substantive = False
    if hint or script or login or setup:
        substantive = _independent_copy(doc.body, gate=bool(gate), local=local or setup, login=login)
    notice = restriction_notice(visible, title) if status in (None, 200, 203) else None
    flags = []
    location = restricted_path(headers.get("location"))
    if location and location != "login":
        flags.append("Location 指向验证路径")
        safe["location"] = location
    if points_to_check:
        flags.append("meta refresh → 验证路径 " + points_to_check)
    if hint and (gate or not substantive):
        flags.append(hint.group())
    if setup and not substantive:
        flags.append("透明验证表单与可见操作提示")
    if script:
        flags.append("挑战脚本标记")
    if (safe.get("sg-captcha") or safe.get("cf-mitigated") or points_to_check
            or "location" in safe or (hint and script and not substantive)):
        state = "challenge"
    elif status == 429 or (status == 503 and "retry-after" in safe):
        state = "limited"
    elif notice:
        state, reason = notice
        flags.append(reason)
    elif location == "login" or "login" in destinations or (login and not substantive):
        flags.append("登录限制")
        state = "denied"
    elif not substantive and (hint or script or setup):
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
