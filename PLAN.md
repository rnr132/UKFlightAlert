# Phase 1 Plan — Flight Deal Scanner

Status: **awaiting approval**. No code written yet.
Written 2026-08-27, after verifying the API surface against current docs.

---

## 1. Corrections to the brief

Three things in `Brief.md` are out of date. Two are cosmetic; one is architectural.

| Brief says | Actually | Impact |
|---|---|---|
| "~300 requests/minute on the calendar endpoint" | **60/min** default since Jun 2024; `429` + timed block on burst | **Architectural** — see §2 |
| `map.aviasales.com/prices.json` is the best "everywhere" call | Superseded by `/aviasales/v3/grouped_prices` | Endpoint choice; `no_visa`/`need_visa` flags don't survive the move, which affects Phase 2 visa filtering |
| `search_by_price_range` at top level | Moved to `/aviasales/v3/` namespace | Path only |

**Not verified:** actual response shapes. That needs a live token. Handled in §6 step 1 — shapes get confirmed before the storage layer is written, not after.

---

## 2. Endpoint choice — settled empirically against live data (step 1 complete)

The 60/min limit decides the *shape* of the call:

| Approach | Calls | Time @ 60/min |
|---|---|---|
| Per-route (`month-matrix`, one call per origin x dest x month) | ~16,200 | ~4.5 h |
| All-destinations (`destination=-`, one call per origin x month) | 108 | ~2 min |

~150x. The per-route form would run 4.5 hours nightly against a 6-hour job ceiling, with no headroom for retries.

**Which endpoint gives that all-destinations shape was not what the docs suggested.** Both candidates were run live against `LON`/September 2026:

| | `/v1/prices/cheap` (`destination=-`) | `/aviasales/v3/grouped_prices` |
|---|---|---|
| Coverage | **372 destinations, one call** | 85 distinct destinations across 324 date-keys — one fare per *day*, picking the single cheapest route across everywhere combined |
| Verdict | **This is the real "everywhere" endpoint** | Not an everywhere endpoint at all — it's a "best deal today" feed. Wrong shape for a route matrix. Dropped from the sweep. |

**Decision: `/v1/prices/cheap` is the sweep endpoint.** `grouped_prices` isn't used going forward — noted here rather than deleted from memory, in case a future "today's single best deal" feature wants it back.

**Two further things the live response revealed, neither guessable from docs:**

- **No endpoint ever reports which airport a fare departs from — not even when querying the `LON` metro code.** Checked all 372 tickets across all fields: no `origin_airport`, no `origin` field, at all. This broke the original origins decision — see §3.
- **`one_way=true` is silently ignored** on both `/v1/prices/cheap` and `/v1/prices/direct` — tested empirically, not assumed from docs. Every ticket came back round-trip regardless of the parameter. Getting real one-way data would mean a per-route endpoint, i.e. reintroducing the ~16,200-call problem this section exists to avoid. This broke the original trip-type decision — see §3.

**Auth: `X-Access-Token` header, never the `token` query param.** A token in a query string lands in every logged URL, permanently, in a public repo. See §5.

### Call budget, revised for 10 origins (§3) x round-trip only (§3)

- Nightly (months 0-6): `10 x 7` = **70 calls**, ~1.4 min @ 50/min
- Weekly tier (months 7-18): `10 x 12` = **120 calls**
- Worst night (both tiers): **190 calls**, ~3.8 min

Lower than the original 228-call estimate, despite querying 10 origins instead of 6 — dropping one-way outweighs the added London airports.

---

## 3. Decisions locked

| Question | Decision | Why |
|---|---|---|
| Origins | **Revised in step 1.** Query `LHR` `LGW` `STN` `LTN` `LCY` directly, plus `MAN` `BHX` `EDI` `GLA` `BRS` — 10 origins, no metro code | The live response never reports which airport a fare used (§2), so the original "query metro, store the airport returned" plan had nothing to store. Only way to get airport granularity is to make it explicit in the request. Costs 4 extra calls/sweep — trivial |
| Destinations | All via `destination=-`; mark a core subset from `/v1/city-directions` | Curation can't discover the deal you weren't looking for |
| Horizon | Rolling 18mo; months 0-6 nightly, 7-18 weekly | Far months barely move and have thin cache data |
| Trip types | **Revised in step 1.** Round-trip only for Phase 1 — `one_way` is silently ignored by both everywhere-shaped endpoints, confirmed live | Round-trip is what the brief already said families actually book. One-way at full-universe scale needs a per-route endpoint, reintroducing the call-volume problem §2 exists to avoid. Revisit only if a bulk one-way source turns up |
| Detection basis (year one) | Lead time (`depart_date` minus `observed_at`), not calendar-month seasonality — see §4 | Four weeks of history covers many future months once each, never the same month a year apart. A seasonal percentile needs ~12 months minimum; lead-time comparison ("has this dropped against its own recent trend?") is what four weeks can actually support. Additive later, not a rewrite — seasonal comparison gets bolted on as a second detector once a year of history exists, using the same stored columns |

---

## 4. Storage schema

**Layout: append-only daily deltas, compacted periodically — not in-place monthly rewrite.**

Originally planned as one Parquet file per month, rewritten nightly. Dropped: Parquet is compressed binary, so a one-row change produces a globally different file, and git cannot delta that. Rewriting 18 month-files nightly would commit 18 fresh blobs every night regardless of how few rows actually changed — on the order of a gigabyte of git history a year, the exact bloat this design is meant to avoid.

Instead:
- Each sweep writes a small `data/deltas/YYYY-MM-DD.parquet` — only the rows that changed that night, across all months.
- A periodic compaction step (weekly) folds deltas older than a few days into the per-month files under `data/monthly/YYYY-MM.parquet`, then deletes the folded deltas.
- Git stores each small delta once, forever. Only the infrequent compaction commits touch the bulkier monthly files.

Row schema, same for deltas and compacted monthly files — **revised against the real `/v1/prices/cheap` payload confirmed in step 1**, not the originally assumed shape:

```
origin_airport  str    # the literal airport queried ("LGW") — no longer
                        # derived from the response; see §3, origins
destination     str
depart_month    str    # YYYY-MM  <- partition key on the compacted files
trip_type       str    # round_trip only for now; column kept so adding
                        # one-way later (§3) needs no schema migration
price_gbp       float
depart_date     date
return_date     date
flight_number   str
airline         str
expires_at      ts     # cache-freshness signal the API actually returns
observed_at     ts     # when our sweep saw it
```

Two fields from the original draft are gone because the live payload never contains them: **`transfers`** (no such field on any of 372 test tickets) and **`origin_query`** (redundant now that origin is queried as a literal airport, not a metro code needing disambiguation). **`found_at` became `expires_at`** — there is no "when Aviasales cached this" field on this endpoint; `expires_at` is the closest real signal to staleness the response provides, so the schema uses what's actually there rather than a name invented in advance.

**Why this satisfies "cheap percentile query later":** the compacted monthly files stay partitioned by `depart_month`, so scoring reads one file and filters two columns. Deltas exist for git efficiency, not query efficiency — Phase 2 queries compacted files, backfilled with the last few days of uncompacted deltas when it needs to be fully current.

**Change detection:** hash the price-bearing fields per `(origin_airport, destination, depart_date, return_date, trip_type)`; write a row to the day's delta only when the hash differs from the last known value.

**Retention and rollup — keep the shape of the distribution, not its average.** Per the brief: 120 days raw, then roll into summaries. A rollup that keeps only mean and count throws away exactly what a bargain-hunting tool needs — the cheap end of the range — and it can't be reconstructed later once the raw rows are gone. The weekly rollup instead keeps, per `(route, depart_month, lead_time_bucket)`: **min, p05, p25, p50, and observation count.**

**Dedup rule for Phase 2, locked in now:** the cache reflects search *volume*, not availability — a viral fare gets searched thousands of times, and naively counted, would make a real deal look "normal" the more real it is. With one sweep per route per night, `(route, price, date(observed_at))` is already close to naturally deduped; the rule matters more if sweep frequency ever increases, so it's recorded here rather than assumed obvious later.

`expires_at` and `observed_at` answer different questions even though neither is the "when Aviasales first cached this" field originally planned: `expires_at` is the API's own signal for how fresh *this specific* cached price is, `observed_at` is pipeline health — whether our sweep ran and saw data at all. Collapsing them loses the ability to tell a stale API from a broken sweep.

**Note for year one:** the lead-time detection basis locked in §3 needs nothing further from this schema — `depart_date` and `observed_at` are both already columns above, so "days until departure" is just their difference. No extra field, no code decision deferred, nothing to remember to add later.

---

## 5. Lifted from PATTERNS.md

Taken directly: thin YAML / logic in `scripts/`, `workflow_dispatch` alongside cron, off-the-hour cron, step-scoped env-injected secrets, the empty-tree commit guard, `git pull --rebase --autostash`, `timeout-minutes`, single bot identity, UTC-stamped commits, one `requirements.txt`, one pinned Python (3.12), pinned deps.

**Fixed here rather than repeated:**

- **§2 log dump.** The Watchlist prints 2000 chars of raw output to a world-readable log on parse failure. Same trap here is worse — the token is a request parameter. Mitigations: header auth, plus a `redact()` helper every error path goes through, plus truncated dumps to a *file artifact* not stdout.
- **§4.4 silent gaps.** Marked "not yet done" there. Built in from day one: on startup, check the newest `observed_at` and warn loudly if the gap exceeds expected cadence. Every run also logs a one-line heartbeat — rows written, routes covered, cheapest fare seen — committed alongside the data. Four weeks of accumulation with a silent hole is four wasted weeks; a heartbeat makes a broken run visible on day two, not day twenty-eight.
- **§4.3 no failure notification.** README will say to confirm per-account Actions failure email is on.
- **§4.2 unpinned actions.** Recommend pinning to SHA this time. Cheap now, annoying to retrofit.

---

## 6. Build order

Dry-run first, deliberately — the brief lists it as deliverable 6, but it's the thing that de-risks everything else.

1. ~~`config/sweep.yaml` + `--dry-run` against one origin.~~ **Done.** `prices/cheap` vs `grouped_prices` compared against live data; `prices_cheap` won, and the origins/trip-type decisions in §3 were revised based on what the real response actually contained (§2).
2. ~~`scripts/storage.py`~~ **Done.** Verified end-to-end against the real captured step-1 response (change detection, delta write/append, compaction, rollup) — not synthetic data. Two implementation choices the original schema didn't specify, recorded here rather than left implicit in code:
   - **A `data/index/latest.parquet` state file**, committed like everything else, tracks the last known price hash per `(origin_airport, destination, depart_date, return_date, trip_type)`. Needed because a fresh Actions checkout has no other memory of "what changed since last night" — without it, every row would look new on every run, defeating changed-rows-only storage entirely.
   - **`lead_time_bucket` uses 30-day buckets** of `depart_date − observed_at`. PLAN.md §4 said to keep lead time; it didn't say at what resolution. 30 days balances rollup file size against how finely year-one detection (§3) can later distinguish "6 weeks out" from "10 weeks out."
