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
# Require a marked, long second component. A model, a year or a bare
# number is insufficient to carry an identifier across a full stop.
# Keep the original offsets. A layout break can bisect the letter prefix.
_CONNECTOR = r"[-‐‑‒–—−－﹣:：﹕]"
_DOT = r"[.．﹒․]"
# Inline letters already concatenate. Allow a layout break inside a dotted
# segment, but never consume ordinary words from an intervening image alt.
_SEGMENT = r"[a-z]+(?:\r?\n[a-z]+){0,3}"
# Match spacing in place so a wrap on either side of a separator keeps
# every DOM offset. Do not cross a blank line or strip spaces inside words.
_DOT_GAP = r"[^\S\r\n]*(?:(?:\r\n?|\n)[^\S\r\n]*)?"
_DOTTED_SEGMENT = rf"{_SEGMENT}{_DOT_GAP}{_DOT}{_DOT_GAP}"
_TAGGED = (rf"(?:[a-z](?:\s*[a-z]){{0,31}}(?:\s*{_DOT})?\s*|"
           rf"(?:{_DOTTED_SEGMENT}){{2,4}})\d{{6,}}(?!\d)")
_PAIR_CORE = rf"(?<!\d)\d{{6,}}\s*{_CONNECTOR}\s*(?P<tail>{_TAGGED})"
_REPEAT = re.compile(r"(?<![a-z])" + _PAIR_CORE, re.I)
_CANDIDATE = re.compile(_PAIR_CORE, re.I)
_PAIR = r"(?<![a-z])" + _PAIR_CORE + r"(?![a-z])"
_PROJECTION = re.compile(r"(?m)^[^\S\n]*(?:[a-z]+\s*|(?:[a-z]+\.\s*){1,4})\d{6,}\b", re.I)
_REFERENCE = re.compile(
    r"\b((?:reference|request)\s+(?:id|number))\b"
    # A sentence ending in the label cannot claim the next block.
    # Leave padding after a hash available to the marked-prefix rule.
    r"(?:\s*[:：﹕#][\s:：﹕#]*?|[^\S\r\n]+(?=[\w.:-]*\d))"
    r"(?P<value>"
    rf"{_PAIR}|"
    # A full stop may end a sentence. Across blocks, accept only a marked
    # alphabetic prefix and a separate, long numeric line as a dotted ID.
    r"(?<=#)[^\S\r\n]*[a-z]+\.[^\S\r\n]*\r?\n\s*\d{6,}(?=\.?[^\S\r\n]*(?:\r?\n|\Z))"
    # A wrapped continuation needs a digit, possibly after another segment.
    # Stop before a new sentence instead of accepting an arbitrary next word.
    r"|\w+(?:[.:-]\w+|(?:\s+[-:]\s*|[-:]\s+)"
    # A dot may join consecutive segments but cannot introduce a new line.
    r"(?=(?:[a-z_]+(?:\.|\s*[-:]\s*))*[a-z_]*\d)\w+)*"
    r")", re.I)


# Real block boundaries only. The right context is a lookahead, so the
# punctuation and every subsequent character retain their original offsets.
_FIELD_START = r"^[^\S\r\n]*(?:reference|request)[^\S\r\n]+(?:id|number)[^\S\r\n]*\r?\n"
_FIELD_END = (r"[^\S\r\n]*(?:\r?$|[!?！？。|;；]|[,，](?!\d)|[({\[（【“‘\"']|"
              r"[^\w\s]+(?=\s|$|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]))")
_FIELD_LABEL = re.compile(
    _FIELD_START + rf"(?=\s*(?:{_PAIR}(?={_FIELD_END})"
    rf"|(?=[\w.:-]*\d)\w+(?:[.:-]\w+)*{_DOT}?[^\S\r\n]*\r?$))", re.I | re.M)
_FIELD_PAIR = re.compile(_FIELD_START + rf"(?=[^\S\r\n]*(?P<pair>{_PAIR_CORE}))", re.I | re.M)
_CLEAR_END = re.compile(rf"(?:{_FIELD_END}|\s)", re.M)
_EXTENSION = re.compile(rf"{_DOT}(?:[a-z]+{_DOT})*[a-z]*\d", re.I)
_LABELLED_PAIR = re.compile(
    r"\b(?:reference|request)\s+(?:id|number)\b(?:\s*[:：﹕#][\s:：﹕#]*|[ \t]+|[ \t]*\r?\n[ \t]*)"
    rf"(?P<pair>{_PAIR_CORE})", re.I)


