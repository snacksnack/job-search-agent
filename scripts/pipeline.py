#!/usr/bin/env python3
"""Deterministic job-search pipeline (no LLM, no browser).

This is the headless backbone that used to run inside the agent. It does all
the cheap, deterministic work in plain Python so it costs no tokens:

  1. Watchlist sweep   -- fetch each company's Greenhouse/Lever/Ashby/Workable/
                          SmartRecruiters/Gem/Recruitee/BambooHR board via public
                          JSON APIs (no auth, no browser).
  2. Inbox ingest      -- read raw postings dropped into data/inbox/*.json by
                          Claude in Chrome (the LinkedIn discovery step) and,
                          where the URL is an ATS board, enrich from that API.
  3. Filter            -- title rules, employer skips, salary, location, and
                          description dealbreakers, all read from profile.json.
  4. Score             -- a transparent matchPercent per the profile's formula.
  5. Dedup + merge     -- by URL and id, against existing jobs.json + state.json.
  6. Write             -- jobs.json (source of truth) and append to search-log.

The LLM (Cowork) is now only used for the fuzzy parts on demand: nuanced
re-scoring, company briefs, and tailored materials.

Usage:
  python3 scripts/pipeline.py                 # full pipeline: sweep + re-enrich, write jobs.json
  python3 scripts/pipeline.py --dry-run       # report only, write nothing (both stages)
  python3 scripts/pipeline.py --sweep-only    # discovery sweep only, skip re-enrich
  python3 scripts/pipeline.py --reenrich      # re-enrich existing roles only, no discovery
  python3 scripts/pipeline.py --max-age-days 3

By default a single run does everything: it sweeps the watchlist for new roles,
writes them, then immediately re-enriches any roles with an enrichable ATS url
(filling full job descriptions — notably for SmartRecruiters, whose sweep is
list-only — and rescoring). One command, no second step.
"""
import argparse
import datetime
import difflib
import gzip
import hashlib
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
TODAY = datetime.date.today().isoformat()

# Domains that mark a URL as an ATS apply link (vs a human-readable source page)
ATS_HINTS = (
    "greenhouse.io", "lever.co", "ashbyhq.com", "myworkdayjobs.com", "workable.com",
    "smartrecruiters.com", "jobvite.com", "icims.com", "bamboohr.com", "breezy.hr",
    "rippling.com", "gem.com", "teamtailor.com", "paylocity.com", "recruitee.com",
    "jobs.openai.com", "openai.com",
)

# Keyword buckets for domain_bonus (derived from profile priority/adjacent domains)
PRIORITY_KW = ["platform", "infrastructure", "infra", "data platform", "ml platform",
               "machine learning", "developer tool", "ci/cd", "devops", "cloud",
               "aws", "kubernetes", "observability", "reliability", "sre"]
ADJACENT_KW = ["martech", "marketing technology", "saas", "fintech", "data product"]

# Positive title signals beyond the profile's explicit lists (inclusive default).
# Both plural and singular "solution(s)" forms: boards use them interchangeably,
# and the singular is NOT a substring of the plural ("solution engineer" vs
# "solutions engineer"), so each needs its own entry.
TITLE_KW = ["technical program manager", "tpm", "solutions engineer", "solution engineer",
            "solutions architect", "solution architect",
            "forward deployed", "sales engineer", "pre-sales engineer", "implementation engineer",
            "integration engineer", "customer engineer", "deployment engineer", "field engineer",
            "professional services engineer", "delivery engineer", "onboarding engineer",
            "platform engineer", "infrastructure engineer"]

QUOTA_SIGNALS = ["sales quota", "carry a quota", "quota-carrying", "quota carrying",
                 "individual quota", "ote", "on-target earnings", "commission", "close deals",
                 "closing deals", "revenue target", "bookings target", "pipeline generation"]
# Word-bounded: a bare substring check let "ote" match inside "note" and product copy
# ("built for agents to close deals faster") count as a quota signal, silently dropping
# quota-free TPM roles (Perchwell Senior TPM, 2026-10-27).
QUOTA_SIGNAL_RES = [re.compile(r"(?<![a-z])" + re.escape(s) + r"(?![a-z])")
                    for s in QUOTA_SIGNALS]

# NYC-metro detection. Catches "New York", "New York City", "NYC", "New York, NY",
# the boroughs, etc. The (?<![a-z]) / (?![a-z]) guards act as punctuation-agnostic
# word boundaries so it still matches inside "New York, NY" or "Brooklyn, New York"
# while NOT matching upstate locations like "Albany, NY" or "Buffalo, NY" (those have
# no "new york"/"nyc"/borough token).
NY_METRO_RE = re.compile(
    r"(?<![a-z])("
    r"new york|nyc|manhattan|brooklyn|the bronx|bronx|queens|"
    r"staten island|long island city|ny metro|nyc metro|greater new york"
    r")(?![a-z])"
)

# US-scope detection for the remote rule (profile.locationRule.includeRemoteScope = "US").
# A remote role qualifies only if it is open to US candidates. US_RE finds a positive US
# signal; NON_US_RE finds a foreign country/region. A role with a foreign location and NO
# US signal is excluded (e.g. "Remote - Netherlands"), but one that names both is kept
# (e.g. "US-Remote, London, England UK" is a US-remote role).
US_RE = re.compile(
    r"(?<![a-z])("
    r"u\.?s\.?a?|united states|north america|americas|stateside|"
    # US states and DC, spelled out. Without these, US_RE saw only country and
    # region words, so a dual-site posting tripped the non-US rule on its foreign
    # city while its US city went unseen: "Remote (San Francisco or Calgary)" read
    # as non-US (RC1-589). Two-letter postal codes are deliberately NOT here --
    # "CA" is also Canada's country code and appears as one ("Montreal, QC, CA").
    r"alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|"
    r"florida|georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|"
    r"louisiana|maine|maryland|massachusetts|michigan|minnesota|mississippi|"
    r"missouri|montana|nebraska|nevada|new hampshire|new jersey|new mexico|"
    r"north carolina|north dakota|ohio|oklahoma|pennsylvania|rhode island|"
    r"south carolina|south dakota|tennessee|texas|utah|vermont|virginia|"
    r"washington|west virginia|wisconsin|wyoming|"
    r"washington,? d\.?c\.?|district of columbia|new england|"
    # Major US metros. "new york" is covered by NY_METRO_RE for inclusion but is
    # listed here too, since this regex answers a different question (is there a
    # US signal at all). Cities whose names also exist abroad -- Ontario CA,
    # Toronto OH, New Brunswick NJ -- are left out on purpose.
    r"san francisco|los angeles|san diego|san jose|seattle|portland|denver|"
    r"austin|dallas|houston|chicago|boston|atlanta|miami|philadelphia|"
    r"pittsburgh|detroit|minneapolis|nashville|charlotte|raleigh|phoenix|"
    r"salt lake city|kansas city|st\.? louis|new orleans|las vegas|"
    r"bay area|silicon valley|brooklyn|manhattan"
    r")(?![a-z])"
)
NON_US_RE = re.compile(
    r"(?<![a-z])("
    # "england" must not match inside "New England" -- it would reject US roles
    # like Zscaler's "Senior Sales Engineer - Majors, New England" (RC1-587).
    r"netherlands|united kingdom|uk|(?<!new )england|scotland|wales|ireland|"
    r"germany|france|spain|portugal|italy|poland|sweden|norway|denmark|finland|"
    r"switzerland|austria|belgium|netherland|greece|romania|czech|hungary|"
    r"europe|emea|apac|latam|india|canada|australia|new zealand|singapore|"
    r"japan|china|hong kong|brazil|mexico|argentina|colombia|israel|uae|"
    r"london|dublin|berlin|munich|paris|madrid|barcelona|amsterdam|"
    r"toronto|vancouver|bangalore|bengaluru|hyderabad|pune|sydney|melbourne|tokyo|"
    # RC1-843: the Gulf, Eastern Europe, Asia, Africa and LATAM were absent, so
    # "Dubai (Remote)", "Riyadh (Remote)" and "Bulgaria" passed the US-remote
    # scope check. US-colliding names stay out on purpose: Georgia (US state),
    # Lima OH, Mena AR, Warsaw IN, Moscow ID (the countries cover those seats).
    r"dubai|abu dhabi|riyadh|saudi arabia|qatar|doha|bahrain|kuwait|"
    r"bulgaria|serbia|croatia|slovakia|slovenia|estonia|latvia|lithuania|"
    r"ukraine|russia|turkey|istanbul|"
    r"south korea|seoul|taiwan|taipei|vietnam|thailand|bangkok|indonesia|"
    r"jakarta|malaysia|philippines|manila|"
    r"egypt|cairo|nigeria|lagos|kenya|nairobi|south africa|cape town|johannesburg|"
    r"chile|peru|ecuador|uruguay|bolivia|venezuela|costa rica|guatemala|"
    # Canadian provinces: a posting often names only the province ("Ontario -
    # Remote"), which passed the US-remote scope check because just the cities
    # and "canada" were listed -- OpenAI's "Support Delivery Lead - Toronto"
    # reached the board that way (RC1-587). "ontario" is guarded because Ontario,
    # California is a real US city; the others have no US collision.
    #
    # RC1-587 held this to provinces only, because US_RE knew no US places and a
    # dual-site posting would trip on its foreign city while its US city went
    # unseen -- adding "calgary" turned CoolIT's "Remote (San Francisco or
    # Calgary)" TPM into a locationNonUS rejection. US_RE now carries US states
    # and metros (RC1-589), so the cities are safe to add: that posting keeps its
    # US signal from "San Francisco". "ontario" is still guarded because Ontario,
    # California is a real US city.
    r"ontario(?!,? ?(?:ca|california|or|oregon)(?![a-z]))|"
    r"quebec|british columbia|alberta|manitoba|saskatchewan|nova scotia|"
    r"newfoundland|ottawa|montreal|calgary|edmonton|winnipeg|halifax|"
    r"mississauga|kitchener|waterloo, on"
    r")(?![a-z])"
)

# A location that names ONLY a US-wide scope -- no city, no state, no arrangement.
# LinkedIn renders exactly this ("United States") when a Remote filter already
# established remoteness and there is no city to show, and Greenhouse boards use
# it for nationwide reqs. It is an eligibility statement, not a worksite, so it
# must not be read as "onsite" (RC1-586).
US_NATIONWIDE_ONLY_RE = re.compile(
    r"^(?:"
    r"u\.?s\.?|u\.?s\.?a\.?|usa|united states(?: of america)?|"
    r"nationwide|anywhere in the (?:u\.?s\.?|united states)"
    r")$"
)

# An in-office requirement stated in prose rather than with one of the literal
# tokens: "3 days a week in the Austin office" carried no "hybrid"/"onsite"/
# "in-office" token and read as fully remote (RC1-589). Only ever applied to the
# location / remoteStatus / remoteNotes fields, never the JD, so "in the office"
# can't collide with body copy like "our office culture".
ARRANGEMENT_RE = re.compile(
    r"hybrid|on-?site|in[- ]office|in[- ]the[- ]office|"
    r"\d+\s*\+?\s*days?\s*(?:a|per)\s*week\s+(?:in|at|from|on)(?![a-z])"
)

# Words that describe an ARRANGEMENT, not a place. Stripping them is how we tell a
# location field that names no geography ("Remote", "Remote (Remote)", "") from one
# that does ("Remote - USA", "New York, NY") -- see _location_names_no_geography.
_ARRANGEMENT_RE = re.compile(r"(?<![a-z])(remote|hybrid|on-?site|in-office|anywhere)(?![a-z])")


# --------------------------------------------------------------------------- IO
def load_json(path, default):
    p = Path(path)
    if not p.exists():
        return default
    with open(p) as f:
        return json.load(f)


def _snapshot_bytes(path):
    """A snapshot's original contents, transparently through gzip (new snapshots)
    or plain .json (legacy ones)."""
    if path.name.endswith(".gz"):
        with gzip.open(path, "rb") as f:
            return f.read()
    return Path(path).read_bytes()


def write_jobs(jobs):
    """Single write path for jobs.json. Compact separators, not indent=2: the
    file is machine-read (board server, skill_match, web_enrich) and the
    pretty-printed 20 MB cost every one of those loads (RC1-842)."""
    jobs.setdefault("meta", {})["totalRoles"] = len(jobs.get("roles", []))
    with open(DATA / "jobs.json", "w") as f:
        json.dump(jobs, f, ensure_ascii=False, separators=(",", ":"))


def backup_sources(keep=20):
    """Snapshot the source-of-truth files BEFORE any mutation so a bad run, a
    corrupt write, or an external delete (e.g. `git clean`) can't lose your data.
    Gzipped, timestamped copies go to data/backups/; a file whose content matches
    its newest snapshot is not re-copied, and only the newest `keep` snapshots per
    file are kept (RC1-841). Legacy plain-.json snapshots are still compared
    against and pruned. Skipped automatically under --dry-run."""
    backups = DATA / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    saved, unchanged = [], 0
    for name in ("jobs.json", "state.json", "profile.json", "search.json"):
        src = DATA / name
        if not src.exists():
            continue
        try:
            raw = src.read_bytes()
            # The timestamp in the name orders plain and gzipped snapshots alike.
            snaps = sorted(list(backups.glob(f"{src.stem}-*{src.suffix}"))
                           + list(backups.glob(f"{src.stem}-*{src.suffix}.gz")),
                           key=lambda p: p.name)
            if snaps:
                try:
                    if _snapshot_bytes(snaps[-1]) == raw:
                        unchanged += 1
                        continue
                except OSError:
                    pass          # unreadable newest snapshot: take a fresh one
            dest = backups / f"{src.stem}-{stamp}{src.suffix}.gz"
            with gzip.open(dest, "wb") as f:
                f.write(raw)
            saved.append(name)
            snaps.append(dest)
        except OSError as e:
            print(f"  backup warning: could not copy {name}: {e}")
            continue
        # prune: keep only the newest `keep` snapshots for this file
        for old in snaps[:-keep]:
            try:
                old.unlink()
            except OSError:
                pass
    if saved or unchanged:
        note = f", {unchanged} unchanged (skipped)" if unchanged else ""
        print(f"Backed up {len(saved)} source file(s) -> data/backups/ ({stamp}){note}")
    return saved


# Worker threads for the fetch fan-outs (RC1-837). These are public, unauthenticated
# board APIs across hundreds of distinct hosts; 12 concurrent requests is modest per
# host while cutting the sweep's wall time by roughly the worker count.
FETCH_WORKERS = 12


def parallel_fetch(items, fetch_one):
    """Run fetch_one over items on up to FETCH_WORKERS threads; results come back
    in input order, so callers' log records stay deterministic. fetch_one must do
    network only, return its outcome (never raise), and leave every mutation of
    shared state to the caller's thread — that keeps "a flaky source never blocks
    the run" exactly where it always was, in the caller's per-item handling
    (RC1-837)."""
    items = list(items)
    if len(items) <= 1:
        return [fetch_one(it) for it in items]
    with ThreadPoolExecutor(max_workers=min(FETCH_WORKERS, len(items))) as ex:
        return list(ex.map(fetch_one, items))


