#!/usr/bin/env python3
"""Check whether Indeed's anonymous bot-detection wall on /viewjob has lifted.

Probes a job detail page through FlareSolverr a few times and reports whether
real job pages are served again. Run after the wall appears persistent:

    python3 tests/probe_indeed_wall.py [jk] [attempts]

Exit code 0 = at least one REAL page got through, 1 = still walled.
"""

import re
import sys

import httpx

FLARESOLVERR = "http://192.168.0.3:8191/v1"
DEFAULT_JK = "991f6241338d49f4"
WALL_TITLE_RE = re.compile(r"<title[^>]*>\s*(?:Sign In\s*\|\s*Indeed Accounts|Authenticating)", re.I)


def probe(jk: str) -> str:
    url = f"https://de.indeed.com/viewjob?jk={jk}"
    payload = {"cmd": "request.get", "url": url, "maxTimeout": 45000}
    with httpx.Client(timeout=60) as client:
        r = client.post(FLARESOLVERR, json=payload)
        r.raise_for_status()
        d = r.json()
    if d.get("status") != "ok":
        return f"ERR ({d.get('message', '?')})"
    s = d.get("solution", {}) or {}
    final = s.get("url") or ""
    html = s.get("response") or ""
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S)
    title = (m.group(1).strip() if m else "")[:50]
    if "secure.indeed.com/auth" in final or WALL_TITLE_RE.search(html[:20000]):
        return f"WALL ({title})"
    if final:
        return f"REAL ({title})"
    return "ERR (no url)"


def main() -> int:
    jk = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_JK
    attempts = int(sys.argv[2]) if len(sys.argv) > 2 else 5
    got_real = False
    for i in range(1, attempts + 1):
        outcome = probe(jk)
        print(f"{i}/{attempts}: {outcome}", flush=True)
        if outcome.startswith("REAL"):
            got_real = True
            break
    if got_real:
        print("Wall lifted: real job pages are being served again.")
        return 0
    print("Still walled: anonymous /viewjob pages are blocked (bot detection).")
    return 1


if __name__ == "__main__":
    sys.exit(main())