def _copies(values, starts=(), *, positions=None):
    """Only complete copies with two independent edges can corroborate a label."""
    result = set()
    for value in values:
        if not isinstance(value, str):
            continue
        for hit in _CANDIDATE.finditer(value):
            start, end = hit.span()
            # The core already excludes numeric extensions across inline nodes.
            if _model_edge(hit):
                continue
            if start and start not in starts and re.match(r"\w", value[start - 1]):
                continue
            if end in starts or _CLEAR_END.match(value, end):
                key = _pair_key(hit[0])
                result.add(key)
                if positions is not None:
                    positions.setdefault(key, set()).add(start)
    return result


def _reference_text(text, copies=()):
    """Replace one newline only when the next block supplies a field."""
    text = _FIELD_LABEL.sub(lambda match: match[0][:-1] + ":", text)
    if not _FIELD_PAIR.search(text):
        return text
    bounded = _copies((text,)).union(copies)

    def confirm(match):
        end = match.end("pair")
        # A directly joined word or a further numbered segment isn't a
        # sentence boundary, even if a shorter ID occurs elsewhere.
        if (_pair_key(match["pair"]) in bounded
                and re.match(r"(?:[^\S\r\n]+(?=[^\W\d_])|[^\S\r\n]*[^\w\s])", text[end:])
                and not _EXTENSION.match(text, end)):
            return match[0][:-1] + ":"
        return match[0]

    return _FIELD_PAIR.sub(confirm, text)


def join_blocks(blocks):
    """Keep boundaries that a later serialization could mistake for an ID."""
    text = "\n".join(blocks)
    flat = text.replace("\n", " ")
    return text if _REFERENCE.search(flat) else flat


def _pair_key(value):
    # Only a complete numeric pair can license a punctuation variant.
    # Do not collapse dots within a multi-segment prefix or a standalone tail.
    compact = re.sub(r"\s+", "", value)
    pair = re.sub(_DOT, ".", re.sub(_CONNECTOR, "-", compact, count=1))
    return re.sub(r"^(\d+-[a-zA-Z]+)\.(\d+)$", r"\1\2", pair).casefold()


def reference_tails(text, copies=()):
    """Store exact continuations and complete identities in this document only."""
    known = set()
    for match in _REFERENCE.finditer(_reference_text(text, copies)):
        if match["tail"]:
            known.update((_pair_key(match["value"]), "".join(match["tail"].split())))
    return known


def _mask(text):
    return re.sub(r"\S", lambda _: "\0", text)


def _model_edge(match):
    """Punctuation connects model segments only between word characters."""
    text = match.string
    return (re.search(r"\w[.-]\Z|_\Z", text[max(0, match.start() - 2):match.start()])
            or re.match(r"[.-]\w|_", text[match.end():match.end() + 2]))


def _annotations(match):
    """Use adjacent words exactly, never a substring of a longer model."""
    text = match.string
    left = re.search(r"[a-zA-Z0-9]+\Z", text[max(0, match.start() - 128):match.start()])
    right = re.match(r"[a-zA-Z0-9]+", text[match.end():match.end() + 128])
    return left and left[0], right and right[0]


def _joined_prose(suffix):
    prose = re.match(r"[^\W\d_]+\s+(?:[^\W\d_]+\b|[12]\d{3}\s+[^\W\d_]+\b)", suffix)
    return prose and prose[0]