def http_get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "job-scout/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_get_text(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "job-scout/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def http_post_json(url, payload, timeout=20):
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={
        "User-Agent": "job-scout/1.0", "Accept": "application/json",
        "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def slugify(*parts):
    s = "-".join(p for p in parts if p)
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return re.sub(r"-{2,}", "-", s)[:80]


def host_of(url):
    m = re.match(r"https?://([^/]+)", url or "")
    return m.group(1).replace("www.", "").lower() if m else ""


def classify_urls(url):
    """Return (sourceUrl, atsUrl) from a single url by domain."""
    if not url:
        return "", ""
    is_ats = any(h in host_of(url) for h in ATS_HINTS)
    return ("", url) if is_ats else (url, "")


# ----------------------------------------------------------------- ATS fetchers
def fetch_greenhouse(slug):
    data = http_get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true")
    out = []
    for j in data.get("jobs", []):
        out.append({
            "title": j.get("title"),
            "location": (j.get("location") or {}).get("name"),
            "url": j.get("absolute_url"),
            "description": re.sub(r"<[^>]+>", " ", j.get("content", "") or ""),
            "postedDate": (j.get("updated_at") or "")[:10] or None,
            "salaryMin": None, "salaryMax": None, "salaryCurrency": "USD",
        })
    return out


def fetch_lever(slug):
    data = http_get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    out = []
    for j in data:
        cats = j.get("categories", {}) or {}
        sr = j.get("salaryRange") or {}
        created = j.get("createdAt")
        posted = datetime.datetime.fromtimestamp(created / 1000, datetime.timezone.utc).date().isoformat() if created else None
        out.append({
            "title": j.get("text"),
            "location": cats.get("location"),
            "url": j.get("hostedUrl"),
            "description": j.get("descriptionPlain", "") or "",
            "postedDate": posted,
            "salaryMin": sr.get("min"), "salaryMax": sr.get("max"),
            "salaryCurrency": sr.get("currency", "USD"),
        })
    return out


def _ashby_location(j):
    """Compose the location string from Ashby's primary `location` plus any
    US-eligible `secondaryLocations`, tagging '(Remote)' when `isRemote` is set.

    Ashby exposes isRemote (bool) and secondaryLocations (each a `location` name
    with an optional `address.postalAddress.addressCountry`). The base fetch read
    only the primary `location`, so a remote-US role with a non-metro HQ -- e.g.
    an SF HQ with isRemote=true and a New York secondary -- normalized to
    'onsite' and was dropped as locationHybrid (RC1-540). Foreign-only secondary
    offices (addressCountry present and not US) are left out so they can't trip
    the US-remote scope check in location_ok; a genuinely foreign *primary* is
    still caught downstream by the non-US rule."""
    names = [j.get("location")] if j.get("location") else []
    for sec in j.get("secondaryLocations") or []:
        name = sec.get("location")
        if not name or name.strip().lower() == "remote":
            continue  # 'Remote' secondary is covered by the (Remote) tag below
        country = (((sec.get("address") or {}).get("postalAddress") or {})
                   .get("addressCountry") or "").strip().lower()
        if country and country not in ("united states", "usa", "us"):
            continue  # drop non-US secondary offices (e.g. Toronto, Montreal)
        names.append(name)
    location = ", ".join(dict.fromkeys(n for n in names if n))
    if j.get("isRemote"):
        location = (location + " (Remote)").strip() if location else "Remote"
    return location or None


def fetch_ashby(slug):
    data = http_get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true")
    out = []
    for j in data.get("jobs", []):
        comp = j.get("compensation") or {}
        cmin = cmax = None
        for c in comp.get("compensationTiers", []) or []:
            for comp_part in c.get("components", []) or []:
                mv = comp_part.get("minValue"); xv = comp_part.get("maxValue")
                if mv:
                    cmin = mv if cmin is None else min(cmin, mv)
                if xv:
                    cmax = xv if cmax is None else max(cmax, xv)
        out.append({
            "title": j.get("title"),
            "location": _ashby_location(j),
            "url": j.get("jobUrl"),
            "description": j.get("descriptionPlain", "") or "",
            "postedDate": (j.get("publishedAt") or "")[:10] or None,
            "salaryMin": cmin, "salaryMax": cmax, "salaryCurrency": "USD",
        })
    return out


def fetch_workable(slug):
    """Public Workable widget API (no auth). `details=true` returns each posting's
    HTML description/requirements/benefits inline, so the sweep gets full text in
    one call. Workable's public widget does not expose salary, so comp is left null."""
    data = http_get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true")
    out = []
    for j in data.get("jobs", []):
        loc_parts = [j.get("city"), j.get("state"), j.get("country")]
        location = ", ".join(p for p in loc_parts if p)
        if j.get("telecommuting"):
            location = (location + " (Remote)").strip() if location else "Remote"
        html = " ".join(j.get(k, "") or "" for k in ("description", "requirements", "benefits"))
        out.append({
            "title": j.get("title"),
            "location": location or None,
            "url": j.get("url") or j.get("shortlink"),
            "description": re.sub(r"<[^>]+>", " ", html).strip(),
            "postedDate": (j.get("published_on") or j.get("created_at") or "")[:10] or None,
            "salaryMin": None, "salaryMax": None, "salaryCurrency": "USD",
        })
    return out


def _smartrecruiters_detail(slug, jid):
    """Fetch one SmartRecruiters posting's full job ad (used by enrich/--reenrich)."""
    d = http_get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{jid}")
    sections = ((d.get("jobAd") or {}).get("sections")) or {}
    html = " ".join((sections.get(s) or {}).get("text", "") or ""
                    for s in ("companyDescription", "jobDescription", "qualifications",
                              "additionalInformation"))
    loc = d.get("location") or {}
    loc_parts = [loc.get("city"), loc.get("region"), loc.get("country")]
    location = ", ".join(p for p in loc_parts if p)
    if loc.get("remote"):
        location = (location + " (Remote)").strip() if location else "Remote"
    return {
        "title": d.get("name"),
        "location": location or None,
        "url": f"https://jobs.smartrecruiters.com/{slug}/{jid}",
        "description": re.sub(r"<[^>]+>", " ", html).strip(),
        "postedDate": (d.get("releasedDate") or "")[:10] or None,
        "salaryMin": None, "salaryMax": None, "salaryCurrency": "USD",
    }


def fetch_smartrecruiters(slug, max_pages=10):
    """Public SmartRecruiters Posting API (no auth). The list endpoint is cheap but
    carries no job description, so the sweep pulls list-level fields only (title,
    location, url, date); the full JD is filled lazily per-posting via enrich_from_ats
    / --reenrich. Paginated; capped at `max_pages` (100/page) to bound large boards."""
    out = []
    offset, limit = 0, 100
    for _ in range(max_pages):
        data = http_get_json(
            f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit={limit}&offset={offset}")
        content = data.get("content", []) or []
        for j in content:
            loc = j.get("location") or {}
            loc_parts = [loc.get("city"), loc.get("region"), loc.get("country")]
            location = ", ".join(p for p in loc_parts if p)
            if loc.get("remote"):
                location = (location + " (Remote)").strip() if location else "Remote"
            jid = j.get("id")
            out.append({
                "title": j.get("name"),
                "location": location or None,
                "url": f"https://jobs.smartrecruiters.com/{slug}/{jid}",
                "description": "",   # list endpoint carries no JD; filled via --reenrich
                "postedDate": (j.get("releasedDate") or "")[:10] or None,
                "salaryMin": None, "salaryMax": None, "salaryCurrency": "USD",
            })
        offset += limit
        if not content or offset >= (data.get("totalFound") or 0):
            break
    return out


def _to_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def fetch_recruitee(slug):
    """Public Recruitee offers API (no auth). Carries the full JD inline
    (description + requirements). Salary is used only when the period is yearly —
    Recruitee boards often list monthly EU salaries (e.g. EUR 2850/month), which
    would wrongly trip the yearly salary filter."""
    data = http_get_json(f"https://{slug}.recruitee.com/api/offers/")
    out = []
    for j in data.get("offers", []):
        location = j.get("location") or ""
        if j.get("remote"):
            location = (location + " (Remote)").strip() if location else "Remote"
        html = " ".join(j.get(k) or "" for k in ("description", "requirements"))
        sal = j.get("salary") or {}
        yearly = str(sal.get("period") or "").lower().startswith(("year", "annu"))
        # careers_url may sit on a custom careers domain; the tenant-domain /o/ url
        # is canonical and host-parseable, so store that one.
        offer_slug = (j.get("careers_url") or "").rstrip("/").split("/")[-1] or j.get("id")
        out.append({
            "title": j.get("title"),
            "location": location or None,
            "url": f"https://{slug}.recruitee.com/o/{offer_slug}",
            "description": re.sub(r"<[^>]+>", " ", html).strip(),
            "postedDate": (j.get("published_at") or j.get("created_at") or "")[:10] or None,
            "salaryMin": _to_int(sal.get("min")) if yearly else None,
            "salaryMax": _to_int(sal.get("max")) if yearly else None,
            "salaryCurrency": (sal.get("currency") or "USD").upper() if yearly else "USD",
        })
    return out


def _bamboohr_location(j):
    loc = j.get("location") or {}
    location = ", ".join(p for p in (loc.get("city"), loc.get("state")) if p)
    if j.get("isRemote"):
        location = (location + " (Remote)").strip() if location else "Remote"
    return location or None


def fetch_bamboohr(slug):
    """Public BambooHR careers API (no auth). The list endpoint carries no JD, so
    the sweep is list-only (like SmartRecruiters/Gem); the full description is
    filled lazily per-posting via enrich_from_ats / --reenrich."""
    data = http_get_json(f"https://{slug}.bamboohr.com/careers/list")
    out = []
    for j in data.get("result") or []:
        out.append({
            "title": j.get("jobOpeningName"),
            "location": _bamboohr_location(j),
            "url": f"https://{slug}.bamboohr.com/careers/{j.get('id')}",
            "description": "",   # list endpoint carries no JD; filled via --reenrich
            "postedDate": None,
            "salaryMin": None, "salaryMax": None, "salaryCurrency": "USD",
        })
    return out


def _bamboohr_detail(slug, jid):
    """Fetch one BambooHR posting's full JD (used by enrich/--reenrich)."""
    d = http_get_json(f"https://{slug}.bamboohr.com/careers/{jid}/detail")
    j = (d.get("result") or {}).get("jobOpening") or {}
    return {
        "title": j.get("jobOpeningName"),
        "location": _bamboohr_location(j),
        "url": f"https://{slug}.bamboohr.com/careers/{jid}",
        "description": re.sub(r"<[^>]+>", " ", j.get("description") or "").strip(),
        "postedDate": (j.get("datePosted") or "")[:10] or None,
        "salaryMin": None, "salaryMax": None, "salaryCurrency": "USD",
    }


# Gem's public job boards (jobs.gem.com/{slug}) are served by an unauthenticated
# GraphQL endpoint. The list query carries no JD (like SmartRecruiters), so the sweep
# is list-only and the full description is filled per-posting via enrich/--reenrich.
GEM_GRAPHQL = "https://jobs.gem.com/api/public/graphql"
GEM_LIST_QUERY = """query JobBoardList($boardId: String!) {
  oatsExternalJobPostings(boardId: $boardId) {
    jobPostings { extId title locations { name city isRemote } job { locationType } }
  }
}"""
GEM_DETAIL_QUERY = """query JobPost($boardId: String!, $extId: String!) {
  oatsExternalJobPosting(boardId: $boardId, extId: $extId) {
    title descriptionHtml locations { name city isRemote }
  }
}"""


def _gem_location(locs, location_type=None):
    names = [loc.get("name") or loc.get("city") for loc in locs if loc.get("name") or loc.get("city")]
    location = ", ".join(dict.fromkeys(names))
    if any(loc.get("isRemote") for loc in locs) or location_type == "REMOTE":
        location = (location + " (Remote)").strip() if location else "Remote"
    return location or None


def _gem_query(query, variables):
    data = http_post_json(GEM_GRAPHQL, {"query": query, "variables": variables})
    if data.get("errors"):
        raise ValueError(f"gem graphql: {data['errors'][0].get('message', 'error')}")
    return data.get("data") or {}


def fetch_gem(slug):
    data = _gem_query(GEM_LIST_QUERY, {"boardId": slug})
    posts = (data.get("oatsExternalJobPostings") or {}).get("jobPostings") or []
    out = []
    for j in posts:
        out.append({
            "title": j.get("title"),
            "location": _gem_location(j.get("locations") or [], (j.get("job") or {}).get("locationType")),
            "url": f"https://jobs.gem.com/{slug}/{j.get('extId')}",
            "description": "",   # list query carries no JD; filled via --reenrich
            "postedDate": None,
            "salaryMin": None, "salaryMax": None, "salaryCurrency": "USD",
        })
    return out


def _gem_detail(slug, ext_id):
    """Fetch one Gem posting's full JD (used by enrich/--reenrich)."""
    d = _gem_query(GEM_DETAIL_QUERY, {"boardId": slug, "extId": ext_id})
    node = d.get("oatsExternalJobPosting") or {}
    return {
        "title": node.get("title"),
        "location": _gem_location(node.get("locations") or []),
        "url": f"https://jobs.gem.com/{slug}/{ext_id}",
        "description": re.sub(r"<[^>]+>", " ", node.get("descriptionHtml") or "").strip(),
        "postedDate": None,
        "salaryMin": None, "salaryMax": None, "salaryCurrency": "USD",
    }


ATS_FETCHERS = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "workable": fetch_workable,
    "smartrecruiters": fetch_smartrecruiters,
    "gem": fetch_gem,
    "recruitee": fetch_recruitee,
    "bamboohr": fetch_bamboohr,
}

# Hosts whose postings can be enriched/re-enriched from a public board API. Kept in one
# place so the inbox-ingest, enrich_from_ats, and --reenrich paths stay in sync.
ENRICHABLE_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com", "workable.com",
                    "smartrecruiters.com", "jobs.gem.com", "recruitee.com", "bamboohr.com")


# ------------------------------------------------ aggregator discovery fetchers
# Plain JSON/RSS feeds (RC1-276) — no auth, no browser, so they run headlessly
# from cron. These are high-volume remote-generalist boards with weak/no server-
# side search, so every fetcher pre-filters titles client-side before postings
# enter the normal normalize -> dedup -> filter -> score cascade. Aggregator
# roles carry a source-page url only; the --resolve-ats pass attaches the real
# ATS apply link afterwards.
AGG_DEFAULT_TERMS = ["program manager", "programme manager", "tpm", "technical program",
                     "solutions engineer", "solutions architect", "forward deployed",
                     "sales engineer", "customer engineer", "implementation manager",
                     "implementation engineer", "delivery manager", "delivery lead",
                     "technical account manager"]


def _title_hit(title, terms):
    t = (title or "").lower()
    return any(k in t for k in terms)


def _strip_tags(html):
    return re.sub(r"<[^>]+>", " ", html or "").strip()