3. ~~`scripts/sweep.py`~~ **Done.** Real sweep loop verified against a live single-origin run (`LHR`, 7 months, 1,505 rows, 0 failures) before touching the full set, per the brief. Idempotency confirmed live too: an immediate re-run against the same data reported `changed=0` across all 1,505 rows. Retry/backoff behaviour (429 + `Retry-After`, persistent 5xx giving up cleanly, non-retryable 401 not retried at all, network errors) verified against simulated failures rather than assumed. One design choice not specified upstream, recorded here: **far-months tier runs on Sundays** (`far_sweep_weekday: 6` in config) — nothing upstream said which day, so this is the concrete pick.
4. ~~`.github/workflows/sweep.yml`~~ **Done.** `37 3 * * *`, `contents: write`, commit guard, rebase, timeout — all lifted from PATTERNS.md as planned. One thing found and fixed only while building this step: `real_sweep()` fetched and ingested data but never called `compact_deltas()`/`rollup_stale()` — if the workflow just ran `sweep.py` nightly, deltas would have accumulated forever with nothing ever folding them, quietly reintroducing the git-bloat problem the whole delta design exists to prevent. Both now run unconditionally at the end of every sweep (no-ops on data too fresh to touch). Also pinned `actions/checkout` and `actions/setup-python` to commit SHAs rather than moving tags — §4.2's fix, applied instead of repeated.
5. ~~`README.md`~~ **Done — Phase 1 complete.** Token setup, the 60-day disable gotcha (resolved, not just noted — see the updated risk above), the per-account failure-email setting, and the "weekly signal, not real-time alert" framing.

Small commits throughout.

---

## 7. Risks

- **The four-week cost of a schema mistake.** A wrong schema isn't found until scoring, by which point the history is wrong. This is why step 1 stops for inspection.
- **60-day inactivity disable — resolved while writing the README (step 5), was an open guess here.** The guess above was backwards: bot/`GITHUB_TOKEN`-authored commits do count as repo activity and reset the clock, confirmed against GitHub's community docs rather than assumed. Since `heartbeat.jsonl` grows on every run, the workflow commits every single night regardless of whether any price changed — in normal operation this is self-sustaining. The real residual gap: a missing/expired token makes `load_token()` fail before anything touches `data/`, so that specific failure produces *no* commit at all — the one path that could compound toward the 60-day disable if unnoticed for two months. README §"Scheduling gotchas" carries this, and recommends turning on GitHub's per-account Actions-failure email as the actual defence.
- **Cache depth on thin routes.** Some `(origin, destination, month)` cells will never get enough observations to support a percentile. Phase 1 should mark observation counts so Phase 2 can refuse to score them, rather than scoring them badly.
- **Data is 2-7 days stale by construction.** Constrains the product promise, exactly as the brief says. A genuine mistake fare dies in hours, well inside that latency, so this can never be a flash-deal alerter — only structural cheapness (capacity dumps, new routes, off-peak) survives long enough to still be true when someone reads the alert. Frame it that way in the README (weekly, no urgency language) before Phase 2 exists to contradict it.
- **Twelve months, not four weeks, until "is this cheap for the season" is answerable.** The four-week accumulation in the brief builds a real baseline for lead-time comparison (§3), but not for seasonal comparison — that needs a full year, because it requires having seen a given month before. Worth saying plainly so year one isn't read as a shortfall against a bar the design never targeted.

---

# Phase 2 Plan — Deal Detection

Status: **built and verified against synthetic scenarios** (2026-08-29). Real
data can't exercise the flag logic yet — see the eligibility note below —
but every branch of the algorithm has been checked against constructed
cases, and the whole pipeline runs clean against real production data,
correctly finding nothing.

Scoped to detection only, not delivery — an explicit choice, not a default:
asked which half of "output" to build first, and detection was picked so
it's ready to tune the moment enough real history exists, rather than
being designed only after the wait is already over.

## What it does

For every flight whose price changed *tonight* (this is deliberately not
"every flight, every night" — a flight whose price didn't move can't
possibly be a new low it wasn't already yesterday, so re-checking it is
wasted work against the brief's "cheap query" goal):

1. **Eligibility gate:** skip it unless it's been observed on at least
   `detection.min_observations` (5) distinct nights. Directly implements
   the plan already recorded in this file's Risks section above — "Phase 1
   should mark observation counts so Phase 2 can refuse to score them."
2. **Flag condition, both required:** tonight's price is a genuine new low
   for that exact flight (same route, same date, same trip type) **and**
   at least `detection.drop_pct_threshold` (15%) below its own recent
   median. Either alone is too weak — "always cheap" would flag forever on
   new-low alone; "slightly cheaper than usual" would flag on the % test
   alone without being a real low.
3. **Output:** `data/flags/YYYY-MM-DD.jsonl`, one line per flag, only
   created on nights with something to say (mirrors `write_delta()`'s
   "empty result is valid, don't write an empty file" convention). Nothing
   gets sent anywhere — this is a record, not an alert.

Verified against constructed scenarios (real data has no eligible route
yet): a genuine 29%-below-median new low flagged correctly; a new low that
was only 12% below median correctly did not flag; a route with a huge drop
but only 3-4 observations correctly did not flag despite the drop size —
the eligibility gate held even under a strong incentive to fire.

## One empirical check done before committing to this design

The whole "compare a fare against its own recent trend" idea only works if
the API keeps returning the *same specific flight* night after night,
rather than jumping between different dates within a queried month. Tested
directly rather than assumed: a fresh live fetch matched an existing index
key on **96% of returned flights**. The signal is real, not a nice idea
sitting on top of noise.

## What changed in storage.py to make this possible

The index (`data/index/latest.parquet`) previously tracked only the latest
price hash per key. It now also tracks `observation_count`, `first_seen`,
`last_seen` — updated for *every* key touched by a sweep, changed or not,
which is what makes "seen on N distinct nights" a real counted fact rather
than a proxy for "the price happened to move N times." An index written
before this existed migrates automatically: missing columns backfill to
`observation_count=1` (conservative — undercounts real history, never
overcounts) rather than requiring a one-off backfill script.

**Real consequence worth knowing:** this was added on 2026-08-29, after
three real sweep nights had already run. The migration doesn't credit
those pre-existing nights — every key's counter effectively restarts from
the day this shipped. The 5-night eligibility gate is about 2-3 days later
in practice than it would have been if this had been built in from day
one. Not a bug, just the honest cost of adding this after the fact rather
than up front.

`storage.load_full_history()` is new too — the first thing that needed a
flight's complete history regardless of whether it's sitting in an
uncompacted delta or an already-folded monthly file, since nothing before
detect.py needed to read both shapes at once.

**A real bug caught by testing before it shipped:** `.values` on a
timezone-aware pandas Series silently strips timezone-awareness — found
because the extended test suite compared `first_seen` against `last_seen`
and got a tz-naive-vs-tz-aware crash, not because it was spotted by
inspection. Fixed by assigning the Series directly instead of `.values`,
and by making every new timestamp column explicitly tz-aware from
construction rather than letting pandas infer a dtype that a later parquet
round-trip could silently degrade.

## A second real bug, found only after real flags fired (2026-08-31)

`observation_count` incremented once per **sweep run**, not once per
**calendar night**. On 2026-08-29, three runs happened on the same UTC day
— one scheduled, plus two of mine (a local test and a manual
`workflow_dispatch`, both while building this feature) — and every LHR key
that already existed got incremented twice for what was really one day.
Two routes (`LHR→YOW`, `LHR→VLC`) rode that inflation to `observation_count:
5` on 2026-08-31 and flagged: both real 15%+ drops, but on a baseline that
was really 4 independent nights, not 5.

**Fix:** `filter_changed()` now checks whether a key's `last_seen` is
already stamped with today's date before incrementing — a same-day rerun
(retry, manual verification) no longer double-counts. Verified against the
exact real scenario (three timestamps on one day, then a genuine next day)
before trusting it.

**Correcting the already-inflated data was only possible approximately, and
that limit is worth recording plainly.** The two flagged keys were
verifiably part of the original migration baseline (`first_seen: NaT`), so
decrementing them from 5 to 4 is exact. But finding *every* similarly
affected key ran into a real structural limit: changed-rows-only storage
never records "checked, price unchanged" — only price changes get written
anywhere — so there's no stored trace of which specific keys were touched
by *both* Aug-29 runs versus touched by only one, or not at all that day.
Both produce indistinguishable final counts. Resolved in the safe
direction rather than left unresolved: every LHR baseline key
(`first_seen.isna()`) had its count decremented by 1, floored at 1 (so
keys never touched since the baseline, correctly still at 1, are
untouched). This may delay a handful of genuinely-unaffected routes by one
extra night before they're eligible — a small, harmless cost, chosen
deliberately over the alternative of leaving some routes wrongly eligible
a night early, which is the actual failure this whole fix exists to
prevent. 1,808 LHR keys were touched by the correction; 899 of them had
already reached `observation_count: 5` and are now correctly back at 4.

## detect.py: don't re-flag a route that only ties its own last flag (2026-09-05)

Found by checking observation counts, not by a report of anything broken:
`LCY→BRE` flagged on both 2026-09-03 and 2026-09-04 at the identical
£239 — because `_price_hash()` includes flight number and airline, a
*different* flight now selling the same fare still counts as "changed"
and gets re-evaluated, and the flag condition was "price ≤ historical
min," which a tied price satisfies. Harmless for storage (a genuinely
different flight is worth recording), wrong for detection — the same
route would have shown up twice in one weekly digest looking like a
copy-paste error.

**Fix:** the index gained a `flagged_min_price` column, stamped with the
price whenever a route flags. A route only re-flags if it beats that
price — strictly, not ties it. `storage.load_index()`'s migration path
backfills `NaN` (never flagged) for any index written before this column
existed, consistent with how `observation_count`'s own migration works.

**Corrected the real historical record, not just the code, since nothing
had been emailed yet:** replayed all 55 real flags in chronological order
against the corrected rule. 54 would still have fired; the Sept-4 BRE
repeat wouldn't have, so it was removed from `data/flags/2026-09-04.jsonl`
and `flagged_min_price` was backfilled for all 54 genuine keys from their
real flag history — not just reset to NaN and left to re-derive slowly,
which would have let BRE (and anything else already flagged at its true
best price) re-flag once more on the next unrelated flight-number change
before the fix could take effect.

Verified against the exact reproduction before touching real data: first
genuine drop flags and records the price; the same price under a
different flight number does not re-flag; a genuine further drop does,
and updates the recorded price down again.

