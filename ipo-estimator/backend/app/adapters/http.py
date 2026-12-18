"""Polite HTTP client shared by every adapter.

* robots.txt is checked before every fetch (RFC 9309 semantics: 4xx on
  robots.txt means no restrictions, 5xx or network failure means do not fetch).
* per-host minimum interval between requests (rate limit)
* on-disk response cache with TTL
* retries with exponential backoff + jitter on network errors, 429 and 5xx,
  honouring Retry-After
* one identifying, non-personal User-Agent
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from ..config import HttpConfig

log = logging.getLogger(__name__)


class FetchError(RuntimeError):
    pass


class RobotsDisallowed(FetchError):
    pass


@dataclass
class FetchResult:
    url: str
    status_code: int
    text: str
    from_cache: bool
    fetched_at: float  # epoch seconds when the bytes were actually downloaded

    def json(self):
        return json.loads(self.text)


class PoliteHttpClient:
    def __init__(
        self,
        config: HttpConfig,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._sleep = sleep
        self._clock = clock
        self._client = httpx.Client(
            headers={"User-Agent": config.user_agent, "Accept-Language": "en-IN,en;q=0.9"},
            timeout=config.timeout_seconds,
            follow_redirects=True,
            transport=transport,
        )
        self._last_request: dict[str, float] = {}
        self._host_interval: dict[str, float] = {}
        self._robots: dict[str, RobotFileParser | None] = {}
        self._lock = threading.Lock()
        self._cache_dir = Path(config.cache_dir)

    # -- configuration -------------------------------------------------
    def set_min_interval(self, host: str, seconds: float) -> None:
        self._host_interval[host] = seconds

    def close(self) -> None:
        self._client.close()

    # -- rate limiting -------------------------------------------------
    def _wait_turn(self, host: str) -> None:
        interval = self._host_interval.get(host, self.config.default_min_interval_seconds)
        with self._lock:
            last = self._last_request.get(host)
            now = self._clock()
            if last is not None and now - last < interval:
                self._sleep(interval - (now - last))
            self._last_request[host] = self._clock()

    # -- robots.txt ----------------------------------------------------
    def _robots_for(self, scheme: str, host: str) -> RobotFileParser | None:
        """Returns a parser, or None meaning 'no restrictions'. Raises
        RobotsDisallowed when robots.txt is unreachable for server reasons."""
        key = f"{scheme}://{host}"
        if key in self._robots:
            return self._robots[key]
        url = f"{key}/robots.txt"
        self._wait_turn(host)
        try:
            resp = self._client.get(url)
        except httpx.TransportError as e:
            raise RobotsDisallowed(f"robots.txt unreachable for {host}: {e}") from e
        if resp.status_code >= 500:
            raise RobotsDisallowed(f"robots.txt returned {resp.status_code} for {host}; not fetching")
        if resp.status_code >= 400:
            parser = None
        else:
            parser = RobotFileParser()
            parser.parse(resp.text.splitlines())
        self._robots[key] = parser
        return parser

    def check_allowed(self, url: str) -> None:
        if not self.config.respect_robots_txt:
            return
        parts = urlsplit(url)
        parser = self._robots_for(parts.scheme, parts.netloc)
        if parser is not None and not parser.can_fetch(self.config.user_agent, url):
            raise RobotsDisallowed(f"robots.txt disallows {url}")

    # -- cache -----------------------------------------------------------
    def _cache_path(self, url: str) -> Path:
        return self._cache_dir / (hashlib.sha256(url.encode()).hexdigest() + ".json")

    def _cache_get(self, url: str, ttl: float) -> FetchResult | None:
        p = self._cache_path(url)
        if ttl <= 0 or not p.exists():
            return None
        data = json.loads(p.read_text())
        if time.time() - data["fetched_at"] > ttl:
            return None
        return FetchResult(url, data["status_code"], data["text"], True, data["fetched_at"])

    def _cache_put(self, res: FetchResult) -> None:
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._cache_path(res.url).write_text(
            json.dumps({"status_code": res.status_code, "text": res.text, "fetched_at": res.fetched_at})
        )

    # -- fetch -----------------------------------------------------------
    def get(self, url: str, *, cache_ttl: float = 0, headers: dict[str, str] | None = None) -> FetchResult:
        cached = self._cache_get(url, cache_ttl)
        if cached:
            return cached
        self.check_allowed(url)
        host = urlsplit(url).netloc
        last_err: Exception | None = None
        for attempt in range(self.config.max_retries + 1):
            self._wait_turn(host)
            try:
                resp = self._client.get(url, headers=headers)
            except httpx.TransportError as e:
                last_err = e
                delay = None
            else:
                if resp.status_code == 429 or resp.status_code >= 500:
                    last_err = FetchError(f"HTTP {resp.status_code} for {url}")
                    delay = _retry_after(resp)
                elif resp.status_code >= 400:
                    raise FetchError(f"HTTP {resp.status_code} for {url}")
                else:
                    res = FetchResult(url, resp.status_code, resp.text, False, time.time())
                    if cache_ttl > 0:
                        self._cache_put(res)
                    return res
            if attempt < self.config.max_retries:
                if delay is None:
                    delay = self.config.backoff_base_seconds * (2 ** attempt) * (1 + random.random() * 0.25)
                log.warning("fetch %s failed (%s); retry %d in %.1fs", url, last_err, attempt + 1, delay)
                self._sleep(delay)
        raise FetchError(f"giving up on {url}: {last_err}") from last_err


def _retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("Retry-After")
    if value and value.isdigit():
        return min(float(value), 300.0)
    return None