def _agg_date(v):
    """Best-effort ISO date from the many formats aggregator feeds use:
    ISO strings, RFC-822 (RSS pubDate), or epoch seconds. None when unparseable."""
    if not v:
        return None
    if isinstance(v, (int, float)):
        try:
            return datetime.datetime.fromtimestamp(v, datetime.timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    s = str(v).strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return s[:10]
    try:
        return parsedate_to_datetime(s).date().isoformat()
    except (TypeError, ValueError):
        return None


def fetch_agg_remotive(params):
    """Remotive's search param is unreliable (often returns the generic latest-jobs
    feed), so the real filtering is the client-side title pre-filter."""
    q = urllib.parse.urlencode({"search": params.get("search", "program manager"),
                                "limit": params.get("limit", 200)})
    data = http_get_json(f"https://remotive.com/api/remote-jobs?{q}")
    out = []
    for j in data.get("jobs", []):
        out.append({
            "company": j.get("company_name"),
            "title": j.get("title"),
            "location": j.get("candidate_required_location") or "Remote",
            "url": j.get("url"),
            "description": _strip_tags(j.get("description")),
            "postedDate": _agg_date(j.get("publication_date")),
            "remoteStatus": "remote",   # remote-only feed; location is eligibility scope
        })
    return out


def fetch_agg_remoteok(params):
    data = http_get_json("https://remoteok.com/api")
    out = []
    for j in data:
        if not isinstance(j, dict) or "position" not in j:
            continue                     # first element is a legal/metadata blob
        out.append({
            "company": j.get("company"),
            "title": j.get("position"),
            "location": j.get("location") or "Remote",
            "url": j.get("url"),
            "description": _strip_tags(j.get("description")),
            "postedDate": _agg_date(j.get("date")),
            "remoteStatus": "remote",   # remote-only feed; location is eligibility scope
            "salaryMin": _to_int(j.get("salary_min")),
            "salaryMax": _to_int(j.get("salary_max")),
        })
    return out


def fetch_agg_himalayas(params):
    q = urllib.parse.urlencode({"limit": params.get("limit", 100)})
    data = http_get_json(f"https://himalayas.app/jobs/api?{q}")
    out = []
    for j in data.get("jobs", []):
        out.append({
            "company": j.get("companyName"),
            "title": j.get("title"),
            "location": ", ".join(j.get("locationRestrictions") or []) or "Remote",
            "url": j.get("applicationLink") or j.get("guid"),
            "description": _strip_tags(j.get("description")),
            "postedDate": _agg_date(j.get("pubDate")),
            "remoteStatus": "remote",   # remote-only feed; location is eligibility scope
            "salaryMin": _to_int(j.get("minSalary")),
            "salaryMax": _to_int(j.get("maxSalary")),
        })
    return out


def fetch_agg_themuse(params):
    out = []
    for page in range(params.get("pages", 3)):
        q = urllib.parse.urlencode({
            "category": params.get("category", "Project Management"),
            "level": params.get("level", "Senior Level"),
            "location": params.get("location", "Flexible / Remote"),
            "page": page})
        data = http_get_json(f"https://www.themuse.com/api/public/jobs?{q}")
        results = data.get("results", []) or []
        for j in results:
            out.append({
                "company": (j.get("company") or {}).get("name"),
                "title": j.get("name"),
                "location": ", ".join(x.get("name", "") for x in j.get("locations", [])) or "Remote",
                "url": (j.get("refs") or {}).get("landing_page"),
                "description": _strip_tags(j.get("contents")),
                "postedDate": _agg_date(j.get("publication_date")),
            })
        if not results:
            break
    return out


def fetch_agg_jobicy(params):
    q = urllib.parse.urlencode({"count": params.get("count", 50),
                                "tag": params.get("tag", "program manager")})
    data = http_get_json(f"https://jobicy.com/api/v2/remote-jobs?{q}")
    out = []
    for j in data.get("jobs", []):
        out.append({
            "company": j.get("companyName"),
            "title": j.get("jobTitle"),
            "location": j.get("jobGeo") or "Remote",
            "url": j.get("url"),
            "description": _strip_tags(j.get("jobDescription")),
            "postedDate": _agg_date(j.get("pubDate")),
            "remoteStatus": "remote",   # remote-only feed; location is eligibility scope
            "salaryMin": _to_int(j.get("annualSalaryMin")),
            "salaryMax": _to_int(j.get("annualSalaryMax")),
        })
    return out


def fetch_agg_workingnomads(params):
    data = http_get_json("https://www.workingnomads.com/api/exposed_jobs/")
    out = []
    for j in data:
        out.append({
            "company": j.get("company_name"),
            "title": j.get("title"),
            "location": j.get("locations") or "Remote",
            "url": j.get("url"),
            "description": _strip_tags(j.get("description")),
            "postedDate": _agg_date(j.get("pub_date")),
            "remoteStatus": "remote",   # remote-only feed; location is eligibility scope
        })
    return out


WWR_DEFAULT_CATEGORIES = ("remote-project-management-jobs", "remote-management-and-finance-jobs")


def fetch_agg_weworkremotely(params):
    """WeWorkRemotely category RSS. Item titles are 'Company: Job Title'."""
    out = []
    for cat in params.get("categories", WWR_DEFAULT_CATEGORIES):
        xml_text = http_get_text(f"https://weworkremotely.com/categories/{cat}.rss")
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as e:
            raise ValueError(f"RSS parse error: {e}") from e
        for item in root.iter("item"):
            raw_title = item.findtext("title") or ""
            company, _, title = raw_title.partition(": ")
            if not title:
                company, title = "", raw_title
            out.append({
                "company": company,
                "title": title,
                "location": item.findtext("region") or "Remote",
                "url": item.findtext("link"),
                "description": _strip_tags(item.findtext("description")),
                "postedDate": _agg_date(item.findtext("pubDate")),
                "remoteStatus": "remote",   # remote-only feed; location is eligibility scope
            })
    return out


def fetch_agg_adzuna(params):
    """Adzuna needs a free key (developer.adzuna.com) via env vars; returns None
    (recorded as 'skipped', never an error) when unset. Adzuna truncates JDs, so
    postings are flagged descriptionTruncated for downstream skill-match."""
    app_id, app_key = os.environ.get("ADZUNA_APP_ID"), os.environ.get("ADZUNA_APP_KEY")
    if not (app_id and app_key):
        return None
    out = []
    for page in range(1, params.get("pages", 2) + 1):
        # NOTE: Adzuna's `where` is strictly geographic — "remote" geocodes to
        # nowhere and returns 0 results. Scope to remote via what_and (the word
        # must appear in the posting) and match the role as an exact phrase.
        q = urllib.parse.urlencode({
            "app_id": app_id, "app_key": app_key,
            "what_phrase": params.get("what", "technical program manager"),
            "what_and": params.get("requireWords", "remote"),
            "results_per_page": params.get("resultsPerPage", 50),
            "salary_min": params.get("salaryMin", 130000)})
        data = http_get_json(f"https://api.adzuna.com/v1/api/jobs/us/search/{page}?{q}")
        results = data.get("results", []) or []
        for j in results:
            # Adzuna fills salary_min/max with its own model's guess when the posting
            # lists none, flagged salary_is_predicted="1" (RC1-649). A guess is not a
            # posted range: keep it out of salaryMin/salaryMax so salary_ok never
            # archives a real role on it and a later ATS sighting can fill the real one.
            predicted = str(j.get("salary_is_predicted", "0")) == "1"
            lo, hi = _to_int(j.get("salary_min")), _to_int(j.get("salary_max"))
            item = {
                "company": (j.get("company") or {}).get("display_name"),
                "title": j.get("title"),
                "location": (j.get("location") or {}).get("display_name") or "Remote",
                "url": j.get("redirect_url"),
                "description": _strip_tags(j.get("description")),
                "postedDate": _agg_date(j.get("created")),
                "salaryMin": None if predicted else lo,
                "salaryMax": None if predicted else hi,
                # Adzuna reports a geographic location even for remote roles; the
                # what_and=remote scope means the posting mentions remote, so mark
                # it remote rather than letting the city read as onsite.
                "remoteStatus": "remote",
                "descriptionTruncated": True,
            }
            if predicted and (hi or lo):
                item["salaryEstimate"] = hi or lo
            out.append(item)
        if not results:
            break
    return out


AGGREGATOR_FETCHERS = {
    "remotive": fetch_agg_remotive,
    "remoteok": fetch_agg_remoteok,
    "himalayas": fetch_agg_himalayas,
    "themuse": fetch_agg_themuse,
    "jobicy": fetch_agg_jobicy,
    "workingnomads": fetch_agg_workingnomads,
    "weworkremotely": fetch_agg_weworkremotely,
    "adzuna": fetch_agg_adzuna,
}


# ------------------------------------------------------------------- filtering
# IC titles like "Program Manager, Professional Services" embed the leadership
# shape "Manager, <team>" — the word before "Manager" decides which one it is.
_IC_MANAGER_PREFIXES = ("program ", "project ", "product ")


def _leadership_title_hit(phrase, t):
    start = t.find(phrase)
    while start >= 0:
        if not phrase.startswith("manager") or not t[:start].endswith(_IC_MANAGER_PREFIXES):
            return True
        start = t.find(phrase, start + 1)
    return False


def _title_text(title):
    """Lowercased title with hyphens and slashes read as spaces, runs of
    whitespace collapsed to one.

    Title matching is substring-based, so "Forward-Deployed Engineer" never
    matched the "Forward Deployed Engineer" always-include and was rejected as
    titleMismatch -- a primary target title losing to a hyphen (RC1-588). The
    same normalization is applied to BOTH sides, here and in score(): a
    configured phrase may carry its own hyphen ("Manager - Sales Engineering" in
    leadershipOverrideTitles), and normalizing only the incoming title would make
    that phrase unmatchable and let a people-manager role through."""
    return " ".join(re.sub(r"[-/\u2010-\u2015]+", " ", (title or "").lower()).split())


def _ceiling_titles(profile):
    """The profile's people-leadership ceiling terms (Director / Head of / VP ...),
    read off the skipTitleRules category that already declares them."""
    out = []
    for rule in profile.get("matching", {}).get("skipTitleRules", []):
        if "seniority too high" in (rule.get("category") or "").lower():
            out += rule.get("titles", [])
    return out


def _ic_target_titles(profile):
    every = (profile.get("matching", {}).get("alwaysIncludeTitles", [])
             + profile.get("matching", {}).get("secondaryIncludeTitles", {}).get("titles", [])
             + profile.get("preferences", {}).get("targetTitles", []))
    return [x for x in (_title_text(e) for e in every) if x]


_TITLE_PREP_CACHE = {}


def _title_prep(profile):
    """The profile's title lists normalized, and the ceiling/IC patterns compiled,
    once per distinct profile content instead of once per candidate —
    title_decision runs tens of thousands of times per sweep and re-deriving
    these dominated its cost (RC1-842). Keyed on the lists' contents, so an
    in-place profile edit (tests, tuning before --refilter) takes effect on the
    next call."""
    m = profile.get("matching", {})
    prefs = profile.get("preferences", {})
    key = repr((m.get("skipTitleRules"), m.get("alwaysIncludeTitles"),
                m.get("secondaryIncludeTitles"), m.get("leadershipOverrideTitles"),
                prefs.get("targetTitles")))
    prep = _TITLE_PREP_CACHE.get(key)
    if prep is None:
        ceiling = sorted((_title_text(c) for c in _ceiling_titles(profile)),
                         key=len, reverse=True)
        prep = {
            "ceiling": [(term, re.compile(r"(?<![a-z])" + re.escape(term) + r"(?![a-z])"))
                        for term in ceiling],
            "ic": [re.compile(r"(?<![a-z])" + re.escape(x) + r"(?![a-z])")
                   for x in _ic_target_titles(profile)],
            "leadership": [_title_text(lo) for lo in m.get("leadershipOverrideTitles", [])],
            "always": [_title_text(a) for a in m.get("alwaysIncludeTitles", [])],
            "secondary": [_title_text(s)
                          for s in m.get("secondaryIncludeTitles", {}).get("titles", [])],
            "skip": [(rule.get("category"), [_title_text(st) for st in rule.get("titles", [])])
                     for rule in m.get("skipTitleRules", [])],
            "targets": [_title_text(x) for x in prefs.get("targetTitles", [])],
            "kw": [_title_text(k) for k in TITLE_KW],
        }
        if len(_TITLE_PREP_CACHE) >= 8:       # a run uses one profile; stay tiny
            _TITLE_PREP_CACHE.clear()
        _TITLE_PREP_CACHE[key] = prep
    return prep


def _seniority_ceiling_hit(t, profile):
    """A people-leadership rank in `t`, matched as a WHOLE WORD, or None.

    Runs before the always-include list. skipTitleRules run after always-include
    and always-include matching is substring-based, so "Director, Forward
    Deployed Engineering" was admitted at 95%: "Forward Deployed Engineering"
    contains the always-include "Forward Deployed Engineer" and the ceiling never
    got a look. 16 such roles were on the board, two of them above everything
    else (RC1-589). Same reason leadershipOverrideTitles already pre-checks
    Manager-of-a-team titles.

    Two carve-outs, both taken from live titles:

      - "Chief of Staff" names the team, not the rank ("Lead Technical Program
        Manager - Chief of Staff Services", 77%).
      - At financial firms the rank is a seniority BAND appended to an IC title:
        "XPG Technical Program Manager - Vice President" (Morgan Stanley),
        "Kinexys Program Manager - Vice President" (JPMorgan), and a BlackRock
        "Technical Project Manager - Strategic Initiatives Office, Vice
        President" that the user saved himself. A rank that TRAILS a target
        title is a suffix, not an office.

    Position, not punctuation, decides the suffix: _title_text() reads hyphens as
    spaces, so "Manager - Vice President" has no separator left to test by the
    time this runs. The target title must match as a whole word, which is what
    separates "Strategic Solutions Engineering Director" (a real director seat --
    "engineering" is not the word "engineer") from the bank titles above."""
    prep = _title_prep(profile)
    for term, pat in prep["ceiling"]:
        for m in pat.finditer(t):
            if term == "chief" and t[m.end():].lstrip(" ,-").startswith("of staff"):
                continue
            head, tail = t[:m.start()], t[m.end():]
            if not tail.strip(" ,.-()") and any(p.search(head) for p in prep["ic"]):
                continue          # rank trails an IC title: a band, not an office
            return term
    return None


# Whole word, so "Internal Tools" and "International" are untouched.
INTERNSHIP_RE = re.compile(r"(?<![a-z])intern(?:ship)?s?(?![a-z])")


def title_decision(title, profile):
    t = _title_text(title)
    prep = _title_prep(profile)
    # Before always-include for the same reason as the ceiling below: "Summer
    # Internship: Solutions Engineering" contains an always-include title, so the
    # junior skip rule never saw it (RC1-886).
    if INTERNSHIP_RE.search(t):
        return False, "titleMismatch: Internship"
    hit = _seniority_ceiling_hit(t, profile)
    if hit:
        return False, "titleMismatch: Seniority too high (people-leadership)"
    # People-leadership overrides beat the always-include list: "Senior Manager,
    # Sales Engineering" contains "sales engineer", and skip rules only run
    # after always-include (whose seniority tier also starts at Director), so
    # Manager-of-team titles need this pre-check. A bare "Manager" term can't
    # go in skip rules — the core IC targets are Manager titles (TPM etc.).
    for lo in prep["leadership"]:
        if _leadership_title_hit(lo, t):
            return False, "titleMismatch: Seniority too high (people-leadership)"
    if any(a in t for a in prep["always"]):
        return True, None
    # Explicit secondary includes beat category skips, same as always-includes —
    # otherwise "Technical Account Manager" dies on the Sales rule's "Account
    # Manager" substring even when listed as an adjacent include. They still
    # rank lower via scoring (required=60).
    if any(s in t for s in prep["secondary"]):
        return True, None
    for category, skip_titles in prep["skip"]:
        if any(st in t for st in skip_titles):
            return False, f"titleMismatch: {category}"
    if any(tt in t for tt in prep["targets"]) or any(k in t for k in prep["kw"]):
        return True, None
    return False, "titleMismatch: no target-title signal"


def employer_ok(company, profile):
    skip = [e.lower() for e in profile.get("matching", {}).get("skipEmployers", [])]
    return (company or "").lower() not in skip


def migrate_predicted_salary(role):
    """Move a legacy Adzuna guess out of salaryMin/salaryMax (RC1-649).

    Rows ingested before the fetcher read salary_is_predicted carry Adzuna's
    single-figure guess as a posted range. The tell is a role seen ONLY on Adzuna
    whose min equals its max. Returns True when the role was changed."""
    lo, hi = role.get("salaryMin"), role.get("salaryMax")
    if (role.get("source") == "adzuna"
            and (role.get("appearedInSources") or ["adzuna"]) == ["adzuna"]
            and lo is not None and lo == hi):
        role["salaryEstimate"] = hi
        role["salaryMin"] = role["salaryMax"] = None
        return True
    return False


def salary_ok(role, profile):
    target = profile.get("preferences", {}).get("salaryTarget")
    lo, hi = role.get("salaryMin"), role.get("salaryMax")
    if not target or hi is None:           # unknown salary -> qualifies (soft target)
        return True, None
    if hi < target:                        # entire range tops out below target
        return False, f"salaryTooLow: max {hi} < target {target}"
    return True, None


def _location_names_no_geography(location):
    """True when the location field names no place at all once arrangement words
    and punctuation are stripped: "", "Remote", "Remote (Remote)".

    This is the only case where the TITLE is the better location signal. Any
    location that names a city, state or country -- including an explicit US one
    -- outranks the title (RC1-587)."""
    t = re.sub(r"[^a-z ]+", " ", (location or "").lower())
    return not _ARRANGEMENT_RE.sub(" ", t).split()


def location_ok(role, profile):
    lr = profile.get("preferences", {}).get("locationRule", {})
    location = (role.get("location") or "").lower()
    status = (role.get("remoteStatus") or "").lower()
    notes = (role.get("remoteNotes") or "").lower()
    # remoteStatus is normally DERIVED from the location string, so a stale
    # derivation must not outrank the text it came from. SingleStore's "Forward
    # Deployment Engineer- Greater NYC" is stored as location "United States
    # (Remote)" with remoteStatus "onsite": the status was derived in August from
    # a bare "United States" (the RC1-586 bug) and a later cross-source merge
    # replaced the location without re-deriving it, so the role read as onsite
    # and an NYC-metro FDE req sat invisible on the board for two months.
    #
    # Narrow on purpose. Dropping remoteStatus from the arrangement test outright
    # would admit every onsite city role, because normalize() derives "onsite"
    # from any location naming a city and that derivation is their ONLY onsite
    # signal. Only a location that itself says remote may override it (RC1-588).
    #
    # Safe because no source ever supplies "onsite"/"hybrid": the fetchers set
    # remoteStatus only to "remote" (the remote-only aggregator feeds), so every
    # onsite/hybrid value in the store came out of normalize(). If a source ever
    # starts reporting an arrangement directly, this needs a provenance flag
    # rather than an inference. Arrangement language in remoteNotes is real
    # information either way, and still rules the role out below.
    if "remote" in location and status in ("onsite", "hybrid"):
        status = ""
    text = f"{location} {status} {notes}"
    metro = [m.lower() for m in lr.get("metroIncludeAnyArrangement", [])]
    us_scope = lr.get("includeRemoteScope", "US").upper() == "US"
    # The metro can be named in the title and nowhere else ("... - Greater NYC").
    # Mirror of RC1-587, which taught the non-US rule to read the title: a metro
    # in the title is where the seat is, and it qualifies in any arrangement.
    title = _title_text(role.get("title"))
    if (NY_METRO_RE.search(text) or any(m in text for m in metro)
            or NY_METRO_RE.search(title) or any(m in title for m in metro)):
        return True, None                  # NYC metro, any arrangement

    # Territory vs worksite. A non-US token in the TITLE is a location signal only
    # when the location field has nothing to say: "Senior Sales Engineer - UK" at
    # "Remote" is a UK seat, and it reached the board three times (10-25, 10-30,
    # 10-31) because "Remote" alone satisfies the US-remote rule. But the same
    # token in a title whose location names a real place is the book of accounts
    # the seat covers, not where it sits -- Atlassian's "Senior Solutions
    # Engineer, Enterprise - LATAM" is a New York, NY seat and BigPanda's "Sales
    # Engineer, LATAM" is Remote - USA. Reading the title unconditionally would
    # have rejected both, so it is consulted only as a fallback (RC1-587).
    if us_scope and _location_names_no_geography(role.get("location")):
        title = (role.get("title") or "").lower()
        if NON_US_RE.search(title) and not US_RE.search(title):
            return False, "locationNonUS: title names a non-US region, location silent"

    # Enforce US remote scope: a foreign location with no US signal is out of scope.
    if us_scope and NON_US_RE.search(text) and not US_RE.search(text):
        return False, "locationNonUS: outside US remote scope"

    # A nationwide-only location ("United States") carries no worksite, so the
    # onsite/hybrid test below has nothing legitimate to match -- it was firing on
    # the "onsite" that normalize() derives from the bare country and rejecting
    # genuinely US-remote roles as locationHybrid (RC1-586, 10 roles lost on
    # 2026-10-31 including Docker's Principal TPM, Forward Deployed Engineering).
    # Only an explicit arrangement in remoteNotes can still rule one out.
    if US_NATIONWIDE_ONLY_RE.match((role.get("location") or "").strip().lower()):
        notes = (role.get("remoteNotes") or "").lower()
        if not ARRANGEMENT_RE.search(notes):
            return True, None

    is_remote = "remote" in text
    if is_remote:
        # remote but tied to a non-US / non-metro geography that requires presence
        if ARRANGEMENT_RE.search(text) and not any(m in text for m in metro):
            return False, "locationHybrid: hybrid/onsite outside NYC metro"
        return True, None                  # treat remote (incl. remote-US) as include
    if ARRANGEMENT_RE.search(text):
        return False, "locationHybrid: hybrid/onsite outside NYC metro"
    return True, None                      # unknown -> inclusive default


US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan",
    "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota",
    "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee",
    "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
_STATE_CODES = {name: code for code, name in US_STATES.items()}
# Longest name first, so "West Virginia" is not read as "Virginia".
_STATE_RE = re.compile(r"\b(" + "|".join(sorted(_STATE_CODES, key=len, reverse=True))
                       + "|" + "|".join(US_STATES) + r")\b")
_STATE_LIST_RE = re.compile(r"\b(?:following|these)\s+(?:U\.?S\.?\s+)?states\b", re.I)
_RESIDENCY_RE = re.compile(
    r"\b(?:resid\w+|based|liv(?:e|ing)|located|hir(?:e|ing)|remote(?:ly)?)\b", re.I)
_PAY_RE = re.compile(r"\b(?:salary|compensation|pay|wage)\b", re.I)
_NEGATED_RE = re.compile(r"\b(?:not|cannot|unable|except|exclud\w+)\b|n['\u2019]t\b", re.I)


def state_list_ok(role, profile):
    """Reject a role whose JD lists the states it hires in and omits the user's.

    "USA (Remote)" can still be closed to a New York resident: BCBS of Rhode
    Island's FDE scored 80 while its JD permits twelve other states (RC1-886).
    Only an explicit residency list counts. A pay-disclosure list names states for
    another reason, a list that runs into the end of the text may be truncated,
    and a role located in the user's metro is open to them by definition. No
    `locationRule.homeState` in the profile turns the check off."""
    lr = profile.get("preferences", {}).get("locationRule", {})
    home = (lr.get("homeState") or "").upper()
    raw = role.get("fullDescription") or role.get("description") or ""
    if home not in US_STATES or "states" not in raw.lower():
        return True, None
    location = (role.get("location") or "").lower()
    if (NY_METRO_RE.search(location)
            or any(m.lower() in location for m in lr.get("metroIncludeAnyArrangement", []))):
        return True, None
    # ATS JDs arrive HTML-escaped, some of them twice.
    text = html.unescape(html.unescape(raw))
    text = " ".join(re.sub(r"<[^>]+>", " ", text).split())
    closed = False
    for m in _STATE_LIST_RE.finditer(text):
        lead = re.split(r"[.!?]\s", text[max(0, m.start() - 160):m.start()])[-1]
        if not _RESIDENCY_RE.search(lead) or _PAY_RE.search(lead):
            continue
        states, end = set(), m.end()
        for hit in _STATE_RE.finditer(text, m.end()):
            if hit.start() - end > (25 if states else 120):
                break
            states.add(_STATE_CODES.get(hit.group(1), hit.group(1)))
            end = hit.end()
        if len(states) < 2 or len(text) - end < 3:
            continue
        if _NEGATED_RE.search(lead):
            closed = closed or home in states
        elif home in states:
            return True, None
        else:
            closed = True
    if closed:
        return False, f"descriptionSkip: remote only in listed states, not {home}"
    return True, None


def description_ok(role, profile):
    ok, reason = state_list_ok(role, profile)
    if not ok:
        return ok, reason
    skips = profile.get("matching", {}).get("descriptionSkips", [])
    if not skips:
        return True, None
    desc = (role.get("fullDescription") or role.get("description") or "").lower()
    strong = sum(1 for rx in QUOTA_SIGNAL_RES if rx.search(desc))
    # Reid's hard-no (2026-10-20): drop any role with strong, central quota signals
    # regardless of title. Pre-sales SE/FDE roles that are NOT quota-carrying have
    # no such signals and still pass; quota-carrying ones (even SE/FDE) are out.
    if strong >= 2:
        return False, "descriptionSkip: quota-carrying role"
    return True, None


# --------------------------------------------------------------------- scoring
def detect_domain_bonus(text):
    t = text.lower()
    if any(k in t for k in PRIORITY_KW):
        return 100, True
    if any(k in t for k in ADJACENT_KW):
        return 70, False
    return 40, False


# matchPercent = (W_TITLE x title/role-type) + (W_FIT x skill fit) + (W_DOMAIN x domain).
# Weighted toward actual fit so a strong title alone can't carry a poor-fit role.
# 2026-06-11: rebalanced title->fit (0.55/0.35 -> 0.45/0.45) alongside the evidence-aware
# fit calibration below, so a confident skill-match drives ranking more than the title floor.
W_TITLE, W_FIT, W_DOMAIN = 0.45, 0.45, 0.10
# Fit baseline used until a role has been skill-matched (or when low-confidence).
# 2026-10-20 (RC1-524): lowered 70 -> 50, the honest midpoint of the 0-100 fit scale.
# At 70, an unassessed role scored close to a genuinely good fit, so title tier alone
# decided the ranking: on the live board the unassessed median (79) outranked the
# assessed median (77), and the score>60 default-view floor pruned almost nothing.
# 50 keeps "fit unknown" truly neutral (neither rewarded nor penalized), so a confident
# skill-match now sorts above the baseline and the floor begins to prune the long tail.
NEUTRAL_FIT = 50


def fit_from_skillmatch(role):
    """Return a 0-100 fit score from the role's cached `skillMatch` (matched vs gaps).

    Evidence-aware (2026-06-11): a bare matched/gaps ratio treats 2-matched/0-gaps the
    same as 10-matched/0-gaps and lets a one-sentence JD hit a perfect fit. Instead we:
      - Laplace-smooth the ratio so extreme ratios at low counts pull toward 50;
      - scale confidence by the total signal count (matched + gaps);
      - scale confidence by JD length (a thin JD can't support a confident fit);
      - blend low-confidence results back toward the neutral baseline.

    Until a role has been assessed (no skillMatch), or when an assessment found no
    concrete signal (0 matched / 0 gaps), fall back to the neutral baseline so the role
    is neither rewarded nor unfairly penalized.
    """
    sm = role.get("skillMatch")
    if not sm:
        return NEUTRAL_FIT
    matched = len(sm.get("matched") or [])
    gaps = len(sm.get("gaps") or [])
    if matched + gaps == 0:
        return NEUTRAL_FIT
    ratio = 100.0 * (matched + 0.5) / (matched + gaps + 1)      # smoothed: 2/0 -> ~83, not 100
    evidence_conf = min(1.0, (matched + gaps) / 6.0)            # more signals -> more confidence
    # RC1-525: the JD-length penalty is a proxy for "can this thin JD support a confident
    # auto-fit?" -- it only makes sense before a role is assessed. Once a real human/LLM
    # assessment exists, it IS the evidence, and evidence_conf already guards low-signal
    # ones; penalizing it for a short/unpersisted JD (common for LinkedIn saves, whose JD
    # text often isn't stored back on the role) just blends a genuine fit back to neutral.
    if is_real_assessment(sm):
        jd_conf = 1.0
    else:
        jd = role.get("fullDescription") or role.get("description") or ""
        jd_conf = 1.0 if len(jd) >= 600 else max(0.3, len(jd) / 600.0)  # thin JD -> low confidence
    conf = evidence_conf * jd_conf
    return ratio * conf + NEUTRAL_FIT * (1 - conf)             # toward neutral when low-confidence


def is_real_assessment(sm):
    """RC1-297: did this cached skillMatch come from a human/LLM assessment?

    Every skillMatch on the board is authored by scripts/skill_match.py, which stamps
    `assessedBy` (older rows recovered from a board render carry `model` instead), or
    pinned by hand with `assessmentLocked`. Any of those is judgment work that a
    pipeline run must not throw away; a block with no provenance at all is not an
    assessment and stays disposable.
    """
    if not isinstance(sm, dict):
        return False
    return bool(sm.get("assessmentLocked") or sm.get("assessedBy") or sm.get("model"))


def flag_stale_assessment(role):
    """A role's JD changed under it, so its cached assessment no longer describes the
    posting. Returns "locked", "cleared" or "" (nothing was cached).

    Deleting a real assessment is destructive twice over: the judgment is gone, and
    the fit it fed into falls back to NEUTRAL_FIT, so the role's matchPercent jumps to
    an unassessed heuristic until someone notices. Keep it, and mark the role so
    scripts/skill_match.py offers it for a deliberate re-assessment instead.
    """
    sm = role.get("skillMatch")
    if sm is None:
        return ""
    if is_real_assessment(sm):
        role["reassessSuggested"] = True
        return "locked"
    role.pop("skillMatch", None)
    return "cleared"


def score(role, profile):
    cand = profile.get("candidate", {})
    # Same normalization as title_decision: otherwise "Forward-Deployed Engineer"
    # clears the cascade and then scores at the no-signal floor (RC1-588).
    title = _title_text(role.get("title"))
    matching = profile.get("matching", {})
    text = " ".join(str(role.get(k, "")) for k in ("title", "domain", "fullDescription", "description"))
    text += " " + " ".join(role.get("tags", []))

    # required_match: strength of the title/role-type signal
    always = [_title_text(a) for a in matching.get("alwaysIncludeTitles", [])]
    targets = [_title_text(x) for x in profile.get("preferences", {}).get("targetTitles", [])]
    secondary = [_title_text(s) for s in matching.get("secondaryIncludeTitles", {}).get("titles", [])]
    if any(a in title for a in always) or any(tt in title for tt in targets):
        required = 95
    elif any(s in title for s in secondary):
        required = 60   # adjacent title (e.g. Technical Project Manager): include but rank below Program Manager
    elif any(_title_text(k) in title for k in TITLE_KW):
        required = 80
    else:
        required = 55

    # seniority nudge
    if any(s in title for s in ["staff", "principal", "senior", "sr."]):
        required = min(100, required + 3)

    # people-management penalty (candidate prefers IC / player-coach)
    desc = (role.get("fullDescription") or role.get("description") or "").lower()
    if re.search(r"manage a team|people management|direct reports|build and lead a team", desc):
        required -= 12

    # experience penalty: role asks for more years than the candidate has
    yrs = cand.get("yearsExperience")
    m = re.search(r"(\d{1,2})\+?\s*years", desc)
    if yrs and m and int(m.group(1)) > yrs:
        required -= 10

    # Fit comes from the cached skill match (matched vs gaps), not a constant -- this is
    # what lets a 0-matched/many-gap role rank below a clean fit with the same title.
    fit = fit_from_skillmatch(role)
    domain_bonus, is_priority = detect_domain_bonus(text)

    pct = W_TITLE * max(0, required) + W_FIT * fit + W_DOMAIN * domain_bonus
    return int(round(max(0, min(100, pct)))), is_priority


# ----------------------------------------------------------------- normalize
def normalize(raw, source):
    title = raw.get("title") or ""
    company = raw.get("company") or raw.get("companyName") or ""
    url = raw.get("url") or ""
    loc = raw.get("location") or ""
    remote_status = raw.get("remoteStatus")
    if not remote_status:
        lt = loc.lower()
        if "remote" in lt:
            remote_status = "remote"
        elif re.search(r"hybrid", lt):
            remote_status = "hybrid"
        elif US_NATIONWIDE_ONLY_RE.match(lt.strip()):
            # "United States" is the hiring scope, not a worksite: deriving
            # "onsite" from it both mislabels the role on the board and used to
            # get it rejected as locationHybrid (RC1-586). We can't prove it is
            # remote from the string alone, so say so.
            remote_status = "unknown"
        elif loc:
            remote_status = "onsite"
        else:
            remote_status = "unknown"
    source_url, ats_url = classify_urls(url)
    # honor explicit fields if the inbox provided them
    source_url = raw.get("sourceUrl", source_url)
    ats_url = raw.get("atsUrl", ats_url)
    # ...but NOT foundDate (RC1-311). It is stamped from TODAY below, never from
    # the incoming payload: an inbox file written by the assistant carries
    # whatever date that session believed it was, and a stale session header
    # back-dates every role in the drop. The board's "found on" grouping is only
    # trustworthy if this one value always comes off the system clock.
    out = {
        "id": raw.get("id") or slugify(company, title),
        "company": company,
        "title": title,
        "source": source,
        "appearedInSources": raw.get("appearedInSources", [source]),
        "location": loc,
        "remoteStatus": remote_status,
        "remoteNotes": raw.get("remoteNotes", ""),
        "matchPercent": 0,
        "salaryMin": raw.get("salaryMin"),
        "salaryMax": raw.get("salaryMax"),
        "salaryCurrency": raw.get("salaryCurrency", "USD"),
        "url": ats_url or source_url or url,
        "sourceUrl": source_url,
        "atsUrl": ats_url,
        "rationale": "",
        "tags": raw.get("tags", []),
        "isPriorityDomain": False,
        "postedDate": raw.get("postedDate"),
        "foundDate": TODAY,
        "experienceRequired": raw.get("experienceRequired", ""),
        "roleType": raw.get("roleType", ""),
        "domain": raw.get("domain", ""),
        "fullDescription": raw.get("fullDescription") or raw.get("description", ""),
    }
    if raw.get("descriptionTruncated"):
        out["descriptionTruncated"] = True   # source serves partial JDs (e.g. Adzuna)
    if raw.get("salaryEstimate"):
        out["salaryEstimate"] = raw["salaryEstimate"]   # aggregator guess, never filtered on
    return out


def make_rationale(role, skip_reason=None):
    if skip_reason:
        return skip_reason
    bits = [f"Title '{role['title']}' matches target roles"]
    if role["isPriorityDomain"]:
        bits.append("in a priority domain")
    if role.get("salaryMax"):
        bits.append("salary in range")
    elif role.get("salaryMin"):
        bits.append("salary partially listed")
    else:
        bits.append("salary not listed")
    return "; ".join(bits) + f". Deterministic score {role['matchPercent']}."


# ------------------------------------------------------------------- pipeline
def gather_candidates(search, log):
    """Return (candidates, live_boards): the list of (raw_posting, source) from the
    watchlist sweep + inbox, plus a per-company snapshot of what is live on each
    SUCCESSFULLY fetched watchlist board ({company: {"urls", "ids"}}), used by the
    closed-listing diff. Companies whose fetch errored are absent from live_boards
    so a network failure can never mass-close their roles."""
    candidates = []
    live_boards = {}

    # 1. Watchlist sweep. Each fetch records one of three outcomes: "ok" (N postings),
    # "empty" (fetch succeeded, board has 0 postings — may be legit), or "error"
    # (fetch FAILED — bad slug, moved board, network). Failure must stay
    # distinguishable from an empty board so a dead slug gets noticed.
    def _sweep_board(entry):
        try:
            return entry, ATS_FETCHERS[entry["ats"]](entry["slug"]), None
        except urllib.error.HTTPError as e:
            return entry, None, f"HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            return entry, None, str(e)

    sweepable = [e for e in search.get("watchlist", [])
                 if ATS_FETCHERS.get(e.get("ats")) and e.get("slug")]
    for entry, postings, err in parallel_fetch(sweepable, _sweep_board):
        ats, slug, company = entry.get("ats"), entry.get("slug"), entry.get("company")
        rec = {"watchlist": company, "ats": ats, "slug": slug}
        if err is not None:
            rec.update(status="error", error=err)
        else:
            board = live_boards.setdefault(company, {"urls": set(), "ids": set()})
            for raw in postings:
                raw["company"] = company
                candidates.append((raw, ats))
                board["urls"].add((raw.get("url") or "").rstrip("/"))
                board["ids"].add(slugify(company, raw.get("title") or ""))
            rec.update(status="ok" if postings else "empty", postings=len(postings))
        log["sources"].append(rec)

    # 1b. Aggregator discovery feeds (RC1-276): searches[] entries with
    # method "api". Same three-outcome health recording as the watchlist,
    # plus "skipped" for feeds whose credentials are absent (Adzuna).
    def _sweep_feed(item):
        entry, fetcher = item
        try:
            return item, fetcher(entry.get("params") or {}), None
        except urllib.error.HTTPError as e:
            return item, None, f"HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            return item, None, str(e)

    feeds = []
    for entry in search.get("searches", []):
        if entry.get("method") != "api" or not entry.get("enabled", False):
            continue
        key = entry.get("platform") or entry.get("source")
        fetcher = AGGREGATOR_FETCHERS.get(key)
        if fetcher:
            feeds.append((entry, fetcher))
    for (entry, fetcher), postings, err in parallel_fetch(feeds, _sweep_feed):
        source_name = entry.get("source") or entry.get("platform")
        terms = [t.lower() for t in (entry.get("titleFilter") or AGG_DEFAULT_TERMS)]
        rec = {"aggregator": source_name}
        if err is not None:
            rec.update(status="error", error=err)
        else:
            if postings is None:
                rec.update(status="skipped", error="ADZUNA_APP_ID/APP_KEY not set")
            else:
                # Client-side title pre-filter: these boards are remote-generalist
                # (high volume, low relevance) and their server-side search is
                # weak or absent. Recording scanned vs matched keeps a quiet feed
                # distinguishable from a dead one.
                matched = [r for r in postings if _title_hit(r.get("title"), terms)]
                for raw in matched:
                    candidates.append((raw, source_name))
                rec.update(status="ok" if matched else "empty",
                           postings=len(matched), scanned=len(postings))
        log["sources"].append(rec)

    # 2. Inbox ingest (raw finds from Claude in Chrome)
    inbox = DATA / "inbox"
    if inbox.exists():
        for fp in sorted(inbox.glob("*.json")):
            try:
                payload = load_json(fp, [])
                items = payload if isinstance(payload, list) else payload.get("roles", payload.get("items", []))
                for raw in items:
                    src = raw.get("source", "linkedin")
                    # Enrich ATS-hosted postings from the canonical board API
                    url = raw.get("url", "")
                    if any(h in host_of(url) for h in ENRICHABLE_HOSTS):
                        enriched = enrich_from_ats(url)
                        if enriched:
                            enriched["company"] = raw.get("company") or enriched.get("company")
                            raw = {**raw, **{k: v for k, v in enriched.items() if v}}
                    candidates.append((raw, src))
                log["sources"].append({"inbox": fp.name, "count": len(items), "status": "ok"})
            except (ValueError, OSError) as e:
                log["sources"].append({"inbox": fp.name, "status": "error", "error": str(e)})
    return candidates, live_boards


# -------------------------------------------------------------- source health
FAILURE_STREAK_THRESHOLD = 3   # consecutive failed sweeps before suggesting slug re-resolution


def _is_error_status(status):
    # New entries use status == "error"; pre-2026-08 entries used "error: <detail>".
    return str(status or "").startswith("error")


def _source_key(s):
    """Streak/display key for a fetch record: watchlist company or aggregator feed."""
    return s.get("watchlist") or s.get("aggregator")


def _source_detail(s):
    return f"({s['ats']}/{s['slug']})" if "watchlist" in s else "(feed)"


def _failure_streaks(prev_runs):
    """Per-source count of consecutive failed fetches (watchlist companies and
    aggregator feeds), walking back from the most recent pipeline run. Only
    pipeline-written run entries (those carrying fetch records in `sources`)
    participate; skill-written entries are skipped."""
    streaks, settled = {}, set()
    for run_entry in reversed(prev_runs or []):
        recs = [s for s in run_entry.get("sources", []) if _source_key(s)]
        if not recs:
            continue
        for s in recs:
            key = _source_key(s)
            if key in settled:
                continue
            if _is_error_status(s.get("status")):
                streaks[key] = streaks.get(key, 0) + 1
            else:
                settled.add(key)
    return streaks


def report_source_health(log, prev_runs=None):
    """Summarize fetch outcomes (watchlist boards + aggregator feeds), annotate
    failures with their consecutive-failure streak (this run included), and print
    FAILED/EMPTY lines so a dead slug or feed is visible the same day instead of
    masquerading as an empty board. prev_runs: the already-loaded search-log runs,
    so run() doesn't load the file twice (RC1-839)."""
    sweep = [s for s in log["sources"] if _source_key(s)]
    if not sweep:
        return
    failed = [s for s in sweep if _is_error_status(s.get("status"))]
    empty = [s for s in sweep if s.get("status") == "empty"]
    skipped = [s for s in sweep if s.get("status") == "skipped"]
    ok_n = len(sweep) - len(failed) - len(empty) - len(skipped)
    log["sourceHealth"] = {"ok": ok_n, "empty": len(empty), "failed": len(failed),
                          "skipped": len(skipped)}
    skip_note = f", {len(skipped)} skipped" if skipped else ""
    print(f"Source health: {ok_n} ok, {len(empty)} empty, {len(failed)} failed"
          f"{skip_note} (of {len(sweep)} sources).")
    if failed:
        if prev_runs is None:
            prev_runs = load_json(DATA / "search-log.json", {}).get("runs", [])
        prior = _failure_streaks(prev_runs)
        for s in failed:
            s["failStreak"] = prior.get(_source_key(s), 0) + 1
            hint = "check slug" if "watchlist" in s else "check the feed endpoint"
            line = (f"  FETCH FAILED  {_source_key(s)} {_source_detail(s)}: "
                    f"{s.get('error', '?')} — {hint}")
            if s["failStreak"] >= FAILURE_STREAK_THRESHOLD:
                fix = ("re-run slug resolution via --resolve-ats or update search.json"
                       if "watchlist" in s else "the feed may have moved; update search.json")
                line += f" ({s['failStreak']} runs in a row; {fix})"
            print(line)
    for s in empty:
        if "scanned" in s:
            print(f"  EMPTY         {_source_key(s)} {_source_detail(s)}: "
                  f"0 title matches of {s['scanned']} scanned (quiet day — may be legit)")
        else:
            print(f"  EMPTY         {_source_key(s)} {_source_detail(s)}: "
                  f"0 postings (board empty — may be legit)")
    for s in skipped:
        print(f"  SKIPPED       {_source_key(s)}: {s.get('error', 'credentials not set')}")


SEARCH_LOG_KEEP_RUNS = 90


def append_run_log(sl, log):
    """Append this run to the already-loaded search log and write it, keeping only
    the newest SEARCH_LOG_KEEP_RUNS runs in the file the pipeline rewrites every
    run. Older runs spill, append-only, to data/logs/search-log-archive.jsonl so
    no history is lost (RC1-839)."""
    runs = sl.setdefault("runs", [])
    runs.append(log)
    overflow = len(runs) - SEARCH_LOG_KEEP_RUNS
    if overflow > 0:
        arch = DATA / "logs" / "search-log-archive.jsonl"
        arch.parent.mkdir(parents=True, exist_ok=True)
        with open(arch, "a") as f:
            for old in runs[:overflow]:
                f.write(json.dumps(old, ensure_ascii=False) + "\n")
        del runs[:overflow]
    with open(DATA / "search-log.json", "w") as f:
        json.dump(sl, f, indent=2, ensure_ascii=False)


# -------------------------------------------------------------- manual checks
# RC1-279: watchlist companies on boards we can't fetch (Workday etc. — no public
# API, and the search-execution rules forbid browsing Workday) would otherwise
# fall off the radar. Any watchlist entry without a working fetcher+slug becomes
# a cadence-based "manually check this board" reminder instead: surfaced in the
# run output/briefing when due, then stamped in a small local state file.
CADENCE_DAYS = {"weekly": 7, "biweekly": 14, "monthly": 30}
MANUAL_CHECK_STATE = "manual-check-state.json"


def manual_check_reminders(search, log, dry_run=False):
    entries = [w for w in search.get("watchlist", [])
               if not (ATS_FETCHERS.get(w.get("ats")) and w.get("slug"))]
    if not entries:
        return []
    state_path = DATA / MANUAL_CHECK_STATE
    state = load_json(state_path, {})
    today = datetime.date.fromisoformat(TODAY)
    due = []
    for w in entries:
        company = w.get("company") or "?"
        cadence = (w.get("cadence") or "weekly").lower()
        days = CADENCE_DAYS.get(cadence, 7)
        last = (state.get(company) or {}).get("lastReminded")
        try:
            overdue = last is None or (today - datetime.date.fromisoformat(last)).days >= days
        except ValueError:
            overdue = True
        if overdue:
            due.append({"company": company, "ats": w.get("ats") or "unknown",
                        "boardUrl": w.get("boardUrl") or w.get("url") or "",
                        "cadence": cadence, "lastReminded": last})
    if not due:
        return []
    log["manualChecks"] = due
    print(f"Manual-check reminders: {len(due)} unfetchable board(s) due — check by "
          f"hand or via WebSearch snippets, never a logged-in browse:")
    for d in due:
        print(f"  CHECK  {d['company']} ({d['ats']}, {d['cadence']}, "
              f"last reminded {d['lastReminded'] or 'never'}): "
              f"{d['boardUrl'] or 'no boardUrl set'}")
    if not dry_run:
        for d in due:
            state[d["company"]] = {"lastReminded": TODAY}
        try:
            with open(state_path, "w") as f:
                json.dump(state, f, indent=2, ensure_ascii=False)
        except OSError as e:                  # reminders are best-effort, never fatal
            print(f"  manual-check warning: could not write state: {e}")
    return due


# --------------------------------------------------------------- title rescue
# RC1-277: fresh postings rejected ONLY on title go to data/queue/title-rescue.json
# for a conservative, batched LLM review (titles only) via scripts/title_rescue.py.
# The queue is replaced each run (yesterday's unreviewed rejects are re-collected
# tomorrow if still live) and capped to keep the batch cheap.
RESCUE_QUEUE = "title-rescue.json"
RESCUE_MAX_PENDING = 400
RESCUE_MAX_DESC = 2000     # enough for the later cascade checks; --reenrich refills


def write_rescue_queue(pending):
    qdir = DATA / "queue"
    try:
        qdir.mkdir(parents=True, exist_ok=True)
        with open(qdir / RESCUE_QUEUE, "w") as f:
            json.dump({"date": TODAY, "roles": pending}, f, indent=2, ensure_ascii=False)
    except OSError as e:                       # rescue is best-effort, never fatal
        print(f"  title-rescue warning: could not write queue: {e}")
        return
    titles = len({(r.get("title") or "").strip().lower() for r in pending})
    print(f"Title-rescue queue: {len(pending)} title-rejected posting(s) "
          f"({titles} distinct titles) -> data/queue/{RESCUE_QUEUE} "
          f"(review via scripts/title_rescue.py --list-pending).")


# --------------------------------------------------------------- rejects log
REJECTS_PREFIX = "rejects-"
REJECTS_KEEP_DAYS = 14


def reject_record(role, reason, started_at):
    """One rejected posting, flattened for the JSONL log. `reason` is the full
    filter string ("salaryTooLow: max 165000 < target 190000"); it splits into
    the bucket the skip breakdown counts and the detail that breakdown drops."""
    key, _, detail = (reason or "").partition(":")
    return {
        "run": started_at,
        "id": role.get("id"),
        "company": role.get("company"),
        "title": role.get("title"),
        "url": role.get("url"),
        "source": role.get("source"),
        "postedDate": role.get("postedDate"),
        "reason": key.strip(),
        "detail": detail.strip() or None,
        # Popped (never written to the JSONL line) by write_rejects_log, which
        # uses it to skip postings already logged unchanged (RC1-840).
        "contentHash": role_content_hash(role),
    }


def write_rejects_log(rejects, keep_days=REJECTS_KEEP_DAYS):
    """Append rejected postings to data/logs/rejects-YYYY-MM-DD.jsonl, once each.

    Counters in search-log.json say how many postings each rule rejected; they
    can't say which ones, so "why didn't role X show up?" had no answer outside
    the title-rescue queue's slice. Append (not "w") so a
    second run the same day adds to the day's file instead of replacing it — the
    history the title-rescue queue deliberately doesn't keep.

    A posting that re-arrives unchanged (same url, contentHash and reason bucket)
    is NOT re-logged while its first line is still inside the keep_days window —
    the same board is re-fetched every run, and re-logging the same rejections
    was most of the log's growth (RC1-840). The seen-rejects.json index tracks
    what's on disk; once the old line's file ages out (or the posting changes,
    or the rule that fired changes) the posting logs again, so every current
    rejection stays explainable from the kept files. Best-effort: a log that
    can't be written must never fail the run that produced it."""
    if not rejects:
        return
    logs = DATA / "logs"
    path = logs / f"{REJECTS_PREFIX}{TODAY}.jsonl"
    index_path = logs / "seen-rejects.json"
    try:
        logs.mkdir(parents=True, exist_ok=True)
        try:
            index = load_json(index_path, {})
        except ValueError:          # corrupt index: rebuild rather than fail the run
            index = {}
        today = datetime.date.fromisoformat(TODAY)
        relog_before = (today - datetime.timedelta(days=keep_days - 1)).isoformat()
        drop_before = (today - datetime.timedelta(days=keep_days)).isoformat()
        fresh, skipped = [], 0
        for r in rejects:
            chash = r.pop("contentHash", None)
            url = r.get("url")
            if not url or chash is None:
                fresh.append(r)
                continue
            seen = index.get(url)
            if (seen and seen.get("hash") == chash and seen.get("reason") == r.get("reason")
                    and seen.get("lastLogged", "") >= relog_before):
                seen["lastSeen"] = TODAY
                skipped += 1
                continue
            index[url] = {"hash": chash, "reason": r.get("reason"),
                          "firstSeen": (seen or {}).get("firstSeen") or TODAY,
                          "lastLogged": TODAY, "lastSeen": TODAY}
            fresh.append(r)
        if fresh:
            with open(path, "a") as f:
                for r in fresh:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
        # postings not seen for keep_days are off the boards; let them re-log if back
        index = {u: v for u, v in index.items() if v.get("lastSeen", "") >= drop_before}
        with open(index_path, "w") as f:
            json.dump(index, f, ensure_ascii=False)
    except OSError as e:
        print(f"  rejects-log warning: could not write {path.name}: {e}")
        return
    # prune: keep only the newest `keep_days` daily files (names sort by date)
    for old in sorted(logs.glob(f"{REJECTS_PREFIX}*.jsonl"))[:-keep_days]:
        try:
            old.unlink()
        except OSError:
            pass
    print(f"Rejects log: {len(fresh)} rejected posting(s) -> data/logs/{path.name}"
          + (f"; {skipped} unchanged (already logged)" if skipped else ""))


# ------------------------------------------------- post-enrichment re-checking
def decided_ids(state):
    """Every role id the user has acted on, so no pass can evict one.

    A decision lives in state["jobs"][id] or, for some applied roles, as a
    top-level id key carrying a status. Either one is the user's."""
    ids = set(state.get("jobs", {}).keys())
    ids |= {k for k, v in state.items()
            if k not in ("schemaVersion", "jobs") and isinstance(v, dict) and "status" in v}
    return ids


def description_recheck(role, profile, decided):
    """Re-apply the description cascade to a role whose JD was just upgraded.

    run()'s cascade can only judge a posting on the text its discovering source
    carried. A LinkedIn find arrives title-only, so description_ok() has nothing
    to fire on and a quota-carrying role lands on the board: Grafana Labs
    "Solutions Engineer | East Coast | Remote" (explicit OTE) was rejected from
    the Greenhouse sweep and accepted from its own thin LinkedIn copy in the same
    run (2026-10-31). The check has to run again at the one moment the canonical
    text arrives -- --reenrich and web_enrich --apply -- or a descriptionSkip is
    simply a function of which source happened to find the req first (RC1-586).

    Returns the rejection reason, or None to keep. A role the user has decided on
    or saved is never evicted, the same rule refilter() honors."""
    if role.get("id") in decided or role.get("userSaved"):
        return None
    ok, reason = description_ok(role, profile)
    return None if ok else reason


# A closed role the user never acted on keeps its full JD on the board file
# forever; after this many days it moves to archive.json (RC1-842). Decided
# roles are never archived here, and the archive keeps the cached assessment.
ARCHIVE_CLOSED_AFTER_DAYS = 60


def archive_evicted(jobs, evicted, started):
    """Move roles off the board into archive.json and the day's rejects log.

    `evicted` is a list of (role, reason). Mirrors refilter()'s archive contract:
    the full record is kept -- including any cached skillMatch, since an
    assessment is never deleted -- and every eviction is explainable from the
    rejects log. Mutates jobs["roles"]; the caller still owns writing jobs.json."""
    if not evicted:
        return
    ids = {r.get("id") for r, _ in evicted}
    for role, reason in evicted:
        role["archivedReason"] = reason
        role["archivedDate"] = TODAY
    jobs["roles"] = [r for r in jobs.get("roles", []) if r.get("id") not in ids]
    archive = load_json(DATA / "archive.json", {"schemaVersion": 1, "roles": [], "meta": {}})
    archive["roles"] = archive.get("roles", []) + [r for r, _ in evicted]
    archive.setdefault("meta", {})
    archive["meta"].update(lastArchive=started, count=len(archive["roles"]))
    with open(DATA / "archive.json", "w") as f:
        json.dump(archive, f, ensure_ascii=False, separators=(",", ":"))
    write_rejects_log([reject_record(r, reason, started) for r, reason in evicted])


# ------------------------------------------------------------- date integrity
def found_date_warnings(new_roles, all_roles, ignored_found_dates=(), today=None):
    """RC1-311: tripwires for a `foundDate` that didn't come off the system clock.

    normalize() stamps every role with TODAY, so nothing that goes through this
    pipeline can be mis-dated. The failure this guards is a role that reached
    jobs.json by another path — hand-written by the assistant from a stale
    session date header — which silently misattributes it to the wrong day in the
    board's date grouping and in the dated text export. Three signals, all cheap:

      - a newly added role not stamped today (a normalize() regression);
      - any stored role dated ahead of the clock, or carrying an unparseable
        date (a bad hand-edit, visible on the next run whenever it happened);
      - an inbox payload that tried to supply its own foundDate (ignored on the
        way in, but worth naming so the source of the drift gets fixed).

    Returns a list of human-readable warning lines; reporting is the caller's job.
    """
    today = today or TODAY
    out = []
    for r in new_roles:
        fd = r.get("foundDate")
        if fd != today:
            out.append(f"new role stamped foundDate={fd!r}, clock says {today}: "
                       f"{r.get('company')} — {r.get('title')}")
    for r in all_roles:
        fd = r.get("foundDate")
        if not fd:
            continue
        try:
            parsed = datetime.date.fromisoformat(fd)
        except (TypeError, ValueError):
            out.append(f"unparseable foundDate={fd!r}: "
                       f"{r.get('company')} — {r.get('title')}")
            continue
        if parsed.isoformat() > today:
            out.append(f"foundDate {fd} is ahead of the system clock ({today}): "
                       f"{r.get('company')} — {r.get('title')}")
    for company, title, fd in ignored_found_dates:
        out.append(f"ignored inbox-supplied foundDate={fd!r} (stamped {today}): "
                   f"{company} — {title}")
    return out


DATE_WARNINGS_SHOWN = 10   # a back-dated inbox drop warns once per posting; stdout stays readable


def report_found_dates(new_roles, all_roles, ignored_found_dates=()):
    warnings = found_date_warnings(new_roles, all_roles, ignored_found_dates)
    if not warnings:
        return warnings
    print(f"Date check: {len(warnings)} foundDate warning(s) — "
          f"the board's date grouping keys off this field.")
    for w in warnings[:DATE_WARNINGS_SHOWN]:
        print(f"  foundDate  {w}")
    if len(warnings) > DATE_WARNINGS_SHOWN:
        print(f"  foundDate  ... and {len(warnings) - DATE_WARNINGS_SHOWN} more "
              f"(full list in search-log.json under foundDateWarnings)")
    return warnings


# ------------------------------------------------------------- closed listings
def mark_closed_listings(roles, live_boards, log=None):
    """RC1-273: a role previously open at a SUCCESSFULLY fetched watchlist company
    that is absent from today's live board gets `closed: true` + `closedDate`.

    Guards:
      - only companies present in live_boards are diffed (fetch succeeded; a
        network failure never mass-closes a company's roles);
      - only roles with a resolved ATS url are diffable (LinkedIn/source-only
        roles can't be checked against a board);
      - a role counts as alive if EITHER its url or its company+title slug is on
        the live board, so a provider-side url-format change can't mass-close;
      - a closed role that reappears on the live board is reopened (reposts are
        excluded from re-adding by dedup, so this is the only resurface path).
    """
    closed = reopened = 0
    for r in roles:
        board = live_boards.get(r.get("company") or "")
        if board is None or not r.get("atsUrl"):
            continue
        url_key = (r.get("atsUrl") or "").rstrip("/")
        alive = (url_key in board["urls"]
                 or slugify(r.get("company") or "", r.get("title") or "") in board["ids"])
        if not alive and not r.get("closed"):
            r["closed"] = True
            r["closedDate"] = TODAY
            closed += 1
        elif alive and r.get("closed"):
            r.pop("closed", None)
            r.pop("closedDate", None)
            reopened += 1
    if log is not None:
        log["closedListings"] = {"companiesDiffed": len(live_boards),
                                 "closed": closed, "reopened": reopened}
    print(f"Closed-listing check: {closed} marked closed, {reopened} reopened "
          f"across {len(live_boards)} successfully-fetched companies.")
    return closed, reopened


# ------------------------------------------------------------ change detection
def role_content_hash(r):
    """RC1-278: stable fingerprint of the fields that make a posting's content."""
    blob = "|".join([r.get("title") or "", r.get("location") or "",
                     r.get("fullDescription") or r.get("description") or ""])
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def apply_content_change(ex, inc):
    """Classify a re-seen posting against its stored role; update in place if changed.
    Returns (changed, desc_changed).

    A list-only sweep row (empty incoming description — SmartRecruiters/Gem) never
    counts as a description change; a drastically shorter incoming JD (< half the
    stored one) is treated as a partial fetch rather than a rewrite, so a rich
    enriched description can't be wiped by a thinner copy of itself; and whitespace
    is normalized before comparing, since different fetch paths (sweep vs enrich vs
    browser) strip HTML with different spacing around the same text."""
    old_desc = ex.get("fullDescription") or ex.get("description") or ""
    new_desc = inc.get("fullDescription") or ""
    old_norm, new_norm = " ".join(old_desc.split()), " ".join(new_desc.split())
    desc_changed = (bool(new_norm) and new_norm != old_norm
                    and len(new_norm) * 2 >= len(old_norm))

    def _norm(v):     # whitespace-insensitive compare (ATS titles carry stray spaces)
        return " ".join(v.split()) if isinstance(v, str) else v
    meta_changed = any(inc.get(k) and _norm(inc.get(k)) != _norm(ex.get(k))
                       for k in ("title", "location", "salaryMin", "salaryMax"))
    if not desc_changed and not meta_changed:
        return False, False
    for k in ("title", "location", "salaryMin", "salaryMax"):
        if inc.get(k):
            ex[k] = inc[k].strip() if isinstance(inc[k], str) else inc[k]
    if inc.get("location") and inc.get("remoteStatus"):
        # The stored remoteStatus was DERIVED from the location just replaced, so
        # keeping it strands a contradiction on the role. SingleStore's req ended
        # up with location "United States (Remote)" and a remoteStatus of
        # "onsite" derived from a bare "United States" two months earlier, and
        # read as onsite everywhere (RC1-588 made the filter resilient to it;
        # this is the cause). The incoming row's status came off the location we
        # are adopting, so it is the one that matches.
        ex["remoteStatus"] = inc["remoteStatus"]
    if desc_changed:
        ex["fullDescription"] = new_desc
    ex["changedDate"] = TODAY
    ex["contentHash"] = role_content_hash(ex)
    return True, desc_changed


def same_posting_location(a, b):
    """RC1-296: do two location strings plausibly describe the same posting site?

    Only used to guard the company+title dedup below. Sources word the same place
    differently ("New York, NY" vs "New York"), so compare token sets by subset
    rather than by equality, and treat an unknown location on either side as
    compatible -- a missing location is no evidence of a different posting.
    """
    def toks(v):
        return set(re.sub(r"[^a-z0-9]+", " ", (v or "").lower()).split())
    ta, tb = toks(a), toks(b)
    if not ta or not tb:
        return True
    return ta <= tb or tb <= ta


def merge_discovery(ex, inc, source):
    """RC1-296: fold a posting re-discovered from another source into the stored role.

    Keeps the richer identity rather than the newer one: an ATS apply link beats a
    listing url (and a stored ATS url is never downgraded to one), the listing url is
    kept as the source url, and the source is recorded so the board shows the posting
    was seen in both places. Content (JD/title/salary) is left to apply_content_change.
    Returns True if anything was filled in.
    """
    changed = False
    if inc.get("atsUrl") and not ex.get("atsUrl"):
        ex["atsUrl"] = inc["atsUrl"]
        ex["url"] = inc["atsUrl"]
        changed = True
    if inc.get("sourceUrl") and not ex.get("sourceUrl"):
        ex["sourceUrl"] = inc["sourceUrl"]
        changed = True
    if inc.get("postedDate") and not ex.get("postedDate"):
        ex["postedDate"] = inc["postedDate"]
        changed = True
    seen = ex.get("appearedInSources")
    if not seen:
        seen = ex["appearedInSources"] = [ex["source"]] if ex.get("source") else []
    if source and source not in seen:
        seen.append(source)
        changed = True
    return changed


def _board_postings(ats, slug, fetcher, board_cache=None):
    """All postings for one board, through the shared per-run cache when given.
    A failed fetch caches [] so a flaky board is fetched once per run, not once
    per role (RC1-835)."""
    if board_cache is None:
        return fetcher(slug)
    key = (ats, slug)
    if key not in board_cache:
        try:
            board_cache[key] = fetcher(slug)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError):
            board_cache[key] = []
    return board_cache[key]