**The fix didn't survive contact with a real second run, and only
re-verifying on real infrastructure caught it.** `filter_changed()`
rebuilds an index row for *every* key touched by a sweep — needed so
`observation_count`/`last_seen` stay correct whether the price changed or
not — but that rebuild only carried forward the columns it already knew
about. `flagged_min_price` was added to `load_index()`'s schema but never
added to this reconstruction, so the very next time *any* sweep touched an
already-flagged key (which is virtually guaranteed — `destination=-`
returns most of the route universe on every call), its `flagged_min_price`
silently reset to NaN. A manual verification run right after deploying the
first fix reproduced exactly the bug the fix was meant to prevent: 20 of
the 54 backfilled keys got wiped and immediately re-flagged at their tied
price, plus the already-fixed BRE case came back too, for 21 fresh
duplicates in one run. The unit tests passed throughout, because none of
them simulated a key being touched by an *unrelated* ingest between being
flagged and being re-evaluated — a real gap in test coverage, not a flaw
in the tests that existed.

**Real fix:** `flagged_min_price` added to `filter_changed()`'s merge and
carried forward unchanged in the rebuilt row — it's detect.py's state, not
something this function should ever modify. A regression test now
specifically reproduces "flagged, then touched again by an unrelated
ingest" and confirms the value survives.

**Corrected the real data a second time**, more thoroughly this time:
rebuilt the entire genuine-flag picture from scratch by replaying all 83
accumulated flag entries (55 original + 29 from the buggy verification
run) in chronological order — 62 genuine events across 61 distinct keys
survived, 21 redundant entries removed, `flagged_min_price` rebuilt
cleanly from that corrected history rather than patched incrementally.

## Delivery — email digest (scripts/notify.py, 2026-09-01)

Built after Telegram was ruled out and email was chosen directly (no
Discord group already in use; WhatsApp's official API breaks the brief's
zero-cost constraint). Weekly, not per-night — the project had already
committed to "weekly signal, not real-time alert, no urgency language" in
README.md and this section before any delivery mechanism existed, and a
per-night email would have quietly contradicted that.

- Reads the last 7 days of `data/flags/*.jsonl`, plain-text template, no
  LLM involved anywhere.
- Skips silently on a non-digest-day or a quiet week — same convention as
  `write_delta()`/`write_flags()`.
- `notify.digest_weekday` matches `far_sweep_weekday` (Sunday) — one
  predictable weekly rhythm for the whole system rather than two.
- Recipients and the SMTP password are env vars only
  (`SMTP_PASSWORD`/`NOTIFY_RECIPIENTS` — see the 2026-09-17 entry below for
  why `SMTP_USER` is gone) — real people's email addresses can't live in
  this public repo's committed config, unlike everything in
  `config/sweep.yaml` so far.

**Verified without ever sending a real email:** the 7-day window
correctly excludes a flag from 9 days back while including ones from
4-6 days back; missing credentials and empty recipients both fail loudly
before any SMTP connection is attempted, not partway through; a
non-digest-day with `--force` still builds the digest correctly.

**Deliberately not wired into the automatic pipeline yet.** Per the plan
agreed before building: one real test email needs to go to an address the
user chooses (most likely their own) for format review — the same
"verify against one origin before the full set" principle applied to
delivery — before this touches the real recipient list or the nightly
workflow.

**Reworked 2026-09-10, after the first real week put 140 fares in the
digest at the 15% bar.** `drop_pct_threshold` raised to 0.20 (detect.py
picks it up for future flagging; `build_digest()` also filters to the
same bar, so it reshaped the existing record straight away — 140 → ~80 in
the 7-day window). The digest now groups by the destination's continent,
sorts by drop size (largest first) within and across groups, and leads
each entry with the place in English — `scripts/places.py` resolves an
IATA code to `City, Country` via `airportsdata` + `pycountry_convert`,
both bundled offline data so the no-network rule still holds; three metro
codes (`BUH`, `TCI`, `BAK`) need a manual override, unknowns fall through
to the raw code under "Other" rather than crashing. Then `min_trip_nights` (2) added on 2026-09-10 as well — same-day and
next-day round trips aren't leisure fares, so `detect.py` skips them and
`build_digest()` filters them out of the existing record (11 flags,
including what had been the 62% Geneva headline, a 1-night trip). Then grouped region -> destination (2026-09-10): every flagged fare to
one place sits under a single heading, repeat flags of the same itinerary
collapsed to the latest/lowest, dates shown as `1-Oct-26`, trip length in
place of the redundant `round_trip` label. Still likely needs a hard entry
cap or per-recipient region filtering before it goes live — noted, not built.
- **Retention-boundary interaction, unresolved by design.** A far-tier
  flight swept for close to its full ~19-month life could have early
  history rolled into a weekly summary (`data/rollups/`) before it's ever
  close enough to flag — `detect.py` only reads raw history
  (`load_full_history()`), not rollups. For now this just means a shorter
  comparison window for such a flight, not a wrong one. Revisit only if
  this turns out to matter in practice.
- **Tuning `min_observations` and `drop_pct_threshold` against real
  signal** — both are config values precisely so this doesn't need a code
  change once there's enough real history to know whether 5 nights and
  15% are the right numbers.

## Delivery sender: Gmail/Yahoo search abandoned, Resend chosen (2026-09-17)

The provider search recorded above (2026-09-01) picked Yahoo as the sender
because it had no *structural* blocker, only an aging wait. That wait
turned out to be the wrong axis to have optimized for. Two different
anti-abuse gates were hit back to back in practice: Gmail rate-limited
*creating* a new account after several attempts in one week (TODO.md,
observed before 2026-09-01), then Yahoo's fraud heuristic on *app-password
issuance* for a new-looking account stayed unresolved for two-plus weeks
with no published timeframe and no way to check progress — still stuck
when raised again on 2026-09-17.

Both gates are checking the same thing: is this a human signing up for a
mailbox. That was never the actual shape of the problem — a script
emailing a fixed small list weekly isn't a human opening an inbox, and
every consumer webmail provider's fraud model is tuned to be suspicious of
exactly that mismatch. The fix isn't a more patient wait for a better
consumer account; it's a tool built for programmatic sending in the first
place.

**Switched to Resend** (free transactional-email tier: 3,000/month,
100/day, SMTP relay included, no card required). Checked live against
Resend's current SMTP docs rather than assumed: host `smtp.resend.com`,
port 587 with STARTTLS — the same connection shape `send_email()` already
used, so the TLS handshake code is untouched. One real incompatibility
with the old Gmail-shaped code: Resend's SMTP username is always the
literal string `resend`, decoupled entirely from the `From:` address,
whereas the Gmail model conflated "login identity" and "sender identity"
into a single value (`SMTP_USER`, used for both). `notify.py`,
`config/sweep.yaml`, and `.env.example` are updated for this split:
`smtp_username` and `from_address` are now separate config fields, and
since neither is secret (the from address is the visible sender on every
email regardless), only the API key stays in `SMTP_PASSWORD`.
`sender_env_var`/`SMTP_USER` are retired — nothing meaningful belongs in
them under this model.

The trade for losing Yahoo's "no structural blocker, just wait" property:
Resend needs a verified sending domain, i.e. one-time DNS changes on
`rohit-nair.com` — see TODO.md for the exact remaining steps. Slower to
describe than "wait," but bounded and self-directed rather than an
unbounded wait on someone else's fraud model — and it was available the
entire time the Yahoo wait was running.

**Not verified end-to-end with a real send yet.** That needs the domain
verification and an API key, both human steps — account creation and DNS
edits aren't things to automate, so they're recorded as the remaining
checklist in TODO.md rather than done here. `notify.py`'s send-path logic
otherwise carries forward unchanged from its 2026-09-01 verification (same
`smtplib`/STARTTLS flow, same fail-loudly-on-missing-credential guard at
startup) — only the provider-specific values moved.

**Update, same day:** domain verified, API key generated, real test send
succeeded on the first attempt — full chain (Namecheap DNS → Resend →
SMTP relay → inbox) confirmed live, not just mocked.

## Digest redesign: HTML + 25% bar (2026-09-17)

The first real test send (plain text, 20% bar) landed with 47 flags / 43
unique itineraries — too plain and too long. Two changes, both requested
directly rather than inferred:

**1. Threshold 0.20 → 0.25.** Checked against the real 7-day window
before picking a number rather than guessing: 47 flags/43 unique at 20%,
31/29 at 25%, 16/16 at 30%, 11/11 at 35%. 25% was the ask; the others are
recorded here in case 29 still reads as too many once seen rendered.
`_prepare_digest()`'s filtering is unchanged in mechanism from the
2026-09-10 change — config value only, reshapes the existing record at
render time, no data migration.

**2. Plain text → HTML, with a text/plain part kept alongside it, not
replaced.** `send_email()` now sends `multipart/alternative`
(`text/plain` first, `text/html` second — RFC 2046 has the client render
the *last* part it understands, so this prefers HTML where supported and
still degrades cleanly on clients/screen readers/settings that don't want
it). Layout: table-based with inline styles throughout, not CSS
grid/flexbox — the one layout approach that survives Outlook's Word
rendering engine as well as Gmail and phone mail apps. No remote images or
web fonts, so nothing for image-blocking to break and nothing to fail to
load; a system font stack renders natively everywhere instead. Deal cards
grouped region → destination → fares, same tree `_prepare_digest()` already
built for the text version — one shared data-preparation function feeding
two renderers, so text and HTML can never disagree about which fares
qualify. Drop-% badges are tier-coloured (blue 25–34%, green 35–49%, amber
"🔥" 50%+) so magnitude reads at a glance, not just from the number.

**A real bug found only by looking at it, not by reading the code:** the
first render used a hard-coded `width="600"` table. Fine on a wide preview
pane; on a real phone width (checked at 375px, the size that matters most
since most email gets read on a phone) it overflowed instead of shrinking,
cutting the discount badge off the right edge entirely behind a horizontal
scrollbar. Fixed to `width="100%"` with `max-width:600px` — fluid up to a
cap rather than fixed — and re-checked at both 375px and desktop width
before trusting it. This is exactly why the visual check happened in an
actual browser rather than from reading the generated markup.

**A second, smaller bug fixed in the same pass, found while refactoring
rather than by symptom:** the subject line and `flags_count` used
`len(flags)` — every flag record read from the 7-day window — not the
count of unique itineraries actually shown after filtering and collapsing
repeats. Harmless while the threshold was stable (today's 43 unique
happened to equal 43... actually equalled 47 raw by coincidence of a
stable bar), but silently wrong the moment the threshold changes: old
flags written under a lower bar stay in the JSONL files and would still
be counted in the subject even after no longer clearing the digest's own
bar. `_prepare_digest()` now returns the shown count directly and every
caller (subject line, "N fares" line in both renderers, `run()`'s return
dict) uses that, not a raw flags count.