def boundary_text(text, starts, known, copies=None):
    """Collect DOM evidence for both ends before projecting flattened fields.

    A boundary alone never licenses masking. Require the complete labelled
    key separately, and keep decimal runs intact even across node breaks.
    """
    # Use the original offsets for both edges. Only the matching view gets
    # a sentinel. Node content is always recovered from the original string.
    bounded = _copies((text,), starts) if copies is None else copies
    joins = set()
    for label in _LABELLED_PAIR.finditer(text):
        end = label.end("pair")
        # A word joined to the last digit needs a separate exact copy and
        # continuing prose. An isolated model suffix is insufficient.
        prose = _joined_prose(text[end:])
        if not prose:
            continue
        key = _pair_key(label["pair"])
        # The excerpt is a separate copy of the body without the head.
        # Carry only this labelled boundary, never a free-standing suffix.
        proof = ("joined", key, prose)
        if key in bounded or proof in known:
            known.add(proof)
            joins.add(end)

    chars = None
    for match in _CANDIDATE.finditer(text):
        if _model_edge(match):
            continue
        left, right = _annotations(match)
        if ((left and match.start() not in starts)
                or (right and match.end() not in starts and match.end() not in joins)):
            continue
        key = _pair_key(match[0])
        if left:
            known.add(("before", key, left))
        if right:
            if match.end() in starts:
                known.add((key, right))
            # Let a label end at this boundary without shifting any offsets.
            if chars is None:
                chars = list(text)
            chars[match.end()] = "|"
    return text if chars is None else "".join(chars)


def _repeats(text, tails, *, wraps=()):
    if not tails:
        return text
    # A standalone continuation may echo an entire field. Do not treat a
    # word in a model description, or a suffix of a longer pair, as a field.
    def echo(match):
        key = "".join(match[0].split())
        if key not in tails:
            return match[0]
        after = match.string[match.end():]
        if not re.match(r"[^\S\n]*(?:\n|$)", after) and ("echo", key) not in tails:
            return match[0]
        return _mask(match[0])

    # A complete explicit field can attest a single identifier as well.
    # Keep that evidence separate from pair tails. Never match inside a
    # different pair, a model, or a longer dotted or hyphenated token.
    singles = {v[1] for v in tails if isinstance(v, tuple) and v[0] == "single"}

    # An extended field licenses only the entire token. Resolve these
    # copies before the ordinary pair scan can split off the suffix.
    extended = {v[1] for v in tails if isinstance(v, tuple) and v[0] == "extended"}
    if extended:
        pieces = []
        offset = 0
        for match in _CANDIDATE.finditer(text):
            start, end = match.start(), _extension_end(text, match, wraps, extended)
            if end == match.end() or start < offset:
                continue
            value = text[start:end]
            if (_field_key(value) in extended
                    and not re.search(r"\w(?:[.-])?\Z", text[max(0, start - 2):start])
                    and not re.match(r"(?:[.-])?\w", text[end:end + 2])):
                pieces.extend((text[offset:start], _mask(value)))
                offset = end
        if pieces:
            text = "".join(pieces) + text[offset:]

    def partial(start, end):
        value = _PROJECTION.sub(echo, text[start:end])
        if not singles:
            return value
        return _TOKEN_COPY.sub(lambda m: _mask(m[0]) if m[0] in singles else m[0], value)

    offset, parts = 0, []
    for match in _CANDIDATE.finditer(text):
        key = _pair_key(match[0])
        # A confirmed single may end the preceding block. Do not let
        # a speculative pair consume it or part of the next field.
        if singles and key not in tails and "\n" in match[0]:
            first = match[0].partition("\n")[0].rstrip()
            if first.rstrip(".") in singles:
                continue
        parts.append(partial(offset, match.start()))
        left, right = _annotations(match)
        if right and ("joined", key, _joined_prose(text[match.end():])) in tails:
            right = None
        confirmed = (key in tails and not _model_edge(match)
                     and (not left or ("before", key, left) in tails)
                     and (not right or (key, right) in tails))
        parts.append(_mask(match[0]) if confirmed else match[0])
        offset = match.end()
    parts.append(partial(offset, len(text)))
    return "".join(parts)


_INLINE_LABEL = re.compile(r"(?:reference|request)[^\S\r\n]+(?:id|number)", re.I)


_HASHES = r"[#＃﹟](?:\s*[#＃﹟])?"
_MARKER = rf"(?:{_HASHES}(?:\s*[:：﹕])?|[:：﹕](?:\s*{_HASHES})?)"


def _field_label(tag):
    # Whitespace disappears only inside an independently bounded label.
    name = "".join(visible_text(tag).split())
    return re.fullmatch(rf"(?:reference|request)(?:id|number){_MARKER}?", name, re.I)


_DECORATIONS = {"(": ")", "[": "]", "（": "）", "【": "】", "［": "］"}


