#!/usr/bin/env python3
"""Offline tests for Indeed bot-detection wall detection and retry logic.

Mocks the FlareSolverr HTTP layer so the probabilistic wall is exercised
deterministically. Run: python3 tests/test_indeed_wall.py
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sources.indeed import Tools  # noqa: E402

WALL_SIGNIN_HTML = (
    "<html><head><title>\n        Sign In | Indeed Accounts\n    </title></head>"
    "<body>please sign in</body></html>"
)
WALL_INTERSTITIAL_HTML = (
    "<html><head><title>Authenticating...</title></head>"
    "<body>checking your browser…</body></html>"
)
REAL_JOB_HTML = (
    "<html><head><title>Softwarearchitekt Embedded Systems (m/w/d) - München - Indeed.com</title>"
    "</head><body><div class='jobsearch-JobInfoHeader'>Real job content here, long enough "
    "to pass the 500 byte minimum check. " + ("x" * 600) + "</div></body></html>"
)


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class FakeFlareClient:
    """Returns scripted FlareSolverr responses in order; repeats the last."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    async def post(self, url, json=None):
        self.calls += 1
        item = self.script[min(self.calls - 1, len(self.script) - 1)]
        kind, payload = item
        if kind == "wall_url":
            return FakeResponse({
                "status": "ok",
                "message": "Challenge not detected!",
                "solution": {
                    "url": "https://secure.indeed.com/auth?hl=en_US&from=bot-detection-anonymous-x",
                    "status": 200,
                    "response": WALL_SIGNIN_HTML,
                },
            })
        if kind == "wall_title":
            return FakeResponse({
                "status": "ok",
                "message": "Challenge not detected!",
                "solution": {
                    "url": "https://de.indeed.com/viewjob?jk=abc",
                    "status": 200,
                    "response": payload,
                },
            })
        if kind == "error":
            return FakeResponse({"status": "error", "message": payload})
        if kind == "short":
            return FakeResponse({
                "status": "ok",
                "message": "Challenge not detected!",
                "solution": {"url": "https://de.indeed.com/x", "status": 200, "response": "tiny"},
            })
        if kind == "real":
            return FakeResponse({
                "status": "ok",
                "message": "Challenge not detected!",
                "solution": {
                    "url": "https://de.indeed.com/viewjob?jk=abc",
                    "status": 200,
                    "response": REAL_JOB_HTML,
                },
            })
        raise AssertionError(f"unknown script kind {kind}")


def make_tools(**overrides):
    t = Tools()
    for k, v in overrides.items():
        setattr(t.valves, k, v)
    # keep tests fast
    t.valves.RETRY_BASE_DELAY_SECONDS = 0.01
    t.valves.RETRY_MAX_DELAY_SECONDS = 0.02
    return t


async def run_async(fn):
    return await fn()


def test_wall_detection():
    t = make_tools()
    assert t._is_signin_wall(WALL_SIGNIN_HTML, "https://de.indeed.com/viewjob?jk=x")
    assert t._is_signin_wall(
        "<html><body>x</body></html>",
        "https://secure.indeed.com/auth?hl=en_US&from=bot-detection-anonymous-y",
    )
    assert t._is_signin_wall(WALL_INTERSTITIAL_HTML, "https://de.indeed.com/viewjob?jk=x")
    assert not t._is_signin_wall(REAL_JOB_HTML, "https://de.indeed.com/viewjob?jk=x")
    # a job page whose body merely mentions the words must not trigger
    assert not t._is_signin_wall(
        "<html><head><title>Dev - Indeed.com</title></head><body>Sign In | Indeed Accounts "
        "is just text here</body></html>",
        "https://de.indeed.com/viewjob?jk=x",
    )
    print("PASS test_wall_detection")


def test_retry_until_real():
    t = make_tools(MAX_FLARE_ATTEMPTS=6)
    client = FakeFlareClient([
        ("wall_url", None),
        ("wall_title", WALL_INTERSTITIAL_HTML),
        ("error", "Error solving the challenge. Timeout"),
        ("real", None),
    ])
    html = asyncio.run(t._fetch_via_flare(client, "https://de.indeed.com/viewjob?jk=abc"))
    assert html == REAL_JOB_HTML
    assert client.calls == 4
    print("PASS test_retry_until_real")