def enrich_from_ats(url, board_cache=None):
    """Given an ATS posting URL, fetch the canonical record from the board API.
    board_cache, a dict shared across calls, keeps a whole-board fetch from
    repeating for every role on the same board (RC1-835)."""
    h = host_of(url)
    try:
        if "greenhouse.io" in h:
            m = re.search(r"greenhouse\.io/([^/]+)/jobs/(\d+)", url) or re.search(r"/([^/.]+)/jobs/(\d+)", url)
            if not m:
                return None
            slug, jid = m.group(1), m.group(2)
            for r in _board_postings("greenhouse", slug, fetch_greenhouse, board_cache):
                if jid in (r.get("url") or ""):
                    return r
        elif "lever.co" in h:
            m = re.search(r"lever\.co/([^/]+)/([0-9a-f-]+)", url)
            if not m:
                return None
            slug, jid = m.group(1), m.group(2)
            for r in _board_postings("lever", slug, fetch_lever, board_cache):
                if jid in (r.get("url") or ""):
                    return r
        elif "ashbyhq.com" in h:
            m = re.search(r"ashbyhq\.com/([^/]+)/", url)
            if not m:
                return None
            for r in _board_postings("ashby", m.group(1), fetch_ashby, board_cache):
                if url.rstrip("/").split("/")[-1] in (r.get("url") or ""):
                    return r
        elif "workable.com" in h:
            # apply.workable.com/{slug}/j/{CODE}  or  {slug}.workable.com/j/{CODE}
            m = re.search(r"workable\.com/([^/]+)/j/([^/?#]+)", url)
            if m:
                slug, code = m.group(1), m.group(2)
            else:
                m = re.search(r"https?://([^.]+)\.workable\.com/j/([^/?#]+)", url)
                if not m:
                    return None
                slug, code = m.group(1), m.group(2)
            for r in _board_postings("workable", slug, fetch_workable, board_cache):
                if code in (r.get("url") or ""):
                    return r
        elif "smartrecruiters.com" in h:
            # jobs.smartrecruiters.com/{slug}/{numericId}[-slug-text]
            m = re.search(r"smartrecruiters\.com/([^/]+)/(\d+)", url)
            if not m:
                return None
            return _smartrecruiters_detail(m.group(1), m.group(2))
        elif "jobs.gem.com" in h:
            # jobs.gem.com/{slug}/{extId}
            m = re.search(r"jobs\.gem\.com/([^/?#]+)/([^/?#]+)", url)
            if not m:
                return None
            return _gem_detail(m.group(1), m.group(2))
        elif "recruitee.com" in h:
            # {slug}.recruitee.com/o/{offer-slug}
            m = re.search(r"https?://([^.]+)\.recruitee\.com/o/([^/?#]+)", url)
            if not m:
                return None
            slug, offer = m.group(1), m.group(2)
            for r in _board_postings("recruitee", slug, fetch_recruitee, board_cache):
                if (r.get("url") or "").rstrip("/").endswith("/" + offer):
                    return r
        elif "bamboohr.com" in h:
            # {slug}.bamboohr.com/careers/{id}
            m = re.search(r"https?://([^.]+)\.bamboohr\.com/careers/(\d+)", url)
            if not m:
                return None
            return _bamboohr_detail(m.group(1), m.group(2))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError):
        return None
    return None