_SINGLE = re.compile(r"(?=[\w.-]*\d)\w+(?:[.-]\w+)*")
_TOKEN_COPY = re.compile(r"(?<![\w-])(?<!\w\.)\w+(?:[.-]\w+)*(?![\w-]|\.\w)")
_FIELD_PREFIX = re.compile(rf"\s*(?P<outer>{_MARKER}\s*)?(?P<opening>[（(【［\[])?\s*"
                           rf"(?(outer)|(?:{_MARKER}\s*)?)")


# Unlike an ordinary prose match, a uniquely bound field may own further
# connected segments. Keep the spelling of every segment in its copy key.
_EXTENDED_COPY = re.compile(_PAIR_CORE + r"(?:[._-]\w+)+", re.I)


def _field_key(value):
    return "".join(value.split())


def _soft_wraps(nodes):
    """Locate layout newlines produced by br, never sibling block boundaries."""
    def owner(n):
        return next((p for p in n.parents
                     if p.name in ("label", "output") or _layout(p)[1]), None)

    previous = None
    for pos, node in nodes:
        if isinstance(node, NavigableString) and previous is not None and pos == end + 1:
            # A break may be nested inside emphasis on either side.
            for item in node.previous_elements:
                if item is previous or isinstance(item, NavigableString):
                    break
                if item.name == "br":
                    if owner(previous) is owner(node):
                        yield end
                    break
                if item.name in ("img", "label", "output") or _layout(item)[1]:
                    break
        previous = node if isinstance(node, NavigableString) else None
        if previous is not None:
            end = pos + len(node)


def _extension_end(fragment, pair, wraps, known, closing=None):
    """Walk token edges in original coordinates, including explicit br gaps.

    First collect the possible endings. A closing marker or an independent
    complete copy disambiguates where prose begins. Never collapse ordinary
    spaces, block boundaries, or text from a different target.
    """
    start, end = pair.span()
    pos = end
    edges = []
    need_word = False
    while pos < len(fragment):
        # A single layout gap may include several indented blank lines.
        # Check every newline against the original node offsets. A block
        # transition ends the run even when the preceding break was soft.
        after = pos
        while (gap := _WRAP_GAP.match(fragment, after)):
            if fragment.index("\n", after, gap.end()) not in wraps:
                break
            after = gap.end()
        if after != pos:
            if not need_word and pos > pair.end():
                edges.append((pos, after))
            pos = after
            if pos == len(fragment):
                break
        if not need_word and fragment[pos] in ".-_":
            need_word = True
            pos += 1
            continue
        if pos == pair.end() or (end == pair.end() and not need_word):
            break
        word = _EXTENSION_WORD.match(fragment, pos)
        if not word:
            break
        end = pos = word.end()
        need_word = False

    if not edges:
        return end
    if closing and fragment[end:].lstrip().startswith(closing):
        return end

    # Prefer the longest exact spelling at a real wrap. A contiguous
    # extension of an independent model never creates a candidate edge.
    if known:
        for stop in [end, *(i for i, _ in reversed(edges))]:
            if _field_key(fragment[start:stop]) in known:
                return stop
    for stop, after in edges:
        line = fragment[after:].partition("\n")[0]
        first = _EXTENSION_WORD.match(line)
        if not first:
            continue
        rest = line[first.end():]
        # A continuation followed by prose still belongs to the field.
        # Test the words *after* the continuation before testing its line.
        if rest[:1].isspace() and _joined_prose(rest.lstrip()):
            if not first[0].istitle() or rest.lstrip()[:1].isupper():
                continue
        if (_joined_prose(line) or re.fullmatch(r"[.!?。！？](?:\s*|[:：].*)", rest)):
            return stop
    return end


_WRAP_GAP = re.compile(r"[^\S\n]*\n[^\S\n]*")
_EXTENSION_WORD = re.compile(r"[^\W_]+")


