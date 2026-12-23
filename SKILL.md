---
name: Job Search (Germany)
description: Search German job postings across Arbeitsagentur, Arbeitnow, and Indeed.de using one unified CLI. Use when asked to find jobs, search the German job market, look up a specific job listing (by refnr/slug/jk), or compare jobs across sources.
---

# Job Search (Germany)

Search German job postings across three sources — **Arbeitsagentur**, **Arbeitnow**,
and **Indeed.de** — through a single self-contained CLI. Use this skill when the
user asks to find jobs, search the German job market, or look up a specific job
listing in Germany. Every result carries a 3-sentence role abstract by default.

## When to Use

- The user asks to "find jobs", "search for C++ positions", "look up a job", etc.
- The user references a job ID (`refnr`, `slug`, or `jk`) from a previous search.
- The user wants to compare jobs across sources.

## Prerequisites

- Python 3 with the dependencies in `requirements.txt` installed:
  ```bash
  pip install -r requirements.txt
  ```
  (packages: `httpx`, `beautifulsoup4`, `pydantic`).
- For the **Indeed** source only: a running **FlareSolverr** instance (default
  `http://192.168.0.3:8191`). If Indeed errors, confirm it is up:
  ```bash
  curl -s http://192.168.0.3:8191/
  ```
  Override the default with the `FLARESOLVERR_URL` environment variable.
- No prerequisites for **Arbeitsagentur** and **Arbeitnow** (public REST APIs).

## How to Run

The skill is **self-contained**: `SKILL.md`, `cli.py`, and `sources/` live in the
same folder. Do not assume any fixed install path — locate the folder at runtime,
then run `cli.py` from inside it.

1. **Locate the skill folder** — the directory that contains this `SKILL.md` and
   `cli.py`. Discover it with `run_command`:
   ```bash
   find /workspace -maxdepth 4 -type f -name cli.py -path '*jobsearch*' 2>/dev/null | head -n1
   ```
   If that returns nothing, broaden the search:
   ```bash
   find / -maxdepth 6 -type f -name cli.py -path '*jobsearch*' 2>/dev/null | head -n1
   ```
2. **`cd` into that folder**, then invoke the CLI by its bare filename:
   ```bash
   python3 cli.py <command> [options]
   ```
   Always run shell work through `run_command`.

## Quick Reference

```bash
# Search all sources
python3 cli.py search --source all --q "C++ Qt" --location "München" --radius 30 --limit 15

# Search one source, skip abstracts for speed
python3 cli.py search --source arbeitnow --q "Python" --location "Berlin" --no-abstract

# Full details for one job
python3 cli.py detail --source indeed --id "2fe1b57551ac3e63"

# List sources and the active FlareSolverr URL
python3 cli.py sources
```

| Flag | Meaning |
|------|---------|
| `--source` | `all` (default), `arbeitsagentur`, `arbeitnow`, or `indeed` |
| `--q` | Free-text keywords (e.g. `"C++ Qt"`, `"Machine Vision"`, `"Team Lead"`) |
| `--location` | City or region (e.g. `"München"`, `"Berlin"`) |
| `--radius` | Search radius in km (arbeitsagentur + indeed) |
| `--remote` | Only remote / home-office jobs |
| `--limit` | Max results per source (default 15) |
| `--no-abstract` | Skip the 3-sentence role abstract per listing (faster, especially for Indeed) |

Each job carries a **source-specific ID** you can feed back into `detail`:
- **arbeitsagentur** → `refnr` (e.g. `10000-1183202339-S`)
- **arbeitnow** → `slug` (e.g. `senior-software-engineer-...`)
- **indeed** → `jk` (e.g. `2fe1b57551ac3e63`)

## Procedure

1. **Locate** the skill folder and `cd` into it (see `## How to Run`).
2. **Search** across all sources (or one) with the user's keywords and location:
   ```bash
   python3 cli.py search --source all --q "<keywords>" --location "<city>" --radius 30 --limit 15
   ```
   Add `--remote` for remote-only, or `--no-abstract` for a faster exploratory pass.
