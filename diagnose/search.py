"""Independent URL evidence for Search. No requests and no site-wide inference."""
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urlsplit, urljoin

from .access import public_url, _CONNECTOR, _PAIR, _TAGGED, _repeats, reference_tails
from .robots import permission


_PARAMETERS = ("max-snippet", "max-image-preview", "max-video-preview", "unavailable_after")


_DIRECTIVE = re.compile(
    r"noindex|index|none|all|nosnippet|nofollow|follow|noarchive|indexifembedded|"
    r"noimageindex|notranslate|nocache|max-(?:snippet|image-preview|video-preview):[a-z0-9-]+"
)


def _scoped_parts(values, headers):
    """Each header line starts a new scope. Parameter names aren't agents."""
    for value in values:
        scope = ""
        for part in str(value).casefold().split(","):
            token = re.sub(r"\s*:\s*", ":", " ".join(part.split()))
            prefix = re.match(r"^([\w*-]+):(.*)$", token) if headers else None
            if prefix and prefix[1] not in _PARAMETERS:
                scope, token = prefix.groups()
            if token:
                # Split a space-delimited directive list only when every
                # item is unambiguous. Keep dates and unknown values intact.
                if headers and " " in token and all(_DIRECTIVE.fullmatch(d) for d in token.split()):
                    for directive in token.split():
                        yield scope, directive
                else:
                    yield scope, token


def robot_header_key(value):
    """Compare complete fields without dropping non-Google scopes or parameters."""
    values = value if isinstance(value, list) else [value]
    return tuple(sorted(set(_scoped_parts(values, True))))


def directives(values, *, headers=False):
    rules = []
    for scope, token in _scoped_parts(values, headers):
        if scope not in ("", "*", "googlebot"):
            continue
        if headers and token in ("index", "all"):
            rules.append(token)
        for directive in re.findall(r"\b(?:noindex|none|nosnippet|indexifembedded)\b|"
                                    r"\bmax-(?:snippet|image-preview|video-preview)\s*:\s*(?:-?\d+|none|large|standard)", token):
            if directive=="none":
                rules.extend(["noindex","nofollow"])
            else:
                rules.append(re.sub(r"\s+","",directive))
    return sorted(set(rules))


def headers_for_search(headers):
    values = []
    for k,v in headers.items():
        if k.strip().lower()=="x-robots-tag":
            values.extend(v if isinstance(v,list) else [v])
    return directives(values, headers=True)


def header_sources(row):
    """Retain independent, normalized observations, including explicitly empty ones."""
    sources = {}
    if isinstance(row.get("headers"), dict):
        sources["原始头"] = headers_for_search(row["headers"])
    if isinstance(row.get("robots_headers"), list):
        sources["解析头"] = directives(row["robots_headers"], headers=True)
    return sources


def preserve_headers(target, raw):
    # Keep only search directives. Never carry raw headers into the report.
    sources = header_sources(raw)
    if "原始头" in sources:
        target["headers"] = {"X-Robots-Tag": sources["原始头"]}
    if "解析头" in sources:
        target["robots_headers"] = sources["解析头"]
    elif "原始头" in sources:
        target["robots_headers"] = sources["原始头"]
        target["derived_search_headers"] = True


def terminal_rules(page, last, *observations):
    sources = {}
    explicit_headers = set()
    rows = [("顶层", page), ("末跳", last)]
    rows.extend((f"访问{i}", row) for i, row in enumerate(observations, 1) if row)
    for prefix, row in rows:
        if isinstance(row.get("headers"), dict):
            explicit_headers.update(robot_header_key(v) for k, v in row["headers"].items()
                                    if k.strip().lower() == "x-robots-tag")
        parsed = row.get("robots_headers")
        if isinstance(parsed, list) and parsed and not row.get("derived_search_headers"):
            explicit_headers.add(robot_header_key(parsed))
        values = header_sources(row)
        # An empty parser default cannot attest that missing raw headers
        # were inspected. Keep explicit or independently observed rules.
        if row.get("derived_search_headers") and values.get("解析头") == values.get("原始头", []):
            values.pop("解析头", None)
        sources.update({prefix + key: rules for key, rules in values.items()})
    rules = sorted({rule for values in sources.values() for rule in values}) if sources else None
    if (observations and not rules and any("headers" not in o for o in observations)
            and not any("headers" in row for _, row in rows)):
        # An empty parser default cannot fill a missing historical response.
        rules = None
    note = ""
    # Missing directives in a partial header map do not assert the opposite.
    explicit = {key: values for key, values in sources.items() if values}
    explicit_headers.discard(())
    if (len(explicit_headers) > 1 or len({tuple(values) for values in explicit.values()}) > 1
            or ("noindex" in (rules or []) and {"index","all"}.intersection(rules))):
        note = "同一终态的响应头记录不一致，核对原始响应。" + "，".join(
            key+"为"+("、".join(values) or "未见指令") for key,values in explicit.items())
    return rules, note


def meta_rules(soup):
    return directives([m.get("content", "") for m in soup.select("meta[name]")
                       if not m.find_parent("template")
                       and m["name"].strip().lower() in ("robots", "googlebot")])


def observed_meta(html):
    """Only explicit positive directives survive an unreadable document."""
    from bs4 import BeautifulSoup
    return meta_rules(BeautifulSoup(html, "lxml")) if html else []


def document_base(soup, url):
    for first in soup.select("base[href]"):
        if first.find_parent("template") or not first["href"].strip():
            continue
        try:
            resolved = urljoin(url, first["href"].strip())
            if public_url(resolved):
                return resolved
        except ValueError:
            pass
    return url


def inline_hidden(style):
    """Only resolve supported inline declarations. External styles still need rendering."""
    from .access import _style_layout, _declarations
    if _style_layout(style)[0]:
        return True
    # Additional rendering evidence only. This never authorizes collection.
    applied = (-1, False)
    for declaration in _declarations(style):
        key, _, value = declaration.lower().partition(":")
        if key.strip() != "content-visibility":
            continue
        value, priority = re.subn(r"!\s*important\s*$", "", value)
        if priority >= applied[0] and value.strip() in {"hidden","visible","auto","initial","unset","inherit","revert","revert-layer"}:
            applied = priority, value.strip() == "hidden"
    return applied[1]


def struck(style):
    # Decorations propagate through descendants. A reset on a child cannot
    # cancel a line drawn by an ancestor. Resolve the cascade on each tag.
    applied = (-1, False)
    from .access import _declarations
    for item in _declarations(style.lower()):
        key, _, value = item.partition(":")
        if key.strip() not in ("text-decoration", "text-decoration-line"):
            continue
        value, priority = re.subn(r"!\s*important\s*$", "", value)
        tokens = value.split()
        if priority < applied[0]:
            continue
        if "line-through" in tokens:
            applied = (priority, True)
        elif value.strip() in ("none", "initial", "unset", "revert", "inherit") or (
                tokens and all(x in ("underline", "overline") for x in tokens)):
            applied = (priority, False)
    return applied[1]


_TERMS = re.compile(
    r"\b(?:quarterly|semiannual(?:ly)?|biweekly|bimonthly)\b|"
    r"(?:\b(?:per|each|every)\s+|/\s*)\d+(?:\.\d+)?[\s-]*(?:hours?|days?|weeks?|months?|years?|quarters?|mo|wk|yr|hrs?)\b|"
    r"\b\d+[- ](?:day|week|month|year|quarter)\s+(?:billing|plan|period|subscription|rate)\b|"
    r"每(?:\d+|[一二三四五六七八九十]+)?(?:季(?:度)?|个月|天|年|周)|季付|"
    r"\b(?:subscription|hourly|nightly|daily|fortnightly|weekly|monthly|yearly|annually|annual|rental|discount|membership|members?|subscribers?)\b|"
    r"\b(?:for|limited to|exclusive to)\s+(?:[\w-]+\s+){0,4}(?:customers|residents|buyers|subscribers)\b|"
    r"\b(?:per|each|every|a|an)\s+(?:hour|day|night|week|fortnight|month|quarter|year)\b|/(?:hr|day|night|wk|fortnight|quarter)\b|每日|每天|每周|每年|日付|周付|"
    r"(?:per\s+|/)\s*(?:mo(?:nth)?|year|week)\b|"
    r"\b(?:for|exclusive to|limited to)\s+(?:(?:new|registered|existing|eligible|verified)\s+)?"
    r"(?:students?|educators?|teachers?|professionals?|seniors?|children|families|employees?|adults?|veterans?|guests?|staff|businesses|teams?|groups?)\b|"
    r"\b(?!(?:regular|standard|normal|retail|list|base|current|everyday)\b)[\w-]+\s+(?:pricing|rates?)\b|"
    r"每晚|每夜|每两周|学生专享|区域价|"
    r"\b(?:customers?|residents?|buyers?|orders?|shipping|market|region|countries)\s+"
    r"(?:only|in|from)|(?:available|valid|ships?)\s+(?:only\s+)?(?:to|in)\b|"
    r"\b(?:[a-z]{2,3}|(?-i:[A-Z][a-z-]+))\s+only\b|订阅|每月|月付|租赁|会员|仅限|地区限定", re.I)
_OLD = ("del", "s", "strike")
_HEADING = ("h1","h2","h3","h4","h5","h6","legend","header")
_CARD = ("article","section","aside","li","table","footer","nav")


# Separate the product and its operating conditions from an offer's market.
# Require positive operating context for every item, even in a list. A
# condition may have several modifiers. Bound the phrase at prepositions,
# conjunctions and transaction words, and require an operating noun at its end.
_MODIFIER = (r"(?!(?:in|for|to|within|only|sales?|orders?|purchases?|sold|billing|"
             r"per|each|every|and|or|from|across|markets?|regions?|available|restricted|limited)\b)"
             r"[a-z]+(?:-[a-z]+)*")
_OPERATING_ITEM = re.compile(
    rf"(?:{_MODIFIER}\s+){{0,4}}"
    r"(?:weather|conditions|rain(?:fall)?|snow(?:fall)?|downpours?|drizzle|ice|heat|fog|"
    r"(?:thunder|hail|snow|rain)?storms?|hail|sleet|mist|humidity|showers?|"
    r"(?:cross|head|tail)?winds?|cold|temperatures?|frost|sun(?:light|shine)?|lightning|"
    r"dew|glare|dust|grit|sand|gusts?|visibility|mud|darkness|smoke|haze|moisture)", re.I)