def _target_span(fragment, wraps, known):
    """Match a complete value and map its last character to the original run."""
    prefix = _FIELD_PREFIX.match(fragment)
    start = prefix.end()
    pair = _CANDIDATE.match(fragment, start)
    value = pair or _SINGLE.match(fragment, start)
    if not value:
        return None
    end = value.end()
    if pair:
        if any(fragment[pos] == "\n" and pos not in wraps for pos in range(start, end)):
            return None
        end = _extension_end(fragment, pair, wraps, known, _DECORATIONS.get(prefix["opening"]))
    suffix = fragment[end:]
    tail = suffix.lstrip()
    if prefix["opening"]:
        if not tail.startswith(_DECORATIONS[prefix["opening"]]):
            return None
    elif tail and (tail[0] in _DECORATIONS.values()
                   or not (_CLEAR_END.match(suffix) or (pair and _joined_prose(suffix)))):
        return None
    return start, end


def _explicit_fields(root, text, nodes):
    """Resolve visible for/id bindings in the original stream, in either order."""
    labels = root.find_all("label", attrs={"for": True})
    if not labels:
        return {}
    identifiers = {}
    document = next((p for p in root.parents if p.name == "[document]"), root)
    for element in document.find_all(id=True):
        identifiers.setdefault(element["id"], []).append(element)
    targets = set()
    for label in labels:
        choices = identifiers.get(label["for"], ()) if label["for"] else ()
        if (len(choices) == 1 and _field_label(label)
                and not any(_layout(parent)[0] for parent in label.parents)):
            targets.add(id(choices[0]))

    # A target's visible descendants occupy a contiguous range. Slice first
    # so neither a preceding digit nor a following sibling can extend it.
    bounds = {}
    if targets:
        for pos, node in nodes:
            if not isinstance(node, NavigableString):
                continue
            for parent in node.parents:
                if id(parent) in targets:
                    bounds.setdefault(id(parent), [pos, pos])[1] = pos + len(node)
    linked = {}
    if not bounds:
        return linked
    wraps = set(_soft_wraps(nodes))
    # Confirmation is local to this visible document. Do not count a
    # truncated first line of a bound target as its own complete copy.
    known = {m[0] for m in _EXTENDED_COPY.finditer(text)
             if not _model_edge(m) and not any(_annotations(m))
             and m.end() not in wraps and not any(a <= m.start() < b for a, b in bounds.values())}
    for left, right in bounds.values():
        local = {pos - left for pos in wraps if left <= pos < right}
        span = _target_span(text[left:right], local, known)
        if not span:
            continue
        start = left + span[0]
        # Inspect the complete candidate even if a layout break split
        # its prefix. A dotted tail outside the field belongs to neither
        # side. A full stop in a later sentence cannot extend the ID.
        if re.search(rf"{_DOT}\s*\Z", text[left:right]):
            continuation = _CANDIDATE.match(text, start)
            if continuation and continuation.end() > right:
                continue
        linked[start] = left + span[1]
    return linked


def association_text(root, text, nodes, rejected=None):
    """Explicit bindings precede adjacency. Keep offsets and reject false links."""
    if not nodes or root is None or not root.find(["label", "output"]):
        return text, {}
    from bisect import bisect_right

    offsets = [pos for pos, _ in nodes]
    linked = _explicit_fields(root, text, nodes)
    chars = list(text)
    for pair in _CANDIDATE.finditer(text):
        start, end = pair.span()
        if start in linked:
            continue
        label_end = start
        while label_end and (text[label_end - 1].isspace() or text[label_end - 1] in ":：﹕#"):
            label_end -= 1
        if not label_end:
            continue
        previous = nodes[bisect_right(offsets, label_end - 1) - 1][1]
        label = previous.find_parent("label", attrs={"for": True})
        value = nodes[bisect_right(offsets, start) - 1][1]
        last = nodes[bisect_right(offsets, end - 1) - 1][1]
        if label is None:
            # An independent field label immediately before a semantic
            # output also identifies the value in the absence of a copy.
            output = value.find_parent("output")
            if output is None:
                continue
            # Ascend through inline emphasis to the complete sibling field.
            # Never consume an ancestor shared with the value.
            label = next((parent for parent in previous.parents
                          if parent.parent is output.parent), None)
            if label is None or label is output:
                continue
            if (not label.find("label", attrs={"for": True}) and _field_label(label)
                    and any(t is output for t in last.parents)
                    and "".join(output.get_text().split()).startswith("".join(pair[0].split()))):
                # Adjacency alone still requires the ordinary end boundary.
                linked[start] = None
                continue
        if _field_label(label):
            # A second recognizer must not re-infer the rejected association.
            chars[label_end - 1] = "|"
            if rejected is not None:
                rejected.add(_pair_key(pair[0]))
    # A for-label is never an invitation to consume unrelated following
    # prose. Break the matching view only. Original node offsets stay intact.
    captions = {id(n) for label in root.find_all("label", attrs={"for": True})
                if _field_label(label) for n in label.strings}
    for pos, node in nodes:
        if id(node) in captions:
            chars[pos:pos + len(node)] = "|" * len(node)
    return "".join(chars), linked


