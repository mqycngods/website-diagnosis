"""Cross-page evidence used by the report."""
from __future__ import annotations

from collections import Counter
from html import escape
from urllib.parse import urldefrag, urlsplit

from .access import STOP, classify, public_url
from .freshness import _parse_date, age_tier


def _readable_sample(page: dict) -> bool:
    """A saved normal label cannot override a restricted response or an empty body."""
    status = page.get("status_code")
    access = page.get("access") or {}
    if (status not in (200, 203) or page.get("error") or page.get("challenge_detected")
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
        html = content if key == "html" else "<body>" + escape(content) + "</body>"
        if classify(page["url"], status, text=html)["state"] != "normal":
            return False
        has_body = True
    # Legacy records may retain only a positive word count. Full document
    # describes the markup structure, not whether there was any content.
    words = page.get("word_count")
    return has_body or (type(words) is int and words > 0)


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
    elif (isinstance(fr.get("best_date"), str) and _parse_date(fr["best_date"])
          and type(age) is int and isinstance(tier, str)):
        expected = age_tier(age)
        if tier and tier != expected:
            page["freshness"] = dict(fr, age_days=None, tier=None, age_pending=True)
        else:
            page["freshness"] = dict(fr, tier=expected)
    return page


def _date_rank(record):
    """Prefer known age, then a dated observation, explicit absence, then no evidence."""
    if not record.get("best_date"):
        return (2 if record else 3, 0)
    age = record.get("age_days")
    return (1, 0) if age is None else (0, age)


def date_samples(articles: dict, homepage: str) -> list[dict]:
    """Filter and merge by original response identity before removing query strings."""
    if not isinstance(articles, dict) or articles.get("error"):
        return []
    samples = {}
    for group in ("pages", "product_pages"):
        rows = articles.get(group)
        if not isinstance(rows, list):
            continue
        for page in rows:
            if not isinstance(page, dict) or not isinstance(page.get("url"), str):
                continue
            url = page["url"]
            if not public_url(url) or urlsplit(url).hostname != urlsplit(homepage).hostname:
                continue
            key = urldefrag(url).url
            if key == urldefrag(homepage).url or not _readable_sample(page):
                continue
            page = dated_page(page)
            prior = samples.get(key)
            if prior is None or _date_rank(page.get("freshness", {})) < _date_rank(prior.get("freshness", {})):
                samples[key] = page
    # Only ambiguous display paths need a number. Share it with audit checks.
    paths = Counter(public_url(url) for url in [homepage, *samples])
    return [dict(page, sample_number=i) if paths[public_url(url)] > 1 else page
            for i, (url, page) in enumerate(samples.items(), 1)]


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
        observations.append({"url": url, **identity, "state": state(record),
                             "best_date": record.get("best_date"), "source": record.get("source"),
                             "age_days": record.get("age_days"), "age_pending": bool(record.get("age_pending"))})
        if record.get("best_date") and (not home.get("best_date") or home.get("age_pending")):
            if _date_rank(record) < _date_rank(selected):
                selected = dict(record, sampled_from=url, **identity)

    measured = bool(home) or any(row["state"] != "unmeasured" for row in observations)
    return {"homepage_state": state(home), "samples": observations, "selected": selected,
            "state": "dated" if selected else "absent" if measured else "unmeasured"}