_USE = (r"for\s+(?:use\s+(?:with|on|as)\s+[\w-]+(?:\s+(?!for\b|in\b|only\b)[\w-]+){0,6}"
        r"|(?:[\w-]+\s+){0,4}use|[a-z-]+ing)")
_ORIGIN = (r"(?:made|built|assembled|designed|manufactured)\s+in\s+"
           r"[\w-]+(?:\s+(?!for\b|only\b|in\b)[\w-]+){0,5}(?:\s*\([a-z]{2,3}\))?")
# Equipment and a design's intended use describe the product. Keep a
# provenance clause separate from any subsequent sale or billing condition.
_EQUIPMENT = re.compile(
    r"(?:vehicles?|cars?|vans?|trucks?|bus(?:es)?|boats?|bicycles?|bikes?|"
    r"devices?|machines?|equipment)", re.I)
_PRODUCT_NOTE = re.compile(rf"(?:{_USE}|{_ORIGIN})", re.I)
_USE_START = re.compile(rf"(?:(?:{_ORIGIN})[\s,;]+|designed\s+)?(?=for\b)", re.I)


_LIST_JOIN = re.compile(r"\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+", re.I)


# In "for use with … in …", a place can be coordinated with an operating
# condition. Check market names independently of title case and word order.
_MARKET_NAME = re.compile(
    r"\b(?:africa|asia|europe|oceania|americas?|eu|eea|emea|apac|uk|usa?|uae|"
    r"united (?:states|kingdom|arab emirates)|great britain|england|scotland|wales|"
    r"argentina|australia|austria|belgium|brazil|bulgaria|canada|chile|china|colombia|"
    r"croatia|cyprus|czech(?:ia| republic)|denmark|egypt|estonia|finland|france|germany|"
    r"greece|hong kong|hungary|iceland|india|indonesia|ireland|israel|italy|japan|kenya|"
    r"korea|latvia|lithuania|luxembourg|malaysia|malta|mexico|netherlands|new zealand|"
    r"nigeria|norway|pakistan|peru|philippines|poland|portugal|romania|russia|saudi arabia|"
    r"singapore|slovakia|slovenia|spain|sweden|switzerland|taiwan|thailand|turkey|ukraine|"
    r"vietnam|regions?|countries|markets?|territories|states?|provinces?|residents?|buyers?|"
    r"customers?|members?|subscribers?)\b", re.I)


_SIZE = r"(?:(?:x{0,4}|[2-9]x)[sl]|m|small|medium|large|(?:extra|[2-9]x)[ -](?:small|large))\b"
_SIZE_UNIT = rf"(?:sizes?(?:\s*[:：]\s*|\s+))?{_SIZE}"
_CARD_KIND = r"(?:credit|debit|bank|prepaid|payment)"
_DETERMINER = r"(?:(?:a|an|the|(?:your|their|our)(?: own)?) )?(?:(?:valid|physical|virtual|original) )*"
# Coordination may share the final noun ("credit, debit and bank cards")
# or repeat the whole equipment phrase. Require an item after every join.
_PAYMENT_CARD = rf"(?:{_CARD_KIND}(?:(?:{_LIST_JOIN.pattern}){_DETERMINER}{_CARD_KIND})* )?cards?"
_CARD_DEVICE = r"(?:readers?|terminals?|holders?|scanners?|machines?|processors?)"
_CARD_ITEM = rf"{_DETERMINER}(?:{_PAYMENT_CARD}(?: {_CARD_DEVICE})?|cash registers?)"
_CARD_EQUIPMENT = re.compile(
    rf"(?:either )?{_CARD_ITEM}(?:(?:{_LIST_JOIN.pattern}){_CARD_ITEM})*", re.I)
_SIZE_LINK = r"(?:\b(?:to|through|thru|up\s+to(?:\s+and\s+including)?)\b|[-–—~～])"
# The annotation can restate the bounds or describe the set they enclose.
# Keep the same units and connectors as the enclosing range. Nothing
# outside the description (including a second clause) is discarded.
_BOUNDS = rf"(?:from\s+)?{_SIZE_UNIT}(?:\s*(?:{_SIZE_LINK}|\band\b)\s*{_SIZE_UNIT})?"
_RANGE_SET = r"(?:(?:both|all|every|each|the\s+two)\s+)?(?:(?:end\s+)?sizes?|end(?:point)?s?)"
_EXTREMES = (r"(?:both\s+)?(?:the\s+)?(?:smallest|minimum|lower)(?:\s+(?:size|limit))?\s+and\s+"
             r"(?:the\s+)?(?:largest|maximum|upper)\s+(?:sizes?|limits?)")
_RANGE_DETAIL = (rf"(?:{_EXTREMES}|(?:(?:both|all|every)\s+)?(?:the\s+)?"
                 rf"(?:(?:(?:full|complete)\s+)?range\s+|sizes?\s+)?{_BOUNDS}(?:\s+sizes?)?|"
                 rf"{_RANGE_SET}(?:\s+in\s+(?:the|this)\s+range|"
                 rf"\s+between\s+{_SIZE_UNIT}\s+and\s+{_SIZE_UNIT})?)")
_RANGE_NOTE = (rf"(?:(?:both\s+)?inclusive(?:\s+of\s+{_RANGE_DETAIL})?|"
               rf"includ(?:e|es|ing)\s+{_RANGE_DETAIL}|"
               rf"{_RANGE_DETAIL}\s+(?:(?:is|are)\s+)?(?:(?:both|all|also)\s+)*"
               rf"(?:inclusive|included)(?:\s+(?:as\s+well|too))?|"
               rf"(?:all|both|every)\s+sizes?(?:\s+from\s+{_BOUNDS})?|"
               rf"(?:size\s+range|sizes?)(?!\s*(?:[:：]|from\b|{_SIZE_UNIT})))")
_SIZE_OPTION = re.compile(
    rf"(?:(?:available\s+(?:in\s+)?)?sizes?(?:\s+range)?(?:\s*[:：]\s*|\s+(?:are\s+)?))?"
    rf"(?:from\s+)?(?P<lower>{_SIZE_UNIT})"
    rf"(?:\s*{_SIZE_LINK}\s*(?P<upper>{_SIZE_UNIT})"
    rf"(?:(?:\s*,\s*|\s+)(?P<note>{_RANGE_NOTE})\b)?)?", re.I)
_SIZE_VALUE = re.compile(rf"\b{_SIZE}", re.I)


def _same_bounds(item):
    # Validate the annotation against this option, before advancing to
    # a different colour or size. Reversed or substituted bounds matter.
    note = item["note"]
    if not note:
        return True
    repeated = _SIZE_VALUE.findall(note)
    if len(repeated) < 2:
        return not repeated or not re.search(r"\brange\b", note, re.I)
    bounds = [_SIZE_VALUE.search(item[key])[0] for key in ("lower", "upper")]
    return [v.casefold() for v in repeated] == [v.casefold() for v in bounds]


_OPTION_SEP = re.compile(r"\s*,\s*plus\s+|" + _LIST_JOIN.pattern + r"|\s*[/&]\s*", re.I)
_VARIANT_ITEM = re.compile(
    r"(?:(?:(?:dark|light|pale|deep|bright|navy|sky|royal|forest|olive|mint|baby|powder|"
    r"midnight|ocean|steel|charcoal|off|ice|rose|pearl|warm|cool|dusty|soft|matte|metallic)[ -])?(?:black|white|gr[ae]y|silver|gold|red|blue|green|orange|yellow|pink|purple|brown|"
    r"beige|navy|teal|violet|ivory|cream|bronze|copper|turquoise|maroon)|"
    r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|multiple|several)"
    r"\s+(?:colou?rs?|sizes?)(?:\s+options?)?)", re.I)


def _variant_note(text):
    # Validate the entire list. In a mixed note, the prefix must be
    # independently recognized as a product description, not a market.
    match = re.fullmatch(r"(?:(.+?)[\s,;.]+)?available\s+in\s+(.+)", text, re.I)
    if not match:
        return False
    # Parentheses may group another option list. Validate its entire
    # contents independently, including after the last color in a series.
    choices = match[2].replace("（", "(").replace("）", ")")
    # Consume each complete range before considering its internal comma
    # or conjunction as a list separator. No unparsed condition is neutral.
    # A complete parenthesized range after a colour starts a new item.
    # A note can attach only to an existing size endpoint.
    choices = re.sub(rf"\b({_SIZE})\s*\(\s*({_RANGE_NOTE})\s*\)", r"\1 \2", choices, flags=re.I)
    # Treat nested option groups as lists, retaining every word. Unmatched
    # delimiters and unrecognized qualifiers cannot license an offer.
    depth = 0
    for char in choices:
        depth += (char == "(") - (char == ")")
        if depth < 0:
            return False
    if depth:
        return False
    choices = choices.replace("(", ", ").replace(")", "").strip()
    pos = 0
    while True:
        item = _SIZE_OPTION.match(choices, pos)
        if item and not _same_bounds(item):
            return False
        if not item:
            item = _VARIANT_ITEM.match(choices, pos)
        if not item:
            return False
        if item.end() == len(choices):
            break
        sep = _OPTION_SEP.match(choices, item.end())
        if not sep:
            return False
        pos = sep.end()
    prefix = match[1]
    return not prefix or (_purpose_or_origin(prefix) and not _TERMS.search(prefix)
                          and not re.search(r"\b(?:orders?|sales?|payments?|billing|shipping|"
                                            r"restricted|limited|available|only|exclusively)\b", prefix, re.I))


# Do not infer a payment obligation from a document, a device or an
# explicitly waived deposit. On the price line only a complete neutral
# clause may be removed; unrecognized text still requires review.
_FUNDS = r"(?:deposits?|pre ?payments?|payments?)"
_DOCUMENT = r"(?:receipts?|guides?|manuals?|calculators?|information|instructions?|identification|assembly)"
_MENTION = rf"(?:(?:a|an|the) )?(?:{_FUNDS} )?(?:{_DOCUMENT}|{_PAYMENT_CARD} readers?)"
_COPULA = r"(?:is|are|was|were|will be|shall be)"
_REQUIRED = r"(?:required|mandatory|compulsory|necessary|payable|needed)"
_NO_FUNDS = r"(?:no|without|not) (?:a )?(?:(?:refundable|security|minimum|cash|initial|advance) )*"
_WAIVER = (rf"(?:(?:{_NO_FUNDS}{_FUNDS} (?:{_COPULA} )?{_REQUIRED})|"
           rf"(?:(?:a|the) )?{_FUNDS}(?: of (?:[a-z]{{3}} )?(?:\d+(?:\.\d+)?|[a-z]+)(?: dollars?| euros?)?)? "
           rf"{_COPULA} (?:not {_REQUIRED}|optional|shown|described|listed)|"
           rf"(?:buyers?|customers?|you) (?:need not|do not need to) (?:pay|provide|make) (?:a )?{_FUNDS})")