def _inline_fields(text, nodes, positions, external, tails, linked_starts):
    """Return spans licensed by adjacent, independent label and value nodes."""
    offsets = {pos: i for i, (pos, _) in enumerate(nodes)}
    for start, end in linked_starts.items():
        if end is not None:
            value = text[start:end]
            if _CANDIDATE.fullmatch(value):
                tails.add(_pair_key(value))
            elif _EXTENDED_COPY.fullmatch(_field_key(value)):
                tails.add(("extended", _field_key(value)))
            else:
                tails.add(("single", value))
            yield start, end
    for pair in _CANDIDATE.finditer(text):
        start, end = pair.span()
        if linked_starts.get(start) is not None:
            continue
        linked = start in linked_starts
        if not linked and not offsets.get(start):
            continue
        prefix = text[text.rfind("\n", 0, start) + 1:start]
        if not linked and not _INLINE_LABEL.fullmatch(prefix.lstrip()):
            continue
        if not linked:
            i = offsets[start]
            if nodes[i - 1][1].parent is nodes[i][1].parent:
                continue
        key = _pair_key(pair[0])
        # The excerpt is parsed again without the document head. Carry a
        # corroborated field across that boundary only with its exact label.
        proof = ("inline", prefix.strip(), key)
        repeated = proof in tails or key in external or bool(positions.get(key, set()) - {start})
        if not linked and not repeated:
            continue
        if (end not in offsets and not _CLEAR_END.match(text, end)
                and not (repeated and _joined_prose(text[end:]))):
            continue
        if repeated:
            tails.add(proof)
        tails.add(key)
        yield start, end


def reference_nodes(root, *, tails=None, copies=(), rejected=None):
    """Map visible reference spans back to text nodes before extracting fields.

    Inline nodes concatenate, while blocks contribute a newline. Retain offsets
    within each node so unrelated occurrences of the same digits stay intact.
    """
    nodes, parts, offset = [], [], 0
    images = []
    for run in _text_runs(root, include_images=True):
        for node in run:
            if isinstance(node, Tag):
                images.append((offset, node))
                continue
            nodes.append((offset, node))
            parts.append(node.replace("\n", " ").replace("\r", " "))
            offset += len(node)
        parts.append("\n")
        offset += 1

    text, linked = association_text(root, "".join(parts), nodes, rejected)
    if tails is None:
        tails = set()
    starts = {pos for pos, _ in nodes}
    positions = {}
    external = set(copies)
    copies = _copies((text,), starts, positions=positions).union(external)
    # Image captions can corroborate a copy, but are independent fields.
    external.update(_copies(image["alt"] for _, image in images))
    bounded = copies | external
    inline = list(_inline_fields(text, nodes, positions, external, tails, linked))
    matching = boundary_text(text, starts, tails, bounded)
    tails.update(reference_tails(matching, copies))
    masked = {}
    # An alt is a separate field. A boundary prevents a complete ID from
    # consuming a neighbouring year or model. Only a marked continuation
    # or an exact, adjacent numeric echo supplies context for bare digits.
    for pos, image in images:
        alt = image["alt"]
        prefix = matching[max(0, pos - 256):pos] + "\n"
        for match in _REFERENCE.finditer(_reference_text(prefix + alt)):
            start, end = match.span("value")
            if end <= len(prefix):
                if match["tail"] and not prefix[end:].strip() and re.fullmatch(r"\d{6,}", alt):
                    if re.search(r"\d+$", match["tail"])[0] == alt:
                        masked[id(image)] = _mask(alt)
                continue
            if start < len(prefix) and not match["tail"]:
                continue
            left, right = max(0, start - len(prefix)), end - len(prefix)
            alt = alt[:left] + _mask(alt[left:right]) + alt[right:]
            masked[id(image)] = alt
            if match["tail"]:
                tails.update((_pair_key(match["value"]), "".join(match["tail"].split())))
    for _, image in images:
        alt = _repeats(masked.get(id(image), image["alt"]), tails)
        if "\0" in alt:
            masked[id(image)] = display_text(alt)

    # Keep a length-preserving view for passage slicing, including repeats
    # before the first label and inline fragments split over multiple nodes.
    view = _REFERENCE.sub(lambda m: m[0][:-len(m["value"])] + _mask(m["value"]),
                          _reference_text(matching, copies))
    wraps = set(_soft_wraps(nodes)) if any(
        isinstance(t, tuple) and t[0] == "extended" for t in tails) else ()
    view = _repeats(view, tails, wraps=wraps)
    for start, end in inline:
        view = view[:start] + _mask(view[start:end]) + view[end:]
    for pos, node in nodes:
        segment = view[pos:pos + len(node)]
        if "\0" in segment:
            masked[id(node)] = "".join("\0" if ch == "\0" else node[i] for i, ch in enumerate(segment))
    return masked