# ATSes the watchlist sweep fetches with FULL JDs inline (Greenhouse content=true,
# Lever/Ashby/Workable description fields). A board just swept on one of these has
# nothing left for reenrich to fetch. SmartRecruiters stays out: its sweep is
# list-only and reenrich is what fills the JD. Fetchers are late-bound (lambda)
# so tests that monkeypatch pipeline.fetch_* still intercept.
_FULL_JD_FETCH = {
    "greenhouse": lambda slug: fetch_greenhouse(slug),
    "lever": lambda slug: fetch_lever(slug),
    "ashby": lambda slug: fetch_ashby(slug),
    "workable": lambda slug: fetch_workable(slug),
}
FULL_JD_SWEEP_ATS = tuple(_FULL_JD_FETCH)


def reenrich(dry_run=False, min_gain=200, swept=None):
    """Re-fetch full job descriptions for existing roles that have a supported ATS
    URL, replacing thin/snippet descriptions with the canonical ATS text. Recomputes
    the deterministic score and, when a description materially changes, flags any
    cached `skillMatch` as stale so the next run re-assesses it on the fuller text.

    The canonical text is also the first text a descriptionSkip can honestly be
    judged on -- a LinkedIn find arrives title-only -- so the description cascade
    re-runs on every upgrade and a role that now trips a skip is archived
    (RC1-586). Roles the user has decided on or saved are never evicted.

    Only touches roles with an enrichable ATS url (see ENRICHABLE_HOSTS). For
    SmartRecruiters this is the step that fills the full JD the watchlist sweep
    intentionally skips. LinkedIn/source-only roles can't be enriched this way and
    are left untouched. Network-bound: run on a machine with access to the ATS APIs
    (not the sandbox).

    swept: (ats, slug) boards the sweep just fetched successfully (RC1-836). A
    role on one of those boards was refreshed by apply_content_change moments
    ago (or closed by the diff), so its full-JD board is not fetched again;
    SmartRecruiters/Gem/BambooHR roles are never skipped this way, because their
    sweep rows are list-only."""
    profile = load_json(DATA / "profile.json", {})
    jobs = load_json(DATA / "jobs.json", {"schemaVersion": 2, "roles": [], "meta": {}})
    roles = jobs.get("roles", [])
    decided = decided_ids(load_json(DATA / "state.json", {"jobs": {}}))
    started = datetime.datetime.now().isoformat(timespec="seconds")
    evicted = []

    updated = recleared = no_ats = not_found = unchanged = skipped_closed = 0
    freshly_swept = 0
    board_cache = {}                    # (ats, slug) -> postings, shared per run (RC1-835)

    to_enrich = []
    for role in roles:
        if role.get("closed"):          # listing gone from the board; don't refetch
            skipped_closed += 1
            continue
        ats_url = role.get("atsUrl") or ""
        if not any(h in host_of(ats_url) for h in ENRICHABLE_HOSTS):
            no_ats += 1
            continue
        if swept:
            parsed = _parse_ats_url(ats_url)
            if (parsed and parsed[0] in FULL_JD_SWEEP_ATS
                    and (parsed[0], parsed[1].lower()) in swept):
                freshly_swept += 1
                continue
        to_enrich.append(role)

    # Prefetch on worker threads (RC1-837): the distinct full-JD boards fill
    # board_cache, and the per-posting detail ATSes (SmartRecruiters/Gem/
    # BambooHR, plus urls _parse_ats_url can't read) prefetch per role. The
    # serial loop below then runs the same logic it always did, with its
    # fetches already answered; anything the prefetch missed just fetches
    # serially, as before.
    def _prefetch_board(key):
        try:
            return key, _FULL_JD_FETCH[key[0]](key[1])
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError):
            return key, []

    boards = sorted({p for p in (_parse_ats_url(r.get("atsUrl") or "") for r in to_enrich)
                     if p and p[0] in FULL_JD_SWEEP_ATS})
    board_cache.update(parallel_fetch(boards, _prefetch_board))

    def _prefetch_detail(role):
        try:
            return role.get("id"), enrich_from_ats(role.get("atsUrl") or "",
                                                   board_cache=board_cache)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError):
            return role.get("id"), None

    detail_roles = [r for r in to_enrich
                    if (_parse_ats_url(r.get("atsUrl") or "") or ("",))[0]
                    not in FULL_JD_SWEEP_ATS]
    prefetched = dict(parallel_fetch(detail_roles, _prefetch_detail))

    for role in to_enrich:
        ats_url = role.get("atsUrl") or ""
        try:
            rid = role.get("id")
            enriched = (prefetched[rid] if rid in prefetched
                        else enrich_from_ats(ats_url, board_cache=board_cache))
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError):
            enriched = None
        if not enriched:
            not_found += 1
            continue

        old_desc = role.get("fullDescription") or role.get("description") or ""
        new_desc = enriched.get("description") or ""
        # Treat it as an upgrade if we have new text AND either the role had no
        # description yet (e.g. list-only SmartRecruiters roles -- fill any real JD)
        # or the ATS text is meaningfully longer than what we had (avoid churn).
        is_upgrade = bool(new_desc) and (
            not old_desc.strip() or len(new_desc) >= len(old_desc) + min_gain)
        if not is_upgrade:
            # still backfill missing salary/location/date even if desc didn't grow
            changed = False
            for k_role, k_raw in (("salaryMin", "salaryMin"), ("salaryMax", "salaryMax"),
                                  ("postedDate", "postedDate")):
                if not role.get(k_role) and enriched.get(k_raw):
                    role[k_role] = enriched[k_raw]; changed = True
            if not role.get("location") and enriched.get("location"):
                role["location"] = enriched["location"]; changed = True
            unchanged += 1
            continue

        role["fullDescription"] = new_desc
        for k in ("salaryMin", "salaryMax"):
            if enriched.get(k) and not role.get(k):
                role[k] = enriched[k]
        if enriched.get("location"):
            role["location"] = enriched["location"]
        if enriched.get("postedDate") and not role.get("postedDate"):
            role["postedDate"] = enriched["postedDate"]

        pct, is_priority = score(role, profile)
        role["matchPercent"] = pct
        role["isPriorityDomain"] = is_priority
        role["rationale"] = make_rationale(role)
        if flag_stale_assessment(role):
            recleared += 1
        updated += 1
        # The canonical JD is the first text a descriptionSkip can honestly be
        # judged on (RC1-586).
        reason = description_recheck(role, profile, decided)
        if reason:
            evicted.append((role, reason))

    print(f"Re-enrich: {updated} updated, {unchanged} already-full, "
          f"{not_found} not found on ATS, {no_ats} have no ATS url, "
          f"{skipped_closed} closed (skipped); {len(board_cache)} board fetch(es)."
          + (f" {freshly_swept} role(s) skipped: their boards were swept this run."
             if freshly_swept else ""))
    if recleared:
        print(f"  Flagged {recleared} role(s) for re-assessment on the fuller JD.")
    for role, reason in evicted:
        print(f"  archived on full JD: {role.get('company')} — {role.get('title')} ({reason})")
    if dry_run:
        print("(dry run: nothing written)")
        return 0
    archive_evicted(jobs, evicted, started)
    if updated or unchanged:
        roles = jobs.get("roles", [])
        jobs.setdefault("meta", {})["totalRoles"] = len(roles)
        write_jobs(jobs)
        print(f"Wrote data/jobs.json ({len(roles)} roles).")
    return 0