_SENDER = r"(?:we|they|(?:(?:the|our|a|your) )?(?:seller|merchant|vendor|carrier|store|warehouse|supplier|shop|(?:delivery )?(?:agent|driver|courier)))"
_CARGO = r"(?:orders?|parcels?|packages?|shipments?|goods|items?|consignments?|products?)"
_DISPATCHED = r"(?:sent|shipped|delivered|dispatched|forwarded|transported|mailed|posted)"
_SEND = rf"(?:sends?|ships?|dispatch(?:es)?|deliver(?:s)?|mails?|posts?|{_DISPATCHED})"
_FROM_ORIGIN = (rf"(?:{_CARGO} (?:is |are )?{_DISPATCHED}|{_SENDER} {_SEND} (?:(?:the|your|a) )?{_CARGO}) "
                r"from (?!(?:buyers?|customers?|members?|residents?)\b)[a-z]+"
                r"(?: (?!(?:to|into|within|only|solely|exclusively|for|with|unless|if|per|each|must|in|at)\b)[a-z]+){0,4}")
_NON_PRICE = re.compile(
    rf"(?:{_WAIVER}|{_MENTION} (?:{_COPULA} (?:{_REQUIRED}|provided|included)|"
    rf"must be (?:shown|presented|provided))|"
    rf"{_FROM_ORIGIN})", re.I)


def _neutral_context(text):
    parts = re.split(r"\s*(?:[,;]|\.(?!\d)|\band\b)\s*", text, flags=re.I)
    return all(_NON_PRICE.fullmatch(part) for part in parts)


def product_note(text):
    text = text.strip().rstrip(".!?。！？:：;；,， ")
    # A plain availability statement carries no buyer/market constraint.
    # Require the entire note, including any parenthetical, to be neutral.
    neutral = re.sub(r"[()（）\s]+", " ", text).strip()
    return (_variant_note(text) or _purpose_or_origin(text) or _neutral_context(text)
            or bool(re.fullmatch(r"(?:orders?\s+(?:are\s+)?accepted|we\s+accept\s+orders)"
                                 r"(?:\s+(?:online|now|currently))?", neutral, re.I)))


def _purpose_or_origin(text):
    # Consume provenance only up to the start of the purpose clause.
    # An origin never licenses an unknown equipment item or a use region.
    start = _USE_START.match(text)
    if not start:
        return bool(_PRODUCT_NOTE.fullmatch(text))
    parts = re.split(r"\s+in\s+", text[start.end():], flags=re.I)
    # A coordinated list after "with" needs the same item evidence as "in".
    equipment = re.fullmatch(r"for\s+use\s+(?:with|on)\s+(.+)", parts[0], re.I)
    if equipment and _CARD_EQUIPMENT.fullmatch(equipment[1]):
        parts[0] = "for use"
    elif equipment and _LIST_JOIN.search(equipment[1]):
        parts[:1] = ["for use", equipment[1]]
    if not _PRODUCT_NOTE.fullmatch(parts[0]):
        return False
    for part in parts[1:]:
        if _MARKET_NAME.search(part):
            return False
        for item in _LIST_JOIN.split(part):
            if not (_EQUIPMENT.fullmatch(item) or _OPERATING_ITEM.fullmatch(item)):
                return False
    return True


# A payment head can have a nominal complement whose exact monetary
# value is unknown. Stop at the next predicate, a new noun clause or a
# coordination boundary. Never let a later subject supply the obligation.
_ADVERBS = r"(?:(?:still|also|always|often|now|[a-z]+ly) )*"
_SETTLED = r"(?:paid|made|provided|submitted|received|sent|collected|placed|remitted|transferred|enclosed)"
_DUTY = r"(?:must|shall|needs? to|ha(?:ve|s) to)"
_REQUEST = (r"(?:(?:the|a|your|their|each|every|all|any|an|our) )*"
            r"(?:(?:signed|online|written|completed|purchase|new|initial|mail|advance|confirmed) )*"
            r"(?:orders?|reservations?|bookings?|purchases?|applications?)")
_SUBMISSION = (rf"(?:be {_ADVERBS}{_SETTLED}|"
               rf"(?:accompany|be {_ADVERBS}included with|go with) {_REQUEST})")
_FUND_PREDICATE = re.compile(
    rf"{_ADVERBS}(?:(?:{_COPULA}|(?:will )?remains?) {_ADVERBS}"
    rf"(?:{_REQUIRED}|obligatory|due|not optional|to {_ADVERBS}{_SUBMISSION})|"
    rf"{_DUTY} {_ADVERBS}{_SUBMISSION})\b", re.I)
# A conjunction can join components of a price basis. Both sides must
# describe charges or the goods and services being valued. A receipt,
# a new subject or a second predicate ends the nominal complement.
_COST_PART = (r"(?:products?|goods|items?|merchandise|services?|shipping|delivery|handling|"
              r"packaging|packing|parts?|installation|supplies|transport|freight|insurance|tax(?:es)?|labou?r|materials?|charges?|fees?|costs?|prices?)")
_COST_PAIR = re.compile(
    rf"(?:{_COST_PART}(?:(?:, (?:and )?| and ){_COST_PART})+|"
    r"costs?(?= (?:of|is|are|will|shall|must|needs?|has|have)\b)) ", re.I)
_AMOUNT_LINK = re.compile(r"(?:of|at|worth|equal to|set at|amounting to|for|per|from|starting at) ", re.I)
# Only words and amounts within a nominal modifier may intervene. A
# comparator belongs to that modifier even when it contains "not" or "or".
_AMOUNT_TERM = re.compile(
    r"(?:(?:no|not) (?:less|more|fewer|greater) than|or (?:more|higher|above|greater|less|lower|below)|"
    r"(?!(?:and|or|but|nor|no|not|never|without|which|who|that|when|if|unless|is|was|were|are|be|"
    r"has|have|must|will|shall|needs?|requires?|includes?|applies|covers?|costs?|remains?)\b)"
    r"(?:[$€£]?\d+(?:[.,/]\d+)*%?|[a-z]+)) ", re.I)


def _fund_obligation(text):
    def governs(pos):
        predicate = _FUND_PREDICATE.match(text, pos)
        if not predicate:
            return False
        # For ordinary payment, "due when ..." needs a transaction
        # event below. A deposit is itself a separate condition.
        if head[0].lower() in ("payment ", "payments ") and predicate[0].lower().endswith(" due"):
            return False
        return True

    for head in re.finditer(rf"\b{_FUNDS} ", text, re.I):
        if re.search(rf"\b{_NO_FUNDS}$", text[:head.start()], re.I):
            continue
        if governs(head.end()):
            return True
        link = _AMOUNT_LINK.match(text, head.end())
        if not link:
            continue
        pos = link.end()
        while term := _COST_PAIR.match(text, pos) or _AMOUNT_TERM.match(text, pos):
            pos = term.end()
            if governs(pos):
                return True
    return False