def test_all_walls_raise_with_count():
    t = make_tools(MAX_FLARE_ATTEMPTS=4)
    client = FakeFlareClient([("wall_url", None)])
    try:
        asyncio.run(t._fetch_via_flare(client, "https://de.indeed.com/viewjob?jk=abc"))
        raise AssertionError("expected RuntimeError")
    except RuntimeError as e:
        msg = str(e)
        assert "failed after 4 attempts" in msg, msg
        assert "4 bot-detection wall hits" in msg, msg
        assert client.calls == 4
    print("PASS test_all_walls_raise_with_count")


def test_short_html_retried():
    t = make_tools(MAX_FLARE_ATTEMPTS=3)
    client = FakeFlareClient([("short", None), ("real", None)])
    html = asyncio.run(t._fetch_via_flare(client, "https://de.indeed.com/viewjob?jk=abc"))
    assert html == REAL_JOB_HTML
    assert client.calls == 2
    print("PASS test_short_html_retried")


def test_search_surfaces_blocked_abstracts():
    """indeed_search must keep the listing usable and note blocked abstracts."""
    t = make_tools(MAX_FLARE_ATTEMPTS=2)
    search_html = (
        "<html><body>"
        "<div class='job_seen_beacon'>"
        "<a data-jk='aaaaaaaaaaaaaaaa' href='#'><span id='jobTitle-1'>Test Job</span></a>"
        "<div data-testid='company-name'>ACME</div>"
        "<div data-testid='text-location'>München</div>"
        "</div></body></html>"
    )

    class SearchClient(FakeFlareClient):
        async def post(self, url, json=None):
            self.calls += 1
            if self.calls == 1:
                # search page is long enough to pass the length check
                return FakeResponse({
                    "status": "ok",
                    "message": "Challenge not detected!",
                    "solution": {
                        "url": "https://de.indeed.com/jobs?q=x",
                        "status": 200,
                        "response": search_html + ("<!-- pad -->" * 60),
                    },
                })
            # every detail fetch (abstract) hits the wall
            return FakeResponse({
                "status": "ok",
                "message": "Challenge not detected!",
                "solution": {
                    "url": "https://secure.indeed.com/auth?from=bot-detection-anonymous-z",
                    "status": 200,
                    "response": WALL_SIGNIN_HTML,
                },
            })

    client = SearchClient([])

    async def _run():
        import httpx
        # monkeypatch the client constructor used inside indeed_search
        real_cls = httpx.AsyncClient

        class PatchedClient(real_cls):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self._fake = client

            async def post(self, url, json=None):
                return await self._fake.post(url, json=json)

        httpx.AsyncClient = PatchedClient
        try:
            return await t.indeed_search(
                q="Test", location="München", limit=5, abstract=True
            )
        finally:
            httpx.AsyncClient = real_cls

    out = asyncio.run(_run())
    assert "### 1. Test Job — ACME" in out, out
    assert "Abstract:** unavailable" in out, out
    assert "bot-detection wall" in out, out
    assert "blocked by Indeed's" not in out  # old wording must be gone
    assert "1 hit Indeed's anonymous bot-detection wall" in out, out
    print("PASS test_search_surfaces_blocked_abstracts")


def test_search_labels_non_wall_failures_correctly():
    """A non-wall fetch error must NOT be labeled as a bot-detection wall."""
    t = make_tools(MAX_FLARE_ATTEMPTS=2)
    search_html = (
        "<html><body>"
        "<div class='job_seen_beacon'>"
        "<a data-jk='bbbbbbbbbbbbbbbb' href='#'><span id='jobTitle-1'>Other Job</span></a>"
        "<div data-testid='company-name'>Beta</div>"
        "<div data-testid='text-location'>Berlin</div>"
        "</div></body></html>"
    )

    class SearchClient(FakeFlareClient):
        async def post(self, url, json=None):
            self.calls += 1
            if self.calls == 1:
                return FakeResponse({
                    "status": "ok",
                    "message": "Challenge not detected!",
                    "solution": {
                        "url": "https://de.indeed.com/jobs?q=x",
                        "status": 200,
                        "response": search_html + ("<!-- pad -->" * 60),
                    },
                })
            # detail fetch fails with a FlareSolverr error (NOT a wall)
            return FakeResponse({"status": "error", "message": "Error solving the challenge. Timeout"})

    client = SearchClient([])

    async def _run():
        import httpx
        real_cls = httpx.AsyncClient

        class PatchedClient(real_cls):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self._fake = client

            async def post(self, url, json=None):
                return await self._fake.post(url, json=json)

        httpx.AsyncClient = PatchedClient
        try:
            return await t.indeed_search(q="Test", location="Berlin", limit=5, abstract=True)
        finally:
            httpx.AsyncClient = real_cls

    out = asyncio.run(_run())
    assert "### 1. Other Job — Beta" in out, out
    assert "Abstract:** unavailable — fetch failed:" in out, out
    # must not blame the bot-detection wall for a non-wall error:
    # no wall annotation line, and the summary must not count wall hits
    assert "served its anonymous bot-detection wall" not in out, out
    assert "hit Indeed's anonymous bot-detection wall" not in out, out
    assert "0 bot-detection wall hits" in out, out
    assert "1 failed for other reasons" in out, out
    print("PASS test_search_labels_non_wall_failures_correctly")