# --------------------------------------------------------------- ATS resolution
# Map a company -> its ATS apply listing for roles that arrived source-only (LinkedIn
# / hiring.cafe) and so have no atsUrl. Network-bound: run where the ATS APIs are
# reachable (the user's Mac), not the sandbox.
ATS_GUESS_ORDER = ("greenhouse", "lever", "ashby", "workable", "smartrecruiters", "gem",
                   "recruitee", "bamboohr")
TITLE_MATCH_THRESHOLD = 0.82          # min similarity to confidently attach an apply link
# Expanded symmetrically on both titles before comparison, so abbreviated board titles
# ("TPM, ... Ops") match canonical ATS titles ("Technical Program Manager, ... Operations").
TITLE_ABBREV = {
    "tpm": "technical program manager", "sr": "senior", "ops": "operations",
    "mgr": "manager", "&": "and",
}


def _parse_ats_url(url):
    """(ats, slug) from an existing ATS posting url, or None."""
    h = host_of(url)
    if "greenhouse.io" in h:
        m = re.search(r"greenhouse\.io/(?:[^/]*/)?([^/?]+)/jobs", url) or re.search(r"greenhouse\.io/([^/?]+)", url)
        return ("greenhouse", m.group(1)) if m else None
    if "lever.co" in h:
        m = re.search(r"lever\.co/([^/?]+)", url)
        return ("lever", m.group(1)) if m else None
    if "ashbyhq.com" in h:
        m = re.search(r"ashbyhq\.com/([^/?]+)", url)
        return ("ashby", m.group(1)) if m else None
    if "workable.com" in h:
        m = re.search(r"workable\.com/([^/?]+)", url) or re.search(r"https?://([^.]+)\.workable\.com", url)
        return ("workable", m.group(1)) if m else None
    if "smartrecruiters.com" in h:
        m = re.search(r"smartrecruiters\.com/([^/?]+)", url)
        return ("smartrecruiters", m.group(1)) if m else None
    return None