def offer_condition(text):
    """Normalize an individual condition, without crossing a card boundary."""
    text = text.strip().rstrip(".!?。！？:：;；,， ")
    count = r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred)"
    # Keep equivalent offsets in the original and normalized views.
    period = re.sub(r"[\s‐‑–—-]+", " ", text)
    offsets = [m.start() for m in re.finditer(r"[\s‐‑–—-]+|[^\s‐‑–—-]", text)] + [len(text)]
    ordinal = (r"(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|"
               r"eleventh|twelfth|[a-z]+teenth|[a-z]+tieth|hundredth)")
    interval = rf"(?:half|other|\d+(?:st|nd|rd|th)?|(?:{count} ){{0,3}}(?:{count}|{ordinal}))"
    # An explicit billing unit needs no multiplier. Keep generic cycles
    # (for example, product lifetime) outside the price-period grammar.
    if re.search(rf"\b(?:per|each|every) (?:{interval} )?"
                 r"(?:(?:days?|weeks?|months?|years?) )?(?:full )?(?:billing|invoice) "
                 r"(?:hours?|days?|weeks?|fortnights?|months?|quarters?|years?|cycles?|periods?)\b", period, re.I):
        return True
    if re.search(rf"\b(?:per|each|every) {interval} (?:calendar )?"
                 r"(?:hours?|days?|weeks?|months?|quarters?|years?)\b", period, re.I):
        return True
    trade = r"(?:sales?|purchases?|orders?|buying)"
    region = r"(?:areas?|markets?|regions?|countr(?:y|ies)|territor(?:y|ies)|jurisdictions?)"
    if re.search(rf"\b(?:(?:eligible|{trade}) {region}|{region} of {trade})\b", period, re.I):
        return True
    # Bind the subject to a restriction and its complement within a
    # short clause. Tense, aspect and parenthetical adverbs are incidental.
    # A parenthesis may itself contain the destination or buyer condition.
    # Check both readings independently, without joining separate clauses.
    # If a document accompanies the order, the funds are its subject
    # matter. Only consume the dependent noun, leaving later duties intact.
    subject = re.sub(rf"\b({_DOCUMENT}) (?:for|of) (?:the |a )?{_FUNDS} "
                      rf"(?=(?:{_DUTY}|{_COPULA} to) )",
                     lambda m: m[1].ljust(len(m[0])), period, flags=re.I)
    expanded = re.sub(r"[()（）]", " ", subject)
    if _fund_obligation(re.sub(r"\s+", " ", expanded)):
        return True
    aside = re.sub(r"\([^()\n;；!?。！？.]*\)|（[^（）\n;；!?。！？.]*）", " ", subject)
    clauses = [re.sub(r"[，,:：\s]+", " ", clause)
               for view in dict.fromkeys((expanded, aside))
               for clause in re.split(r"[;；!?。！？]|\.(?!\d)", view)]

    clauses = [re.sub(rf"\b{_WAIVER}\b|\b(?:do(?:es)? not|never) (?:require|demand)\b",
                      " | ", clause, flags=re.I) for clause in clauses]

    def qualifies(pattern):
        return any(re.search(pattern, clause, re.I) for clause in clauses)

    fulfillment = r"(?:deliver(?:y|ies|s|ed)?|ship(?:ment|ments|ping|s|ped)?|dispatch(?:es|ed)?)"
    payment = r"(?:pre ?payments?|prepaid|deposits?|payments?|pay(?:s|ing|able)?|paid|checkout)"
    transaction = rf"(?:{trade}|offers?|{fulfillment}|{payment}|prices?|pricing|transactions?)"
    # Parse the relation independently of whether a channel or destination
    # is in parentheses, before a modal, or followed by an exclusivity term.
    exclusive = r"(?:only|solely|exclusively)"
    channel = (rf"(?:{_PAYMENT_CARD}|(?:bank|wire) transfers?|"
               r"cash(?: on delivery)?|(?:mobile|digital) wallets?|direct debit|checks?|cheques?)")
    # Payment timing, obligation and channel are independent qualifiers.
    # Keep them within the trade clause, including postposed exclusivity.
    obligation = rf"(?:required|mandatory|compulsory|payable|{exclusive})"
    cargo = _CARGO
    transfer = _DISPATCHED
    auxiliary = r"(?:(?:is|are|was|were|will|have|has|had|be|been|being|to) )*"
    manner = rf"(?:(?:directly|always|normally|{exclusive}) )*"
    # A particle can precede or follow its object. Require the object
    # when the particle follows it, and distinguish a receipt from a card.
    goods = rf"(?:it|them|(?:(?:the|a|an|your|their|our|her|his|these) )?(?:{cargo}|boxes|box))"
    recipient = r"(?:you|them|us|(?:(?:the|a|our) )?(?:buyers?|customers?|recipients?|purchasers?))"
    handover = rf"hand(?:s|ed|ing)? (?:over {goods}|{goods} (?:over|to \w+)|{recipient} {goods})"
    pickup = rf"pick(?:s|ed|ing)? (?:up|{goods} up)"
    receipt = r"(?:(?:a|the|your|their) )?(?:delivery (?:receipts?|notes?|confirmations?|slips?)|proofs? of delivery)"
    event = (r"(?:delivery|dispatch|shipping|shipment|receipt|checkout|purchase|ordering|"
             r"collection|pick ?up|arrival|receiving|placing|sale|signing for|picking up|(?:taking|accepting) delivery|"
             rf"{_SENDER} {auxiliary}(?:{_SEND}|{handover})|"
             rf"{recipient} {auxiliary}"
             r"(?:orders?|places?|receives?|received|collects?|collected|purchases?|"
             rf"(?:takes?|taken|took|taking|accept(?:s|ed|ing)?) (?:delivery|(?:possession of )?{goods})|"
             rf"{pickup}|sign(?:s|ed|ing)? (?:for|{receipt}))|"
             rf"{goods} {auxiliary}{manner}"
             rf"(?:ships?|arrives?|arrived|leaves?|left|departs?|departed|{transfer}|received|"
             r"collected|picked up|signed for|handed (?:over|to \w+)))")
    timing = (rf"(?:in advance|up front|upfront|(?:prior to|before|after|upon|when|once|as soon as|on|at) "
              rf"(?:the (?:time|point|day) of )?{event}|within (?:\d+|{count}) (?:(?:business|working|calendar) )?(?:hours?|days?|weeks?))")
    # Bind modal verbs to the payment object in the same clause. A product
    # that merely works with a card or a cash register has no obligation.
    # Amounts can qualify either side of a payment noun. Parse the
    # comparator, magnitude, basis and unit independently of the obligation.
    limit = r"(?:at (?:least|most)|no (?:less|more|fewer|greater) than|up to|(?:a )?(?:minimum|maximum) of)"
    fraction = rf"(?:(?:{count}|a) (?:half|thirds?|quarters?|fourths?|fifths?|tenths?)|\d+/\d+)"
    number = rf"(?:\d+(?:\.\d+)?|{fraction})"
    unit = r"(?:%| percent| (?:us |canadian |australian )?dollars?| euros?| pounds?| [a-z]{3}\b)"
    quantity = rf"(?:{limit} )?(?:[$€£] ?|[a-z]{{3}} )?{number}{unit}?"
    basis = r"(?:of (?:the |your )?(?:(?:order|purchase|total|full|sale) )*(?:total|price|value|amount|balance))"
    scale = r"(?:(?:per|for each|for every) (?:order|item|purchase|transaction|unit)|apiece|each)"
    suffix = rf"(?:or (?:more|less|higher|greater)|{basis}|{scale})"
    amount = rf"(?:{quantity}(?: {suffix})*)"
    modifier = (r"(?:cash|advance|full|partial|initial|minimum|valid|security|refundable|"
                r"non ?refundable|upfront|down)")
    # Separate amount qualifiers from the instrument. A coordinated list
    # can share its final noun or have a determiner on each instrument.
    # A list heading introduces alternatives. It never substitutes
    # for the instrument itself. Keep possessives local to each item.
    choice = rf"(?:(?:the|these|those|your|their) )?(?:following )?(?:(?:{count}|\d+) )?"
    selection = rf"(?:(?:one|any) of {choice}(?:(?:{_CARD_KIND} )?cards )?|either )?"
    method = rf"{_DETERMINER}{channel}"
    methods = rf"{selection}{method}(?: (?:or|and) {method})*"
    instrument = (rf"(?:(?:a|an|the) )?(?:{modifier} )*(?:{amount} (?:{modifier} )*)?"
                  rf"(?:{methods}|{_FUNDS})(?! (?:registers?|{_CARD_DEVICE}|{_DOCUMENT})\b)"
                  rf"(?: (?:of|equal to|amounting to|worth) {amount})?")
    modal = rf"(?:{_DUTY}|(?:is|are|will be) (?:required|obliged) to)"
    action = r"(?:use|provide|present|show|make|submit|pay|send|receive|supply|place|put down)"
    frequency = r"(?:(?:always|also|usually|typically|strictly) )*"
    payment_object = (rf"(?:{amount}|{timing}|(?:the )?(?:full |remaining )?(?:amount|balance|price)"
                      r"|for (?:the |your )?(?:orders?|goods|items?)|in full|(?:by|with|via|using) \w+)")
    if qualifies(rf"\b(?:require[sd]?|demand[sd]?) {instrument}\b|"
                 rf"\b{modal} {frequency}(?:prepay|pay {payment_object}|put down {amount}|{action} {instrument})(?!\w)|"
                 rf"\b(?:{trade}|goods|items?) {modal} be paid\b|"
                 rf"(?<!\w)(?:{instrument} {frequency}(?:is|are|will be|shall be) {frequency}(?:not optional|{obligation})|"
                 rf"(?:{instrument}|{amount}) {modal} be "
                 rf"{frequency}(?:used|paid|sent|provided|presented|shown|made|submitted|received|supplied|completed))\b"):
        return True
    # The direction belongs to a shipment, not a place mentioned in
    # isolation. The same verb can describe cargo or a delivery service.
    movement = rf"(?:bound|destined|headed|heading|going|en route|shipping|arriving|available|{transfer})"
    direction = r"(?:for|to|into|towards?|within|inside|in)"
    # Bind each transport leg to its shipment, including a sequence of
    # carrier, origin and transit phrases. Keep the remaining clauses for
    # payment and eligibility checks, even when they share the same title.
    # A carrier can be the sender or the agent of a passive verb.
    # Attribute a stated base to that noun, leaving the shipment's own
    # destination and independent order/payment clauses in the stream.
    carrier = (r"(?:carriers?|couriers?|(?:shipping|delivery|logistics|transport|freight) "
               r"(?:partners?|companies|company|providers?|agents?))")
    base = (r"(?:(?:(?:which|that) (?:is|are) )?(?:based|located|situated|headquartered)|"
            r"(?:with (?:its |their )?|whose )headquarters(?: (?:is|are))?)")
    agent = rf"\b{carrier}\s*,?\s+{base}"
    place_word = rf"(?!(?:{_SEND}|{trade}|{payment}|and|but|or|if|when|unless|from|via|by|{direction})\b)\w+"
    active = (rf"{agent} (?P<base_prep>in|within) {place_word}(?: {place_word})*,? "
              rf"{auxiliary}{manner}{_SEND} {goods}")
    shipment = re.compile(
        rf"\b(?:(?:{fulfillment}|{cargo}) {auxiliary}{manner}{movement}|"
        rf"{_SENDER} {auxiliary}{manner}{_SEND} {goods}|{active})\b", re.I)
    # "in" may attach to the dispatch facility, not to the shipment.
    # Keep offsets so only an attributed location preposition is hidden
    # from the final, more general market test.
    location = re.compile(r"\b(?:warehouses?|depots?|hubs?|branch(?:es)?|facilit(?:y|ies)|"
                          r"cent(?:er|re)s?|stations?|offices?|terminals?|based|located|situated)$", re.I)
    carrier_base = re.compile(rf"{agent}$", re.I)
    leg = re.compile(rf"(?:\s*,\s*|\s+){manner}(by|via|through|from|{direction})\s+(?=\w)", re.I)
    stop = (rf"(?:from|by|via|through|{direction}|and|but|or|if|when|unless|"
            rf"accepted|accepts?|{trade}|{payment}|{exclusive}|directly|must|shall|can|may)")
    item = re.compile(rf"(?!(?:{stop})\b)\w+", re.I)
    join = re.compile(rf"\s+(?:and )?|\s*,\s*(?:and )?(?=(?:rail|road|air|sea|land|mail|courier|{base})\b)", re.I)
    attributed = []

    def bind_route(match):
        if match["base_prep"]:
            attributed.append(match.span("base_prep"))
        pos = match.end()
        while via := leg.match(match.string, pos):
            if via[1].lower() not in ('from', 'by', 'via', 'through'):
                return True
            pos = start = via.end()
            while word := item.match(match.string, pos):
                pos = word.end()
                link = leg.match(match.string, pos)
                if link:
                    if (link[1].lower() in ('within', 'in') and ',' not in link[0]
                            and (location.search(match.string[start:pos])
                                 or carrier_base.search(match.string[start:pos]))):
                        attributed.append(link.span(1))
                        pos = link.end()
                        continue
                    break
                sep = join.match(match.string, pos)
                if not sep or not item.match(match.string, sep.end()):
                    break
                pos = sep.end()
        return False

    if any(bind_route(m) for m in shipment.finditer(expanded)):
        return True
    for start, end in attributed:
        start, end = offsets[start], offsets[end]
        text = text[:start] + ' ' * (end - start) + text[end:]
    if qualifies(rf"\b(?:{channel}|{payment})(?: payments?)? "
                 rf"(?:(?:is|are|must be|accepted|allowed|supported|due|in full|{timing}) ){{0,3}}{obligation}\b|"
                 rf"\b(?:{payment}|balance) (?:(?:is|are|will|must|shall|be|made|completed|received|due|in|full) )*{timing}\b|"
                 rf"\b(?:pay|pays|paid|paying) {channel}\b|"
                 rf"\b{payment} (?:(?:is|are|must|shall|be|made|due|in) ){{1,4}}{channel}\b|"
                 rf"\b(?:{trade}|transactions?) (?:(?:must|shall|be|are|is) ){{1,3}}prepaid\b|"
                 rf"\b{exclusive} prepaid {trade}\b"):
        return True
    if qualifies(rf"\b{fulfillment} (?:destinations?|address(?:es)?|locations?) \w|"
                 rf"\b{fulfillment} (?:(?:orders?|is|are|must|be|go|made|sent|directly|{exclusive}) )*"
                 r"(?:to|within|inside|in|throughout|destined for) \w|"
                 rf"\b{payment} (?:method|channel|option)s? \w|"
                 rf"\b{exclusive} (?:via |using |with |by )?(?:{channel}|payments?)\b"):
        return True
    # A destination can qualify either a delivery or the order itself.
    # Payment restrictions can precede or follow the acceptance verb.
    if qualifies(rf"\b{transaction}\b(?:\s+\w+){{0,8}}\s+{exclusive}\s+"
                 r"(?:to|via|through|by|using|with)\s+\w|"
                 rf"\b{payment}\b(?! {_DOCUMENT}\b)(?:\s+\w+){{0,5}}\s+(?:via|through|by|using|with)\s+\w|"
                 r"\bonly\s+(?:\w+\s+){1,6}(?:accepted|supported|allowed)\b"):
        return True
    if _neutral_context(text):
        return False
    # In an order clause, eligibility can refer to the buyer's
    # origin rather than the seller's destination.
    # A cargo noun also names a transaction. Only an acceptance
    # predicate or a direct modifier of the transaction binds these
    # prepositions to buyers or an order channel. Dispatch verbs cannot.
    order = rf"(?:{trade}|transactions?)"
    accepting = r"(?:accept(?:s|ed|ing)?|receiv(?:e|es|ed|ing)|tak(?:e|es|en|ing))"
    order_head = (rf"(?:{order} (?:(?:must|can|may|shall|should) )?{auxiliary}{manner}"
                  rf"(?:(?:{accepting}|placed|made|submitted) )?|"
                  rf"{accepting} {manner}{order} |accepted ){manner}(?:online )?")
    if qualifies(rf"\b{order_head}(?:(?:from|via|through|within|in) \w|by (?:phone|telephone|mail|email)\b)|"
                 rf"\b{trade}\s+(?:(?:must|can|may|shall|only|be|are)\s+)+made\s+in\s+\w"):
        return True
    if _variant_note(text):
        return False
    if qualifies(r"\b(?:sold|shipped|delivered|available|offered)\s+(?:(?:only|exclusively)\s+)?"
                 r"(?:to|within|in)\s+\w|\b(?:restricted|confined)\s+(?:to|within)\s+\w"):
        return True
    if qualifies(rf"\b{transaction}\b(?:[ ,]+[a-z]+){{0,9}}[ ,]+(?:restricted|limited|confined)"
                 r"(?:[ ,]+[a-z]+){0,3}[ ,]+(?:to|within|in)\b"):
        return True
    if re.search(r"\b(?:for\s+sale\s+in|"
                 r"for\s+(?:[\w.-]+\s+){0,5}(?:customers?|buyers?|residents?))\b", text, re.I):
        return True
    if re.search(rf"(?:\b(?:per|every|each|a|an|by) |/ *)(?:(?:\d+|{count}|other) )?"
                 r"(?:full )?calendar (?:days?|weeks?|months?|quarters?|years?)\b", period, re.I):
        return True
    if re.search(r"\b(?:only\s+(?:in|for|within)|exclusive(?:ly)?\s+to|limited\s+to)\s+[a-z]|"
                 r"\b[a-z][a-z-]*(?:\s+[a-z][a-z-]*){0,4}\s+only\b", text, re.I):
        return True
    # A geographical name in a provenance clause is not a market.
    # Test billing and other restrictions independently of this distinction.
    if _TERMS.search(text):
        return True
    if product_note(text):
        return False
    # Discharge just the use phrase. A following market or payment
    # restriction is still checked in its own right.
    text = re.sub(rf"\bfor use (?:with|on) {_CARD_EQUIPMENT.pattern}(?=\s*(?:[)）;]|$))",
                  " ", text, flags=re.I)
    if re.search(r"\bfor\s+use\b.*?\b(?:in|with|on)\s+\w", text, re.I):
        return True
    if _MARKET_NAME.search(text) and re.search(r"\b(?:in|for|within|across)\s+", text, re.I):
        return True
    # A document describing another document does not name a market.
    text = re.sub(rf"\b{_DOCUMENT} for (?:the |a )?{_DOCUMENT}\b", " ", text, flags=re.I)
    return bool(re.search(
            r"\b(?:for|in|within|across)\s+(?:the\s+)?[a-z][a-z-]+"
            r"(?:\s+[a-z][a-z-]*){0,7}(?:\s*\([a-z]{2,3}\))?$", text, re.I))