MOSAIC_SEARCH_HTML = (
    "<html><body><div class='mosaic-zone'>"
    # card WITH snippet (new mosaic layout)
    "<li><div class='cardOutline tapItem result job_aaaaaaaaaaaaaaaa'>"
    "<a data-jk='aaaaaaaaaaaaaaaa' href='#'><span id='jobTitle-1'>Embedded C++ Dev</span></a>"
    "<div data-testid='company-name'>ACME</div>"
    "<div data-testid='text-location'>München</div>"
    "<div data-testid='belowJobSnippet'><ul>"
    "<li>Entwicklung von Embedded-Software in C++.</li>"
    "<li>Arbeit in einem agilen Team.</li>"
    "</ul></div>"
    "</div></li>"
    # card WITHOUT snippet (must fall back to detail fetch)
    "<li><div class='cardOutline tapItem result job_bbbbbbbbbbbbbbbb'>"
    "<a data-jk='bbbbbbbbbbbbbbbb' href='#'><span id='jobTitle-2'>Qt Engineer</span></a>"
    "<div data-testid='company-name'>Beta</div>"
    "<div data-testid='text-location'>Berlin</div>"
    "</div></li>"
    "</div></body></html>"
)


def test_snippet_based_abstracts_skip_detail_fetch():
    """Cards with a belowJobSnippet must produce abstracts with NO detail fetch."""
    t = make_tools(MAX_FLARE_ATTEMPTS=2)

    class SearchClient(FakeFlareClient):
        async def post(self, url, json=None):
            self.calls += 1
            if self.calls == 1:
                return FakeResponse({
                    "status": "ok",
                    "message": "Challenge not detected!",
                    "solution": {
                        "url": "https://de.indeed.com/jobs?q=x",
                        "status": 200,
                        "response": MOSAIC_SEARCH_HTML + ("<!-- pad -->" * 60),
                    },
                })
            # detail fetch for the snippet-less card -> wall
            return FakeResponse({
                "status": "ok",
                "message": "Challenge not detected!",
                "solution": {
                    "url": "https://secure.indeed.com/auth?from=bot-detection-anonymous-z",
                    "status": 200,
                    "response": WALL_SIGNIN_HTML,
                },
            })

    client = SearchClient([])

    async def _run():
        import httpx
        real_cls = httpx.AsyncClient

        class PatchedClient(real_cls):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self._fake = client

            async def post(self, url, json=None):
                return await self._fake.post(url, json=json)

        httpx.AsyncClient = PatchedClient
        try:
            return await t.indeed_search(q="Test", location="München", limit=5, abstract=True)
        finally:
            httpx.AsyncClient = real_cls

    out = asyncio.run(_run())
    # card 1: snippet-based abstract, no wall message
    assert "### 1. Embedded C++ Dev — ACME" in out, out
    assert "Embedded-Software in C++" in out, out
    # card 2: no snippet -> detail fetch attempted -> walled, noted
    assert "### 2. Qt Engineer — Beta" in out, out
    assert "served its anonymous bot-detection wall" in out, out
    # The snippet card made NO detail call; only the snippet-less card did
    # (MAX_FLARE_ATTEMPTS=2, so the walled fetch retried once: 1 search + 2 detail).
    assert client.calls == 3, f"expected 3 calls (search + 2 detail retries), got {client.calls}"
    print("PASS test_snippet_based_abstracts_skip_detail_fetch")


if __name__ == "__main__":
    test_wall_detection()
    test_retry_until_real()
    test_all_walls_raise_with_count()
    test_short_html_retried()
    test_search_surfaces_blocked_abstracts()
    test_search_labels_non_wall_failures_correctly()
    test_snippet_based_abstracts_skip_detail_fetch()
    print("ALL TESTS PASSED")