"""AI 爬虫 UA 重放实测 — 经验性补充 robots.txt 声明（声明 ≠ 实际）。

先抓浏览器基线，再以每个爬虫 UA 重放，对比状态码 / 内容相似度，
识别"robots 放行但 WAF 静默拦截"的不一致。

并发探测会被 Cloudflare 等 WAF 判定为爬虫洪峰并返回 429，导致全部 UA
被误判为「拦截」。因此改为串行 + 间隔，并对 429/503 做一次退避重试：
只有重试后仍被限流才记为拦截。
"""
from __future__ import annotations

import re
import time
from difflib import SequenceMatcher
from urllib.parse import urlparse

from .crawlers import AI_CRAWLERS, BOT_CLASSES
from .http_utils import get, is_challenge_page

_WAF_PRODUCTS = (
    ("Cloudflare", lambda h, c: "cf-ray" in h or "cloudflare" in h.get("server", "")),
    ("AWS CloudFront", lambda h, c: "x-amz-cf-id" in h),
    ("Akamai", lambda h, c: "akamai" in h.get("server", "") or "akamaighost" in h.get("server", "")),
    ("Sucuri", lambda h, c: "sucuri" in h.get("server", "")),
    ("Imperva Incapsula", lambda h, c: "x-iinfo" in h or "incap_ses" in c),
    ("Fastly", lambda h, c: "fastly" in h.get("server", "") or "x-fastly-request-id" in h),
)


def _detect_waf(resp) -> list:
    headers = {k.lower(): str(v).lower() for k, v in resp.headers.items()}
    cookies = headers.get("set-cookie", "")
    found = []
    for product, pred in _WAF_PRODUCTS:
        try:
            if pred(headers, cookies) and product not in found:
                found.append(product)
        except Exception:
            pass
    return found


def _similarity(a: str, b: str) -> float:
    norm = lambda t: re.sub(r"\s+", " ", (t or "")[:10000]).strip().lower()
    return SequenceMatcher(None, norm(a), norm(b)).ratio()


def probe_bots(url: str, timeout: int = 15, delay: float = 1.0) -> dict:
    result = {
        "url": url, "baseline": {}, "wafs_detected": [], "probes": [],
        "class_scores": {}, "verdict": "", "overall_score": None, "errors": [],
    }
    if urlparse(url).scheme not in ("http", "https"):
        result["errors"].append("不支持的协议")
        return result

    try:
        base = get(url, timeout=timeout)
    except Exception as e:
        result["errors"].append(f"基线抓取失败：{e}")
        return result

    base_html = base.text or ""
    result["baseline"] = {"status": base.status_code, "length": len(base_html)}
    result["wafs_detected"] = [{"product": p} for p in _detect_waf(base)]
    base_len = result["baseline"]["length"]

    def _probe_one(name: str, meta: dict) -> dict:
        probe = {"bot": name, "class": meta["class"], "operator": meta["operator"],
                 "status": None, "similarity": None, "blocked": False,
                 "payment_required": False, "block_reason": None,
                 "attempts": 0}
        # 429/503 往往来自并发触发的限流而非针对性封禁：退避后重测一次
        for attempt in range(2):
            probe["attempts"] = attempt + 1
            try:
                r = get(url, timeout=timeout, headers={"User-Agent": meta["ua"]})
            except Exception as e:
                if scope:
                    probe["block_reason"] = "未测量"
                    return probe
                probe["blocked"] = True
                probe["block_reason"] = f"request_error: {e}"
                return probe
            body = r.text or ""
            probe["status"] = r.status_code
            if scope and r.access["state"] != "normal":
                probe["block_reason"] = "未测量"
                return probe
            if r.status_code == 429 or r.status_code == 503:
                if attempt == 0 and delay > 0:
                    time.sleep(delay * 3)
                continue
            if r.status_code == 402:
                probe["payment_required"] = True
                probe["block_reason"] = "payment-required"
            elif r.status_code in (403, 406):
                probe["blocked"] = True
                probe["block_reason"] = f"http_{r.status_code}"
            elif not scope and is_challenge_page(body, r.status_code):
                probe["blocked"] = True
                probe["block_reason"] = "challenge_page"
            else:
                sim = _similarity(base_html, body)
                probe["similarity"] = round(sim, 3)
                ratio = len(body) / base_len if base_len else 1.0
                if sim < 0.4 and ratio < 0.5:
                    probe["blocked"] = True
                    probe["block_reason"] = "content_stripped"
            return probe
        probe["blocked"] = True
        probe["block_reason"] = f"http_{probe['status']}"
        return probe

    from .scope import active_scope
    scope = active_scope.get()
    # 串行重放：并发会触发 WAF 的速率限制，把限流误判成针对性封禁
    for name, meta in AI_CRAWLERS.items():
        if scope and scope.stopped:
            result["error"] = "访问受限，未完成模拟探测"
            result["verdict"] = "INCONCLUSIVE"
            return result
        probe = _probe_one(name, meta)
        if scope and (scope.stopped or probe["block_reason"] == "未测量"):
            result["error"] = "访问受限或响应异常，模拟探测未完成"
            result["verdict"] = "INCONCLUSIVE"
            return result
        result["probes"].append(probe)
        if delay > 0:
            time.sleep(delay)

    result["probes"].sort(key=lambda p: list(AI_CRAWLERS).index(p["bot"]))

    result.update(summarize(result["probes"]))
    return result


def summarize(probes):
    """Use the collector's scoring rules for both collection and historical verification."""
    result = {"class_scores": {}}
    # 分类得分：每类 100 - 100*受阻占比；总分为检索0.5/传统0.35/训练0.15 加权
    by_class = {c: [] for c in BOT_CLASSES}
    for p in probes:
        by_class[p["class"]].append(p)
    for cls in BOT_CLASSES:
        group = by_class[cls]
        if group:
            blocked = sum(1 for p in group if p["blocked"])
            result["class_scores"][cls] = max(0, round(100 * (1 - blocked / len(group))))
        else:
            result["class_scores"][cls] = None

    retrieval = [s for c in ("live-retrieval", "search-index")
                 for s in [result["class_scores"].get(c)] if s is not None]
    retrieval = sum(retrieval) // len(retrieval) if retrieval else None
    traditional = result["class_scores"].get("traditional-search")
    training = result["class_scores"].get("training")

    def meets(v, t):
        return v is None or v >= t

    if retrieval is None:
        verdict = "INCONCLUSIVE"
    elif meets(retrieval, 90) and meets(traditional, 90):
        verdict = "OPEN" if meets(training, 70) else "HEALTHY_PUBLISHER"
    elif meets(retrieval, 70) and meets(traditional, 70):
        verdict = "PARTIALLY_BLOCKED"
    elif (retrieval or 0) >= 40 or (traditional or 0) >= 40:
        verdict = "MOSTLY_BLOCKED"
    else:
        verdict = "BLOCKED"
    result["verdict"] = verdict

    weighted = [(retrieval, 0.5), (traditional, 0.35), (training, 0.15)]
    wsum = sum(w for s, w in weighted if s is not None)
    result["overall_score"] = (
        round(sum(s * w for s, w in weighted if s is not None) / wsum) if wsum else None
    )
    return result
