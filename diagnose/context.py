"""Cross-page evidence used by the report."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from html import escape
from urllib.parse import urlsplit

from .access import STOP, classify, public_url, restriction_notice
from .freshness import _parse_date, age_tier


def page_key(url, query_sample=None):
    """Match raw URLs before redaction, or use a saved batch ordinal after it."""
    public = public_url(url)
    query = urlsplit(url).query if public else ""
    ordinal = query_sample if type(query_sample) is int and query_sample > 0 else None
    return public, query or ordinal


def identity(page):
    return page_key(page.get("url"), page.get("query_sample"))


def readable_sample(page, homepage):
    """Qualify each response before merging functional, saved or sampled pages."""
    if not isinstance(page, dict) or not isinstance(page.get("url"), str):
        return False
    url = page["url"]
    if not public_url(url) or urlsplit(url).hostname != urlsplit(homepage).hostname:
        return False
    status = page.get("status_code")
    access = page.get("access") or {}
    if (page.get("retained_copy")
            or status not in (200, 203) or page.get("error") or page.get("challenge_detected")
            or page.get("truncated_body") or page.get("full_document") is False
            or not isinstance(access, dict) or access.get("state", "normal") != "normal"
            or access.get("status", status) not in (200, 203)):
        return False

    # Check both header sources independently. The projection in access may
    # omit fields, and a reconstructed body may no longer contain the HTML gate.
    for record in (page, access):
        headers = record.get("headers")
        if headers and (not isinstance(headers, dict)
                        or classify(page["url"], status, headers)["state"] in STOP):
            return False
    has_body = False
    for key in ("html", "text_content"):
        content = page.get(key)
        if content is None:
            continue
        if not isinstance(content, str) or not content.strip():
            return False
        if key == "text_content" and restriction_notice(content, page.get("title"), extracted=True):
            return False
        html = content if key == "html" else "<body>" + escape(content) + "</body>"
        if classify(page["url"], status, text=html)["state"] != "normal":
            return False
        has_body = True
    # Legacy records may retain only a positive word count. Full document
    # describes the markup structure, not whether there was any content.
    words = page.get("word_count")
    return has_body or (type(words) is int and words > 0)


def independent_pages(rows):
    """Use the larger proven cohort at a path, never infer a cross-batch match.

    Apply after filtering and within-selection deduplication. Explicit bare
    responses are independent of both sets of query addresses.
    """
    counts = Counter((public_url(p.get("url")), bool(p.get("identity_pending")))
                     for p in rows if p.get("has_query") is not False)
    result = []
    for page in rows:
        path = public_url(page.get("url"))
        use_selection = counts[path, True] > counts[path, False]
        if page.get("has_query") is False or bool(page.get("identity_pending")) == use_selection:
            result.append(page)
    return result


def _observed_time(page):
    access = page.get("access")
    stamp = access.get("observed_at") if isinstance(access, dict) else None
    stamp = stamp or page.get("observed_at")
    if isinstance(stamp, str):
        try:
            value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if value.tzinfo is not None:
                return value
        except ValueError:
            pass
    return None


def dated_page(page: dict) -> dict:
    """Keep explicit observations. A conflicting age does not invalidate the source date."""
    if not isinstance(page, dict) or "freshness" not in page:
        return page
    page = page.copy()
    fr = page.pop("freshness")
    if not isinstance(fr, dict) or "error" in fr:
        return page
    tier = fr.get("tier", "")
    age = fr.get("age_days")
    if tier == "unknown":
        fields = ("date_published", "date_modified", "best_date", "age_days", "source")
        if all(k in fr and fr[k] is None for k in fields):
            page["freshness"] = fr.copy()
    elif (isinstance(fr.get("best_date"), str) and (published := _parse_date(fr["best_date"]))
          and type(age) is int and isinstance(tier, str)):
        expected = age_tier(age)
        observed = _observed_time(page)
        record = dict(fr, tier=expected)
        if observed:
            record["observed_at"] = observed.isoformat()
        if ((tier and tier != expected)
                or (observed and (observed - published).days != age)):
            record.update(age_days=None, tier=None, recorded_age_days=age, age_pending=True)
            record.pop("tier_zh", None)
        page["freshness"] = record
    return page


def _date_rank(record):
    """Prefer known age, then a dated observation, explicit absence, then no evidence."""
    if not record.get("best_date"):
        return (2 if record else 3, 0)
    age = record.get("age_days")
    return (1, 0) if age is None else (0, age)


def date_samples(articles: dict, homepage: str, home_sample=None) -> list[dict]:
    """Filter and merge by original response identity before removing query strings."""
    if not isinstance(articles, dict) or articles.get("error"):
        return []
    samples = {}
    for group in ("pages", "product_pages"):
        rows = articles.get(group)
        if not isinstance(rows, list):
            continue
        for page in rows:
            if not readable_sample(page, homepage):
                continue
            key = identity(page)
            if key == page_key(homepage, home_sample):
                continue
            page = dated_page(page)
            prior = samples.get(key)
            if prior is None or _date_rank(page.get("freshness", {})) < _date_rank(prior.get("freshness", {})):
                samples[key] = page
    return number_samples(list(samples.values()), homepage, home_sample)


def number_samples(rows, homepage, home_sample):
    """Distinguish equal display paths without reconstructing a missing query."""
    paths = Counter([public_url(homepage), *(public_url(p["url"]) for p in rows)])
    assigned = {}
    for p in rows:
        number = p.get("query_sample") or p.get("sample_number") or (p.get("access") or {}).get("sample")
        if type(number) is int and number > 0:
            assigned[identity(p)] = number
    reserved = home_sample if type(home_sample) is int and home_sample > 0 else 0
    next_number = max([reserved, *assigned.values()]) + 1
    result = []
    for page in rows:
        key = identity(page)
        if key not in assigned and paths[key[0]] > 1:
            assigned[key] = next_number
            next_number += 1
        result.append(dict(page, sample_number=assigned[key]) if key in assigned else page)
    return result


def derive_site_freshness(fetch: dict, samples: list[dict]) -> dict:
    """Prefer a reliable homepage date, then the lowest recorded sample age."""
    def state(record):
        if not record:
            return "unmeasured"
        return "dated" if record.get("best_date") else "absent"

    home = fetch.get("freshness") or {}
    selected = home.copy() if home.get("best_date") else {}
    observations = []
    for page in samples:
        record = page.get("freshness") or {}
        url = public_url(page["url"])
        identity = {"sample": page["sample_number"]} if page.get("sample_number") else {}
        evidence = {key: record[key] for key in ("recorded_age_days", "observed_at") if key in record}
        observations.append({"url": url, **identity, **evidence, "state": state(record),
                             "best_date": record.get("best_date"), "source": record.get("source"),
                             "age_days": record.get("age_days"), "age_pending": bool(record.get("age_pending"))})
        if record.get("best_date") and (not home.get("best_date") or home.get("age_pending")):
            if _date_rank(record) < _date_rank(selected):
                selected = dict(record, sampled_from=url, **identity)

    measured = bool(home) or any(row["state"] != "unmeasured" for row in observations)
    return {"homepage_state": state(home), "samples": observations, "selected": selected,
            "state": "dated" if selected else "absent" if measured else "unmeasured"}