def display_text(text):
    return re.sub(r"\x00+", "[redacted]", text)


def label_text(tag, separator="", *, masks=None):
    """Preserve inline boundaries in labelled references until serialization."""
    if tag.find("label", attrs={"for": True}):
        return display_text(visible_text(tag, masks=masks, preserve_blocks=True))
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


TEXT_META = frozenset(("description", "og:description", "twitter:description",
                       "og:title", "twitter:title"))


def _head_text(soup):
    for title in soup.select("head title"):
        yield title.get_text()
    for meta in soup.find_all("meta", content=True):
        if (meta.get("name") or meta.get("property") or "").lower() in TEXT_META:
            yield meta["content"]


def document_references(soup, *, rejected=None):
    """Resolve a single document's sources before projecting any field."""
    tails = set()
    for text in _head_text(soup):
        tails.update(reference_tails(text))
    # A heading echoed verbatim by the document's title
    # also identifies its leading copy in a flattened excerpt.
    if soup.title and soup.body and _PROJECTION.fullmatch(soup.title.get_text(strip=True)):
        title = soup.title.get_text(strip=True)
        if title and any(h.get_text(strip=True) == title for h in soup.body.find_all("h1")):
            tails.add(("echo", title))
    copies = _copies(_head_text(soup))
    masks = reference_nodes(soup.body, tails=tails, copies=copies, rejected=rejected)
    # The legacy text_content view includes every title, even on malformed pages.
    for title in soup.select("head title"):
        masks.update(reference_nodes(title, tails=tails))
    return masks, tails


def page_tails(page):
    """Recover the evidence from one saved response, before slicing excerpts."""
    meta = page.get("meta_tags")
    fields = [page.get(k) for k in ("title", "description", "text_content", "visible_excerpt")]
    if isinstance(meta, dict):
        fields.extend(v for k, v in meta.items() if isinstance(k, str) and k.lower() in TEXT_META)
    headings = page.get("h1_tags")
    copies = _copies(fields + (headings if isinstance(headings, list) else []))
    tails = set()
    for text in fields:
        if isinstance(text, str):
            matching = boundary_text(text, (), tails, copies)
            tails.update(reference_tails(matching, copies))
    html = page.get("html")
    if isinstance(html, str) and html:
        # Some older records retain markup instead of extracted body fields.
        rejected = set()
        _, embedded = document_references(BeautifulSoup(html, "lxml"), rejected=rejected)
        # A flattened excerpt cannot re-establish a link the DOM contradicts.
        # An independent positive in this same document still takes priority.
        tails.difference_update(rejected)
        tails.update(embedded)
    else:
        # Legacy headings have no node map. Only infer an adjoining word
        # when both the saved heading and the body attest the same copy.
        body = page.get("text_content") or ""
        for heading in (page.get("h1_tags") or ()) if isinstance(body, str) else ():
            if not isinstance(heading, str) or not heading or heading not in body:
                continue
            for match in _REPEAT.finditer(heading):
                word = re.match(r"[A-Z][a-z]+\b", heading[match.end():])
                if word and _pair_key(match[0]) in tails:
                    tails.add((_pair_key(match[0]), word[0]))
    return tails