def slug_candidates(company):
    """Plausible ATS slugs for a company name, most-likely first."""
    c = (company or "").lower()
    base = re.sub(r"[^a-z0-9]+", "", c)                 # "grafanalabs", "cohere"
    hyph = re.sub(r"[^a-z0-9]+", "-", c).strip("-")     # "grafana-labs"
    first = re.sub(r"[^a-z0-9]", "", c.split()[0]) if c.split() else base
    out = []
    for s in (base, hyph, first):
        if s and s not in out:
            out.append(s)
    return out


def _norm_title(t):
    words = re.sub(r"[^a-z0-9& ]", " ", (t or "").lower()).split()
    return " ".join(TITLE_ABBREV.get(w, w) for w in words)


def title_match_score(a, b):
    return difflib.SequenceMatcher(None, _norm_title(a), _norm_title(b)).ratio()


def best_title_match(title, postings):
    """Return (posting, score) of the best title match, or (None, score) if none clears
    the confidence threshold. Conservative by design: a wrong apply link is worse than none."""
    best, best_score = None, 0.0
    for p in postings:
        s = title_match_score(title, p.get("title", ""))
        if s > best_score:
            best, best_score = p, s
    if best is not None and best_score >= TITLE_MATCH_THRESHOLD:
        return best, best_score
    return None, best_score


def _has_ats_url(role):
    return any(h in (role.get("atsUrl") or "") for h in ENRICHABLE_HOSTS)


def resolve_ats(dry_run=False, allow_guess=True, limit=None, min_gain=200):
    """Attach an ATS apply link (atsUrl) to source-only roles by matching them to the
    company's ATS board. Confident-title-match only. Optionally backfills salary/location
    and swaps a thin scraped JD for the canonical ATS one. Idempotent: resolved roles are
    skipped, and companies/roles that can't be resolved are flagged `atsResolveStatus`."""
    profile = load_json(DATA / "profile.json", {})
    search = load_json(DATA / "search.json", {})
    jobs = load_json(DATA / "jobs.json", {"schemaVersion": 2, "roles": [], "meta": {}})
    roles = jobs.get("roles", [])

    # Known company -> (ats, slug): from the watchlist and from roles that already resolve.
    known = {}
    for w in search.get("watchlist", []):
        if w.get("company") and w.get("ats") and w.get("slug"):
            known[w["company"].strip().lower()] = (w["ats"], w["slug"])
    for r in roles:
        if _has_ats_url(r):
            m = _parse_ats_url(r.get("atsUrl") or "")
            if m:
                known.setdefault((r.get("company") or "").strip().lower(), m)

    pending = [r for r in roles
               if not _has_ats_url(r) and r.get("atsResolveStatus") != "unresolved"
               and not r.get("closed")]
    by_company = {}
    for r in pending:
        by_company.setdefault((r.get("company") or "").strip(), []).append(r)

    board_cache, resolved, unresolved, reassessed, companies = {}, 0, 0, 0, 0
    for company, comp_roles in by_company.items():
        if limit and companies >= limit:
            break
        companies += 1
        key = company.lower()
        if key in known:
            mappings = [known[key]]
        elif allow_guess:
            mappings = [(ats, slug) for slug in slug_candidates(company) for ats in ATS_GUESS_ORDER]
        else:
            mappings = []

        postings = None
        for ats, slug in mappings:
            ck = (ats, slug)
            if ck not in board_cache:
                try:
                    board_cache[ck] = ATS_FETCHERS[ats](slug)
                except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError):
                    board_cache[ck] = []
            if board_cache[ck]:
                postings = board_cache[ck]
                break

        if not postings:
            for r in comp_roles:
                r["atsResolveStatus"] = "unresolved"
            unresolved += len(comp_roles)
            continue

        for r in comp_roles:
            best, _ = best_title_match(r.get("title", ""), postings)
            if not best or not best.get("url"):
                r["atsResolveStatus"] = "unresolved"
                unresolved += 1
                continue
            r["atsUrl"] = best["url"]
            r["url"] = best["url"]
            for k in ("salaryMin", "salaryMax"):
                if not r.get(k) and best.get(k):
                    r[k] = best[k]
            if best.get("location"):
                r["location"] = best["location"]
            # Prefer the canonical ATS JD only when it's materially fuller; re-assess it.
            bd = best.get("description") or ""
            if len(bd) > len(r.get("fullDescription") or "") + min_gain:
                r["fullDescription"] = bd
                if flag_stale_assessment(r):
                    reassessed += 1
            r["atsResolveStatus"] = "resolved"
            pct, is_priority = score(r, profile)
            r["matchPercent"], r["isPriorityDomain"] = pct, is_priority
            r["rationale"] = make_rationale(r)
            resolved += 1

    print(f"ATS-resolve: {resolved} roles linked, {unresolved} unresolved "
          f"across {companies} companies.")
    if reassessed:
        print(f"  {reassessed} role(s) had a fuller JD pulled in and are flagged for "
              f"re-assessment on the fuller text.")
    if dry_run:
        print("(dry run: nothing written)")
        return 0
    if resolved or unresolved:
        jobs.setdefault("meta", {})["totalRoles"] = len(roles)
        write_jobs(jobs)
        print(f"Wrote data/jobs.json ({len(roles)} roles).")
    return 0


# ------------------------------------------------------- liveness re-verification
VERIFY_STALE_DAYS = 30            # only re-check roles that have sat this long
VERIFY_BOARD_LIMIT = 40           # distinct ATS boards fetched per run (bounds HTTP)


def verify_open(dry_run=False, stale_days=VERIFY_STALE_DAYS, board_limit=VERIFY_BOARD_LIMIT):
    """Re-verify that long-open roles are still posted, for companies the daily
    sweep never checks.

    `mark_closed_listings` only diffs roles that carry an `atsUrl` AND sit at a
    successfully-fetched WATCHLIST company, so a role discovered at any other
    company is never looked at again. On 2026-11-02 that was 695 undecided open
    roles older than 30 days -- 45% of the board -- 560 of them at non-watchlist
    companies, several in the top ten by score (RC1-589).

    375 of those do carry a parseable ATS url, so the company's board can be
    fetched on demand from the url itself (`_parse_ats_url`) and diffed with the
    same rules. Roles with no `atsUrl` at all are out of reach here; `--resolve-ats`
    is the step that gives them one.

    Reuses mark_closed_listings rather than re-implementing the diff, so the two
    guards that matter are shared: a role counts as alive if EITHER its url or its
    company+title slug is on the board (RC1-588 -- a reposted req gets a NEW ATS
    id, so SingleStore's stored url 404s while the posting is live, and a direct
    url probe would have wrongly retired it), and a company whose fetch fails is
    never diffed at all. Decided roles are skipped: a closed flag on a role the
    user has acted on tells them nothing they want.

    Network-bound. Run on a machine with ATS access, not the sandbox."""
    profile = load_json(DATA / "profile.json", {})
    jobs = load_json(DATA / "jobs.json", {"schemaVersion": 2, "roles": [], "meta": {}})
    state = load_json(DATA / "state.json", {"jobs": {}})
    decided = decided_ids(state)
    roles = jobs.get("roles", [])

    cutoff = (datetime.date.fromisoformat(TODAY) - datetime.timedelta(days=stale_days)).isoformat()
    stale, no_ats = [], 0
    for r in roles:
        if r.get("closed") or r.get("id") in decided:
            continue
        found = r.get("foundDate") or ""
        if not found or found > cutoff:
            continue
        if not _parse_ats_url(r.get("atsUrl") or ""):
            no_ats += 1
            continue
        stale.append(r)

    # Group by the board each role lives on, so a company is fetched once however
    # many of its roles are stale. Boards with the most stale roles go first, so a
    # capped run still clears the largest blocks.
    by_board = {}
    for r in stale:
        by_board.setdefault(_parse_ats_url(r["atsUrl"]), []).append(r)
    order = sorted(by_board, key=lambda k: -len(by_board[k]))
    picked, deferred = order[:board_limit], order[board_limit:]

    print(f"Verify-open: {len(stale)} role(s) idle >{stale_days}d across {len(order)} board(s); "
          f"fetching {len(picked)}, deferring {len(deferred)}. "
          f"{no_ats} role(s) have no resolvable ATS url (use --resolve-ats).")

    def _verify_board(key):
        fetcher = ATS_FETCHERS.get(key[0])
        if not fetcher:
            return key, None, "no fetcher"
        try:
            return key, fetcher(key[1]), None
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError) as e:
            return key, None, str(e)

    live_boards, failed = {}, []
    for key, postings, err in parallel_fetch(picked, _verify_board):
        if err is not None:
            failed.append((key, err))
            continue
        # One board can serve roles stored under several company spellings, so key
        # the diff by each stale role's own company string.
        for r in by_board[key]:
            company = r.get("company") or ""
            board = live_boards.setdefault(company, {"urls": set(), "ids": set()})
            for raw in postings:
                board["urls"].add((raw.get("url") or "").rstrip("/"))
                board["ids"].add(slugify(company, raw.get("title") or ""))

    checked = [r for key in picked for r in by_board[key]]
    closed, reopened = mark_closed_listings(checked, live_boards)
    for r in checked:
        if r.get("closedDate") == TODAY:
            print(f"  closed  {r.get('matchPercent')}%  {r.get('company')} — {r.get('title')}")
    if failed:
        print(f"  {len(failed)} board fetch(es) failed, their roles left untouched: "
              + ", ".join(f"{k[0]}/{k[1]}" for k, _ in failed[:6])
              + (" …" if len(failed) > 6 else ""))
    if dry_run:
        print("  --dry-run: no files written.")
        return 0
    if closed or reopened:
        jobs.setdefault("meta", {})["lastVerifyOpen"] = TODAY
        write_jobs(jobs)
        print(f"  wrote jobs.json ({len(roles)} roles).")
    return 0


def refilter(dry_run=False):
    """Re-apply the current filter cascade + scoring to the EXISTING board.

    run()'s cascade only judges newly discovered roles; a stored role is never
    re-tested, so a tightened profile (titles, location, salary) never prunes the
    backlog it already let in. This pass walks data/jobs.json, re-runs the same
    cascade and re-scores each role against the current profile, keeps the ones
    that still qualify, and moves the rest to data/archive.json.

    Honors the hard rules: a role the user has decided on (state.json: the `jobs`
    map or a top-level id decision) or saved themselves (userSaved) is never
    archived; an archived role keeps its full record, including any cached
    skillMatch, so no assessment is ever deleted; every archive is appended to the
    rejects log with its reason bucket and detail. --dry-run writes nothing.
    """
    profile = load_json(DATA / "profile.json", {})
    if not profile:
        print("ERROR: data/profile.json missing. Run job-search-setup first.", file=sys.stderr)
        return 1
    jobs = load_json(DATA / "jobs.json", {"schemaVersion": 2, "roles": [], "meta": {}})
    state = load_json(DATA / "state.json", {"jobs": {}})
    archive = load_json(DATA / "archive.json", {"schemaVersion": 1, "roles": [], "meta": {}})
    roles = jobs.get("roles", [])

    decided = decided_ids(state)      # the user's decisions -> never archived

    kept, archived, rejects = [], [], []
    started = datetime.datetime.now().isoformat(timespec="seconds")
    breakdown = {}
    protected = 0
    estimates = 0
    for role in roles:
        estimates += migrate_predicted_salary(role)   # RC1-649: legacy Adzuna guesses
        if role.get("id") in decided or role.get("userSaved"):
            kept.append(role)
            protected += 1
            continue
        ok, reason = title_decision(role.get("title"), profile)
        if ok and not employer_ok(role.get("company"), profile):
            ok, reason = False, "skipEmployer"
        for check in (salary_ok, location_ok, description_ok):
            if ok:
                ok, reason = check(role, profile)
        if ok:
            pct, is_priority = score(role, profile)
            role["matchPercent"], role["isPriorityDomain"] = pct, is_priority
            role["rationale"] = make_rationale(role)
            kept.append(role)
        else:
            role["archivedReason"] = reason
            role["archivedDate"] = TODAY
            archived.append(role)
            key = reason.split(":")[0]
            breakdown[key] = breakdown.get(key, 0) + 1
            rejects.append(reject_record(role, reason, started))

    print(f"Refilter: {len(roles)} on board -> keep {len(kept)}, archive {len(archived)} "
          f"({protected} decided/saved roles protected).")
    if estimates:
        print(f"  moved {estimates} Adzuna predicted salaries to salaryEstimate (not filtered on).")
    for key, n in sorted(breakdown.items(), key=lambda kv: -kv[1]):
        print(f"  archive  {key:<18} {n}")
    if dry_run:
        print("  --dry-run: no files written.")
        return 0

    archive["roles"] = archive.get("roles", []) + archived
    archive.setdefault("meta", {})
    archive["meta"].update(lastRefilter=started, count=len(archive["roles"]))
    jobs["roles"] = kept
    jobs.setdefault("meta", {})
    jobs["meta"]["lastRefilter"] = started
    write_jobs(jobs)
    with open(DATA / "archive.json", "w") as f:
        json.dump(archive, f, ensure_ascii=False, separators=(",", ":"))
    write_rejects_log(rejects)
    print(f"  wrote jobs.json ({len(kept)}) + archive.json ({len(archive['roles'])} total).")
    return 0


def rescore(dry_run=False):
    """Recompute matchPercent for every EXISTING role against the current scoring.

    A scoring change -- a weight, NEUTRAL_FIT, or the fit formula -- only reaches a
    role when that role is re-scored, and run() re-scores new/JD-changed roles only.
    So merging a scoring change leaves the whole backlog on its old scores until
    something else touches each role. This pass walks data/jobs.json and re-scores
    every role, writing nothing else.

    Unlike --refilter it never re-applies the cascade and never archives, and unlike
    a full run it does no discovery or enrichment. Cached assessments (skillMatch) are
    read, never modified -- so the cache-once cost model is untouched. --dry-run reports
    the distribution of changes and writes nothing.
    """
    profile = load_json(DATA / "profile.json", {})
    if not profile:
        print("ERROR: data/profile.json missing. Run job-search-setup first.", file=sys.stderr)
        return 1
    jobs = load_json(DATA / "jobs.json", {"schemaVersion": 2, "roles": [], "meta": {}})
    roles = jobs.get("roles", [])

    changed = 0
    deltas = []
    for role in roles:
        before = role.get("matchPercent")
        pct, is_priority = score(role, profile)
        role["matchPercent"], role["isPriorityDomain"] = pct, is_priority
        role["rationale"] = make_rationale(role)
        if pct != before:
            changed += 1
            if isinstance(before, (int, float)):
                deltas.append(pct - before)

    up = sum(1 for d in deltas if d > 0)
    down = sum(1 for d in deltas if d < 0)
    print(f"Rescore: {len(roles)} role(s) on board, {changed} score(s) changed ({up} up, {down} down).")
    if deltas:
        print(f"  delta: mean {sum(deltas) / len(deltas):+.1f}, max {max(deltas):+d}, min {min(deltas):+d}")
    if dry_run:
        print("  --dry-run: no files written.")
        return 0

    started = datetime.datetime.now().isoformat(timespec="seconds")
    jobs["roles"] = roles
    jobs.setdefault("meta", {})["lastRescore"] = started
    write_jobs(jobs)
    print(f"  wrote jobs.json ({len(roles)}).")
    return 0