**Verified:** real 7-day data end to end at the new bar (29 unique
itineraries, matches the pre-computed number above) via `--dry-run`;
non-ASCII place names (e.g. "Türkiye") and the unresolved-destination
fallback (bare code, no dangling formatting — PLAN.md's "Other" case)
both render correctly; the MIME message was parsed back apart (not just
grepped as raw text, which broke on quoted/base64 transfer-encoding) to
confirm true `multipart/alternative` structure, correct part order, and
utf-8 survival; mocked-SMTP login/from/to unchanged from the Resend
verification above. Not yet sent as a real email in this form — that's
next, pending a look at the rendered preview.

## Three more, same day (2026-09-17): 25% → 30%, school-holiday tag, rebrand

**Threshold 0.25 → 0.30**, requested directly rather than off another
volume complaint. Real 7-day window at the time: 16 flags / 16 unique —
already fully unique, nothing left to collapse at this bar (30%+ drops
are rare enough that repeat-flagging the same itinerary within a week
essentially stops happening). 35% was also checked and recorded (11/11)
in case 30 still isn't the number once seen rendered.

**New: `scripts/school_holidays.py`.** Tags a fare when its
`[depart_date, return_date]` falls within ±2 days of a London school
holiday — shown as a small violet pill under the route/dates line,
deliberately a different colour from the drop-% badge so it reads as a
different *kind* of signal (timing, not price). There is no single
"London" term-date calendar — England's ~33 boroughs, plus academies, each
set their own, typically within a few days of one another — so this is
one common-case estimate, which is what was actually asked for ("most
likely"), not a per-school lookup.
- **2026-27 school year: sourced from real, currently-published borough
  term dates** (Bexley, Greenwich, Lambeth, Harrow, Hounslow, Tower
  Hamlets — checked live; they converged on the same or near-identical
  dates rather than needing to be reconciled). Each holiday window is the
  *full calendar gap* between terms (weekends included, not just the
  Mon–Fri closed days) — the more honest definition of "on holiday," and
  it hands the ±2-day tolerance a more generous edge on top.
- **2027-28 school year: extrapolated**, not sourced — no borough
  publishes that far out yet (typically 1-2 years ahead only). Same
  seasonal pattern as 2026-27, weekday-verified so term boundaries land on
  the right days of the week, but flagged inline in the module and here as
  an estimate to revisit once real dates exist.
- Checked against real flag data, both directions: Harare's 13–30 Oct trip
  correctly tags "October half-term"; Faro's 4–11 Nov trip — one day past
  the tolerance window's end (half-term's calendar gap ends 1 Nov, +2 days
  = 3 Nov) — correctly does *not* tag. The boundary is precise, not just
  roughly right.

**Rebrand: "Flight Deal Scanner" → "London Flight Deals" in every
recipient-facing string** (subject line, HTML `<title>`, in-body header,
text-digest header) **and the sender identity** (`from_address` →
`londondeals@flightalert.rohit-nair.com`, new `from_name: "London Flight
Deals"` sent via `email.utils.formataddr` — not hand-built string
interpolation, so a display name with a space is always encoded
correctly). The project's own internal name (this repo, `PLAN.md`,
`README.md`) is untouched — that's a separate thing from what a recipient
sees in their inbox, and only the latter was asked for. Domain-level
DKIM/SPF verification authorizes any local part at `flightalert.
rohit-nair.com`, so the address change needed no new DNS work — confirmed
by construction, to be reconfirmed by the next real test send.