def expired(tag):
    return tag.name in _OLD or struck(tag.get("style",""))


def price_parts(node):
    """Track text origins after whitespace normalization, including split amounts."""
    from bs4 import Comment
    text,owners=[],[]
    def append(value,tag):
        for char in value:
            if char.isspace():
                if not text or text[-1]==" ":
                    continue
                char=" "
            text.append(char)
            owners.append(tag)
    previous=None
    for part in node.find_all(string=True):
        if isinstance(part, Comment):
            continue
        deleted=next((tag for tag in part.parents if expired(tag)),None)
        if deleted is not None:
            if deleted is not previous:
                old=deleted.get_text("",strip=False).strip()
                append(" " if re.fullmatch(r"[A-Z]{3}\s*[0-9][0-9,.]*",old) else " [superseded] ",deleted)
            previous=deleted
            continue
        previous=None
        if part.parent.name in ("p","div","td","li","tr") and part is part.parent.contents[0]:
            append(" ",part.parent)
        append(str(part),part.parent)
    return "".join(text).rstrip(),owners


def price_text(node):
    return price_parts(node)[0]


def nearby_term(siblings):
    from bs4 import Comment
    for sibling in siblings:
        if isinstance(sibling,Comment):
            continue
        if sibling.name:
            if expired(sibling):
                continue
            if (sibling.name in _CARD + _HEADING or sibling.has_attr("data-sku")
                    or sibling.select_one("[data-sku], section, article, [itemtype$='/Product']")):
                break
            text=price_text(sibling)
        else:
            text=str(sibling).strip()
        if re.search(r"\b[A-Z]{3}\s*\d",text):
            break
        if offer_condition(text):
            return True
    return False


def scoped(tag):
    return any(tag.has_attr("data-"+key) for key in (
        "market","region","country","condition","period","discount","promo","billing",
        "subscription","rental","plan","eligibility"))


def scoped_amount(node,owners,match):
    checked=set()
    for tag in owners[match.start():match.end()]:
        while tag is not node and tag is not None and id(tag) not in checked:
            checked.add(id(tag))
            if expired(tag) or scoped(tag):
                return True
            tag=tag.parent
    return qualified_amount(node)


def qualified_amount(node):
    """Use only the local offer, its heading hierarchy and enclosing conditions."""
    child = None
    for tag in (node, *node.parents):
        if tag.name in _OLD or struck(tag.get("style", "")):
            return True
        if scoped(tag):
            return True
        if child is not None:
            if child.name not in _CARD and (nearby_term(child.previous_siblings) or nearby_term(child.next_siblings)):
                return True
            level = 7
            for sibling in child.previous_siblings:
                if sibling.name not in _HEADING or expired(sibling):
                    continue
                if sibling.name == "header" and tag.name == "body":
                    continue
                rank = int(sibling.name[1]) if sibling.name[1:].isdigit() else 1
                if rank >= level:
                    continue
                level = rank
                if offer_condition(price_text(sibling)):
                    return True
        if tag.name == "body":
            break
        child = tag
    return False


def visible_body(soup):
    """Inline visibility only. Preserve the original DOM for directives and JSON-LD."""
    from copy import deepcopy

    # Match the access gate. ARIA alone does not hide text, offers or conditions.
    def hidden(tag):
        if not tag:
            return False
        return (tag.name in {"script", "style", "noscript", "template"} or tag.has_attr("hidden")
                or inline_hidden(tag.get("style", "")))

    body = deepcopy(soup.body)
    if body and (hidden(body) or hidden(soup.html)):
        body.clear()
    if body:
        for tag in body.select("style,script,noscript,template,[hidden],[style]"):
            if tag.parent and hidden(tag):
                tag.decompose()
    return body


# Keep the evidence scoped to a single original response. A long numeric
# component alone is never authority to censor unrelated numbers.
_LABEL = r"\b(?:reference|request)\s+(?:id|number)\b(?:\s*[:：﹕#][\s:：﹕#]*|[ \t]+)"


def _collect(text, known):
    known.update(reference_tails(text))


def _project(text, known):
    return _repeats(text, known)


def _runs(body):
    from .access import _text_runs
    from bs4 import Tag
    spans, parts, pos = [], [], 0
    for run in _text_runs(body, include_images=True):
        for node in run:
            image = isinstance(node, Tag)
            value = node["alt"] if image else str(node)
            if image:
                # A caption without digits cannot complete a tagged value.
                # Keep it out of the preceding segment even when the next
                # text node begins with a dot. The alt remains its own field.
                boundary = "\n" if re.search(r"\d", value) else "|\n"
                parts.append(boundary)
                pos += len(boundary)
            spans.append((pos, node, value, image))
            parts.append(value)
            pos += len(value)
            if image:
                parts.append("\n")
                pos += 1
        parts.append("\n")
        pos += 1
    from .access import association_text
    text, _ = association_text(body, "".join(parts), [(pos, node) for pos, node, *_ in spans])
    return spans, text


def document_fields(soup):
    from .access import document_references, _head_text
    masks, known = document_references(soup)
    for value in _head_text(soup):
        _collect(value, known)
    masks = field_masks(soup.body, masks=masks, tails=known)
    for title in soup.select("head title"):
        masks.update(field_masks(title, tails=known))
    return masks, known


