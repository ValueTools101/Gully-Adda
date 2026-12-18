import httpx
import pytest

from app.adapters.http import FetchError, PoliteHttpClient, RobotsDisallowed
from app.config import HttpConfig


def make(handler, tmp_path, **cfg):
    sleeps: list[float] = []
    t = [0.0]
    def sleep(s):
        sleeps.append(s)
        t[0] += s
    client = PoliteHttpClient(
        HttpConfig(cache_dir=str(tmp_path), default_min_interval_seconds=cfg.pop("interval", 0), **cfg),
        transport=httpx.MockTransport(handler), sleep=sleep, clock=lambda: t[0])
    return client, sleeps


def test_robots_disallow_blocks_fetch(tmp_path):
    calls = []
    def handler(req):
        calls.append(req.url.path)
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
        return httpx.Response(200, text="ok")
    c, _ = make(handler, tmp_path)
    assert c.get("https://x.test/public").text == "ok"
    with pytest.raises(RobotsDisallowed):
        c.get("https://x.test/private/data")
    assert "/private/data" not in calls


def test_robots_404_allows_and_5xx_refuses(tmp_path):
    c, _ = make(lambda r: httpx.Response(404) if r.url.path == "/robots.txt" else httpx.Response(200, text="ok"), tmp_path)
    assert c.get("https://a.test/x").text == "ok"
    c2, _ = make(lambda r: httpx.Response(503), tmp_path)
    with pytest.raises(RobotsDisallowed):
        c2.get("https://b.test/x")


def test_retries_with_backoff_then_succeeds(tmp_path):
    n = {"i": 0}
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        n["i"] += 1
        if n["i"] == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        if n["i"] == 2:
            return httpx.Response(503)
        return httpx.Response(200, text="done")
    c, sleeps = make(handler, tmp_path, backoff_base_seconds=1.0)
    assert c.get("https://r.test/x").text == "done"
    assert 7.0 in sleeps                         # honoured Retry-After
    assert any(2.0 <= s <= 2.5 for s in sleeps)  # exponential backoff on 2nd failure


def test_client_errors_not_retried_and_giving_up(tmp_path):
    hits = {"n": 0}
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        hits["n"] += 1
        return httpx.Response(403)
    c, _ = make(handler, tmp_path)
    with pytest.raises(FetchError):
        c.get("https://f.test/x")
    assert hits["n"] == 1
    c2, _ = make(lambda r: httpx.Response(404) if r.url.path == "/robots.txt" else httpx.Response(500), tmp_path, max_retries=2)
    with pytest.raises(FetchError, match="giving up"):
        c2.get("https://g.test/x")


def test_rate_limit_spaces_requests_per_host(tmp_path):
    c, sleeps = make(lambda r: httpx.Response(404) if r.url.path == "/robots.txt" else httpx.Response(200), tmp_path, interval=5)
    c.get("https://h.test/1")
    c.get("https://h.test/2")
    assert sum(sleeps) >= 10  # robots, /1, /2 each 5s apart


def test_cache_serves_within_ttl(tmp_path):
    hits = {"n": 0}
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        hits["n"] += 1
        return httpx.Response(200, text=f"v{hits['n']}")
    c, _ = make(handler, tmp_path)
    first = c.get("https://c.test/x", cache_ttl=60)
    second = c.get("https://c.test/x", cache_ttl=60)
    assert (first.text, second.text, second.from_cache, hits["n"]) == ("v1", "v1", True, 1)
    assert c.get("https://c.test/x", cache_ttl=0).text == "v2"
