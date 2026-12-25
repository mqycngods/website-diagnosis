"""Bounded HTTP transport for CLI audits. No proxy, credentials or automatic redirects."""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from urllib.parse import urldefrag, urljoin, urlsplit

from requests.structures import CaseInsensitiveDict

from .access import classify, public_url, restricted_path, STOP
from .cache import CachedResponse, MemoryCache
from .context import page_key

active_scope = ContextVar("audit_scope", default=None)


def target(url):
    p = urlsplit(url)
    if (p.scheme not in ("http", "https") or not p.hostname or p.username is not None
            or p.port not in (None, 443 if p.scheme == "https" else 80)
            or "\\" in url or re.search(r"[\x00-\x20\x7f]", url)
            or not re.fullmatch(r"[a-z0-9.-]+", p.hostname)
            or "." not in p.hostname or p.hostname.endswith((".local", ".internal", ".localhost", "."))):
        raise ValueError("仅接受公开 HTTP(S) 地址和默认端口")
    try:
        address = ipaddress.ip_address(p.hostname)
    except ValueError:
        return p
    if not _public(address):
        raise ValueError("不访问非公网地址")
    return p


def _public(ip):
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_link_local)


def _request(url, headers, timeout):
    p = target(url)
    port = p.port or (443 if p.scheme == "https" else 80)
    answers = socket.getaddrinfo(p.hostname, port, type=socket.SOCK_STREAM)
    if not answers or any(not _public(ipaddress.ip_address(a[4][0])) for a in answers):
        raise ValueError("域名含非公网解析结果")
    # Connect to the vetted address, preserving Host, TLS SNI and certificate checks.
    family, kind, proto, _, address = answers[0]
    conn_type = http.client.HTTPSConnection if p.scheme == "https" else http.client.HTTPConnection
    conn = conn_type(p.hostname, port=port, timeout=timeout)

    def connect(*args, **kwargs):
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(address)
            return sock
        except OSError:
            sock.close()
            raise

    conn._create_connection = connect
    try:
        path = p.path or "/"
        conn.request("GET", path + ("?" + p.query if p.query else ""),
                     headers={**headers, "Accept-Encoding": "identity"})
        response = conn.getresponse()
        body = response.read(5_000_001)
        if len(body) > 5_000_000 or response.getheader("Content-Encoding", "identity") != "identity":
            raise ValueError("响应体超限或编码不支持")
        safe_headers = CaseInsensitiveDict((k, v) for k, v in response.getheaders()
                                           if k.lower() != "set-cookie")
        result = CachedResponse(response.status, safe_headers,
                                body.decode(response.headers.get_content_charset() or "utf-8", "replace"), url)
        result.observed_at = datetime.now(timezone.utc).isoformat()
        result.byte_count = len(body)
        return result
    finally:
        conn.close()


def link_id(batch, destination):
    """Batch-local equality check. Only the ledger needs this digest."""
    return hashlib.sha256((batch + "\n" + urldefrag(destination).url).encode()).hexdigest()


class Scope:
    def __init__(self, root, cache=None, *, single=False):
        self.root = target(urldefrag(root).url)
        self.single = single
        self.cache = cache or MemoryCache()
        self.stopped = set()
        self.paths = {}
        self.last_response = {}
        self.observations = {}
        self.outputs = {}
        self.query_samples = {}
        self.sample_offset = 0
        self.batch = os.urandom(16).hex()
        self.link_ids = {}
        self.requests = 0
        self.brand_lookup = False

    def identify(self, page):
        """Keep query identity in memory only. Persist an ordinal, never a URL digest."""
        key = page_key(page["url"])
        if key[1]:
            number = self.query_samples.setdefault(key, self.sample_offset + len(self.query_samples) + 1)
            page["query_sample"] = number
            if page.get("access"):
                page["access"]["sample"] = number

    def persist(self, work, previous=None, checks=()):
        """Keep the last stage and stop decision with the batch, including supplemental fetches."""
        previous = previous or {}
        ledger = dict(previous, stopped=bool(self.stopped or previous.get("stopped")),
                      observations=[*previous.get("observations", []), *self.observations.values()])
        if self.link_ids:
            ledger["batch"] = self.batch
            ledger["link_ids"] = self.link_ids
        if checks:
            ledger["supplemental"] = [row for row in checks if row["key"] in
                                      ("privacy", "terms", "subdomain") and row["state"] != "未测"]
        path = work / "access.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)

    @contextmanager
    def activate(self):
        token = active_scope.set(self)
        try:
            yield self
        finally:
            active_scope.reset(token)

    def check(self, url):
        p = target(url)
        if restricted_path(url):
            self.stopped.add(self.root.hostname)
            raise ValueError("禁止访问验证或登录目标")
        if self.brand_lookup and not self.stopped and p.scheme == "https" and p.path == "/w/api.php" \
                and p.hostname in ("www.wikidata.org", "en.wikipedia.org"):
            return
        if (p.hostname != self.root.hostname or
                (p.scheme != self.root.scheme and p.scheme != "https") or
                (self.single and p.geturl() != self.root.geturl())):
            raise ValueError("目标超出授权范围")

    def get(self, url, headers, timeout):
        from .crawlers import AI_CRAWLERS
        ua = headers["User-Agent"]
        current = urldefrag(url).url
        trail = self.paths[url, ua] = []
        seen = set()
        for _ in range(6):
            self.check(current)
            if current in seen:
                raise ValueError("重定向环路")
            seen.add(current)
            response = self.cache.get(current, ua)
            if response is None:
                if self.stopped:
                    raise ValueError("访问受限，已停止请求")
                if self.requests >= 64:
                    raise ValueError("已达本次请求上限")
                self.requests += 1
                response = _request(current, headers, timeout)
                self.cache.set(current, ua, response)
            response.headers = CaseInsensitiveDict(response.headers)
            step = {"url": public_url(current), "status": response.status_code}
            trail.append(step)
            bot = next((name for name, meta in AI_CRAWLERS.items() if meta["ua"] == ua), None)
            observation = classify(current, response.status_code, response.headers, response.text,
                                   ua=bot or "浏览器 UA", simulated=bool(bot),
                                   size=getattr(response, "byte_count", None),
                                   observed_at=getattr(response, "observed_at", None))
            # probe_bots compares decoded text, not the wire size or rendered text.
            observation["decoded_chars"] = len(response.text)
            key = page_key(current)
            observation["is_target"] = key == page_key(self.root.geturl())
            if key in self.query_samples:
                observation["sample"] = self.query_samples[key]
            self.observations[current, ua] = observation
            self.last_response[url, ua] = observation
            response.access = observation
            if observation["state"] in STOP or response.status_code == 503:
                self.stopped.add(self.root.hostname)
                raise ValueError(f"访问受限或挑战页 HTTP {response.status_code}")
            if response.url != current:  # older cache only recorded the final URL
                self.check(response.url)
                step["cached_final"] = public_url(response.url)
            if response.status_code not in (301, 302, 303, 307, 308):
                return response
            location = response.headers.get("Location")
            if not location:
                raise ValueError("重定向无 Location")
            current = urldefrag(urljoin(current, location)).url
            step["location"] = public_url(current)
        raise ValueError("重定向超过五次")