def saved_fields(page):
    from .access import page_tails
    known = page_tails(page)
    if isinstance(page.get("html"), str) and page["html"]:
        from bs4 import BeautifulSoup
        doc = BeautifulSoup(page["html"], "lxml")
        from .access import _head_text
        for text in _head_text(doc):
            _collect(text, known)
        _collect(_runs(doc.body)[1], known)
    return known


def project_fields(value, known=(), sources=None, field=""):
    """Project before shared serialization can remove just the tail of a pair."""
    from .access import _URL_FIELD, display_text
    if sources is not None and id(value) in sources:
        known = sources[id(value)]
    if not known and sources is None:
        return value
    if isinstance(value, dict):
        return {k: project_fields(v, known, sources, k) for k,v in value.items()}
    if isinstance(value, (list, tuple)):
        return [project_fields(v, known, sources, field) for v in value]
    if not isinstance(value, str) or not known or _URL_FIELD.search(str(field)):
        return value
    if field in ("raw", "raw_preview", "__raw_preview", "html", "note"):
        return value
    return display_text(_project(value, known))


def field_masks(body, *, masks=None, tails=None):
    """Merge length-preserving offsets without inserting alt text into the DOM."""
    from .access import boundary_text, reference_nodes, display_text, _reference_text
    known = tails if isinstance(tails, set) else set(tails or ())
    marks = dict(masks) if masks is not None else reference_nodes(body, tails=known)
    spans, joined = _runs(body)
    joined = _reference_text(boundary_text(joined, {pos for pos, *_ in spans}, known))
    _collect(joined, known)
    pattern = re.compile(
        _LABEL + rf"(?P<value>{_PAIR}|"
        r"(?:[a-z_]+\.\s*)+\d{6,}|"
        r"(?=[\w.:-]*\d)\w+(?:[.:-]\w+)*"
        # Only a long tagged continuation can claim another field.
        rf"(?:\s*{_CONNECTOR}\s*{_TAGGED})?)", re.I)
    projected = _project(joined, known)
    regions = [hit.span("value") for hit in pattern.finditer(joined)]
    regions.extend(hit.span() for hit in re.finditer(r"\x00+", projected))
    view = list(joined)
    for start,end in regions:
        view[start:end] = re.sub(r"\S", "\0", joined[start:end])
    for pos,node,value,image in spans:
        segment = view[pos:pos+len(value)]
        if "\0" not in segment:
            continue
        old = marks.get(id(node), value)
        if image:
            alt = display_text("".join(segment))
            marks[id(node)] = alt if old in (alt,value) else "[redacted]"
        else:
            marks[id(node)] = "".join("\0" if ch == "\0" else old[i] for i,ch in enumerate(segment))
    return marks


def page_data(soup, url):
    from .access import excerpt_prefix, label_text
    document_masks, tails = document_fields(soup)
    body = visible_body(soup)
    base = document_base(soup, url)
    marked = [tag for tag in soup.select("[data-nosnippet]") if not tag.find_parent("template")]
    invalid = sorted({tag.name for tag in marked if tag.name not in {"div", "span", "section"}})
    excluded = sum(tag.name not in invalid for tag in marked) if soup.body else None
    from bs4 import Doctype
    links, images, products = [], [], _ObservedOffers()
    # A direct parser call can still carry the source DOM. A serialized list cannot.
    products.document = bool(soup.head and soup.body and any(isinstance(x, Doctype) for x in soup.contents))
    meta = meta_rules(soup)
    canonicals = [urljoin(base,x.get("href","")) for x in soup.select("head link[href]")
                  if not x.find_parent("template") and "canonical" in [r.lower() for r in x.get("rel",[])] and x.get("href","").strip()]
    prose = None
    if body:
        from .access import label_text

        # visible_body owns a different set of text nodes. Match on the
        # whole copy before splitting off labels or truncating excerpts.
        masks = field_masks(body, tails=tails)
        for a in body.select("a"):
            container = a.find_parent(["nav","header","footer","main","article","aside"])
            href = (a.get("href") or "").strip()
            resolved = urljoin(base,href)
            if public_url(resolved) and urlsplit(public_url(resolved))[:2] != urlsplit(public_url(url))[:2]:
                continue
            if href.startswith(("#","mailto:","tel:")):
                continue
            label = label_text(a, " ", masks=masks) or " ".join(masks.get(id(img), img.get("alt","")) for img in a.select("img"))
            links.append({"区块":container.name if container else "body",
                          "地址":public_url(resolved) if href else "", "锚文本":excerpt_prefix(label, 100)})
        for img in body.select("img"):
            alt = masks.get(id(img), img.get("alt"))
            context = img.find_parent(["figure","a","p","article","section"]) or img.parent
            images.append({"alt":alt,"语境":excerpt_prefix(label_text(context, " ", masks=masks), 90),
                           "用途":"缺属性" if alt is None else "描述" if alt.strip()
                           else "装饰候选" if not img.find_parent("a") else "链接图片待核"})
        for node in body.select("[data-sku], [itemtype$='/Product']"):
            def prop(name):
                field=next((item for item in node.select(f'[itemprop="{name}"]')
                            if not expired(item) and not any(expired(t) for t in item.parents)),None)
                return field.get_text(" ",strip=True) if field else ""
            text,owners=price_parts(node)
            sku=node.get("data-sku") or prop("sku")
            version=node.get("data-version") or prop("version")
            currency=node.get("data-currency") or prop("priceCurrency")
            price=prop("price") or node.get("data-price")
            matches=list(re.finditer(r"\b([A-Z]{3})\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?!\w|[.,]\d)",text))
            if len(matches) > 1:
                # Ignore a currency token only inside a complete waiver or
                # non-price display clause. Keep the original owner offsets.
                notes = list(re.finditer(rf"\b{_WAIVER}\b", text, re.I))
                matches = [m for m in matches if not any(n.start() <= m.start() < n.end() for n in notes)]
            if len(matches)!=1 or not sku or not version or node.select("[data-sku]"):
                continue
            money=matches[0]
            cc,amount=money.groups()
            if (currency and currency!=cc) or (price and price.replace(",","")!=amount.replace(",","")):
                continue
            # Only compare a plain amount. Other text may qualify market, duration,
            # bundle, eligibility or purchase terms and must not be silently dropped.
            context=text[:money.start()]+" "+text[money.end():]
            for part in (sku,version):
                context,count=re.subn(r"(?<!\w)"+re.escape(part)+r"(?!\w)"," ",context)
                if not count:
                    break
            else:
                context=re.sub(r"\b(?:sku|version|price|model)\b","",context,flags=re.I)
                context = context.strip(" \t\n,.:|·–—-")
                if context and (offer_condition(context) or not product_note(context)):
                    continue
                if not scoped_amount(node,owners,money):
                    products.append(dict(sku=sku,version=version,currency=cc,price=amount.replace(",","")))
        main = body.find("main") or body.find("article") or body
        for el in main.select("nav,header,footer,aside,h1,h2,h3,h4,h5,h6,button,form"):
            if el.parent:
                el.decompose()
        from .access import visible_text
        text = visible_text(main)
        prose = bool(text and not re.fullmatch(r"(?:loading|enable javascript|加载中)[.… ]*",text,re.I))
    return dict(search_prose=prose,robots_meta=meta,data_nosnippet=excluded, unsupported_nosnippet=invalid,
                titles=[excerpt_prefix(label_text(t, " ", masks=document_masks), 180) for t in soup.select("head title")],
                canonicals=canonicals,dom_links=links,image_context=images,visible_products=products,offer_context_checked=True)


def document_complete(page):
    """Only the terminal observation can establish a complete document."""
    last = (page.get("redirects") or [{}])[-1]
    if any(row.get("truncated_body") or row.get("search_incomplete")
           or row.get("full_document") is False for row in (page,last)):
        return False
    if "full_document" not in page and getattr(page.get("visible_products"), "document", False):
        return True
    if page.get("full_document") is not True:
        return False
    html = page.get("html")
    if html and not all(re.search(fr"<{tag}\b",html,re.I) for tag in ("html","head","body")):
        return False
    return bool(html or page.get("visible_excerpt") or page.get("text_content") or
                page.get("word_count") or page.get("search_prose") is not None or
                (page.get("access") or {}).get("visible_chars"))


def meta_evidence(page, complete, terminal=None):
    sources={}
    for key,label in (("robots_meta","解析"),("archived_meta","存档"),("response_meta","响应解析"),("html_meta","HTML")):
        if isinstance(page.get(key),list):
            sources[label]=directives(page[key])
    if page.get("html"):
        sources["原文重解析"]=observed_meta(page["html"])
    if terminal:
        for key,label in (("robots_meta","末跳解析"),("archived_meta","末跳存档"),("html_meta","末跳 HTML")):
            if isinstance(terminal.get(key),list):
                sources[label]=directives(terminal[key])
        if terminal.get("html"):
            sources["末跳原文重解析"]=observed_meta(terminal["html"])
    seen=sorted({item for values in sources.values() for item in values})
    note=""
    # An absent tag in a fragment is not evidence against archived positives.
    # For --responses the parser runs on the same supplied bytes as HTML.
    # A separate explicit empty archive field is an observation in its own right.
    comparable = {label: values for label, values in sources.items()
                  if complete or values or label == "存档" or
                  (label == "解析" and "html_meta" not in page)}
    if len({tuple(v) for v in comparable.values()})>1:
        note="同一响应的 meta 记录不一致，核对留存范围。" + "，".join(
            k+"为"+("、".join(v) or "未见指令") for k,v in comparable.items())
    return (seen if seen or (complete and sources) else None),note,sources


class _ObservedOffers(list):
    """A parse of actual markup. Serialized price lists cannot establish provenance."""


def compare_products(page):
    from .evidence import nodes, types
    rows=[]
    for product in nodes(page.get("structured_data")):
        if "Product" not in types(product):
            continue
        offers = product.get("offers") or []
        for offer in offers if isinstance(offers,list) else [offers]:
            if not isinstance(offer,dict) or "price" not in offer:
                continue
            sku=offer.get("sku") or product.get("sku")
            version=offer.get("version") or product.get("version")
            currency=offer.get("priceCurrency")
            matched=[p["price"] for p in page.get("visible_products",[]) if sku and version and currency and
                     (p["sku"],p["version"],p["currency"])==(sku,version,currency)]
            state="待核"
            qualified = any(k in record for record in (product,offer) for k in (
                "eligibleRegion","ineligibleRegion","eligibleCustomerType","priceSpecification","itemCondition",
                "eligibleDuration","eligibleQuantity","businessFunction","areaServed","priceValidUntil"))
            if (page.get("offer_context_checked") is True and document_complete(page)
                    and len(set(matched))==1 and not qualified
                    and re.fullmatch(r"[0-9]+(?:[.]\d+)?",str(offer["price"]))):
                try:
                    state="一致" if Decimal(str(offer["price"]))==Decimal(matched[0]) else "冲突"
                except InvalidOperation:
                    pass
            rows.append(dict(sku=sku,version=version,currency=currency,structured=offer["price"],
                             visible=matched,state=state))
    amounts = Counter((str(x["sku"]),str(x["version"]),str(x["currency"])) for x in rows)
    for row in rows:
        if amounts[str(row["sku"]),str(row["version"]),str(row["currency"])]>1:
            row["state"]="待核"
    return rows