**A judgment call, flagged rather than assumed:** the in-body HTML/text
header was changed to match the new sender name even though only "the
name from which the emails come" was asked for — a `From: London Flight
Deals` envelope opening into a body still headed "Flight Deal Scanner"
would read as a mismatch, not a deliberate two-name design. Easy to
revert if the internal project name was meant to stay visible in the body.

**Verified:** real data end to end at 30% (16, matches the pre-check);
`From:` header parsed back apart to confirm `"London Flight Deals"
<londondeals@flightalert.rohit-nair.com>` — display name in the header,
bare address still passed to `sendmail()` as the SMTP envelope sender,
which are two different things and easy to conflate; browser-checked at
375px again after the changes (not assumed still fine from the last
check). Not yet sent as a real email — next.

**Refined same day: "near {holiday}" → during/before/after.**
`school_holidays.nearby()` now classifies the relation, not just
proximity — "during" is a genuine overlap against the holiday's *real*
window (not the padded one, so this can't blur into a false "during");
"before"/"after" are the two ways a trip can miss the real window but
still land inside the ±2-day tolerance. Display text carries the
distinction ("During October half-term" / "Just before …" / "Just
after …"); the pill itself stays one consistent colour, since only the
wording was asked to change.

Verified two ways: real flag data re-run at the new wording (Hurghada's
post-Christmas trip → "Just after", Harare's Oct trip → "During", both
match a hand-check done before running); and a synthetic boundary sweep,
since the real data didn't happen to contain a "before" case to exercise
that branch directly rather than trust it by symmetry with "after". One
real off-by-one caught in *my own test*, not the code: a trip returning
exactly on the tolerance boundary correctly still counts (inclusive
`>=`), which my first hand-written expectation got wrong before checking
it against actual behaviour.

## places.py: two more metro-code overrides — CHI, ROM (2026-09-17)

Noticed by inspection of the rendered digest, not a report: `CHI`
(Chicago's metro code, spanning `ORD`+`MDW`) sat under "Other" instead of
resolving. Confirmed rather than assumed before fixing —
`airportsdata.load("IATA").get("CHI")` really does return `None`, while
`ORD` and `MDW` individually resolve fine, same shape as the three
existing overrides (`BUH`/`TCI`/`BAK`, §"digest rework" above). `ROM`
(Rome, spanning `FCO`+`CIA`) gets the same treatment — not currently
showing in the digest at the 30% bar, but the same class of gap, fixed
alongside rather than waiting for it to resurface and get re-diagnosed
from scratch. Country/continent strings for both
(`("Chicago","United States","North America")`,
`("Rome","Italy","Europe")`) match exactly what `pycountry_convert`
produces for a real airport in the same country — checked directly, not
retyped from memory.

Verified against real data: `CHI` now renders as "Chicago, United States"
under a new NORTH AMERICA section (the digest's first — everything so far
had been Africa/Europe/Asia), and the "OTHER" section — which `CHI` was
the only occupant of at the current bar — disappears entirely rather than
printing empty, confirming that section is genuinely data-driven and not
a static placeholder.

## Airline + flight number, end to end (2026-09-17)

Asked directly, with the reason stated up front: so a reader can go book
what they're looking at, not just recognise it's cheap. The data was
already there and unused — `airline`/`flight_number` are original
schema columns (`PLAN.md §4`), already load-bearing internally
(`_price_hash()` keys change detection on them), just never copied into a
flag record. `detect.py` now includes both when a flag is built.

**No pip package covers this the way `airportsdata` covers airports** —
checked before building anything, not assumed absent (see `scripts/
airlines.py`'s docstring for exactly what was searched). Vendored
`scripts/airlines_data.csv` instead, generated from OpenFlights' open
airline dataset, filtered to active + valid-2-letter-IATA rows. That
source has genuine duplicate-code entries even among active rows
(`VY` matches both Vueling Airlines and a much smaller Formosa Airlines).
Checked against one real night's swept data (`data/deltas/2026-09-17.
parquet`) rather than trusted blind:

- **91 distinct airline codes** in that one delta alone (destinations are
  worldwide, so this was always going to be a big list, not a handful of
  overrides like the `places.py` ones).
- **89 of 91 resolved** against the active+valid-IATA subset with no
  further work. `X1` has only a stale, inactive OpenFlights entry ("Nik
  Airways", marked "N") — left unresolved (falls back to the raw code)
  rather than shown on unreliable data, same convention `places.py`
  already uses for genuinely unknown codes. `RR` is the deliberate
  exclusion below.
- **A second real data-quality pass, caught by reading the generated file
  before committing it, not by any test:** the first cut of the CSV kept
  every row whose IATA field was exactly 2 characters — which let 10
  junk entries through (`&T`, `-+`, `--`, `..`, `;;`, a literal `\N`
  null-dump artifact, three Cyrillic-character codes) that happen to be
  2 characters but aren't real IATA codes at all. None were in the real
  91, so nothing user-visible broke, but they'd have shipped as silently
  wrong reference data. Fixed by validating `^[A-Z0-9]{2}$`, not just
  length — regenerated, re-confirmed all 91 real codes and the 4 hand-
  verified ones unchanged, junk count zero.
- **4 of the source's 19 duplicate-code groups actually appeared in real
  data** (`JL`, `LH`, `SQ`, `VY`) and were resolved by hand, checked
  against the actual route each flew (`VY` on `LHR`→`ALC` is obviously
  Vueling, a major European carrier on a plausible Spain route — not the
  small Taiwanese airline sharing that code in the source data). The
  other 15 duplicate groups never showed up in real data; they got a
  best-effort tiebreak (prefer a name without a Cargo/Domestic/Express/
  Regional qualifier, else the shorter name) that's recorded as
  unverified in the module docstring rather than presented with the same
  confidence as the 4 checked ones.
- **One code dropped outright by hand, not by any rule:** `RR`'s only
  "active" OpenFlights match was "REXAIR VIRTUEL" — a virtual/community
  entity, not a real commercial carrier a flight-search API would return.
  Spotted by reading the generated output and noticing one entry looked
  wrong, not by an automated check. Excluded; falls back to the raw code
  like `X1`.

Displayed as "Vueling Airlines VY1234" under the route/dates line, in
both the text and HTML renderers, built from one shared `_airline_label()`
so the two can't disagree — same pattern as `_holiday_phrase()`.

**A real gap, handled deliberately rather than hit by accident:** flags
already sitting in `data/flags/*.jsonl` were written by the old
`detect.py` and have no `airline`/`flight_number` keys at all. The 7-day
digest window mixes those with newly-flagged entries for about a week.
`_airline_label()` returns `None` for a flag missing the fields (checked
with a synthetic flag built to look like an old one, not just assumed
safe), and both renderers treat that exactly like "no holiday match" —
omit the line, never crash. Confirmed against real current data (today's
existing flags correctly show no airline line) and against a synthetic
flag with the fields present (confirmed the happy path renders in both
text and HTML, including alongside a holiday tag on the same fare card).

**Booking links are explicitly future work, not started** — recorded in
`TODO.md` along with what's already known from the abandoned
`grouped_prices` endpoint's `link` field, so that doesn't need
rediscovering later.

## min_trip_nights: a Saturday-to-Sunday exception (2026-09-17)

Prompted by the min_trip_nights=1 exploration earlier the same day, which
surfaced a real example (`LGW -> MAN`, Gatwick to Manchester — flagged as
likely noise at the time) alongside two plausible genuine 1-night trips.
Rather than lowering the floor for every 1-night trip, the ask was
narrower and more specific: let a real weekend getaway through, nothing
else under 2 nights.

`detect.is_eligible_trip_length(depart_date, return_date,
min_trip_nights)` is the one place this rule lives — the floor, plus a
named exception for a *literal* Saturday-to-Sunday 1-night trip, nothing
looser (not Friday-to-Sunday, not "starts on a weekend"). Both
`detect.py`'s flagging gate and `notify.py`'s digest-render filter
(`_flag_trip_eligible()`, converting a flag's ISO date strings before
delegating to the same function) call it, so the two can't independently
drift on what counts — same principle as `_prepare_digest()` and every
other shared-rule helper in this file.

**Real data answered its own open question:** all three fares the
min_trip_nights=1 exploration found turned out to be genuine
Saturday-to-Sunday trips, including the one flagged as probable noise
(`LGW -> MAN`). Under the literal rule as specified, a domestic weekend
break is exactly as eligible as an international one — a real
consequence, not a loophole, and worth knowing rather than silently
narrowing further on an assumption the user didn't ask for.

**Verified, and the limit of what verifying accomplished today, both
worth recording:** `is_eligible_trip_length()` checked directly against
five hand-built cases (Sat->Sun true; Sun->Mon, Fri->Sat, and same-day
all false; an ordinary 2-night midweek trip true) — confirms the rule is
exactly as narrow as specified, not "any weekend-adjacent" shape. Then
the same read-only simulation technique used earlier the same day
(`detect()`
re-run per real sweep date, `storage.save_index` patched to a no-op so
nothing touches disk) against real data. But: none of the three real
examples appear in tonight's actual digest, and grep against
`data/flags/*.jsonl` explains why precisely rather than leaving it a
mystery — `LGW -> MAN` has never been flagged at all (this rule is the
first time it could be), while the `TRN`/`TOS` instances *were* flagged
once, on 2026-09-05 to 09-09, before `min_trip_nights` existed as a rule
at all (added 2026-09-10) — both now outside the 7-day digest window
regardless. `detect()` only ever re-evaluates rows whose price changed on
a given delta night, by design (the whole point of delta-based storage);
it doesn't retroactively re-score prices that haven't moved. So this fix
is real and correct, but it's forward-looking only — none of today's
three examples will reappear in a real digest unless their price changes
again in a future sweep.

## digest_weekday: Sunday -> Friday (2026-09-17)

Reasoning stated directly: land with the weekend still ahead to decide,
not with it already over — a Sunday-morning digest gives a reader zero
days to act on it before Monday; a Friday-morning one gives two.

This breaks the original "`notify.digest_weekday` matches
`far_sweep_weekday`... one predictable weekly rhythm... rather than two
different cadences to track" reasoning from the 2026-09-01 delivery
section above — deliberately, not by oversight. That coupling was a
cognitive-load argument (one weekly day to remember, not two), not a
functional dependency: `far_sweep_weekday` only decides which night's
sweep also covers months 7-18, nothing about it reads or depends on
`digest_weekday`. Only the digest day was actually asked to move, so
`far_sweep_weekday` was left at Sunday rather than moved to match — noted
here in case the two cadences drifting apart matters later, rather than
silently reintroduced without a record of it.

## An alternate grouping: by trip length, not region (2026-09-18)

Asked for directly: "show me a format grouped by trip length" — built as
a genuine alternative to compare, not a replacement.
`build_digest_text_by_length()` / `build_digest_html_by_length()` exist
alongside the region-grouped versions; `run()` still calls the region
ones. Nothing wired into production changed.

Shares eligibility with the region view through a new `_eligible_fares()`
— the filter/collapse/place-resolve/holiday-check step both groupings
now call, split out specifically so a second grouping couldn't become a
second copy of that logic that could quietly drift from the first.
Bucket boundaries (`_LENGTH_BUCKETS`: Short 1-4, Medium 5-9, Long 10+)
were checked against a real week's actual distribution before being
picked, not guessed — 2,2,3,5,7,7,9,10,11,12,14,14,15,21 nights splits
3/4/7 across those three ranges, close enough to even to justify three
buckets over two or four.

**The real structural cost of the new axis, found by building it and
looking, not assumed away:** region-grouping nests every fare to the
same destination under one shared heading; trip-length grouping can't,
because the same destination's fares might belong in different buckets.
So every fare becomes its own full card, and the place name + continent
— previously inherited from a shared destination heading — move onto
each fare's own heading instead (continent shown as a second small muted
tag next to the code, not a new kind of element). The real week's data
happened not to contain a fare that splits across buckets, but it did
show the cost anyway: Strasbourg has two fares that land in the *same*
bucket, and where the region view would have shown one "Strasbourg,
France" card with two price rows nested in it, the length view shows two
separate "Strasbourg, France" cards. Less compact in that specific case —
a real trade-off of the new axis, not a defect, but worth knowing before
deciding whether to adopt it.

Verified: real current data end to end in both text and HTML: bucket
split matched the pre-check exactly (3/4/7); browser-checked at 375px,
not assumed fine from the text output — one continent name ("North
America") wraps to a second line on the fare-card heading at that width,
which reads fine but is worth knowing since nothing wrapped there in the
region-grouped view (continent was never inline with anything else).

## Booking links, end to end (scripts/booking_links.py, 2026-09-18)

TODO.md had already found the real mechanism live (not guessed) the same
day, before this was built: a plain search URL
(`https://www.aviasales.com/search/{ORIGIN}{DDMM}{DEST}{DDMM}{adults}`)
carries no affiliate credit on its own — it has to be converted via
`POST /links/v1/create`, which takes account-specific `trs` (Project ID)
and `marker` (Partner ID). Both were missing and, per that doc, not
something to invent or assume.

**Getting trs/marker was itself a walked-through live session, not a
side note.** The user had a Travelpayouts account (from the existing
`TRAVELPAYOUTS_TOKEN`) but no Project yet — `marker` (771104) was visible
immediately in the dashboard's lower-left corner; `trs` needed a Project
to exist first. Created live: "Flight Alerts", traffic-source URL
`https://flightalert.rohit-nair.com` (the domain this project already
sends email from — the truthful thing to declare, not the personal site,
since the links go out via the digest, not a live webpage), landing on
Project ID **575278**. Both values confirmed non-secret (marker already
appears in Travelpayouts' own public widget snippets elsewhere), so they
live in `config/sweep.yaml`'s new `booking_links` block as plain config,
same treatment as `notify.smtp_username`/`from_address`.

**One deliberate deviation from TODO.md's sketch.** TODO.md had proposed
threading `partner_url` through "detect.py's flag dict" directly. Building
it, `detect.py`'s own docstring rules that out: "Pure arithmetic ... no
API calls" is a stated invariant, and link conversion is the one network
call in this whole feature. Rather than break that invariant, the call
lives in `sweep.py` instead — `booking_links.attach_booking_links()` runs
between `detect.detect()` and `detect.write_flags()`, so the persisted
flag dict still ends up with the link fields TODO.md wanted, but
`detect.py` itself is completely untouched, including its own standalone
CLI (`python scripts/detect.py --date ...`), which still makes no network
calls at all.

**Two functions, split because only one touches the network:**
`build_search_url()` is pure string formatting (verified against the
documented worked example — `LGW1110KTW14101` for LGW→KTW, 11→14 Oct, 1
adult — byte for byte); `create_partner_links()` batches up to 10 URLs per
call and throttles to 100/min *per marker* (Travelpayouts' documented
limit for this endpoint, unrelated to and much higher than
`rate_limit.requests_per_minute`, which throttles the price-sweep
endpoint — kept as a separate config key rather than reused, since the
two limits belong to different endpoints entirely).

**Failure isolation, matching PATTERNS.md's "optional inputs degrade to a
skip, never a failure":** `attach_booking_links()` never raises. Every
flag always gets a plain `search_url` (pure, can't fail); `partner_url`
is added only when the batched API call succeeds, and a total failure
(bad credentials, network error, API downtime) prints a warning and
leaves every flag with just `search_url` rather than reddening the whole
nightly sweep over what's an enhancement on top of core price data, not
core data collection. `notify.py`'s new `_booking_url()` prefers
`partner_url`, falls back to `search_url`, and returns `None` for a flag
written before this field existed (2026-09-18) — same "no field -> omit
the line, never crash" convention `_airline_label()` already established.
Wired into both plain-text renderers directly and into the one shared
`_render_fare_row()` for HTML, which means the trip-length-grouped HTML
view (still unwired into production, 2026-09-18 above) picked up the link
for free, with no separate edit.

**Verified for real, not just synthetically:** `create_partner_links()`
called live against 3 real flagged fares (from `data/flags/2026-09-17.
jsonl`) using the real `trs`/`marker`/`TRAVELPAYOUTS_TOKEN` — all 3
converted successfully to real `aviasales.tpk.mx` short links. One
followed in-browser: resolved to
`aviasales.com/search/STN1909HER24091?marker=771104...` — the exact
original route/dates, with the real marker attached — and rendered a
genuine Aviasales results page with real flights and real prices, not an
error or placeholder. Rendering checked at 375px against real recent
flags with the 3 real partner links spliced in, plus one flag
deliberately left without either field to force the pre-feature fallback
path: all three states (`partner_url` present, `search_url`-only, no link
at all) render correctly — a "Search this fare →" link under the
airline/holiday rows when a link exists, nothing when it doesn't, no
crash, no dangling empty row.

**Not yet true of a real sent digest.** Today's sweep already ran
(`Sweep: 2026-09-18 08:30 UTC`) before this landed, so tonight's flags
file predates it. The earliest a real flag carries a link is tomorrow's
sweep; the earliest a recipient actually sees one is the next Friday
digest.

## Correction: `expires_at` is not a per-fare freshness signal (2026-09-19)

Raised while discussing whether the digest could ever get fresher data:
this file's own §4 originally called `expires_at` "the closest real
signal to staleness the response provides" — the API's estimate of how
long *that specific cached price* is still good for. Checked directly
against real data before building anything on top of that claim (not
assumed correct because it was already written down): across four real
delta files (2026-09-16 through -19, ~8,000 rows total),
`expires_at - observed_at` is **1.000-1.022 hours for every single row**,
with no variance beyond clock jitter. That's not a per-fare cache-age
signal — it's a flat, generic "this API response is valid for an hour"
TTL stamped identically onto every ticket regardless of route, price, or
how long the underlying fare has actually been cached.

**Consequence: no `expires_at`-based freshness gate was built.** In this
project's nightly-cadence pipeline, `detect.py` and `notify.py` both run
within minutes of the sweep that produced the data — always comfortably
inside that 1-hour window. A gate checking "has `expires_at` already
passed" would never fire, on any row, ever; shipping it would be dead
code dressed up as a safety feature. The honest answer, unchanged from
the live doc check earlier the same day: nothing in Travelpayouts' free
tier exposes genuine per-fare freshness, and there's no way around that
within the zero-cost constraint. The real, working lever stays what it
already was — minimizing this pipeline's own added delivery lag, which
the nightly-cadence pivot below already does.

## Hyperspecializing into two products: Weekend Deals and Holiday Deals (2026-09-19)

Requested directly, with the reasoning stated up front: almost nobody can
act on a random mid-week, random-length fare found on short notice — the
"very few people can fly to Zimbabwe on a week's notice because a random
set of days happened to be available" case. Rather than a general "2+
nights, any shape" detector with a couple of named exceptions bolted on,
the system now flags *only* the two trip shapes a normal person can
actually act on: a spontaneous weekend, or a trip during a school
holiday that's booked months ahead anyway. This replaces the old rule
entirely — it is not an additional filter layered on top, and a 2-night
midweek trip that used to qualify no longer does.

**detect.py: `is_weekend_trip()` and `is_during_holiday()` replace
`is_eligible_trip_length()`.** The old function (a floor plus a
Saturday-to-Sunday exception, 2026-09-17) is deleted outright rather than
kept unused — its whole shape doesn't generalize to two independent
products.

- `is_weekend_trip(depart_date, return_date)`: true only for
  Friday→Sunday, Saturday→Monday, or Saturday→Sunday — checked against
  both the day-of-week *pair* and the actual night count together, not
  the pair alone. A Friday departure and a Sunday return three weeks
  later share the same weekday pair as a genuine weekend trip but isn't
  one; missing this would have been a real, silent false-positive bug.
  Caught before shipping, not after: verified against 9 hand-built cases
  including that exact trap, all passing.
- `is_holiday_trip(depart_date, return_date)`: originally shipped
  2026-09-19 as strict "during" only, not `school_holidays.nearby()`'s
  ±2-day before/after tolerance — reasoning at the time: "a dedicated
  holiday-alerter means what it says." **Revised the next day
  (2026-09-20), requested directly:** some people would happily take a
  couple of days of annual leave on either side of a holiday for a
  cheaper fare, so "before"/"after" (still bounded by the same 2-day
  tolerance, not opened further) now count too — renamed from
  `is_during_holiday` since "during" was no longer accurate. Function
  body shrank to `result is not None`, the same `school_holidays.nearby()`
  call now accepting every relation it can return rather than filtering
  to one. `notify.py`'s recipient-facing copy updated to match ("during,
  or within a couple of days of"). No trip-length floor either way — a
  holiday trip is reasonably 3 days or 3 weeks. Verified against 8
  hand-built cases against the real October half-term window: the two
  boundary cases that had to fail under the old rule (2 days before/after)
  now correctly pass, and a 3-day-out case (one day past the tolerance)
  still correctly fails — the tolerance itself didn't change, only which
  relations within it count. Re-ran the real 4-night replay below after
  the change: a genuine real "just after" case appeared
  (`EDI→LPA`, depart 3 Nov — 2 days after October half-term's 1 Nov end —
  the same Gran Canaria fare already seen tagged "Just after" in the
  2026-09-17 work), correctly absent under the old strict rule and
  correctly present under the new one.

**Both products track flagging state independently, not through one
shared column.** The same fare can legitimately clear both bars at once
— a Saturday flight during half-term is both a weekend trip and a
holiday trip — and flagging it for one must not block the other from
ever flagging it. `storage.py`'s single `flagged_min_price` column
became two, `flagged_min_price_weekend` and `flagged_min_price_holiday`
(`storage.FLAGGED_PRICE_COLUMNS`), both starting fresh at NaN for every
existing index row — the old column's values belonged to the now-retired
general detector and don't semantically carry over to either new
product, so they're not migrated, just left out of `INDEX_COLUMNS` going
forward (dropped from the file on the next `save_index()`, not
backfilled). `filter_changed()`'s carry-forward loop (the fix for the
2026-09-05 "flagged_min_price silently reset by an unrelated ingest"
bug) now loops over both columns, since the same risk applies to each
independently. Verified directly with a synthetic two-flag scenario
(flag under "weekend", confirm "holiday" untouched; then flag under
"holiday" too, confirm "weekend" survives unchanged) before trusting the
real replay below.

**`detect()` takes a `product` argument** (`detect.PRODUCTS`, a
name → predicate dict — the one place both products are defined, so
`sweep.py`/`notify.py` iterate it rather than hard-coding two names
twice each) and writes to `data/flags/<product>/YYYY-MM-DD.jsonl`
instead of one shared `data/flags/`. `sweep.py`'s `real_sweep()` now
calls `detect.detect()` once per product, attaches booking links to each
independently, and records a per-product breakdown
(`flags_found_by_product`) in the heartbeat alongside the existing total.

**notify.py: nightly, not weekly, and two sections in one email, not two
separate sends.** Cadence reasoning: the old "weekly signal, not
real-time alert" framing fit a generic route-is-cheap-for-the-season
alert; a weekend-trip deal is inherently short-lead-time, and batching it
up to six days before sending ate directly into the window that's the
whole premise of that product. This doesn't touch the data's own
staleness (still the same 2-7-day-old cache, confirmed unchanged above)
— it only removes delivery lag this pipeline was adding on top of that
for no reason. `notify.digest_weekday` and the whole
`is_digest_day`/`--force` mechanism are deleted; `run()` now always
attempts and skips silently only when *neither* product has anything
clearing the bar that night — same "empty result is valid" convention
as everything else, just with the weekday condition removed rather than
bypassed.

Delivery shape: **one email, two sections**, not two separate sends or
independent per-product subscriptions. Chosen because today there is
exactly one shared `NOTIFY_RECIPIENTS` list with no per-user preferences
at all (Brief.md deferred that from day one); true independent
subscriptions would mean building that infrastructure now, which nobody
asked for. One combined email needs nothing new and is easy to split
later without touching any detection logic, since the two products
already write to fully separate files.

`_load_recent_flags()`'s old 7-day rolling window is gone — nightly
delivery means "new since last night" *is* "tonight", so
`_load_tonight_flags(as_of, product)` reads exactly one file. A wider
window was considered and rejected: it would have reintroduced the
"same flag shown again the next day" problem the old system never fully
solved either, since nothing tracks "already sent" separately from
"within the window". A missed night is replayed by hand via
`workflow_dispatch` instead — the same established pattern this project
already relies on for a missed sweep (PATTERNS.md), not new machinery.

**Rendering:** the region → destination card layout (`_render_continent_section`,
`_render_destination_card`, `_render_fare_row` and everything under it)
is unchanged and reused for both products' sections — it was never tied
to the old eligibility rule, only to an already-filtered fare list. What's
deleted outright: `_prepare_digest_by_length`, `build_digest_text_by_length`,
`build_digest_html_by_length`, `_length_bucket`, `_LENGTH_BUCKETS`,
`_render_fare_card_by_length`, `_render_length_section` — the
trip-length-grouped alternate view built 2026-09-18 to compare against
region-grouping. That comparison is moot once weekend trips are
uniformly short and holiday trips don't need that axis either; keeping
it as unused dead code once its whole reason for existing was superseded
would have contradicted how every other retired piece in this project
has been handled (deleted, not commented out — see `grouped_prices` in
`sweep.py`, `is_eligible_trip_length` above).

**Verified before trusting any of this:** both new predicates against 16
combined hand-built cases (above); the independent-flagging-state fix
synthetically; then a real, read-only replay of `detect()` across the
four real delta nights still on disk (2026-09-16 through -19,
`storage.save_index` patched to a no-op, the same technique already
established in this project's 2026-09-17 min_trip_nights work) —
8 weekend flags and, after the 2026-09-20 before/after revision above,
2 holiday flags — all genuinely correct shapes (`LGW→MAN` Sat→Sun,
`LGW→CWL`/`LTN→CWL`/`LHR→CWL` all Fri→Sun, `LCY→CMN` genuinely during
October half-term, `EDI→LPA` genuinely 2 days after it). The combined digest
was then rendered from those real flags (not synthetic) end to end in
both text and HTML, and browser-checked at 375px: both section headers,
the divider between them, the region/destination cards, the holiday tag
inside the Holiday Deals section, and the footer's updated "nightly
signal" wording all render correctly with no overflow.

**Not yet true of a real production run.** Everything above was verified
read-only, deliberately — writing real flags or mutating the real index
outside the automated pipeline would produce a bot-attributed commit
under a human/assistant hand, breaking PATTERNS.md's "single bot
identity" convention for `data/` changes. The first genuine run is
whichever real sweep — scheduled or `workflow_dispatch` — happens next;
worth a deliberate look at the first couple of real nights once it does,
the same way the Resend rollout got a deliberate look before trusting it
at scale.

## Real first run, and a real gap it surfaced: no lead-time cap (2026-09-25)

The pivot went live for real starting the 2026-09-21 sweep (the first
one to run with this code). Six real flags across four nights, both
products working correctly on genuine changed prices — but every single
one turned out to be 29-144 days ahead of departure:

| Product | Route | Flagged | Departs | Lead time |
|---|---|---|---|---|
| weekend | LGW→TOS | 09-21 | 05-Dec-26 | 75 days |
| weekend | STN→ROM | 09-21 | 09-Jan-27 | 110 days |
| holiday | STN→RVN | 09-21 | 12-Feb-27 | 144 days |
| holiday | LCY→HOU | 09-22 | 21-Oct-26 | 29 days |
| holiday | LTN→DBV | 09-22 | 01-Nov-26 | 40 days |
| holiday | LHR→ISB | 09-24 | 15-Dec-26 | 82 days |

Raised directly after the 09-24 send (the 82-day LHR→ISB holiday alert):
"there should be no alert if the time frame is more than 21 days." Real
gap, not a design disagreement — neither `is_weekend_trip()` nor (the
then-named) `is_during_holiday()` ever decided anything about *how far
in the future* a flagged departure could be. The 2026-09-19 pivot was
entirely about trip *shape*; lead time was simply never bounded on
either product, not a considered choice for either one. The spread above
(29 to 144 days, no pattern) is exactly what "unbounded" looks like in
practice, not evidence either product wanted long lead times specifically.

**Fix: `detection.max_lead_days: 21`**, checked in `detect()` right after
the trip-shape gate, shared by both products for the same reason
`drop_pct_threshold`/`min_observations` are — no evidence either needs a
different bar yet. `lead_days = (row["depart_date"].date() - sweep_date).days`;
skipped when `lead_days > max_lead_days` (so exactly 21 days out still
clears it — the ask was "more than 21", not "21 or more"). Doesn't touch
what gets *swept* — `horizon.far_months` still fetches and stores months
8-19 out, since that history still feeds the eventual seasonal-comparison
detector (PLAN.md §7's year-one note) — it only stops those far-future
rows from ever being *alerted on*.

One real consequence worth stating plainly: applying this cap to the six
real flags above would have excluded every single one of them — nothing
sent under the new system so far would have gone out under this rule.
That's expected, not a red flag: it means the products have been
correctly finding genuine statistical anomalies, just far further out
than anyone asked to hear about. Old flag files are left as-is, not
retroactively rewritten — unlike the 2026-09-05 BRE re-flag bug (which
left the *index* in a state that would have caused wrong future
behaviour), this doesn't corrupt any ongoing state; it's just a stricter
rule applied going forward, the same way past threshold changes
(15%→30% across several dates) never rewrote old flags either.

No cap was added on the *holiday* product specifically because it might
"reasonably" want a longer horizon (school holidays are often booked
months out) — that tension was considered, but the literal ask plus the
finding that lead time was never a deliberate design axis for either
product argued for one shared rule rather than inventing an asymmetry
neither product had actually asked for. Flagged to the user rather than
silently assumed correct.

Verified: the exact boundary (21 days -> included, 22 days -> excluded,
5 days -> included, 0 days -> included) checked directly against the raw
arithmetic; then a real, read-only replay of all four real delta nights
above (`storage.save_index` patched to a no-op, the same technique used
throughout this file) confirmed all six real over-cap flags are now
correctly excluded, with no error.

## Fri->Mon shape, 30% -> 20%, and a bounded "new low" (2026-10-04)

Three changes, all directly requested:

**1. Added Friday->Monday as a fourth weekend shape.** `_WEEKEND_SHAPES`
gains `(4, 0): 3` alongside the existing Fri->Sun, Sat->Mon, Sat->Sun —
a long weekend over a Monday is the same short-notice trip as the other
three, just one night longer. Checked against the same kind of
false-positive `is_weekend_trip()` already guards against (a Friday
departure with a Monday return *weeks* later shares the weekday pair but
isn't a weekend trip) — the night-count check already in place covers
the new shape for free, no separate guard needed.

**2. `drop_pct_threshold` 0.30 -> 0.20**, directly requested (looser
again, more volume wanted) — reverses most of the 0.20->0.25->0.30
tightening from 2026-09-17. Same mechanism as every past change to this
value: `notify.py` filters at render time against the live config, so
this takes effect on the existing `data/flags/*.jsonl` record
immediately, not just on new flags.

**3. Bounded "new low" to a trailing 6-month window
(`detection.new_low_lookback_days: 183`), replacing the all-time
comparison.** Raised directly: an all-time floor only ever gets *harder*
to clear as a flight accrues more history — eventually ordinary price
drift (inflation, fuel surcharges, seasonal creep) would put every
flight's true all-time low permanently out of reach, silently stopping
all future flagging for it even while a fare is still a genuine deal
against its current typical price. `detect()` now slices `prior` down to
observations within `new_low_lookback_days` of tonight before taking
`baseline_min` from that window; `baseline_median` (the
`drop_pct_threshold` check) is unaffected — still computed over full
prior history, since only the new-low floor was the one that ratchets
one-directionally and was the one actually raised as a problem. A key
with prior history but nothing inside the window is skipped (same
"nothing to compare against" treatment as `prior.empty`), rather than
either flagging unconditionally or falling back to the all-time min.

Verified: `is_weekend_trip()` re-checked against six hand-built cases
(Fri->Sun, the new Fri->Mon, Sat->Mon, Sat->Sun, a Fri->Sat 1-nighter,
and a Fri->Mon pair 17 nights apart) — all four real shapes true, both
negatives false. The windowed-vs-all-time new-low logic checked against
a synthetic history with a single 150 fare over 8 months stale and a
recent 6-month floor of 260: the old all-time rule permanently blocks
255 (255 <= 150 is false, forever); the new windowed rule correctly
allows it (255 <= 260). Config confirmed loading both new values
(`drop_pct_threshold: 0.2`, `new_low_lookback_days: 183`) via
`load_config()`.

**Noted for later, not acted on now:** once a full year of history
exists and the seasonal-comparison detector this file has flagged twice
already (§3's "Detection basis (year one)", §7's "Twelve months, not
four weeks, until 'is this cheap for the season' is answerable") can
actually be built, revisit whether the trailing 6-month
`new_low_lookback_days` window should fold into that seasonal window
rather than stay a separate flat lookback — e.g. comparing against the
same calendar month a year back instead of (or alongside) the last 183
days, so a winter fare isn't judged against a summer baseline just
because both fall inside one trailing window. Five-ish weeks of real
history exist as of this entry, nowhere near enough to design this
properly — recorded here so it isn't rediscovered from scratch once
there is.

## Digest privacy, unsubscribe, and retry-safety (2026-10-06)

Found while looking for things nobody had asked for yet, not reported by
anyone: `send_email()` built **one** message with every recipient on the
`To:` line and handed the full list to `sendmail()`. With one recipient
(the owner) that was harmless; the 2026-09-24 and 2026-10-02 sends each
went to three, so each of those three could read the other two
addresses — and by then the public signup page meant two of them could
plausibly be strangers to the third. Confirmed from the code
(`msg["To"] = ", ".join(recipients)`) rather than from a received email;
nothing about Resend's relay would have rewritten it. There was also no
way out: no unsubscribe text in the digest, and a reply to
`londondeals@flightalert.rohit-nair.com` had nowhere to land — that name
CNAMEs to Vercel for the signup page, there's no MX record, and a CNAME
can't coexist with one. (The "reply to unsubscribe" wording suggested for
the signup page on 2026-09-22 therefore couldn't have worked as written.)

**Fix, all in `notify.py`:**

- **One message per recipient**, `To:` holding only that person, over a
  single SMTP session, paced 0.6s apart (Resend allows 2 requests/second).
  One refused address no longer blocks the rest; connection loss counts
  everyone not yet attempted as failed rather than silently dropping them.
- **`Reply-To` + `List-Unsubscribe: <mailto:…>`** from a new optional
  secret, `REPLY_TO` (`notify.reply_to_env_var`) — a secret, not config,
  because it's a personal address in a public repo and recipients will see
  it in the header. The footer gains "reply to this one and say stop"
  **only when `REPLY_TO` is set**: promising a reply path that doesn't
  exist would be worse than saying nothing. Unset, digests still send
  (the reply path was already missing, so this is no regression), with a
  warning in the run log. `mailto:` rather than the one-click `https:`
  form because the latter needs a live endpoint and the signup page is
  static.
- **Failure text never contains an address.** smtplib's own exception
  strings include the rejected recipient, and this runs in a public repo's
  Actions log. Failures are reduced to kinds and SMTP codes, counts are
  printed, addresses never are — same principle as `sweep.py`'s `redact()`
  for the token, applied to a different secret.
- **Recipient list hygiene** (`_load_recipients()`): case-insensitive
  de-duplication and a single-address syntax check, with counts-only
  logging. The signup page makes both likely (someone signs up twice; a
  stray space or quote comes along when pasting out of the Sheet).
  `REPLY_TO` gets the same syntax check, which also closes header
  injection through a newline in a pasted value.

**One addition nobody asked for, and why:** the heartbeat now records
`sent_flag_ids` (route + dates + price — no personal data, safe in the
committed file) and `sent_count`/`failed_count`, and a same-day re-run
only sends fares not already emailed. Reason: the documented way to
replay a missed night is `workflow_dispatch` (PATTERNS.md), which on a
night that already sent would have re-emailed every recipient the
identical digest — and per-recipient sending makes a partial-failure retry
*more* likely, not less. A re-run that finds genuinely new flags still
sends those; the same itinerary at a *lower price* counts as new. A
pre-existing heartbeat line with `sent: true` but no ids is treated as
"everything in that day's file went out" — the safe direction for the one
night of transition. Known limit, deliberately accepted: after a partial
failure, a retry won't re-send to the person who failed (their address
isn't stored anywhere to retry against, by design); the run log's failure
count is the signal. `--resend` overrides the guard; `--date` previews or
replays another night.

**Verified:** 19 new pytest cases (`tests/test_notify_sending.py`, SMTP
faked, every path tmp-dir'd) covering each property above, then
**mutation-checked** — each of three bugs deliberately re-introduced
(envelope to everyone, the already-sent filter off, a rejected address
leaked into the failure summary) and confirmed to fail a specific test,
file restored byte-for-byte after each. Rendered a real past night
(2026-10-02) through `--dry-run` with placeholder values and browser-
checked the new footer at 375px.

**Not verified live, and needs one human step:** no real email has gone
out under this code, and `REPLY_TO` isn't set yet (TODO.md) — the first
real send will warn and carry no unsubscribe line until it is. Sending a
real test email is deliberately left to the owner (`--test you@x.com`).
Removal on a "stop" reply is manual, same loop as adding (README).

## Seeing what the system did before recipients do (2026-10-06)

The pattern behind most rule changes in this file: a problem (duplicate
BRE flags, the 1-night trips, the 82-day alert) was found by someone
*reading an email that had already gone out*. Fine with one recipient;
not with strangers on the list. And the opposite failure is invisible
too — a quiet system looks exactly like a broken one. Between 09-25 and
10-05 the pipeline sent **1 alert in 11 nights** (all sweeps green, zero
failed API calls), and nothing on disk could say whether that was
"nothing cheap" or "something over-filtering".

**What the silence actually was (traced by hand first, then built in).**
On the 10-05 sweep, 1,887 fares changed price; only 445 depart within 21
days. Of those, 54 are a weekend shape and 215 a holiday one. The "seen
on 5+ nights" rule then keeps 15 and 39 — cutting roughly 72% and 82% of
what reaches it — and none of those cleared the new-low-and-20%-below
test that night. So the dominant cut after trip shape and lead time is
the observation-count rule, with "new low" next; the price threshold
itself was almost never the thing deciding. Replaying the 4 nights still
on disk under the 2026-10-04 settings (20%, Fri→Mon) gives about 5 flags
against the 1 actually sent under the old 30% bar — a volume that reads
as "an email on roughly half the nights", not a flood and not silence.
(An approximation: it judges old nights against today's index. Stated in
the tool, not hidden.)

**Built:**

- **`detect.detect(..., stats=, persist=)`.** `stats` is filled with the
  `FUNNEL_STAGES` counts — how many of tonight's changed fares survived
  each gate — and `sweep.py` records them per product in
  `data/heartbeat.jsonl`. `persist=False` makes a run strictly read-only.
- **Gate reorder.** The gates now run shape → lead time → seen-enough →
  history → new low → drop → not-already-flagged, so the counts read as a
  funnel instead of reflecting whichever test happened to run first. They
  are ANDed, so this cannot change which fares flag; checked rather than
  assumed — old and new `detect()` compared on every real night on disk,
  under the current settings and four deliberately loosened ones (one
  producing 268 flags), **527 flags identical**.
- **`scripts/replay.py`.** Re-runs detection on the real nights still on
  disk under current settings or `--set detection.x=y` overrides, prints
  the funnel per night/product and the flags that would have fired next
  to what current settings flag. Read-only by construction
  (`persist=False`) and verified so (index frame compared before/after).
  Refuses a setting name that doesn't exist: a typo'd name would
  otherwise quietly replay the *current* behaviour and read as "that
  change makes no difference". Its tests found a real hole in my first
  version — `--set detection=0.3` was accepted and would have replaced
  the whole section with a number.
- **Weekly owner report** (`notify.owner_report_weekday`, Monday),
  emailed to the `REPLY_TO` inbox only: sweep health, digests sent, and
  the funnel summed over the week with the tightest *tunable* gate named
  next to the setting that controls it. **Weekly, not the nightly "nothing
  fired because…" note first proposed** — most nights send nothing, and a
  nightly "nothing happened" email is noise nobody reads. It is sent by
  the same job it reports on, so it can't announce that job's death: a
  Monday with no report is the alarm, and the report's last line says so.
  It runs in a `finally` around the digest step (a failed night is when
  it's most wanted), is idempotent per day, and is auxiliary by design —
  any failure prints a one-line warning and can't affect the digest.

**Known limits:** only the nights whose raw delta still exists can be
replayed (~4), because "which fares changed on which night" isn't
recoverable from the compacted monthly files, and `observation_count`
can't be reconstructed for old nights since unchanged-price sightings
were never stored (PLAN.md's Phase 2 section). The nightly funnel in the
heartbeat is the faithful long-run record; replay is the preview.
`has_history` currently equals `seen_enough` on every real night (5+
sightings implies history exists); kept as its own stage because the
lookback window can in principle empty it.

**Verified:** 29 new pytest cases across the funnel, read-only mode,
replay and the owner report, then mutation-checked — five deliberate
breakages (a funnel stage that stops counting, `persist=False` writing
anyway, the owner report sending on every weekday, the report moved off
the failure path, the typo guard removed), each caught by a specific
test; one of my own mutations was invalid Python and told me nothing, so
it was redone as a real one rather than counted. The owner report was
also rendered from the real heartbeats and matches the facts found by
hand (7 nights, 0 failed calls, 1 digest, 3 recipients). Not yet seen:
a real report email (needs `REPLY_TO`, TODO.md) or a funnel in a real
heartbeat (starts with the next sweep).

## Tests, a gate before the email, and four things checking turned up (2026-10-06)

The repo had no committed tests. Every verification so far — and there
were dozens, many of them careful (the Fri→Sun "wrong week" trap, the
±2-day boundaries, 21 vs 22 days, per-product flagged state) — lived in
shell one-liners that evaporated with the session. Meanwhile the rules
changed roughly six times in three weeks, the last two by another session
with nothing to catch a regression, and the output goes to real people.

**Built:** about 125 pytest cases in `tests/`, hermetic by construction —
SMTP faked, `data/` replaced by a tmp-dir store seeded through the real
parquet schema (so a schema change breaks them loudly), no secrets, no
network. By area: the two trip-shape rules and the holiday window incl.
the year boundary; detection through `detect()` (lead cap inclusive at 21
and exclusive at 22, the 5-night rule, drop boundary, new-low window,
already-flagged ties, one fare qualifying for both products without either
blocking the other); storage's index bookkeeping (the 08-31
double-counting and 09-05 wiped-flagged-price regressions pinned);
booking links (batching, token only in the header, a rejected token not
retried, a conversion failure never failing the sweep); the sending path
and owner report (see the two entries above); the school-holiday calendar's
assumptions (ordered, and windows far enough apart that a trip is only
ever near one); and the *real* `config/sweep.yaml` and `sweep.yml`
checked structurally — every key the code reads exists, and the test step
sits after the sweep and before the digest, can fail the run, and is given
no secrets.

**The gate:** a `Run tests` step between the sweep and the digest. A red
test blocks that night's email and nothing else — the sweep's data is
already fetched and the last step still commits it. Cost: a night the
suite fails leaves that night's flags on disk but unsent, and a
single-night digest won't revisit them tomorrow, so recovery is a
`workflow_dispatch` replay once fixed (documented in README and the
workflow). Accepted: emailing strangers from code that fails its own
rules is the worse failure.

**Checked by breaking things, not only by passing:** 16 deliberate
breakages — shape rule ignoring the night count, lead cap off by one,
holiday back to "during" only, ties re-flagging, new-low back to
all-time, 5-night rule off, flagged prices wiped on ingest, same-day
double counting, the retired column no longer dropped, the token in the
URL, a rejected token retried, link failures failing the sweep, the test
step made non-blocking or removed, the calendar edited into overlap, a
setting deleted from the YAML — **16 of 16 caught**, and for the four
where `pytest -x` stopped at a different test than the one written for
that bug, re-run without it to confirm the dedicated test fails too.

**Four things building this turned up, none hypothetical:**

1. **My own 2026-09-19 claim was wrong.** That entry said the retired
   `flagged_min_price` column would be "dropped from the file on the next
   `save_index()`." It wasn't: `filter_changed()` carries every column of
   untouched rows forward, so it was still in the real committed index 17
   nightly saves later (90 stale values among 61,049 rows). Harmless to
   behaviour, but dead data forever and a false statement in this file.
   `load_index()` now drops anything outside `INDEX_COLUMNS`; a test pins
   it. The original entry above is left as written.
2. **`new_low_lookback_days: 183` can't be honoured** against
   `retention.raw_days: 120`: `rollup_stale()` deletes raw rows older than
   that and `detect()` only reads raw history, so from about 2026-12-26
   (when the first rows reach 120 days) the "6-month" window silently
   becomes 4. Nothing was wrong *yet* — the project has only ~39 days of
   history, so the window is all of it either way. `detect.
   effective_new_low_lookback_days()` caps the window at retention and
   says so once per run; it changes neither number, because which one
   moves is the owner's call (TODO.md, with the cost below).
3. **The repo grows ~2 MB a night, and the growth is set by retention.**
   Measured from the last three sweep commits: ~2.0–2.2 MB of new binary
   data each (index ≈ 0.9 MB, monthly files ≈ 1.0–1.3 MB, deltas/heartbeat
   negligible), none of which git can delta against the previous night —
   the exact failure §4 designed against ("on the order of a gigabyte of
   git history a year"). Two causes: `compact_deltas()` runs *nightly*,
   rewriting every touched monthly file each time (§4 specified weekly),
   and the index — whose `observation_count` changes for most keys every
   night — is rewritten whole. The pack is only 37 MB after 39 nights
   because the files were small early; it's accelerating, and monthly files
   hold up to `raw_days` of history, so at 120 days they'd be ~3x today's
   size and at 183 ~4.7x (rough, linear in history): very roughly 1.6 GB/
   year at 120 days, 2.3 GB at 183, against GitHub's ~1 GB guidance. Not
   urgent — local clones are the cost, `actions/checkout` is shallow — but
   it's why raising retention to honour the 183 days is expensive *until*
   compaction stops running nightly. **Not changed here** (design-level,
   needs sign-off).
4. **Bug found by the tests of the tool I'd just written:** `replay.py`
   accepted `--set detection=0.3` and would have replaced the whole section
   (recorded in the entry above; fixed before it shipped).

5. **Found by the first real CI run, not by anything local:** the
   production sweep was emitting a NumPy `DeprecationWarning` every
   night — `pd.Timedelta(days=…)` in `detect()` trips NumPy 2.5's
   deprecated "generic" timedelta unit, which NumPy says "will raise an
   error in the future." CI installs the latest NumPy (2.5.3; `numpy`
   isn't pinned, it's a transitive dependency of the pinned pandas) while
   the local venv had 2.0.2, so it never showed up here. It also didn't
   show up in the nightly log: Python hides `DeprecationWarning`s raised
   outside `__main__`, so the sweep had been emitting it unseen — pytest
   surfaced it as 35 warnings. Reproduced exactly (a throwaway Python
   3.12 environment built from `requirements.txt`), confirmed it fires on
   the **real data path** (replay on real nights with warnings promoted to
   errors) and not just in tests, and fixed by using the stdlib
   `timedelta` — same value, no pandas constructor. After: zero warnings
   under CI's versions; the same 279 flags on both Python 3.9/NumPy 2.0.2
   and Python 3.12/NumPy 2.5.3 across every real night and three settings
   (identical result hash), so the two environments agree. `pytest.ini`
   now promotes that one warning to an error, so any return of it is a red
   test before the digest rather than a silent future outage. `numpy` is
   deliberately left floating — pinning a transitive dependency is a
   separate call; the gate is what turns a breaking release into a red
   run before anything is emailed.

**What this does not cover, stated so it isn't assumed:** whether a
threshold is a good *choice* (that's `replay.py`); `places.py`/`airlines.py`
data quality; the real Resend/Travelpayouts behaviour (both faked — a real
send is still the owner's `--test`); the HTML's look (browser-checked at
375px, by hand, per this project's convention). The local venv is Python
3.9 and CI is 3.12, so the first green CI run is the real check of the
suite itself.

## Incident: a date-dependent test blocked 14 digests over October half-term (found 2026-12-10)

**What happened.** From 16 to 29 Oct 2026 every nightly run went red on
the `Run tests` step, so the gate skipped `Send nightly digest` for 14
straight nights. The sweep itself was fine throughout (0 failed API
calls) and kept committing data and flags — but **10 flags (4 weekend, 6
holiday) were found and never emailed, 7 of them for trips touching
October half-term**: the first real school holiday the Holiday product
existed for. Nobody noticed for six weeks: the run-failure emails either
aren't switched on or weren't seen, and the weekly owner report that was
built to surface exactly this never ran, because `REPLY_TO` was never set.

**Cause — a bug in my own test, not in the product.**
`test_sweep_wiring` (added 2026-10-06) seeded a fake fare on "the next
Saturday" by the *real* calendar and asserted that exactly one product
flagged it. Whenever that Saturday fell inside a school-holiday window,
the fare was correctly a weekend trip *and* a holiday trip, both
products flagged it, and `assert 2 == 1` failed. Confirmed three ways:
the failed runs' own logs (`assert 2 == 1` in that test, nothing else
failing); replaying the test's date logic across the calendar, which
predicts failures on exactly 16-29 Oct and nowhere else that month; and
running the whole suite under a faked clock (`time-machine`, throwaway
venv, CI's Python 3.12 / NumPy versions), which fails on the predicted
dates and passes on others. Left alone it would have failed again from
**11 Dec to 31 Dec — all of Christmas** — then every half-term and
holiday in 2027 (79 nights through August).

**Fix.** The test now freezes the clock (`sweep.datetime` and
`storage._today_utc`) at fixed dates, so it can't depend on when it runs,
and a new test pins the overlap as intended behaviour: a Sat-Sun trip in
half-term is flagged by both products. Verified with the full suite under
the faked clock on nine dates spanning every predicted window (Dec 10,
11, 24, 31; Feb 10; Mar 25; May 25; Jul 20; Aug 26): 126 passed on each,
and no other test reads the real clock (grep). Shipped on 10 Dec, before
the first failing night.

**The lesson, for this project specifically.** A gate in front of the
email makes every test part of the delivery path, so a flaky or
time-dependent test is now an outage, not an annoyance. Tests here must
be hermetic in *time* as well as in data and network. And the two alarms
— Actions failure emails, and the Monday owner report — have to actually
reach the owner, or the gate fails silently in a new way.