def redact_text(text, tails=()):
    value = _REFERENCE.sub(r"\1 [redacted]", _reference_text(text))
    return display_text(_repeats(value, tails)) if tails else value


def contains_reference(text):
    """Check raw markup and joined inline text without changing the response."""
    # Keep even ambiguous, unseparated labelled pairs in memory only.
    # This precaution is not evidence for removing text from a report.
    if _FIELD_PAIR.search(text) or _REFERENCE.search(_reference_text(text)):
        return True
    if not ("<" in text or "&" in text):
        return False
    doc = BeautifulSoup(text, "lxml")
    # HTML entities in attributes are decoded only by the DOM parser.
    joined = "\n".join("".join(run) for run in _text_runs(doc.body))
    return bool(_FIELD_PAIR.search(joined)
                or any(_FIELD_PAIR.search(t) or _REFERENCE.search(_reference_text(t))
                       for t in _head_text(doc))
                or document_references(doc)[0] or _REFERENCE.search(doc.get_text("\n")))


def public_data(value, field="", *, tails=(), sources=None):
    """Redact structured references at serialization, after all comparisons."""
    if sources is not None and id(value) in sources:
        # The report knows which response produced this record, even on legacy files.
        tails = sources[id(value)]
    elif isinstance(value, dict) and ("visible_excerpt" in value or "text_content" in value):
        tails = page_tails(value)
    if isinstance(value, dict):
        source = value.get("key") or field
        return {key: public_data(item, source if key == "value" else key, tails=tails, sources=sources)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [public_data(item, field, tails=tails, sources=sources) for item in value]
    if not isinstance(value, str):
        return value
    if field in ("raw", "raw_preview", "__raw_preview", "html") and contains_reference(value):
        return "（含请求或参考编号的原始片段已省略）"
    value = redact_text(value, () if _URL_FIELD.search(str(field)) else tails)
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


def _text_runs(root, skip_blocks=(), *, include_transparent=False, skip_controls=False, include_images=False):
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
            if include_images and node.name == "img" and node.get("alt"):
                parts.append(node)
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
    # Preserve a visible field boundary through plain strings and JSON.
    # Add it only while flattening, after all node-relative masks are known.
    boundaries = set()
    if root:
        for label in root.find_all("label", attrs={"for": True}):
            if _field_label(label):
                visible = [n for run in _text_runs(label) for n in run if n.strip()]
                if visible:
                    boundaries.add(id(visible[-1]))
    for run in _text_runs(root, skip_blocks, **options):
        text = "".join((masks.get(id(node), node) if masks else node)
                       + (" · " if id(node) in boundaries else "") for node in run)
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


def excerpt_prefix(text, limit):
    """Do not turn a different model or extended copy into a shorter ID."""
    if len(text) <= limit:
        return text
    for pair in _CANDIDATE.finditer(text):
        if pair.start() >= limit:
            break
        if pair.end() > limit or (pair.end() == limit and text[limit].isalnum()):
            return text[:pair.start()].rstrip()
    # The cut can also fall in a model suffix after the numeric pair,
    # or in a connected single. Keep the limit without exposing a prefix.
    for token in _TOKEN_COPY.finditer(text):
        if token.start() >= limit:
            break
        if token.end() > limit and re.search(r"\d{6,}", token[0]):
            return text[:token.start()].rstrip()
    return text[:limit]


def visible_excerpt(body, title, *, tails=None):
    """Filter controls only on a private copy of the body."""
    masks = reference_nodes(body, tails=tails)
    _, login, local, setup = prepare_body(body)
    gate = bool(_INSTRUCTIONS.search(title) or _INSTRUCTIONS.search(visible_text(body)))
    blocks = _content_blocks(body, local=local or setup, gate=gate, login=login, masks=masks)
    return excerpt_prefix(display_text("\n".join(blocks)), 1200)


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
    retries = {str(value).strip() for k, v in (headers or {}).items()
               if k.strip().lower() == "retry-after"
               for value in (v if isinstance(v, list) else [v])}
    headers = {k.strip().lower(): str(v).strip().lower() for k, v in (headers or {}).items()}
    headers.pop("retry-after", None)
    if len(retries) == 1:
        headers["retry-after"] = next(iter(retries)).lower()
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
    flags = ["Retry-After 重复值冲突，未采信"] if len(retries) > 1 else []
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