def load_evidence(path):
    """Read only supplied evidence. Duplicated JSON keys would lose observations."""
    import json
    from .scope import target

    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("搜索证据键重复，同址多次检查请使用数组")
        return result

    if path is None:
        return {}
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    if not isinstance(data, dict) or not isinstance(data.get("urls", {}), dict):
        raise ValueError("搜索证据须为逐 URL 记录")
    robots = data.get("robots", {})
    if (not isinstance(robots, dict) or not isinstance(robots.get("sitemap", {}), dict)
            or not isinstance(robots.get("content", ""), str)
            or not isinstance(robots.get("url", ""), str)
            or ("status" in robots and type(robots["status"]) is not int)):
        raise ValueError("抓取规则证据格式错误")
    samples = robots.get("sitemap", {}).get("sample_urls", [])
    if not isinstance(samples, list) or not all(isinstance(v, str) for v in samples):
        raise ValueError("地图样本须为网址数组")
    for url, entry in data.get("urls", {}).items():
        if target(url).fragment:
            raise ValueError("请提供不含片段的完整网址")
        for row in entry if isinstance(entry, list) else [entry]:
            if not isinstance(row, dict):
                raise ValueError("逐网址证据须为对象或对象数组")
    return data


def valid_address(value, *, absolute=False):
    """Check unmodified stored URI references before urlsplit can strip bytes."""
    from ipaddress import IPv4Address, IPv6Address
    if not isinstance(value, str) or re.search(r"[\s\x00-\x1f\x7f\\]|%(?![0-9a-fA-F]{2})", value):
        return False
    try:
        parsed = urlsplit(value)
        if absolute and parsed.scheme not in ("http", "https"):
            return False
        if parsed.netloc or parsed.scheme in ("http", "https") or value.startswith("//"):
            host = parsed.hostname
            if (not host or parsed.username is not None or parsed.port == 0
                    or parsed.netloc.endswith(":")):
                return False
            if ":" in host:
                if not re.fullmatch(r"\[[a-fA-F0-9:.]+\](?::[0-9]+)?", parsed.netloc):
                    return False
                IPv6Address(host)
            else:
                if (len(host) > 253 or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]+)?", parsed.netloc)
                        or any(not 1 <= len(part) <= 63 or part.startswith("-") or part.endswith("-")
                               for part in host.split("."))):
                    return False
                if re.fullmatch(r"[\d.]+", host):
                    IPv4Address(host)
        elif not parsed.scheme and ":" in parsed.path.split("/", 1)[0]:
            return False
    except ValueError:
        return False
    # Only the query and fragment components permit embedded question marks.
    component = r"[a-zA-Z0-9._~!$&'()*+,;=:@%/-]*"
    return all(re.fullmatch(component, part) for part in
               [parsed.path, *parsed.query.split("?"), *parsed.fragment.split("?")])


def _address_key(value):
    """Require an absolute, public, fragment-free URL for canonical evidence."""
    from .context import page_key
    from .scope import target
    if not valid_address(value, absolute=True) or "#" in value:
        return None
    try:
        target(value)
    except ValueError:
        return None
    return page_key(value)


def proof(record, key, valid, url=None):
    value=record.get(key) if isinstance(record,dict) else None
    if not isinstance(value,dict) or not isinstance(value.get("result"),str) or value.get("result") not in valid or not all(
            isinstance(value.get(k),str) and value[k].strip() for k in ("date","source")):
        return None
    if (not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value["date"])
            or (url and (value.get("url", url) != url or record.get("url", url) != url))):
        return None
    try:
        if date.fromisoformat(value["date"]) > date.today():
            return None
    except ValueError:
        return None
    result = {k:value[k][:150] for k in ("date","source","result")}
    if key=="index" and _address_key(value.get("google_canonical")):
        result["google_canonical"]=public_url(value["google_canonical"])
    return result


def observations_by_url(samples, robots, extra, usable, *, supplements=None):
    """Count readable URLs separately. Never collapse conflicting observations."""
    from collections import defaultdict
    rows, groups, titles = [], defaultdict(list), defaultdict(set)
    for sample in samples:
        url = sample.get("url")
        row, endpoint = _inspect(sample, robots, extra, usable(sample), (supplements or {}).get(len(rows), ()))
        row["record_id"] = len(rows) + 1
        # A batch ordinal survives query removal. It separates observations
        # with the same public path without exporting their private URLs.
        key = (url, sample.get("query_sample"))
        groups[key].append((row, endpoint))
        rows.append(row)
        for title in row["titles"] or []:
            titles[title.casefold()].add(key)
    # Request groups describe repeat visits. Independently compare all
    # verified destinations before removing queries from the public view.
    peers = defaultdict(list)
    for group in groups.values():
        for row, endpoint in group:
            if endpoint:
                peers[endpoint].append(row)
    disagreements = {
        endpoint for endpoint, visits in peers.items()
        if any(len({tuple(sorted(v[key])) if isinstance(v[key], list) else v[key]
                    for v in visits if v[key] is not None}) > 1
               for key in ("status", "meta", "headers", "observed_noindex", "snippet_blocked"))
    }
    for group in groups.values():
        different = len({endpoint for _, endpoint in group if endpoint}) > 1
        for number, (row, endpoint) in enumerate(group, 1):
            names = row["titles"]
            row["title_review"] = None if names is None else (
                len(names) != 1 or not names[0] or len(titles[names[0].casefold()]) > 1)
            disagreement = endpoint in disagreements
            if len(group) > 1 or disagreement:
                row["conflict"] = different or disagreement
                reasons = []
                if different:
                    reasons.append("终点不同，分别核对完整地址与跳转链")
                if disagreement:
                    reasons.append("同一终点状态或指令冲突，按时间、UA 与原响应复核")
                prefix = ""
                if len(group) > 1:
                    row.update(observation=number, observations=len(group))
                    prefix = f"同址样本 {number}/{len(group)}，"
                row["review"].append(prefix + ("，".join(reasons) or "保留各次记录"))
    return rows


def inspect(page, robots, extras, readable):
    return _inspect(page, robots, extras, readable)[0]


def status_values(row):
    return {row[key] for key in ("status", "status_code")
            if isinstance(row, dict) and type(row.get(key)) is int and 100 <= row[key] <= 599}


def valid_chain(requested, trail, allowed=()):
    """Validate before discarding raw Location. Never recover a hidden query."""
    from .context import page_key
    from .scope import target
    if not trail:
        return True
    if not isinstance(trail,list) or len(trail)>6:
        return False
    try:
        if not valid_address(requested, absolute=True):
            return False
        start = target(requested)
        seen = set()
        for i,step in enumerate(trail):
            url = step["url"]
            if not valid_address(url, absolute=True):
                return False
            here = target(url)
            status = step["status"]
            if (here.hostname != start.hostname and url not in allowed
                    or start.scheme == "https" and here.scheme != "https"
                    or type(status) is not int or status_values(step) != {status}
                    or (status in (301,302,303,307,308)) != (i+1<len(trail))
                    or (i == 0 and page_key(url)!=page_key(requested))
                    or page_key(url) in seen):
                return False
            seen.add(page_key(url))
            if i+1<len(trail):
                locations=[v for k,v in (step.get("headers") or {}).items() if k.lower()=="location"]
                if "location" in step:
                    locations.append(step["location"])
                for value in locations:
                    if not value or not valid_address(value):
                        return False
                    resolved=urljoin(url,value.strip())
                    target(resolved)
                    if page_key(resolved)!=page_key(trail[i+1]["url"]):
                        return False
            cached=step.get("cached_final")
            if cached and (not valid_address(cached, absolute=True)
                           or target(cached).hostname!=here.hostname or page_key(cached)!=page_key(url)):
                return False
        return True
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def destination(page):
    """Resolve the original request before redaction. Never use a public path as proof."""
    requested = page.get("url") or ""
    url = page.get("final_url") or requested
    trail = page.get("redirects") or []
    status = page.get("status_code")
    # Live hop attributes are not serialized. Redacted historical paths remain unknown.
    trail = [dict(hop, url=hop.address, cached_final=getattr(hop, "endpoint", None), query_hidden=False)
             if hasattr(hop, "address") else hop for hop in trail]
    hidden_start = bool(page.get("query_hidden") or (trail and trail[0].get("query_hidden")))
    if not public_url(requested):
        return "", "", None, trail, True
    if page.get("_route_invalid") or not valid_chain(requested, trail, getattr(page, "allowed_hops", ())):
        return requested, "", None, trail, hidden_start
    if hidden_start and len(trail) < 2:
        url, status = "", None
    elif trail:
        last = trail[-1]
        endpoint = last.get("cached_final") or last.get("url")
        redirects = (301,302,303,307,308)
        if (last.get("query_hidden") or not public_url(endpoint)
                or any(not public_url(hop.get("url")) for hop in trail)
                or not isinstance(last.get("status"),int) or last["status"] in redirects
                or any(step.get("status") not in redirects for step in trail[:-1])
                or trail[0].get("url") != requested
                or (page.get("final_url") and url != endpoint)
                or (status is not None and status!=last["status"])):
            url, status = "", None
        else:
            # A failed hop may still carry response directives even without a parsed document.
            url, status = endpoint, last["status"]
    elif page.get("final_url") and url != requested:
        # A changed address with no trail cannot bind a response to a destination.
        url, status = "", None
    elif status in (301,302,303,307,308):
        url = ""
    return requested, url, status, trail, hidden_start