3. **Present** the results. The CLI prints a markdown list; each job has a source
   label, a source-specific ID, and a 3-sentence abstract.
4. **Fetch details** if the user picks a job:
   ```bash
   python3 cli.py detail --source <arbeitsagentur|arbeitnow|indeed> --id "<id>"
   ```
5. **Refine** by re-running `search` with adjusted `--q` / `--location` / `--radius`.

### Source notes

| Source | Backend | Strengths | Limitations |
|--------|---------|-----------|-------------|
| **arbeitsagentur** | REST API | ~25k jobs, structured data, salary info | Some jobs only here (public sector, temp agencies) |
| **arbeitnow** | REST API | Newest-first, ATS-powered, includes descriptions | Smaller pool; `--q` is client-side AND matching |
| **indeed** | FlareSolverr → HTML | Largest volume, broadest coverage | Slower (~5–15s/call), requires FlareSolverr |

Abstracts: **arbeitsagentur** fetches descriptions concurrently (max 5 in
parallel) via a lightweight endpoint; **arbeitnow** includes them in the search
response; **indeed** builds them from the description snippet embedded in the
search page (`data-testid="belowJobSnippet"`, present since ~2026-12) — no
detail-page fetch needed, so abstracts are fast and immune to the bot-detection
wall. Cards without a snippet fall back to a FlareSolverr detail fetch (slow,
and may hit the wall). Use `--no-abstract` only to skip snippet parsing.

## Pitfalls

- **Do not hardcode `/workspace/skills/jobsearch/cli.py`.** That path does not
  exist; the skill is self-contained and its location can vary. Always discover
  it at runtime and run `cli.py` from inside the folder.
- **Indeed needs FlareSolverr.** Without a running instance, Indeed calls error
  out. Check `curl -s http://192.168.0.3:8191/` and the `FLARESOLVERR_URL` value.
- **Abstracts are slow on Indeed.** Each one is a browser call; use `--no-abstract`
  for broad searches.
- **Indeed detail pages (`/viewjob`) are walled for anonymous bots (since ~2026-12-19).**
  Indeed redirects anonymous `/viewjob` requests to
  `secure.indeed.com/auth?from=bot-detection-anonymous-...` or an "Authenticating..."
  interstitial. FlareSolverr reports this as a SUCCESS (HTTP 200), so the skill
  detects the wall explicitly (final URL / page title) and retries with backoff
  (MAX_FLARE_ATTEMPTS=6). This wall is now **persistent from this IP** (verified
  across an IP change on 2026-12-23) — it is fingerprint/IP-based, not a solvable
  challenge, and UA spoofing does not bypass it (Indeed validates crawler UAs via
  reverse DNS + IP). **Search abstracts no longer depend on it**: they are built
  from the `belowJobSnippet` embedded in the search page. Only `detail --source
  indeed` and snippet-less cards still touch `/viewjob`. If a detail fetch fails,
  say so explicitly — never present a "Sign In | Indeed Accounts" page as a job.
  To check whether the wall has lifted, run `python3 tests/probe_indeed_wall.py`
  from the skill folder (exit 0 = real pages served again).
- **`--q` behaves differently per source.** For arbeitnow it matches title, tags,
  and client-side; for arbeitsagentur it maps to the `was` field and location to
  `wo`.

## Verification

Run a quick end-to-end check that the skill is correctly located and the CLI
works:

```bash
DIR=$(find /workspace -maxdepth 4 -type f -name cli.py -path '*jobsearch*' 2>/dev/null | head -n1)
cd "$(dirname "$DIR")" && python3 cli.py sources
```

`python3 cli.py sources` should list the three sources and the active
FlareSolverr URL with no import errors. A real search (e.g. a single-source
`--no-abstract` pass) confirms the full pipeline returns a markdown job list.

## Files

```
cli.py                    ← unified entry point (run from this folder)
sources/
├── abstract.py           ← shared 3-sentence abstract helper
├── arbeitsagentur.py     ← Bundesagentur für Arbeit parser
├── arbeitnow.py          ← Arbeitnow API parser
└── indeed.py             ← Indeed.de via FlareSolverr
requirements.txt          ← Python dependencies
```