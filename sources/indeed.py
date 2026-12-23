"""
title: Indeed DE Job Search
author: you
version: 1.3.0
license: MIT
description: Search German job postings on Indeed.de (Cloudflare-protected) via a FlareSolverr proxy and fetch full job details. Requires a running FlareSolverr instance.
requirements: httpx, beautifulsoup4
"""

import asyncio
import html as html_mod
import os
import random
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx
from pydantic import BaseModel, Field
from bs4 import BeautifulSoup

from .abstract import make_abstract

EventEmitter = Optional[Callable[[Dict[str, Any]], Awaitable[None]]]

# Salary pattern: "60.000 € – 75.000 € pro Jahr" or "€48,000 - €57,000" etc.
SALARY_RE = re.compile(
    r"(\d[\d.,]*)\s*(?:€|EUR|eur)?\s*(?:–|—|-|bis|to)\s*(\d[\d.,]*)\s*(?:€|EUR|eur)?\s*(pro\s+Jahr|/?\s*Jahr|/year|per year)?",
    re.I,
)


def _clean_text(text: Optional[str]) -> str:
    """Strip HTML tags/entities and collapse whitespace."""
    if not text:
        return ""
    text = re.sub(r"<\s*br\s*/?\s*>|</\s*(p|li|div|h\d)\s*>", "\n", text, flags=re.I)
    text = re.sub(r"<li[^>]*>", "- ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html_mod.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


def _fmt_salary(raw: str) -> str:
    """Normalize a salary string from Indeed (German format)."""
    if not raw:
        return ""
    m = SALARY_RE.search(raw)
    if m:
        lo, hi = m.group(1), m.group(2)
        period = m.group(3) or "per year"
        fmt = lambda d: f"{int(d.replace('.', '').replace(',', '')):,}".replace(",", ".") + " €"
        return f"{fmt(lo)} – {fmt(hi)} {period}"
    # Single number
    nums = re.findall(r"(\d[\d.,]*)\s*(?:€|EUR)", raw)
    if nums:
        return f"{int(nums[0].replace('.', '').replace(',', '')):,}".replace(",", ".") + " €"
    return raw.strip()


# Indeed bot-detection wall (since ~2026-12-19): anonymous /viewjob requests
# are intermittently redirected to Indeed's sign-in / interstitial pages.
# FlareSolverr reports these as a SUCCESS (HTTP 200, "Challenge not detected"),
# so they must be detected explicitly and retried. The wall is probabilistic
# per request (measured pass rate roughly 20-50%), and bursts raise the rate.
# The final URL lands on secure.indeed.com/auth?...from=bot-detection-anonymous-...
# (title "Sign In | Indeed Accounts") or an interstitial (title "Authenticating...").
_SIGNIN_HOST_MARKERS = ("secure.indeed.com/auth", "accounts.indeed.com")
_WALL_TITLE_RE = re.compile(
    r"<title[^>]*>\s*(?:Sign In\s*\|\s*Indeed Accounts|Authenticating)", re.I
)


class IndeedWallError(RuntimeError):
    """Raised when Indeed serves its anonymous bot-detection wall.

    Distinguished from generic fetch errors (challenge timeouts, proxy
    unreachable, ...) so callers can label failures accurately.
    """


class Tools:
    class Valves(BaseModel):
        FLARESOLVERR_URL: str = Field(
            default_factory=lambda: os.environ.get("FLARESOLVERR_URL", "http://192.168.0.3:8191"),
            description="Base URL of the FlareSolverr proxy (e.g. http://192.168.0.3:8191)",
        )
        INDEED_BASE: str = Field(
            default="https://de.indeed.com",
            description="Indeed base URL",
        )
        TIMEOUT_SECONDS: int = Field(
            default=90,
            description="HTTP timeout for the FlareSolverr request (seconds). FlareSolverr launches a browser, so this must be generous.",
        )
        MAX_TIMEOUT_MS: int = Field(
            default=90000,
            description="Max time for FlareSolverr to solve the Cloudflare challenge (milliseconds). Indeed's interstitial needs headroom; 60000 was too tight and caused 'Error solving the challenge. Timeout' on detail pages.",
        )
        WAIT_SECONDS: int = Field(
            default=0,
            description="Extra seconds to wait after solving the challenge before capturing HTML. 0 is the FlareSolverr default; a nonzero value measurably increases the chance that Indeed serves a challenge interstitial instead of the page.",
        )
        DISABLE_MEDIA: bool = Field(
            default=True,
            description="Disable loading images/CSS/fonts in the headless browser (faster)",
        )
        DEFAULT_RESULTS: int = Field(default=15, description="Default number of results to show")
        MAX_RESULTS: int = Field(default=50, description="Upper limit for results per search")
        MAX_PAGES: int = Field(default=3, description="Upper limit for pages fetched in one search")
        MAX_DESCRIPTION_CHARS: int = Field(
            default=8000, description="Truncate long job descriptions to this many characters"
        )
        MAX_ABSTRACT_CONCURRENCY: int = Field(
            default=1,
            description=(
                "Max concurrent FlareSolverr detail fetches when building abstracts. "
                "Keep at 1: Indeed's bot detection rate-limits per request, so bursts of "
                "detail fetches measurably increase the sign-in wall rate."
            ),
        )
        MAX_FLARE_ATTEMPTS: int = Field(
            default=6,
            description=(
                "Max attempts per FlareSolverr fetch. Covers both challenge timeouts and "
                "the anonymous sign-in wall. With a ~30% per-attempt pass rate, 6 attempts "
                "give ~88% success per job."
            ),
        )
        RETRY_BASE_DELAY_SECONDS: float = Field(
            default=3.0,
            description="Base delay between FlareSolverr retry attempts (seconds), grown exponentially with jitter",
        )
        RETRY_MAX_DELAY_SECONDS: float = Field(
            default=8.0,
            description="Upper cap for the delay between FlareSolverr retry attempts (seconds)",
        )

    def __init__(self):
        self.valves = self.Valves()

    # ------------------------------------------------------------------ helpers

    async def _status(self, emitter: EventEmitter, description: str, done: bool = False):
        if emitter:
            await emitter(
                {"type": "status", "data": {"description": description, "done": done}}
            )

    @staticmethod
    def _is_signin_wall(html: str, final_url: str = "") -> bool:
        """True when the response is Indeed's anonymous bot-detection wall.

        Since ~2026-12-19 Indeed redirects anonymous /viewjob requests to
        secure.indeed.com/auth?from=bot-detection-anonymous-... or serves an
        "Authenticating..." interstitial. FlareSolverr reports this as a
        successful solve (HTTP 200), so the wall must be detected from the
        final URL or the page title and treated as a failed attempt instead
        of being parsed as a job page.
        """
        if any(marker in (final_url or "") for marker in _SIGNIN_HOST_MARKERS):
            return True
        return bool(_WALL_TITLE_RE.search(html[:20000] or ""))

    async def _fetch_via_flare(self, client: httpx.AsyncClient, url: str) -> str:
        """Fetch a URL through FlareSolverr and return the HTML.

        Retries up to MAX_FLARE_ATTEMPTS times with exponential backoff and
        jitter. Two failure modes are covered:

        1. Cloudflare challenge timeouts ('Error solving the challenge. Timeout')
           — retrying the same payload usually gets through.
        2. The anonymous sign-in wall (redirect to secure.indeed.com/auth).
           This is a probabilistic per-request block, so retries with pauses
           are the only way through it.

        Raises RuntimeError when all attempts fail; callers surface this as an
        explicit error instead of parsing a wall/challenge page as a job.
        """
        fs_url = self.valves.FLARESOLVERR_URL.rstrip("/") + "/v1"
        payload = {
            "cmd": "request.get",
            "url": url,
            "maxTimeout": self.valves.MAX_TIMEOUT_MS,
            "disableMedia": self.valves.DISABLE_MEDIA,
            "waitInSeconds": self.valves.WAIT_SECONDS,
        }
        attempts = max(1, self.valves.MAX_FLARE_ATTEMPTS)
        last_error: Exception | None = None
        wall_log: List[Exception] = []
        for attempt in range(1, attempts + 1):
            try:
                resp = await client.post(fs_url, json=payload)
                resp.raise_for_status()
                data = resp.json()
                if data.get("status") != "ok":
                    raise ValueError(
                        f"FlareSolverr error: {data.get('message', 'unknown')}"
                    )
                solution = data.get("solution", {})
                html = solution.get("response", "") or solution.get("html", "")
                final_url = solution.get("url", "") or ""
                # Wall check BEFORE the length check: the sign-in / interstitial
                # pages are small, and must be reported as bot-detection walls.
                if self._is_signin_wall(html, final_url):
                    raise IndeedWallError(
                        "Indeed bot-detection wall (anonymous sign-in / "
                        "'Authenticating...' interstitial)"
                    )
                if not html or len(html) < 500:
                    raise ValueError(
                        f"FlareSolverr returned no usable HTML (got {len(html)} bytes). "
                        f"The site may have changed its protection."
                    )
                return html
            except Exception as e:  # noqa: BLE001 - retry any failure with backoff
                last_error = e
                if "bot-detection wall" in str(e):
                    wall_log.append(e)
                if attempt < attempts:
                    delay = min(
                        self.valves.RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1)),
                        self.valves.RETRY_MAX_DELAY_SECONDS,
                    )
                    delay += random.uniform(0, 1.0)
                    await asyncio.sleep(delay)
        if last_error is not None:
            wall_hits = len(wall_log)
            if wall_hits == attempts:
                # Every attempt was walled — surface it as a wall error.
                raise IndeedWallError(
                    f"Indeed fetch failed after {attempts} attempts "
                    f"({wall_hits} bot-detection wall hits; last error: {last_error}). "
                    "This is Indeed's anonymous bot-detection wall; retry later."
                )
            raise RuntimeError(
                f"Indeed fetch failed after {attempts} attempts "
                f"({wall_hits} bot-detection wall hits; last error: {last_error}). "
                "Retry later; for Indeed searches, --no-abstract avoids detail fetches."
            )
        raise RuntimeError("FlareSolverr fetch failed")

    async def _fetch_description(self, jk: str) -> str:
        """Fetch just the description text for one Indeed job (via FlareSolverr).

        Returns "" only when the page parses cleanly but carries no
        description body (e.g. an expired listing). Raises RuntimeError when
        the fetch itself fails (bot-detection wall, challenge timeout, ...),
        so abstract failures are surfaced instead of silently dropped.
        """
        url = f"{self.valves.INDEED_BASE}/viewjob?jk={jk}"
        async with httpx.AsyncClient(timeout=self.valves.TIMEOUT_SECONDS) as client:
            html = await self._fetch_via_flare(client, url)
        return self._parse_detail_page(html, jk).get("description", "")

    def _parse_search_page(self, html: str) -> List[Dict[str, str]]:
        """Parse an Indeed search results page into a list of job dicts.

        Handles both card layouts Indeed has served:
        - the classic <div class="job_seen_beacon"> card, and
        - the newer "mosaic" layout <div class="cardOutline ... result job_<jk>">.
        Deduplicates by jk so a page carrying both layouts is not double-counted.
        """
        soup = BeautifulSoup(html, "html.parser")
        jobs: List[Dict[str, str]] = []
        seen_jk: set = set()

        # Collect candidate cards from both layouts, preferring the mosaic layout.
        cards = soup.select("div.cardOutline.result") or soup.find_all(
            "div", class_="job_seen_beacon"
        )

        for card in cards:
            job: Dict[str, str] = {}

            # Job ID (data-jk attribute on the title link)
            title_link = card.find("a", attrs={"data-jk": True})
            if title_link:
                job["jk"] = title_link.get("data-jk", "")

            # Title
            title_span = card.find("span", attrs={"id": re.compile(r"^jobTitle-")})
            if title_span:
                job["title"] = title_span.get("title", "") or title_span.get_text(strip=True)
            else:
                h3 = card.find("h3")
                job["title"] = h3.get_text(strip=True) if h3 else "Untitled"

            # Company
            company_el = card.find(attrs={"data-testid": "company-name"})
            job["company"] = company_el.get_text(strip=True) if company_el else "n/a"

            # Location
            loc_el = card.find(attrs={"data-testid": "text-location"})
            job["location"] = loc_el.get_text(strip=True) if loc_el else "n/a"

            # Salary (from the metadata container)
            salary = ""
            meta = card.find("ul", class_=re.compile(r"metadataContainer"))
            if meta:
                meta_text = meta.get_text(" ", strip=True)
                m = SALARY_RE.search(meta_text)
                if m:
                    salary = _fmt_salary(meta_text)

            # Date posted ("vor X Tag/Wochen")
            date_text = ""
            meta_text_full = card.get_text(" ", strip=True)
            dm = re.search(r"vor\s+(\d+)\s+(Tag|Tags|Wochen|Woche|Monaten|Monat|Stunden|Stunde)", meta_text_full)
            if dm:
                date_text = f"{dm.group(1)} {dm.group(2)} ago"

            # Tags / metadata keywords (Gleitzeit, Homeoffice, etc.)
            tags: List[str] = []
            if meta:
                for li in meta.find_all("li"):
                    txt = li.get_text(strip=True)
                    if txt and len(txt) < 60 and not re.search(r"\d+\s*€", txt):
                        tags.append(txt)
            job["tags"] = ", ".join(tags[:8])

            # Description snippet embedded in the card itself. Since ~2026-12
            # Indeed's mosaic search layout ships a short description
            # (data-testid="belowJobSnippet") on every card, which lets us build
            # abstracts WITHOUT fetching the /viewjob detail page — that page is
            # behind an anonymous sign-in wall that FlareSolverr cannot pass.
            # Extracted as a plain-text string so the caller can run make_abstract.
            snippet_el = card.find(attrs={"data-testid": "belowJobSnippet"})
            snippet = ""
            if snippet_el:
                parts = [li.get_text(" ", strip=True) for li in snippet_el.find_all("li")]
                if not parts:
                    parts = [snippet_el.get_text(" ", strip=True)]
                snippet = " ".join(p for p in parts if p).strip()
            job["snippet"] = snippet

            job["salary"] = salary
            job["date"] = date_text

            # Dedup by jk (a page may carry both layouts for the same jobs).
            jk = job.get("jk", "")
            if jk and jk in seen_jk:
                continue
            if jk:
                seen_jk.add(jk)

            jobs.append(job)

        return jobs

    def _pick_description_div(self, soup: BeautifulSoup) -> Optional[object]:
        """Return the div that holds the actual job description body.

        Indeed wraps the description in a <style> block whose CSS references
        ".simple-job-description-html". The description itself is NOT the first
        sibling div after that <style> tag — the first sibling usually only holds
        meta info (location / working time / contract type). The real body is a
        later sibling div. We therefore score candidate sibling divs by the amount
        of text they contain and return the one with the most content, which is
        robust against structural variations.
        """
        for style_tag in soup.find_all("style"):
            style_text = style_tag.string or style_tag.get_text()
            if ".simple-job-description-html" in style_text:
                # Collect the sibling divs that follow this <style> tag.
                candidates: List[object] = []
                sib = style_tag.find_next_sibling()
                while sib is not None:
                    if getattr(sib, "name", None) == "div":
                        candidates.append(sib)
                    sib = sib.find_next_sibling()
                    if sib and getattr(sib, "name", None) in ("html", "body"):
                        break

                # Score by amount of meaningful text; ignore tiny meta-only divs.
                best = None
                best_score = 0
                for cand in candidates:
                    txt = cand.get_text("\n", strip=True)
                    score = len(txt)
                    if score > best_score:
                        best_score = score
                        best = cand
                if best is not None:
                    return best

                # Fallback: first sibling div in the parent if no siblings found.
                parent = style_tag.parent
                if parent:
                    for child in parent.children:
                        if getattr(child, "name", None) == "div":
                            return child
                return None

        # No matching <style> block: fall back to class-based selectors.
        for cls in ("jobDescription", "simple-job-description", "simplejobdescription"):
            el = soup.find("div", class_=cls)
            if el and el.get_text(strip=True):
                return el
        return None

    def _parse_detail_page(self, html: str, jk: str) -> Dict[str, str]:
        """Parse an Indeed job detail page into a dict with full info."""
        soup = BeautifulSoup(html, "html.parser")
        job: Dict[str, str] = {}

        # Title from <title> tag: "Job Title - Location - Indeed.com"
        title_tag = soup.find("title")
        if title_tag:
            raw_title = title_tag.get_text(strip=True)
            raw_title = re.sub(r"\s*-\s*Indeed\.com\s*$", "", raw_title)
            parts = raw_title.rsplit(" - ", 1)
            job["title"] = parts[0].strip() if len(parts) > 1 else raw_title
            if len(parts) > 1:
                job["location"] = parts[1].strip()

        # Company: og:description meta tag has the company name on detail pages
        company = ""
        og_desc = soup.find("meta", attrs={"property": "og:description"})
        if og_desc and og_desc.get("content"):
            company = og_desc["content"].strip()
        if not company:
            company_el = soup.find(attrs={"data-testid": "company-name"})
            company = company_el.get_text(strip=True) if company_el else ""
        job["company"] = company or "n/a"

        # Location (more specific, from the page body)
        loc_el = soup.find(attrs={"data-testid": "text-location"})
        if loc_el:
            job["location"] = loc_el.get_text(strip=True)

        # Salary (search the full page text)
        salary = ""
        body_text = soup.get_text(" ", strip=True)
        m = SALARY_RE.search(body_text)
        if m:
            salary = _fmt_salary(body_text)
        job["salary"] = salary

        # Date posted
        dm = re.search(r"vor\s+(\d+)\s+(Tag|Tags|Wochen|Woche|Monaten|Monat|Stunden|Stunde)", body_text)
        job["date"] = f"{dm.group(1)} {dm.group(2)} ago" if dm else ""

        # Description: locate the div that actually contains the job description body.
        desc_el = self._pick_description_div(soup)

        if desc_el:
            job["description"] = _clean_text(desc_el.decode_contents())
        else:
            job["description"] = ""

        # Build the Indeed URL
        job["url"] = f"{self.valves.INDEED_BASE}/viewjob?jk={jk}"

        return job

    # ------------------------------------------------------------------ tools

    async def indeed_search(
        self,
        q: Optional[str] = None,
        location: Optional[str] = None,
        radius_km: Optional[int] = None,
        page: int = 1,
        limit: Optional[int] = None,
        abstract: bool = False,
        __event_emitter__: EventEmitter = None,
    ) -> str:
        """
        Search job postings on Indeed.de (Germany). Uses FlareSolverr to bypass
        Cloudflare. Returns a list of jobs with title, company, location, salary
        (when shown), tags, and a job ID (`jk`) for follow-up.

        :param q: Search query / keywords, e.g. "C++ Qt", "Embedded Software", "Machine Vision".
        :param location: Location, e.g. "München", "Berlin", "Hamburg".
        :param radius_km: Search radius in km around the location (e.g. 25, 50, 100).
        :param page: Result page (1-based). Each page has ~15 jobs.
        :param limit: Number of results to show (default 15, max 50).
        :param abstract: Add a short abstract to each listing. Built from the description snippet embedded in the search page (no extra network calls since ~2026-12); cards without a snippet fall back to fetching the detail page via FlareSolverr, which can be slow or blocked.
        :return: Markdown list of matching job postings with `jk` ID for follow-up.
        """
        limit = max(1, min(limit or self.valves.DEFAULT_RESULTS, self.valves.MAX_RESULTS))
        start = (max(1, page) - 1) * 15  # Indeed uses 0-based start offset

        # Build the search URL
        params: List[str] = []
        if q:
            params.append(f"q={q}")
        if location:
            params.append(f"l={location}")
        if radius_km:
            params.append(f"radius={radius_km}")
        params.append(f"start={start}")
        query_string = "&".join(params)
        url = f"{self.valves.INDEED_BASE}/jobs?{query_string}"

        await self._status(__event_emitter__, f"Searching Indeed.de via FlareSolverr…")

        jobs: List[Dict[str, str]] = []
        try:
            async with httpx.AsyncClient(timeout=self.valves.TIMEOUT_SECONDS) as client:
                html = await self._fetch_via_flare(client, url)
                jobs = self._parse_search_page(html)
        except Exception as e:
            return (
                f"Error: could not fetch Indeed search results "
                f"({type(e).__name__}: {e}). "
                f"Make sure FlareSolverr is running at {self.valves.FLARESOLVERR_URL}."
            )

        await self._status(
            __event_emitter__, f"Found {len(jobs)} job(s) on this page", done=True
        )

        if not jobs:
            return (
                "No jobs were returned for this search. The search returned no results "
                "or the page structure may have changed. Try different keywords or a "
                "broader location."
            )

        shown = jobs[:limit]

        # Abstracts: since ~2026-12 Indeed embeds a short description snippet
        # (data-testid="belowJobSnippet") on every search card, so we can build
        # abstracts directly from the search page WITHOUT fetching the /viewjob
        # detail page — that page is behind an anonymous sign-in wall that
        # FlareSolverr cannot pass. Snippets are used whenever present; the
        # (now rarely reachable) detail page is only a fallback for cards that
        # carry no snippet.
        abstracts: Dict[str, str] = {}
        blocked: Dict[str, tuple] = {}  # jk -> (failure reason, is_wall)
        if abstract and shown:
            # 1) snippet-based abstracts (no extra network calls)
            need_detail: List[Dict[str, str]] = []
            for job in shown:
                jk = job.get("jk", "")
                snippet = (job.get("snippet") or "").strip()
                if jk and snippet:
                    abstracts[jk] = snippet
                elif jk:
                    need_detail.append(job)

            # 2) fallback: fetch the detail page for cards without a snippet
            if need_detail:
                sem = asyncio.Semaphore(max(1, self.valves.MAX_ABSTRACT_CONCURRENCY))

                async def _abs_one(job):
                    jk = job.get("jk", "")
                    if not jk:
                        return jk, "", None, False
                    async with sem:
                        try:
                            desc = await self._fetch_description(jk)
                            return jk, desc, None, False
                        except IndeedWallError as e:  # keep search usable, note the wall
                            return jk, "", f"{type(e).__name__}: {e}", True
                        except Exception as e:  # noqa: BLE001 - note the failure
                            return jk, "", f"{type(e).__name__}: {e}", False

                quadruples = await asyncio.gather(*[_abs_one(j) for j in need_detail])
                for jk, desc, _, _ in quadruples:
                    if desc:
                        abstracts[jk] = desc
                blocked = {jk: (err, is_wall) for jk, _, err, is_wall in quadruples if err}

        lines = [
            f"**{len(jobs)} job(s) on page {page}** (showing {len(shown)}):",
            "",
        ]
        for i, job in enumerate(shown, 1):
            lines.append(f"### {i}. {job['title']} — {job['company']}")
            loc = job["location"]
            salary = job.get("salary", "")
            date = job.get("date", "")
            meta = f"- **Location:** {loc}"
            if salary:
                meta += f" | **Salary:** {salary}"
            if date:
                meta += f" | **Posted:** {date}"
            lines.append(meta)
            tags = job.get("tags", "")
            if tags:
                lines.append(f"- **Tags:** {tags}")
            jk = job.get("jk", "")
            if jk:
                lines.append(f"- **jk:** `{jk}`")
                lines.append(f"- **Link:** {self.valves.INDEED_BASE}/viewjob?jk={jk}")
            ab = make_abstract(abstracts.get(jk, ""))
            if ab:
                lines.append(f"- **Abstract:** {ab}")
            elif jk in blocked:
                reason, is_wall = blocked[jk]
                if is_wall:
                    lines.append(
                        "- **Abstract:** unavailable — Indeed served its anonymous bot-detection "
                        "wall after all retry attempts. Retry later, or run with --no-abstract."
                    )
                else:
                    lines.append(f"- **Abstract:** unavailable — fetch failed: {reason}")
            lines.append("")

        if blocked:
            wall_n = sum(1 for _, is_wall in blocked.values() if is_wall)
            other_n = len(blocked) - wall_n
            note = f"_Note: {len(blocked)} of {len(shown)} abstract(s) unavailable"
            if wall_n:
                note += f" — {wall_n} hit Indeed's anonymous bot-detection wall"
            if other_n:
                note += f" — {other_n} failed for other reasons (see per-job notes)"
            note += " after all retry attempts._"
            lines.append(note)
        lines.append("Use indeed_job with the `jk` ID for the full description of a single job.")
        return "\n".join(lines)

    async def indeed_job(
        self,
        jk: str,
        __event_emitter__: EventEmitter = None,
    ) -> str:
        """
        Get the full details of one job posting on Indeed.de, including the
        complete description, salary, location, and company.

        :param jk: The job ID from indeed_search, e.g. "7db6bee4b04eca07". A full Indeed viewjob URL is also accepted.
        :return: Markdown with the complete job details and description.
        """
        # Extract jk from a URL if needed
        jk = (jk or "").strip()
        m = re.search(r"jk=([a-f0-9]{16})", jk)
        if m:
            jk = m.group(1)
        if not re.match(r"^[a-f0-9]{16}$", jk):
            return "Error: a valid 16-character hex job ID (jk) is required."

        url = f"{self.valves.INDEED_BASE}/viewjob?jk={jk}"
        await self._status(__event_emitter__, f"Loading Indeed job {jk} via FlareSolverr…")

        try:
            async with httpx.AsyncClient(timeout=self.valves.TIMEOUT_SECONDS) as client:
                html = await self._fetch_via_flare(client, url)
        except Exception as e:
            return (
                f"Error: could not fetch Indeed job details "
                f"({type(e).__name__}: {e}). "
                f"Make sure FlareSolverr is running at {self.valves.FLARESOLVERR_URL}."
            )

        job = self._parse_detail_page(html, jk)

        if not job.get("title") or job["title"] == "Untitled":
            await self._status(__event_emitter__, "Job not found or page structure changed", done=True)
            return (
                f"Job `{jk}` could not be parsed. It may have expired or the page "
                "structure may have changed. Check the jk from a fresh indeed_search call."
            )

        await self._status(__event_emitter__, "Job details loaded", done=True)

        out = [f"# {job['title']}", f"**Company:** {job['company']}", ""]
        facts = [
            ("Location", job.get("location")),
            ("Salary", job.get("salary")),
            ("Posted", job.get("date")),
        ]
        for label, value in facts:
            if value:
                out.append(f"- **{label}:** {value}")

        description = job.get("description", "")
        if description:
            if len(description) > self.valves.MAX_DESCRIPTION_CHARS:
                description = description[: self.valves.MAX_DESCRIPTION_CHARS].rstrip() + " … [truncated]"
            out += ["", "## Description", description]

        out.append("")
        out.append(f"**View on Indeed:** {url}")
        return "\n".join(out)