def _inspect(page, robots, extras, readable, supplements=()):
    """Keep the verified destination private until all observations are compared."""
    requested, url, status, trail, hidden_start = destination(page)
    # A saved batch ordinal distinguishes observations, but cannot recover
    # the original query for URL-specific search evidence or permissions.
    opaque = bool((page.get("query_sample") or page.get("has_query") or page.get("identity_pending"))
                  and not urlsplit(requested).query)
    sample_rules = {}
    if not url and (requested or not readable):
        # Preserve only positive observations, never project them onto a URL.
        # A conflicting final hop is only a sample, never page evidence.
        last = trail[-1] if trail and trail[-1].get("status") not in (301,302,303,307,308) else {}
        observed, _, sources = meta_evidence(page,False,last)
        head,_ = terminal_rules(page,last)
        if observed or head:
            sample_rules = dict(meta=observed or [],headers=head or [],sources=sources)
            if last and page.get("status_code") not in (None,last.get("status")):
                sample_rules["statuses"] = [page.get("status_code"),last.get("status")]
        page, readable = {}, False
    elif not document_complete(page):
        page = dict(page)
        readable = False
        for key in ("titles", "canonicals", "data_nosnippet", "h1_tags"):
            if not page.get(key):
                page[key] = None
    access = page.get("access") or {}
    if (access.get("state") in {"suspected", "denied", "limited", "challenge"}
            or access.get("status") not in (None, status) or page.get("identity_pending")):
        readable = False
    observed = extras.get("urls",{}).get(url,{}) if url and not opaque else {}
    history = []
    invalid = False
    for record in observed if isinstance(observed, list) else [observed]:
        checks = {}
        for kind, valid in (("live", {"accessible", "blocked", "unknown"}),
                            ("index", {"indexed", "not_indexed", "unknown"}),
                            ("render", {"content", "empty", "unknown"})):
            if kind in record:
                item = proof(record, kind, valid, url)
                if item:
                    checks[kind] = item
                else:
                    invalid = True
        if checks:
            history.append(checks)

    def single(kind):
        matches = [entry[kind] for entry in history if kind in entry]
        return matches[0] if len(matches) == 1 else None

    live, indexed, rendered = (single(k) for k in ("live", "index", "render"))
    policy="unknown" if opaque else permission(robots,url)
    headers, header_note = terminal_rules(page, trail[-1] if trail and url else {},
                                          *(supplements if url else ()))
    whole = document_complete(page) and readable
    meta,meta_note,meta_sources = meta_evidence(page,whole,trail[-1] if trail and url else None)
    if whole and page.get("html"):
        from bs4 import BeautifulSoup
        html=page["html"]
        soup=BeautifulSoup(html,"lxml")
        # An archive may contain the original document without parser output.
        # Reuse the HTML-only parser for declarations from this same response.
        if not page.get("structured_data") and soup.select_one('script[type="application/ld+json"]'):
            from .fetch import fetch_page
            parsed = fetch_page(url, html=html)
            page = dict(page, structured_data=parsed["structured_data"])
        checked=page_data(soup,url)["visible_products"]
        if checked and soup.find(["s","strike","del"]):
            alt=page_data(BeautifulSoup(html,"html.parser"),url)["visible_products"]
            checked=_ObservedOffers(item for item in checked if item in alt)
        page=dict(page,visible_products=checked,offer_context_checked=True)
    elif not whole or not isinstance(page.get("visible_products"),_ObservedOffers):
        page=dict(page,visible_products=[],offer_context_checked=False)
    all_rules=set(headers or []) | set(meta or [])
    static=page.get("search_prose") if readable else None
    noindex = "noindex" in all_rules
    # A positive in a fragment says nothing about other, unseen tags.
    complete = whole and headers is not None and meta is not None and not page.get("error")
    snippet_blocked = bool({"nosnippet", "max-snippet:0"} & all_rules)
    initial = "unknown" if hidden_start or opaque else permission(robots,requested)
    paths = [x.get("url") for x in trail]
    loop = len(paths)!=len(set(paths)) and not any(h.get("query_hidden") for h in trail)
    hops = [dict(url=public_url(x.get("url")),status=x.get("status"),
                 googlebot="unknown" if opaque or x.get("query_hidden") or (i == 0 and hidden_start) else permission(robots,x.get("url") or ""))
            for i,x in enumerate(trail)]
    permissions = [initial,policy]+[h["googlebot"] for h in hops[1:-1]]
    stops = (page.get("access") or {}).get("state") in {"challenge","denied","limited","suspected"}
    if requested and not url and (trail or status is None):
        state="跳转终点待核，补完整地址与逐跳响应"
    elif status is not None and status!=200:
        state="终态非 200 或跳转未完成"
    elif loop:
        state="跳转链重复，核实响应顺序与终点"
    elif "blocked" in permissions:
        state="规则限制抓取，指令是否被读取未知"
    elif "unknown" in permissions or status is None:
        state="抓取或 HTTP 证据不足"
    elif stops or not readable:
        state="响应受限或不完整，指令与正文待核"
    elif noindex:
        state="发现 noindex，核查抓取与生效时间"
    elif live and live["result"]=="blocked":
        state="实时检查报告受限，核对时间与访问环境"
    elif rendered and rendered["result"]=="empty":
        state="渲染样本未见正文，核对资源与脚本"
    elif not static or headers is None or meta is None:
        state="需补正文、响应头或渲染证据"
    else:
        state="静态初筛未见阻断，仍须查实际抓取和收录"
    links=page.get("dom_links")
    sm = robots.get("sitemap") or {}
    if policy == "unknown" and (opaque or not url or not public_url(robots.get("url"))
                                or urlsplit(robots["url"])[:2] != urlsplit(url)[:2]):
        sm = {}
    samples=sm.get("sample_urls") or []
    canonical=page.get("canonicals")
    sample=(page.get("access") or {}).get("sample")
    properties = [note for note in (header_note,meta_note) if note]
    if opaque:
        properties.append("仅按本批次编号区分，查询已隐去，地址级搜索证据待核")
    if sample_rules:
        properties.append("仅本次响应已见指令，终点待核，不归入页面："+"、".join(sorted(set(sample_rules["meta"]+sample_rules["headers"]))))
    if not requested and not readable:
        properties.append("原始请求地址缺失，无法将本次响应归入指定页面")
    elif hidden_start and requested:
        properties.append("起点参数不全，须按完整请求核对起点抓取规则")
    if url and not whole and (status is not None or page.get("html") or meta or page.get("full_document") is False):
        properties.append("留存响应不完整，仅列已见指令，未见项和报价范围待核")
    offers = compare_products(page)
    if not page.get("offer_context_checked") and offers:
        properties.append("缺少完整的金额节点、划线及交易条件证据，须补同次原 HTML 后核价")
    if not readable and meta:
        properties.append("已见页面指令，正文可读性和其他未见指令仍待核")
    if "none" in all_rules or "noindex" in all_rules:
        properties.append("检查 noindex 生效日期及抓取权限")
    if "nosnippet" in all_rules or "max-snippet:0" in all_rules:
        properties.append("限制文本摘要，单独核对适用展示功能")
    if any(x.startswith("max-") for x in all_rules):
        properties.append("按内容类型核对预览限制")
    if status in (301, 302, 303, 307, 308):
        properties.append(f"仅见中间响应 HTTP {status}，终态和终点指令未测")
    if page.get("unsupported_nosnippet"):
        properties.append("data-nosnippet 用于不支持的标签 " + "、".join(page["unsupported_nosnippet"])
                          + "，未计入局部排除，请核对 div、span 或 section")
    if canonical and len(canonical)==1 and canonical[0]!=url:
        properties.append("核对首选版本、跳转、内链和地图是否一致")
    if any(entry.get("index", {}).get("result") == "indexed" for entry in history) and (
            noindex or policy == "blocked" or (status is not None and status != 200)):
        properties.append("收录与当前样本有差异，核对日期、Google 选定规范页与最近抓取")
    if not url:
        properties.append("终点未知，不沿用起点的抓取、地图与收录证据")
    declared = {_address_key(c) for c in canonical or []} - {None}
    selected = [_address_key(row["index"].get("google_canonical"))
                for row in (observed if isinstance(observed, list) else [observed])
                if proof(row, "index", {"indexed", "not_indexed", "unknown"}, url)]
    if None in selected:
        properties.append("Google 所选规范页缺少有效完整网址，待补")
    if declared and any(key and key not in declared for key in selected):
        properties.append("Google 所选规范页与页面声明不同，核对证据日期和网址")
    if len(history) > 1:
        properties.append("同址多次外部检查，逐次核对来源及时间，不合并推断")
        for kind, label in (("live", "实时"), ("index", "收录"), ("render", "渲染")):
            if len({entry[kind]["result"] for entry in history if kind in entry}) > 1:
                properties.append(label + "结果不一致，按日期和来源分别复核")
    if len({item["date"] for entry in history for item in entry.values()}) > 1:
        properties.append("观察日期不同，请按各次记录核对")
    if any("render" in entry and entry["render"]["result"] in ("empty", "content")
           and static is not None and static != (entry["render"]["result"] == "content") for entry in history):
        properties.append("渲染与静态正文有差异，复核资源和观察时间")
    if invalid or (observed and not history):
        properties.append("补齐逐网址的日期、证据位置与结果")
    return dict(external_history=history,sample_directives=sample_rules,url=public_url(url),requested=public_url(requested),sample=sample,initial_googlebot=initial,
                review=properties,status=status,http_200=status==200 if status is not None and url else None,
                readable=readable,static_body=static,googlebot=policy,
                google_extended="unknown" if opaque else permission(robots,url,"Google-Extended"),robots_status=robots.get("status"),
                document_complete=whole,meta_sources=meta_sources,meta=meta,headers=headers,observed_noindex=noindex if noindex or complete else None,
                snippet_blocked=snippet_blocked if snippet_blocked or complete else None,
                snippet=sorted(x for x in all_rules if "snippet" in x or "preview" in x) or ([] if complete else None),
                excluded_fragments=page.get("data_nosnippet"),assessment=state,render=rendered,
                gsc_live=live,gsc_index=indexed,redirects=hops,redirect_loop=loop,
                canonical=[public_url(c) for c in canonical] if canonical is not None else None,
                canonical_review=canonical!=[url] if canonical is not None else None,
                sitemap_sample=url in samples if samples and url and not opaque else None,
                canonical_in_sample=canonical[0] in samples if samples and canonical and len(canonical)==1 else None,
                titles=page.get("titles"),h1=page.get("h1_tags"),images=page.get("image_context"),
                internal_links=links,
                internal_sections=dict(Counter(x["区块"] for x in links if x["地址"])) if links is not None else None,
                link_review=[v for v in links if not v["地址"] or not v["锚文本"]] if links is not None else None,
                offers=offers), (None if opaque or page.get("simulated") or access.get("simulated") else _address_key(url))
