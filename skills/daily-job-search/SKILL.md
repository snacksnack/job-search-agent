---
name: daily-job-search
description: Run the personalized daily job search for Technical Program Manager, Solutions Engineer, and Forward Deployed Engineer roles. Use when the user says "run my job search", "find new jobs", "check for jobs today", "do my daily job scan", or when the scheduled task triggers. Reads profile.json and search.json from the workspace folder, uses Claude in Chrome to discover roles on LinkedIn (dropping raw finds into data/inbox/), then runs the deterministic Python pipeline (scripts/pipeline.py) which sweeps the Greenhouse/Lever/Ashby public APIs, ingests the inbox, deduplicates, scores, and writes results to jobs.json. Local JSON files are the source of truth; the board is served locally by scripts/serve.py. Appends a run entry to search-log.json and produces a morning briefing. With agentic options on, it also expands the company watchlist, generates company briefs, and proposes self-tuning adjustments. Requires job-search-setup to have been run first.
---

# Daily Job Search

Perform the searches in `data/search.json`, enrich and score the results against `data/profile.json`, write new roles to `data/jobs.json`, log the run to `data/search-log.json`, and deliver a morning briefing. Only include roles posted within the last 24 hours.

## Architecture (local-first, deterministic core)

The deterministic, no-LLM work lives in plain Python so it costs no tokens:

- **`scripts/pipeline.py`** — sweeps the Greenhouse/Lever/Ashby public APIs for every company in `search.json.watchlist`, ingests raw LinkedIn finds from `data/inbox/*.json`, enriches ATS-hosted postings, then deduplicates, applies all filters, scores, and writes `data/jobs.json`. Run it with `python3 scripts/pipeline.py` (add `--dry-run` to preview).
- **`scripts/serve.py`** — the local board server (`python3 scripts/serve.py`, then open http://127.0.0.1:8000). Renders the board live from `jobs.json` + `state.json` and exposes a tiny API so the **Mark Applied / Hide / Restore** buttons write decisions straight to `state.json`, and **Draft Cover Letter** appends to `data/queue/cover-letters.json`.
- **`scripts/render.py`** — shared HTML renderer (imported by the server; also writes a static `data/board.html` snapshot when run directly).

**Local JSON files are the source of truth.** There is no Notion and no second store to reconcile. The LLM (this skill, via Cowork) is used only for the parts that need judgment: LinkedIn discovery through Claude in Chrome, company briefs, self-tuning proposals, and drafting tailored materials on demand.

Your role in a daily run: do the LinkedIn discovery step in Claude in Chrome and write the raw postings to `data/inbox/linkedin-<date>.json` (schema below), then invoke the pipeline, then surface the briefing. Let the Python pipeline do the fetching/dedup/filter/score — do not re-implement that work in the chat.

## First-run guard — read the profile before anything else

Every personal value comes from `data/profile.json`. Do this first:

1. Read `data/profile.json`. If missing, STOP and tell the user "I don't have your profile yet — let's run setup first," then invoke `job-search-setup`.
2. Read `data/search.json`. If missing, also send the user to setup.
3. Read `data/state.json` (your applied/hidden/priority decisions) and `data/jobs.json` (existing roles) so you can deduplicate and avoid re-surfacing things you've acted on.

Placeholders resolve from the profile: **{salaryTarget}** = `preferences.salaryTarget`; **{targetTitles}** = `preferences.targetTitles`; **{locationRule}** = `preferences.locationRule`; **{seniorityLevels}** = `preferences.seniorityLevels`; **{candidate}** = the `candidate` object; **{matching}** = the `matching` object; **{topN}** = `preferences.agentic.topN`; **{agentic}** = `preferences.agentic`; **{enrichCap}** = `preferences.agentic.enrichCap` (max LinkedIn JDs to browser-enrich per run; default 10 if absent, 0 disables the step).

## File locations

All data lives in the `data/` subdirectory of the workspace folder:

- `data/profile.json` — candidate profile + preferences (read only; never modify here)
- `data/search.json` — search configuration + watchlist + ATS API templates (read; the self-expanding step may append to `watchlist`)
- `data/jobs.json` — master job listings (read/write)
- `data/search-log.json` — daily run log (append)
- `data/state.json` — the user's applied/hidden/status decisions (READ ONLY here — written only by the board server `scripts/serve.py`; never overwrite from the daily run)
- `data/inbox/` — raw LinkedIn finds you drop for the pipeline to ingest (write)
- `data/queue/cover-letters.json` — cover-letter requests queued from the board (read; drained by tailored-materials)
- `data/briefs/` — generated company briefs (write)
- `data/board.html` — optional static snapshot; the live board is served by `scripts/serve.py`

## Pre-authorized actions — do NOT ask for confirmation

Execute the workflow autonomously. The user has authorized: running `scripts/pipeline.py` (which makes HTTP GET requests to the public ATS APIs boards-api.greenhouse.io, api.lever.co, api.ashbyhq.com); navigating to LinkedIn, hiring.cafe, Wellfound, Built In NYC, Google, and any job-board/ATS site via Claude in Chrome; clicking into postings to read full descriptions (including the capped daily JD-enrichment pass in step 5); accepting/dismissing cookie banners (most privacy-preserving option); writing to `data/inbox/`, `data/jobs.json`, `data/search-log.json`, `data/briefs/`, `data/board.html`; running `scripts/pipeline.py --resolve-ats` / `--reenrich` and `scripts/web_enrich.py` (`--list-pending` / `--apply`); running `scripts/skill_match.py` and spawning a Sonnet subagent for skill-match assessment; appending discovered companies to `search.json`'s `watchlist`; and creating folders as needed. NEVER auto-send any outreach, message, or application — those are always staged for the user (`agentic.autoSend` is false). Do NOT write to `data/state.json` — that is the user's decision store, owned by the board server.

## Run order

> **Standing rule — today's date comes from the system clock, never from your context.** Before any step that writes or reasons about a date, run `date +%F` via Bash and use that value. Do NOT use the "Today's date" header in your environment/session context: it is stamped when the session starts and goes stale in a session that spans days, which is exactly how roles added on the 22nd and 23rd all got dated the 21st (RC1-311). This governs inbox filenames, anything you say about "today" in the briefing, and any date you write into a file. The same rule is why you never hand-write roles into `jobs.json` — drop raw finds in `data/inbox/` and let `scripts/pipeline.py` stamp `foundDate` from the clock. The pipeline ignores any `foundDate` an inbox file supplies and reports it under `Date check:` in its stdout.

1. **Read** `profile.json`, `search.json`, `state.json`, `jobs.json` (first-run guard above).
2. **LinkedIn discovery (Claude in Chrome).** For each enabled `linkedin`/discovery search in `search.json`, browse and capture raw postings, then write them to `data/inbox/linkedin-<date>.json` (schema in `references/output-schemas.md` → "Inbox finds"). Do not score or filter in the chat — that is the pipeline's job. See `references/search-execution.md`.

   > **Standing rule — stop on LinkedIn throttling.** At any sign LinkedIn is throttling or rate-limiting (HTTP 429, a "you've reached the commercial use limit"/"unusual activity" interstitial, a CAPTCHA/checkpoint/login wall, repeated empty results, or pages that suddenly stop loading), **stop the LinkedIn browsing immediately.** Do not retry, switch accounts, or attempt to work around the block. Save whatever was captured so far to the inbox, tell the user LinkedIn was throttling and that you stopped, and continue with the non-LinkedIn parts of the run (pipeline ingest of what's already captured, ATS sweep, etc.). The user does not need to remind you of this each time — treat it as always-on. Prefer light-touch capture (read posting links/IDs from the saved-jobs or results list rather than clicking into every card) to avoid tripping limits in the first place.
3. **Run the pipeline.** Invoke `python3 scripts/pipeline.py` via Bash. It performs the watchlist sweep (Greenhouse/Lever/Ashby APIs), ingests `data/inbox/*.json`, enriches ATS-hosted postings, deduplicates against `jobs.json` + `state.json` (by url, id, and company+title, so a posting already on the board from another source is merged rather than duplicated — the `Cross-source dedup:` line reports those), applies all filters (title, employer, salary, location, description) and scoring per `references/scoring-and-filters.md`, then writes new roles to `data/jobs.json` and appends a run entry to `data/search-log.json`. Read its stdout summary for the counts, including the `Source health:` block — any `FETCH FAILED` line is a broken fetch (renamed slug, ATS migration), not an empty board, and must be surfaced in the morning briefing's Source health section (see `references/output-schemas.md`). The `Closed-listing check:` line reports roles marked closed because they vanished from a successfully-fetched board; mention the count in the briefing's run stats, and call out by name any closed role the user had applied to. The `Change detection:` lines report re-seen postings whose content changed (JD edited, salary added, location moved) — updated roles pending re-assessment surface via the normal skill-match flow, and any `changed (decided)` line means a posting changed after the user acted on it, which belongs in the briefing. `Manual-check reminders:` lines list watchlist companies on unfetchable boards (Workday etc.) whose check cadence has elapsed — surface them in the briefing as action items for the user; a WebSearch-snippet pass is the most you may do yourself, never a logged-in or Workday browse.
4. **Title-rescue review (inline, cheap).** The pipeline saves fresh title-rejected postings to `data/queue/title-rescue.json`. Run `python3 scripts/title_rescue.py --list-pending` — it prints the DISTINCT rejected titles (with counts and sample companies; no JDs). Review them yourself, conservatively: approve ONLY titles a senior program / delivery / solutions / customer-engineering candidate would credibly hold — nonstandard phrasings of in-scope roles ("PgM III", "Program Mgr", "Technical Programme Manager", "Delivery Lead" variants). NEVER approve software-engineering, product, marketing, sales, support, success, design, or people-leadership (Director+) titles — those are filtered on purpose. Expect to approve few or none most days; an empty approval is a fine outcome. Then write `{"approved": ["<exact title>", ...]}` to a temp file and run `python3 scripts/title_rescue.py --apply <file>` — approved postings re-enter the cascade (employer/salary/location/description checks still apply), get flagged `titleRescued`, and appear on the board with a "Rescued" badge. Mention any rescued roles in the briefing. Failure at any point is non-fatal — skip and continue; the queue is rebuilt next run.
5. **JD enrichment of thin survivors (ATS-first, LinkedIn fallback, capped).** Fill in real job descriptions for roles that landed on the board with a thin, title-only JD, so the skill-match in step 6 assesses them on their full text instead of under-scoring a blank JD. This runs *after* the pipeline's filter + score pass, so it only ever touches **filter-surviving roles** — everything in `jobs.json` already passed the title/employer/salary/location cascade; the pre-filter firehose is never enriched. Order matters: cheap and policy-clean first, browser last.
   1. **ATS-first (deterministic, no browser, no tokens).** `python3 scripts/pipeline.py --resolve-ats` attaches an ATS apply link (`atsUrl`) to any source-only survivor whose company board carries a confident title match, then `python3 scripts/pipeline.py --reenrich` fills those (and any still-thin ATS roles) with the canonical ATS JD and rescores. Roles that resolve this way never need the browser. Roles that can't be resolved are flagged `atsResolveStatus: unresolved` and fall through to the next step. Both commands are idempotent and non-fatal — on error, skip and continue.
   2. **LinkedIn fallback (browser, capped, throttle-aware).** For the survivors that are genuinely LinkedIn-only with no ATS behind them, read the JD from the posting page via Claude in Chrome — but **capped at {enrichCap} per run** (default 10; skip this sub-step entirely if `enrichCap` is 0). Run `python3 scripts/web_enrich.py --list-pending --limit {enrichCap} --source linkedin` to get the highest-value pending roles (sorted by matchPercent). Open each `url` in Chrome, extract the full description (and salary/location/posted date if shown), space the visits out, and **obey the standing stop-on-throttle rule** (below): at the first sign of throttling, stop browsing, keep what you captured, and continue the rest of the run. Assemble the results as JSON (`[{"id", "fullDescription", "salaryMin"?, "salaryMax"?, "location"?, "postedDate"?}, ...]`) to a temp file and merge with `python3 scripts/web_enrich.py --apply <file>` — it rescores, flags `enrichedVia: "web"`, and marks the cached `skillMatch` stale so the role re-assesses on the fuller JD. See "Browser enrichment" under Agentic steps for the mechanics. Skip the whole step on quiet days when `--list-pending` is empty.

   > **Standing rule — stop on LinkedIn throttling (applies here too).** The step-2 stop-on-throttle rule governs this enrichment pass exactly as it governs discovery: at any 429 / commercial-use interstitial / CAPTCHA / checkpoint / repeated empty or non-loading pages, stop immediately, do not retry or switch accounts, apply whatever was captured so far (partial progress is saved), tell the user LinkedIn was throttling, and carry on with the non-LinkedIn remainder of the run. The {enrichCap} limit and the filter-first ordering are what keep this policy-safe — bulk pre-filter JD harvesting is the throttle trigger and the ToS-risky pattern, and this step never does that.
6. **Skill-match assessment (Sonnet subagent).** This is the only LLM cost in the run, and it happens once per role (cached thereafter). See "Skill-match assessment" under Agentic steps. Skip if `skill_match.py --list-pending` returns nothing. Roles freshly enriched in step 5 appear here (flagged `reassessSuggested`) and get matched on their full text.
7. **Self-expanding discovery** (if `agentic.selfExpandingDiscovery`): see "Agentic steps" below. New companies are appended to `search.json.watchlist` so the pipeline monitors them directly on the next run.
8. **Company briefs** (if `agentic.companyBriefs`): generate briefs for the top {topN} new roles (see "Agentic steps").
9. **Self-tuning** (if `agentic.selfTuningMatching`): analyze `state.json` and propose matching adjustments (see "Agentic steps"). Propose — do not silently apply.
10. **Morning briefing.** Output the briefing (see `references/output-schemas.md` → "Morning briefing"). Point the user to the local board: `python3 scripts/serve.py` → http://127.0.0.1:8000. Note in the run stats how many JDs were enriched in step 5 (ATS-resolved vs browser) and whether a throttle cut the browser pass short.

The deterministic fetch/dedup/filter/score work (old steps 2–6, 8, 11) now lives entirely in `scripts/pipeline.py`. Don't replicate it in the chat — running the script is both cheaper and the canonical implementation.

Note the pipeline also runs on its own daily launchd schedule (`ops/install-pipeline-schedule.sh`, 07:00, no Claude involved), so the data is usually already fresh when this skill runs. Still run step 3 anyway — it's idempotent (dedup + backups make a same-day rerun harmless) and it picks up whatever LinkedIn discovery just dropped into the inbox. This skill's value on top of the schedule is the judgment work: skill-match, title rescue, browser discovery, and the briefing.

## Search configuration — data/search.json (v2)

`search.json` is the source of truth for which searches run. Only run searches where `enabled` is true; process in array order. Each entry has `id`, `name`, `source`, `platform` (`google` / `hiringCafe` / `linkedin` / `custom` / `ats`), `url`, `method`, `resultLimit`, `targetSites` (google only), `queryTemplate` (optional), and `filters` (`keywords[]`, `excludeKeywords[]`, `salaryMin`, `experienceLevel[]`, `remote`, `datePosted`). Top-level `watchlist` lists companies for direct ATS monitoring; `atsApi` holds the per-provider URL templates. Full execution rules are in `references/search-execution.md`.

## Source reliability tiers

Lead with the reliable tier; treat the rest as best-effort and never let a flaky source block the run.

- **Tier 1 — official ATS APIs** (Greenhouse/Lever/Ashby): plain HTTP, no browser, clean salary + full JD. Used for the watchlist sweep and for enriching discovered postings. Most dependable.
- **Tier 1.5 — aggregator API feeds** (Remotive, RemoteOK, Himalayas, The Muse, Jobicy, Working Nomads, Adzuna): plain JSON feeds swept automatically by `scripts/pipeline.py` (`searches[]` entries with `method: "api"`) — no browser work needed from this skill. Titles are pre-filtered client-side; qualifying roles enter the normal cascade and get their real ATS link via `--resolve-ats`.
- **Tier 2 — discovery sources** (hiring.cafe, LinkedIn, Wellfound, Built In NYC, WeWorkRemotely): browser-based or unofficial endpoints; searchable by title across companies. Flakier; capture what you can, then enrich via Tier 1 where possible. WeWorkRemotely sits here (not Tier 1.5) because its site Cloudflare-challenges headless clients — browse its category pages per `references/search-execution.md`.

## Agentic steps

### Self-expanding discovery
When a discovered role scores well (matchPercent >= 75) and its company isn't already in `watchlist`:
1. Resolve the company's ATS provider + slug from the posting URL and add it to `search.json.watchlist` (so future runs monitor it directly).
2. Sweep that company's full board via the ATS API and score any other matching roles.
3. Identify 1–3 *similar* companies (same space, competitors, or shared investors — use WebSearch sparingly) and note them as watchlist candidates in the briefing for the user to approve, rather than auto-adding.

### Skill-match assessment
Shows, per role on the board, how the candidate's resume skills/experience line up with what the JD asks for. **Done by an LLM once per role, then cached** on the role as `skillMatch` in `jobs.json` — never recomputed on later runs (the pipeline dedups, so a role is "pending" exactly once). An assessment is never deleted by a pipeline run: when a role's JD changes under it (re-seen posting, re-enrich, browser enrichment), the assessment and the score it produced are kept and the role is flagged `reassessSuggested: true`, which puts it back in the pending list for a deliberate re-assessment.

1. `python3 scripts/skill_match.py --list-pending` prints the roles that need assessing — those with no `skillMatch` yet, plus those flagged `reassessSuggested` because their JD changed (id, company, title, location, trimmed description). If empty, skip this step.
2. Spawn a subagent **pinned to the Sonnet model** (`model: "sonnet"` on the Agent/Task call — do NOT rely on the session's selected model). Give it the output of `python3 scripts/skill_match.py --context` (the profile's skills, the resume summary, and `portfolio`: the candidate's shipped projects, each with a lead, description, headline result and technologies) and the pending roles' descriptions. For many pending roles, batch them (~20–30 per subagent call) to amortize the resume context; the one-time backfill of a full board may take several batches.
3. The subagent returns, per role, `{"id", "matched": [...], "gaps": [...], "rationale": "..."}` where **matched** = skills/experience from the profile **or the portfolio** the JD asks for (allow sensible synonyms — "Postgres"≈"PostgreSQL" — and transferable experience), and **gaps** = skills the JD requests that neither the profile nor the portfolio covers. A portfolio project is real, shipped evidence: when one covers a JD ask, cite it by name with its proof (e.g. "JD 'run large-scale migrations' — matched by ESP Migration Agent: 4,255 of 4,255 contacts reconciled on a live run"), and do not list that ask as a gap. Use only what the portfolio entry says; never infer a skill it does not state. Keep `rationale` to one sentence. Return strict JSON only.
4. Write the results to a temp file and merge with `python3 scripts/skill_match.py --apply <file> --model sonnet`. It stamps each with the model + date and writes `jobs.json` atomically.

To refresh after the resume/skills change, `--list-pending --all` re-lists everything for a forced re-assessment. Never put an LLM call inside `scripts/pipeline.py` — that stays deterministic and token-free.

Roles with thin descriptions can be upgraded first with `python3 scripts/pipeline.py --reenrich` (refetches full JDs for roles that have a Greenhouse/Lever/Ashby `atsUrl`, rescores, and flags their cached `skillMatch` stale so they re-assess on the fuller text). LinkedIn/source-only roles have no ATS url and can't be re-enriched this way — use browser enrichment (below) for those.

### Browser enrichment (source-only roles)
LinkedIn / hiring.cafe roles have no ATS API behind them, so their full JD must be read from the posting page via Claude in Chrome. This is the mechanics behind **run-order step 5** (the capped, throttle-aware LinkedIn fallback that runs every day after the ATS-first pass) and is also the same procedure for an **on-demand backfill** of the existing board. Work highest-value first and stop anytime.

1. `python3 scripts/web_enrich.py --list-pending --limit N [--source linkedin|hiringcafe]` prints the pending roles (source-only, thin description, with a link), sorted by matchPercent. In the daily run, `N` = {enrichCap} and `--source linkedin`; for an on-demand backfill you can raise the limit or use `--source all` to include hiring.cafe and other hosts.
2. For each row, open its `url` in Claude in Chrome and read the posting. Requires the user to be signed in to LinkedIn in that browser. Extract the full job description text and, if shown, salary, location, and posted date. If the posting is expired/removed or behind a wall, skip it — do not invent content. Space the visits out, and obey the stop-on-throttle rule — on any throttle signal, stop, apply what you have, and move on.
3. Assemble results as JSON: a list of `{"id", "fullDescription", "salaryMin"?, "salaryMax"?, "location"?, "postedDate"?}`. Write to a temp file and merge with `python3 scripts/web_enrich.py --apply <file>`. It rescores, flags the role `enrichedVia: "web"`, and marks any cached `skillMatch` stale (`reassessSuggested`) so the role re-assesses without losing the existing assessment. A throttle that cuts the pass short just means fewer ids in the file — the apply is partial-safe, and the rest stay pending for the next run.
4. Run the skill-match assessment step afterward so the freshly-enriched roles get matched on their full text.

Notes: this is browser/LLM work, so it costs tokens and is best-effort — LinkedIn may rate-limit, and older postings are often gone. The daily {enrichCap} cap keeps the per-run cost and throttle exposure bounded; a larger backfill is best done in batches. `scripts/web_enrich.py` does only the list/apply I/O; the browsing and extraction are done by Cowork via Claude in Chrome. ATS-hosted roles are deliberately excluded from this list — they are the cleaner `--resolve-ats` / `--reenrich` path and never need the browser.

### Company briefs
For the top {topN} new roles by matchPercent, write `data/briefs/{role-id}.md`: company one-liner, stage/funding, recent news, product & who the team serves, tech stack if discoverable, and 2–3 talking points connecting the role to {candidate}'s background. Use WebSearch; never fabricate — mark unknowns "Not found". Keep each brief to ~1 page.

### Self-tuning matching
Read `state.json`. Look for patterns in what the user applied to vs. hid vs. starred (e.g., consistently hiding a domain, salary band, role family, or company stage). Draft concrete proposed edits to `profile.json.matching` (e.g., "add X to descriptionSkips", "raise salaryTarget", "demote domain Y"). Append each proposal with a timestamp and rationale to `data/tuning-log.json` and surface them in the briefing as suggestions. Only apply a change if the user confirms — never rewrite `profile.json` silently.

## Daily run behavior

Quality over quantity. On quiet days produce a short briefing with a few roles or zero — never pad with older listings. Only genuinely new postings from the past 24 hours.

## Reference files

- `references/search-execution.md` — per-platform execution, ATS API fetch, URL capture, outreach/JD capture.
- `references/scoring-and-filters.md` — skip rules, salary rule, location rule, match scoring, self-tuning inputs (these rules are implemented in `scripts/pipeline.py`; the doc is the spec of record).
- `references/output-schemas.md` — jobs.json schema (incl. the `skillMatch` block), inbox finds schema, the local pipeline/board model, search-log schema, morning briefing format.

Helper scripts: `scripts/pipeline.py` (deterministic ingest; `--reenrich` to refetch ATS JDs), `scripts/skill_match.py` (skill-match I/O: `--list-pending` / `--context` / `--apply` / `--stats`), `scripts/web_enrich.py` (browser-enrichment I/O for source-only roles: `--list-pending` / `--apply` / `--stats`), `scripts/serve.py` (board server), `scripts/render.py` (board HTML).