def run(dry_run=False, max_age_days=1, swept=None):
    """swept, when given, is a set the caller owns: run() adds the (ats, slug)
    of every watchlist board whose fetch succeeded, so the follow-on reenrich
    pass can skip roles those boards just refreshed (RC1-836)."""
    profile = load_json(DATA / "profile.json", {})
    search = load_json(DATA / "search.json", {})
    jobs = load_json(DATA / "jobs.json", {"schemaVersion": 2, "roles": [], "meta": {}})
    state = load_json(DATA / "state.json", {"jobs": {}})

    if not profile:
        print("ERROR: data/profile.json missing. Run job-search-setup first.", file=sys.stderr)
        return 1

    existing = jobs.get("roles", [])
    by_id = {r.get("id"): r for r in existing}
    by_url = {(r.get("url") or "").rstrip("/"): r for r in existing if (r.get("url") or "").strip()}
    # RC1-296: identity index on company+title. A stored role's id and url both
    # depend on where it was found -- a LinkedIn/hiring.cafe save carries an `li-`/
    # `hc-` id and the listing url, while the ATS sweep carries the canonical slug
    # and the apply url -- so id- and url-dedup both miss when the same posting is
    # re-discovered from a different source, and it gets appended a second time.
    # Key it with slugify(), the same normalization that generates ids, so the two
    # indexes can never disagree about what counts as the same company+title.
    by_ct = {}
    for r in existing:
        ck = slugify(r.get("company") or "", r.get("title") or "")
        if ck:
            by_ct.setdefault(ck, r)
    decided = set(state.get("jobs", {}).keys())

    log = {"date": TODAY, "startedAt": datetime.datetime.now().isoformat(timespec="seconds"),
           "sources": [], "counts": {}}
    skip_breakdown = {}
    cutoff = (datetime.date.today() - datetime.timedelta(days=max_age_days)).isoformat()

    candidates, live_boards = gather_candidates(search, log)
    if swept is not None:
        swept.update((s["ats"], (s["slug"] or "").lower()) for s in log["sources"]
                     if "watchlist" in s and not _is_error_status(s.get("status")))
    sl = load_json(DATA / "search-log.json", {"schemaVersion": 1, "runs": []})
    report_source_health(log, prev_runs=sl.get("runs", []))
    mark_closed_listings(existing, live_boards, log)
    manual_check_reminders(search, log, dry_run=dry_run)
    reviewed = len(candidates)
    new_roles = []
    batch_urls, batch_ids, batch_cts = set(), set(), set()
    changed_active, changed_decided, changed_ids, reassessing = [], [], set(), 0
    loc_evict = []                     # RC1-843: changed roles now out of scope
    merged_cross_source, merged_ids = [], set()
    rescue_pending = []
    rejects = []
    ignored_found_dates = []
    # RC1-501: inbox sources whose finds are already human-vetted (the user's own
    # LinkedIn saves). Dedup and decisions still apply; the filter cascade does not.
    trusted_sources = set((profile.get("matching") or {}).get("trustedSources", []))

    # RC1-843: archived roles must stay archived. refilter() prunes a stored role
    # on its ENRICHED content (merged location, parsed salary, full JD), but its
    # posting is usually still live, and the next sweep's payload is thinner --
    # no arrangement notes, no salary, a shorter JD -- so the same cascade that
    # archived it waves the fresh copy through, and 89 pruned roles bounced back
    # onto the board within hours of the first refilter. A candidate whose id or
    # url is in the archive is skipped; a trusted-source find (the user's own
    # save) still overrides, the same way it overrides the cascade.
    _archive_roles = load_json(DATA / "archive.json", {"roles": []}).get("roles", [])
    archived_reason_by_key = {}
    for _a in _archive_roles:
        _reason = _a.get("archivedReason") or "archived"
        if _a.get("id"):
            archived_reason_by_key.setdefault(_a["id"], _reason)
        _au = (_a.get("url") or "").rstrip("/")
        if _au:
            archived_reason_by_key.setdefault(_au, _reason)

    for raw, source in candidates:
        role = normalize(raw, source)
        if raw.get("foundDate") and raw["foundDate"] != TODAY:
            # RC1-311: normalize() dropped it in favor of the clock. Name it so a
            # drop that keeps back-dating gets traced to whatever wrote the inbox.
            ignored_found_dates.append((role["company"], role["title"], raw["foundDate"]))

        # dedup (existing + within-batch + already decided)
        ukey = (role["url"] or "").rstrip("/")
        ckey = slugify(role["company"], role["title"])
        ex = (by_url.get(ukey) if ukey else None) or by_id.get(role["id"])
        if ex is not None:
            # Same slug id but a different posting url = a sibling listing (same
            # title, another location/req). That's a distinct posting the id-dedup
            # collapses, not a content change of the stored role -> plain skip.
            ex_url = (ex.get("url") or "").rstrip("/")
            if ukey and ex_url and ukey != ex_url:
                continue
            # RC1-843: same id/url slot, but the incoming location names a
            # different place and the urls can't prove it is the same posting
            # (one side is unknown). Treat it as a sibling, like the cases
            # above: letting it through handed Braze's NYC TAM row a "Tokyo"
            # location via apply_content_change. Identical urls fall through —
            # that IS the stored posting, and a real location change on it is
            # re-tested right after apply_content_change below.
            if ((not ukey or not ex_url) and
                    not same_posting_location(ex.get("location"), role.get("location"))):
                continue
        elif ckey and by_ct.get(ckey) is not None:
            # RC1-296: neither index matched, but this company+title is already on
            # the board under another source's id/url -- the same job, found again
            # somewhere else. Merge the apply link and source into the stored row and
            # let the change-detection path below fold in the JD, instead of
            # appending a duplicate. A different location means a genuine sibling
            # posting in another metro rather than this one, so skip it the way the
            # id-collision case above does -- never collapse two metros into one row.
            ex = by_ct[ckey]
            if not same_posting_location(ex.get("location"), role.get("location")):
                continue
            if merge_discovery(ex, role, source) and ex.get("id") not in merged_ids:
                merged_ids.add(ex.get("id"))
                merged_cross_source.append(ex)
            # The stored row now answers to this posting's url too, so a later
            # candidate for the same job this run resolves straight to it.
            merged_url = (ex.get("url") or "").rstrip("/")
            if merged_url:
                by_url[merged_url] = ex
        if ex is not None:
            # Re-seen posting (RC1-278): unchanged -> skip as before; changed ->
            # update the stored role. For undecided roles a changed JD marks the
            # cached skillMatch stale (RC1-297: a real assessment is kept and
            # flagged, never deleted) and rescores; decided roles get the data
            # update + changedDate only, so they are never resurfaced.
            changed, desc_changed = apply_content_change(ex, role)
            if changed and ex.get("id") not in changed_ids:
                changed_ids.add(ex.get("id"))
                if ex.get("id") in decided:
                    changed_decided.append(ex)
                else:
                    # RC1-843: a content change can move the posting out of the
                    # location scope (the stored location was empty, or the same
                    # posting genuinely moved). Re-test it; an undecided,
                    # non-userSaved role that now fails leaves the board the same
                    # way refilter would evict it — archived with its assessment
                    # kept, and logged with its detail.
                    ok_loc, loc_reason = location_ok(ex, profile)
                    if not ok_loc and not ex.get("userSaved"):
                        loc_evict.append(
                            (ex, f"{loc_reason} (location changed on re-seen "
                                 f"posting: now '{ex.get('location')}')"))
                        continue
                    if desc_changed and flag_stale_assessment(ex):
                        reassessing += 1
                    pct, is_priority = score(ex, profile)
                    ex["matchPercent"], ex["isPriorityDomain"] = pct, is_priority
                    ex["rationale"] = make_rationale(ex)
                    changed_active.append(ex)
            continue
        if role["id"] in batch_ids or role["id"] in decided:
            continue
        if ukey and ukey in batch_urls:
            continue
        # RC1-296: the same job reached this run from two feeds at once (an inbox
        # save and the ATS sweep) -- different ids, different urls, one posting.
        if ckey and ckey in batch_cts:
            continue

        # RC1-501: a trusted-source find skips the age filter and the cascade --
        # saving it was the user's decision, and the board badges it as theirs.
        trusted = role.get("source") in trusted_sources
        if trusted:
            role["userSaved"] = True

        # RC1-843: previously archived and still posted -> stays archived.
        if not trusted:
            akey = role["id"] if role["id"] in archived_reason_by_key else (
                ukey if ukey in archived_reason_by_key else None)
            if akey:
                skip_breakdown["archivedDuplicate"] = skip_breakdown.get("archivedDuplicate", 0) + 1
                rejects.append(reject_record(
                    role, f"archivedDuplicate: previously archived "
                          f"({archived_reason_by_key[akey]}), posting still live",
                    log["startedAt"]))
                continue

        # age filter (only when we actually know the posting date)
        if not trusted and role.get("postedDate") and role["postedDate"] < cutoff:
            skip_breakdown["expired"] = skip_breakdown.get("expired", 0) + 1
            rejects.append(reject_record(role, f"expired: posted {role['postedDate']} < cutoff {cutoff}",
                                         log["startedAt"]))
            continue

        # filter cascade
        if trusted:
            ok, reason = True, ""
        else:
            ok, reason = title_decision(role["title"], profile)
        if ok and not trusted and not employer_ok(role["company"], profile):
            ok, reason = False, "skipEmployer"
        for check in (salary_ok, location_ok, description_ok):
            if ok and not trusted:
                ok, reason = check(role, profile)
        if not ok:
            key = reason.split(":")[0]
            skip_breakdown[key] = skip_breakdown.get(key, 0) + 1
            rejects.append(reject_record(role, reason, log["startedAt"]))
            # RC1-277: keep fresh title-rejects for the LLM title-rescue pass —
            # nonstandard phrasings ("PgM III", "Delivery Lead") that the keyword
            # filter can't enumerate. Reviewed via scripts/title_rescue.py.
            if key == "titleMismatch" and len(rescue_pending) < RESCUE_MAX_PENDING:
                pending = dict(role)
                pending["fullDescription"] = (pending.get("fullDescription") or "")[:RESCUE_MAX_DESC]
                rescue_pending.append(pending)
            continue

        # score
        pct, is_priority = score(role, profile)
        role["matchPercent"] = pct
        role["isPriorityDomain"] = is_priority
        role["rationale"] = make_rationale(role)

        role["contentHash"] = role_content_hash(role)
        new_roles.append(role)
        batch_ids.add(role["id"])
        if ukey:
            batch_urls.add(ukey)
        if ckey:
            batch_cts.add(ckey)

    log["counts"] = {"reviewed": reviewed, "qualified": len(new_roles), "skipped": skip_breakdown}
    if merged_cross_source:
        log["counts"]["mergedCrossSource"] = len(merged_cross_source)
        print(f"Cross-source dedup: {len(merged_cross_source)} posting(s) already on the "
              f"board under another source's id/url — merged, not duplicated.")
        for r in merged_cross_source:
            print(f"  merged            {r.get('company')} — {r.get('title')}")
    if changed_active or changed_decided:
        log["changedRoles"] = {
            "active": [f"{r.get('company')} — {r.get('title')}" for r in changed_active],
            "decided": [f"{r.get('company')} — {r.get('title')}" for r in changed_decided],
            "reassessing": reassessing,
        }
        print(f"Change detection: {len(changed_active)} re-seen role(s) updated "
              f"({reassessing} re-assessing), {len(changed_decided)} decided role(s) "
              f"had JD/detail updates.")
        for r in changed_active:
            print(f"  changed           {r.get('company')} — {r.get('title')}")
        for r in changed_decided:
            print(f"  changed (decided) {r.get('company')} — {r.get('title')}")

    print(f"Reviewed {reviewed} postings -> {len(new_roles)} new qualified roles.")
    if skip_breakdown:
        print("Skips:", ", ".join(f"{k}={v}" for k, v in sorted(skip_breakdown.items())))
    top = sorted(new_roles, key=lambda r: -r["matchPercent"])[:10]
    for r in top:
        print(f"  {r['matchPercent']:>3}  {r['company']} — {r['title']}")

    date_warnings = report_found_dates(new_roles, existing + new_roles, ignored_found_dates)

    if dry_run:
        print("(dry run: nothing written)")
        return 0

    write_rejects_log(rejects)

    if rescue_pending:
        write_rescue_queue(rescue_pending)

    # contentHash is derived from title|location|description, so refresh it on every
    # role at write time — this backfills pre-RC1-278 roles and re-syncs any role
    # whose JD was edited by another path (reenrich, resolve-ats, browser enrich).
    for r in existing:
        r["contentHash"] = role_content_hash(r)

    jobs["roles"] = existing + new_roles
    if date_warnings:
        log["foundDateWarnings"] = date_warnings

    archive_cutoff = (datetime.date.today()
                      - datetime.timedelta(days=ARCHIVE_CLOSED_AFTER_DAYS)).isoformat()
    decided_all = decided_ids(state)
    long_closed = [
        (r, f"archivedClosed: closed {r.get('closedDate')}, undecided after "
            f"{ARCHIVE_CLOSED_AFTER_DAYS} days")
        for r in jobs["roles"]
        if r.get("closed") and (r.get("closedDate") or TODAY) <= archive_cutoff
        and r.get("id") not in decided_all
    ]
    if long_closed:
        archive_evicted(jobs, long_closed, log["startedAt"])
        print(f"Archived {len(long_closed)} long-closed undecided role(s) -> data/archive.json.")

    if loc_evict:
        archive_evicted(jobs, loc_evict, log["startedAt"])
        print(f"Archived {len(loc_evict)} changed role(s) now outside the location "
              f"scope -> data/archive.json.")

    jobs.setdefault("meta", {})["lastRun"] = TODAY
    jobs["meta"]["totalRoles"] = len(jobs["roles"])
    write_jobs(jobs)

    append_run_log(sl, log)

    print(f"Wrote {len(new_roles)} new roles to data/jobs.json ({len(jobs['roles'])} total).")
    return 0


def main():
    ap = argparse.ArgumentParser(
        description="Deterministic job-search pipeline. By default a single run does "
                    "the full job: discovery sweep, then a re-enrich pass over roles "
                    "with an enrichable ATS url.")
    ap.add_argument("--dry-run", action="store_true", help="report only; write nothing")
    ap.add_argument("--max-age-days", type=int, default=1, help="max posting age to include (default 1)")
    ap.add_argument("--reenrich", action="store_true",
                    help="ONLY refetch full JDs for existing ATS roles; skip discovery")
    ap.add_argument("--resolve-ats", action="store_true",
                    help="ONLY resolve & attach ATS apply links for source-only roles; skip discovery")
    ap.add_argument("--no-guess", action="store_true",
                    help="with --resolve-ats: only use known watchlist/existing mappings, no slug guessing")
    ap.add_argument("--limit", type=int, default=None,
                    help="with --resolve-ats: cap how many companies to attempt this run")
    ap.add_argument("--sweep-only", action="store_true",
                    help="ONLY run the discovery sweep; skip the follow-on re-enrich pass")
    ap.add_argument("--refilter", action="store_true",
                    help="ONLY re-apply the current filter cascade + scoring to the existing "
                         "board; archive roles that no longer qualify. No discovery.")
    ap.add_argument("--rescore", action="store_true",
                    help="ONLY recompute matchPercent for every existing role against the "
                         "current scoring; no cascade, no archiving, no discovery. Run after "
                         "a scoring change to land it on the whole board.")
    ap.add_argument("--verify-open", action="store_true",
                    help="ONLY re-verify that long-idle roles are still posted, by fetching "
                         "each one's own ATS board (not just watchlist companies) and marking "
                         "the ones that have vanished closed. No discovery.")
    ap.add_argument("--stale-days", type=int, default=VERIFY_STALE_DAYS,
                    help=f"with --verify-open: only check roles idle this long "
                         f"(default {VERIFY_STALE_DAYS})")
    ap.add_argument("--board-limit", type=int, default=VERIFY_BOARD_LIMIT,
                    help=f"with --verify-open: max distinct ATS boards to fetch "
                         f"(default {VERIFY_BOARD_LIMIT})")
    args = ap.parse_args()

    # Snapshot the source-of-truth files before mutating anything (no-op on --dry-run).
    if not args.dry_run:
        backup_sources()

    # --refilter: re-apply cascade + scoring to the existing board, no discovery.
    if args.refilter:
        sys.exit(refilter(dry_run=args.dry_run))

    # --rescore: recompute scores for the existing board only, no cascade/archiving.
    if args.rescore:
        sys.exit(rescore(dry_run=args.dry_run))

    # --verify-open: liveness re-check for long-idle roles, no discovery.
    if args.verify_open:
        sys.exit(verify_open(dry_run=args.dry_run, stale_days=args.stale_days,
                             board_limit=args.board_limit))

    # --reenrich: enrich-only, no discovery.
    if args.reenrich:
        sys.exit(reenrich(dry_run=args.dry_run))

    # --resolve-ats: attach apply links to source-only roles, no discovery.
    if args.resolve_ats:
        sys.exit(resolve_ats(dry_run=args.dry_run, allow_guess=not args.no_guess, limit=args.limit))

    # Default: full pipeline in one command -- sweep, then re-enrich. The sweep
    # persists new roles first (unless --dry-run), so the re-enrich pass sees and
    # fills them (e.g. SmartRecruiters JDs) in the same invocation. --sweep-only
    # stops after discovery.
    swept = set()
    rc = run(dry_run=args.dry_run, max_age_days=args.max_age_days, swept=swept)
    if rc == 0 and not args.sweep_only:
        print("\n— re-enrich pass —")
        rc = reenrich(dry_run=args.dry_run, swept=swept)
    sys.exit(rc)


if __name__ == "__main__":
    main()
