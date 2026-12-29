"""Bounded HTTP transport for CLI audits. No proxy, credentials or automatic redirects."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import socket
import stat
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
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
        # Preserve per-header UA scopes, including an earlier restrictive value.
        tags = response.headers.get_all("X-Robots-Tag")
        if tags:
            safe_headers["X-Robots-Tag"] = tags
        result = CachedResponse(response.status, safe_headers,
                                body.decode(response.headers.get_content_charset() or "utf-8", "replace"), url)
        result.observed_at = datetime.now(timezone.utc).isoformat()
        result.byte_count = len(body)
        return result
    finally:
        conn.close()


def _local_path(work, batch):
    # Bind the private comparison key to this collection and this directory.
    # A copied work file must not grant access to the original comparison key.
    info = work.stat()
    local = f"{work.resolve()}:{info.st_dev}:{info.st_ino}:{batch}"
    return Path(tempfile.gettempdir()) / ("audit-" + hashlib.sha256(local.encode()).hexdigest())


def local_key(work, ledger):
    batch = ledger.get("match_batch")
    if os.name != "posix" or not work or not isinstance(batch, str) or not re.fullmatch("[0-9a-f]{32}", batch):
        return None
    try:
        fd = os.open(_local_path(work, batch), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and not info.st_mode & 0o077 and info.st_size == 32):
                key = os.read(fd, 32)
                return key if len(key) == 32 else None
        finally:
            os.close(fd)
    except OSError:
        pass
    return None


def link_id(key, destination):
    """Compare canonical addresses without exporting a guessable URL digest."""
    return hmac.digest(key, json.dumps(page_key(destination)).encode(), "sha256").hex()


def hidden_paths(ledger, retained, articles):
    """Remember redacted link targets even after their source page is replaced."""
    paths = {public_url(url) for url in ledger.get("hidden_paths", []) if isinstance(url, str)}
    rows = [*ledger.get("observations", []), *retained, articles,
            *(articles.get("pages") or []), *(articles.get("product_pages") or [])]
    for row in rows:
        if not isinstance(row, dict):
            continue
        for ref in [row, *(row.get("internal_links") or [])]:
            if not isinstance(ref, dict):
                continue
            path, query = page_key(ref.get("url"))
            if (query or ref.get("has_query") or ref.get("query_sample") or ref.get("sample")
                    or ref.get("previous_sample") or (ref.get("access") or {}).get("sample")):
                paths.add(path)
    return paths - {""}


class _Hop(dict):
    """URLs retained for this run only. JSON contains the redacted mapping."""
    pass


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
        self.reserved = {}
        self.retained_raw = set()
        self.sample_offset = 0
        self.pending_paths = set()
        self.batch = os.urandom(16).hex()
        self.match_key = os.urandom(32)
        self._saved_key = False
        self.link_ids = {}
        self.requests = 0
        self.brand_lookup = False

    def identify(self, page):
        """Keep a confirmed retained ordinal, otherwise number this selection."""
        key = page_key(page["url"])
        if not key[1]:
            page["has_query"] = False
            return
        if key[0] in self.pending_paths:
            page["identity_pending"] = True
        if key not in self.query_samples:
            number = self.reserved.get(key)
            if not number:
                number = max([self.sample_offset, *self.query_samples.values()]) + 1
            self.query_samples[key] = number
        number = self.query_samples[key]
        page["query_sample"] = number
        if page.get("access"):
            page["access"]["sample"] = number

    def persist(self, work, previous=None, checks=(), *, articles=None):
        """Keep the last stage and stop decision with the batch, including supplemental fetches."""
        previous = previous or {}
        ledger = dict(previous, stopped=bool(self.stopped or previous.get("stopped")),
                      observations=[*previous.get("observations", []), *self.observations.values()])
        retained = [self.outputs.get("fetch"), *(self.outputs.get("pages", {}).get("found") or {}).values()]
        paths = hidden_paths(ledger, retained, articles or self.outputs.get("articles", {}))
        if paths:
            ledger["hidden_paths"] = sorted(paths)
        if self.outputs and os.name == "posix":
            tags = {str(p["query_sample"]): link_id(self.match_key, p["url"])
                    for p in retained if isinstance(p, dict) and p.get("query_sample")}
            if tags or self.link_ids:
                # The CLI persists twice when deep checks follow collection.
                if not self._saved_key:
                    try:
                        path = _local_path(work, self.batch)
                        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                        with os.fdopen(fd, "wb") as f:
                            f.write(self.match_key)
                        self._saved_key = True
                    except OSError:
                        pass  # No private storage: leave future matches unconfirmed.
                if self._saved_key:
                    ledger.update(match_batch=self.batch, query_ids=tags, link_ids=self.link_ids)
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
            step = _Hop(url=public_url(current), status=response.status_code, query_hidden=bool(urlsplit(current).query))
            step.address = current
            from .search import headers_for_search
            step["robots_headers"] = headers_for_search(response.headers)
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
            if key[1]:
                observation["has_query"] = True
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
                step.endpoint = response.url
                step["query_hidden"] |= bool(urlsplit(response.url).query)
            if response.status_code not in (301, 302, 303, 307, 308):
                return response
            location = response.headers.get("Location")
            if not location:
                raise ValueError("重定向无 Location")
            current = urldefrag(urljoin(current, location)).url
            step["location"] = public_url(current)
        raise ValueError("重定向超过五次")
