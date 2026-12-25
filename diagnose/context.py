"""Cross-page evidence used by the report."""
from __future__ import annotations

from urllib.parse import urlsplit

from .access import public_url


def date_samples(articles: dict, homepage: str) -> list[dict]:
    """Use the same readable, same-host responses for date selection and blockers."""
    from .audit import usable

    if not isinstance(articles, dict) or articles.get("error"):
        return []
    samples = []
    for group in ("pages", "product_pages"):
        rows = articles.get(group)
        if not isinstance(rows, list):
            continue
        for page in rows:
            if not isinstance(page, dict) or page.get("status_code") not in (200, 203) or not usable(page):
                continue
            url = public_url(page.get("url"))
            if url and url != homepage and urlsplit(url).hostname == urlsplit(homepage).hostname:
                samples.append(page)
    return samples


def derive_site_freshness(fetch: dict, samples: list[dict]) -> dict:
    """Prefer the homepage date, otherwise the lowest recorded age among dated samples."""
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
        observations.append({"url": url, "state": state(record), "best_date": record.get("best_date"),
                             "source": record.get("source"), "age_days": record.get("age_days")})
        if not home.get("best_date") and record.get("best_date"):
            if not selected or record["age_days"] < selected["age_days"]:
                selected = dict(record, sampled_from=url)

    measured = bool(home) or any(row["state"] != "unmeasured" for row in observations)
    return {"homepage_state": state(home), "samples": observations, "selected": selected,
            "state": "dated" if selected else "absent" if measured else "unmeasured"}
