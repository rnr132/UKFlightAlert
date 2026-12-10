# TODO

Operational reminders that don't belong in `PLAN.md` (Phase 1's architecture
record, now closed) or `README.md` (how the system runs) — ongoing things a
human needs to actually go *do*, independent of any single phase.

---

## Watch the first run after 19 Oct: `ubuntu-latest` becomes Ubuntu 26 (2026-10-06)

GitHub flagged it on the 2026-10-06 run: the `ubuntu-latest` label migrates
to Ubuntu 26 from 19 Oct. Python comes from `actions/setup-python` (3.12),
not the image, so it should be a non-event — but the test step now runs
before the digest, so if anything about the new image breaks the install
or the suite, it fails *before* anyone is emailed rather than after. If
the first post-19-Oct run is red, that's the first place to look.

## Decide: new-low window vs how much history is kept (2026-10-06)

`detection.new_low_lookback_days` is 183 but `retention.raw_days` is 120, so
the window can never be longer than 120 days (it's capped, and says so in
the run log). Nothing is wrong yet — there are only ~39 days of history —
but from about 26 Dec the "6-month" window is really 4 months. Pick one:

- **Lower the window to 120** — free, matches what's true. Do this unless
  you specifically need 6 months.
- **Raise `raw_days` to 183** — honours the 6 months but makes the
  monthly data files ~1.5x bigger, and the repo already grows ~2 MB a
  night (next item). Only worth it after that's fixed.

## Repo growth: ~2 MB of new binary data every night (2026-10-06)

Measured on the last three sweep commits (index ~0.9 MB + monthly files
~1.0-1.3 MB, rewritten whole each night; git can't compress that against
the previous night). Very roughly 0.8 GB/year now and rising with
retention — PLAN.md §4 designed against exactly this. Not urgent
(`actions/checkout` is shallow; only local clones feel it), but it's
cheapest to fix early. The likely fix is compacting weekly instead of
nightly (what §4 specified; also widens `replay.py`'s window from ~4 nights
to ~10), plus something smarter for the index. Needs your call before I
touch storage — see PLAN.md's 2026-10-06 tests entry for the numbers.

---

## Connect the two alarms — neither fired during a 14-night outage (2026-12-10)

From 16 to 29 Oct every nightly run was red (a time-dependent test of
mine, now fixed — PLAN.md's incident entry) and no digest went out for
two weeks, through October half-term. Two things built to catch that
never reached you:

1. **Actions failure emails.** GitHub → your account (not the repo)
   Settings → Notifications → Actions: make sure failed workflow runs
   email you, and that the address is one you read.
2. **The Monday owner report** needs `REPLY_TO` (next item). It has never
   run; it would have said "Sweeps 7, digests 0" on 19 and 26 October.

---

## Set the REPLY_TO secret (2026-10-06) — the one step only you can do

The digest now sends one message per recipient (nobody sees anyone
else's address) and carries a "reply to say stop" line **once `REPLY_TO`
exists**. Until then it warns in the run log and sends without one. Pick
an inbox you read and are happy for recipients to see (a dedicated alias
works well), then:

1. Add `REPLY_TO=that@address` to your local `.env`.
2. `gh secret set REPLY_TO --body "$(grep '^REPLY_TO=' .env | cut -d= -f2-)"`
3. For a real look at the result: `set -a; source .env; set +a; python scripts/notify.py --test you@x.com --date 2026-10-02`
   (`--date` picks a past night that had flags, so the preview works on a quiet day).

When a "stop" reply arrives, remove that address from `NOTIFY_RECIPIENTS`
the same way you add one (README, "Adding or removing a recipient").

`REPLY_TO` is also where the **weekly owner report** goes (first one:
Monday 12 Oct; preview any time with `python scripts/notify.py --owner-report`).
It says how the week went and where fares dropped out of detection, so a
quiet week can be told apart from a broken one. If a Monday passes with no
report, the nightly job has stopped — check the Actions tab.

---

## Watch the first few real nights of Weekend/Holiday Deals (2026-09-19)

**Update 2026-09-25 — this watch already paid off once.** The first four
real nights (09-21 through 09-24) surfaced a real gap: no lead-time cap
existed on either product, so every one of the six real flags sent so
far was 29-144 days ahead of departure — including an 82-day-out Holiday
Deals alert that prompted the fix. `detection.max_lead_days: 21` now
caps both products; full record in `PLAN.md`. Worth continuing to watch
now that this is in place: does real nightly volume stay sane once
capped to near-term deals only (untested — every real flag so far would
have been excluded by this rule, so there's no real data yet on what
volume looks like *with* the cap), and does the two-section email still
read well on an actual phone inbox.

---

## Book at least one real trip through Travelpayouts/Aviasales

**Why this matters:** Travelpayouts gives Data API access for free because
they expect it to drive bookings — that's the whole business model (see
`Brief.md`: "affiliate-monetised rather than per-call"). This project has
been pulling ~70 calls a night since 2026-08-28 and will keep doing so for
at least the 18-month horizon in `Brief.md`, sending zero bookings back the
whole time. An account that only ever takes and never converts is a
plausible candidate for throttling or revocation — and losing the token
mid-way through the four-week (or longer) accumulation window would be a
much worse day than a booked flight.

**What to do:** the next time anyone in the family actually books a flight,
route it through a Travelpayouts/Aviasales affiliate link on this account
rather than booking direct or through another site. It doesn't need to be
related to this project's swept routes — any real, completed booking is
plausibly what keeps the account looking legitimate to them.

**How:** Travelpayouts' affiliate/deep-link tools are at
[travelpayouts.com/programs/100/tools](https://www.travelpayouts.com/programs/100/tools) —
check there for the current recommended way to generate a trackable link.
Worth knowing, though it's not written down anywhere durable: the
`/aviasales/v3/grouped_prices` response inspected during step 1's dry run
had a `link` field carrying what looked like an Aviasales deep link with
tracking parameters attached. That scratch file is gone now (it lived in
the gitignored `scratch/`, since cleaned up), `grouped_prices` isn't wired
into `sweep.py` at all any more (dropped after step 1 in favour of
`prices_cheap` — see `PLAN.md §2`), and this fact only survives in this
session's conversation history. To look at it again later, hit the
endpoint directly rather than expecting the current scripts to do it —
e.g. a one-off `requests.get(...)` call against
`https://api.travelpayouts.com/aviasales/v3/grouped_prices` with the
`X-Access-Token` header, the way step 1's investigation itself did it
before `sweep.py`'s dry-run mode existed.

**Cadence:** no hard deadline was set for this — it's a "don't let it go to
zero for too long" reminder, not a scheduled task. A sensible-sounding
target would be at least once within Phase 1's data-collection window, but
that's a suggestion, not something from the brief.

---

## Resend domain verification — the remaining delivery setup step (2026-09-17)

**Decided:** Resend (free transactional-email tier), replacing the
Gmail/Yahoo consumer-webmail search. Full reasoning in `PLAN.md`'s
delivery section — short version: Gmail rate-limited *creating* a new
account after several attempts in one week, and Yahoo gated *app-password
issuance* behind a "does this look like an established account" fraud
heuristic that stayed unresolved for two-plus weeks with no published
timeframe. Both are anti-abuse gates aimed at a human signing up for a
mailbox, which this never was. Resend is built for programmatic sending
and has no such gate — it asks for a one-time domain verification instead,
which is slower to describe but has a definite end.

`config/sweep.yaml`, `.env.example`, and `scripts/notify.py` are already
updated for Resend's SMTP relay (`smtp.resend.com`, fixed username
`resend`, an API key as the password).

**Done, in order:**
1. ~~Create a free Resend account.~~
2. ~~Add and verify a sending domain~~ — `flightalert.rohit-nair.com`,
   DKIM/SPF confirmed live via DNS lookup, not just Resend's dashboard
   saying so.
3. ~~Update `notify.from_address`~~ — `londondeals@flightalert.
   rohit-nair.com`, matching the "London Flight Deals" rebrand
   (`PLAN.md`, 2026-09-17).
4. ~~Generate an API key, put it in local `.env`.~~
5. ~~`python scripts/notify.py --test <address>`~~ — sent successfully,
   format approved after two redesign passes (HTML, then a decluttering
   fix from direct feedback).
7. ~~Wire `notify.py` into the workflow~~ — runs as its own step every
   night, before the commit (so its heartbeat lands in the same commit as
   the night's data), deliberately not `continue-on-error` so a real
   failure reddens the run instead of hiding.

6. ~~Add `SMTP_PASSWORD` and `NOTIFY_RECIPIENTS` as GitHub Secrets~~ —
   done 2026-09-17, run by hand (not by Claude — moving a live credential
   into GitHub isn't something to automate, same line held on `.env`
   earlier). Confirmed set via `gh secret list` (names/timestamps only,
   values never seen). `smtp_username`/`from_address` are plain config,
   not secrets, so neither needed one.

**This whole checklist is now done.** Every step 1-7 above is complete —
delivery is genuinely production-ready, not just code-ready. The next
real send happens automatically the first time `notify.digest_weekday`
(Friday, moved from Sunday 2026-09-17 — see `config/sweep.yaml`) comes
around on the nightly workflow; nothing further to do
unless the format or recipient list needs changing.

**Worth a deliberate look before that first real Sunday send:** confirm
`NOTIFY_RECIPIENTS` actually holds the intended list — the value moved
into the secret came straight from whatever was in local `.env` at the
time, which may still just be the single test address rather than the
real family/friend list.

**Nothing else is blocked by this.** The nightly sweep, detection, and
retention pipeline all run independently of delivery being resolved — true
before this pivot and still true after.

**The Yahoo account** needs nothing further — just stop the deliberate
"use it normally so it ages" routine, since it's no longer on the critical
path.

---

## Re-pin GitHub Actions to newer SHAs — now automated

**Done once by hand on 2026-09-10:** `actions/checkout` v4.4.0 → v7.0.1,
`actions/setup-python` v5.6.0 → v7.0.0, in both workflow files. Both new
majors (checkout v5, setup-python v6) target Node 24 natively, so the
"Node.js 20 is deprecated … forced to run on Node.js 24" notice that had
printed on every run since 2026-08-28 is gone. Release notes for the
major jumps were checked first — the only breaking changes
(`pull_request_target` fork-checkout defaults, persist-credentials
location, Node 24 minimum runner) don't touch a `schedule` +
`workflow_dispatch`, checkout-then-commit workflow on GitHub-hosted
runners.

**Standing check, so this doesn't need remembering again:**
`scripts/check_action_pins.py`, run quarterly by
`.github/workflows/check-action-pins.yml` (09:27 UTC, 1st of
Jan/Apr/Jul/Oct) and on demand via `workflow_dispatch`. It reads every
SHA-pinned `uses:` out of the workflow files, asks the GitHub API for
each action's latest release, and opens (or refreshes) a single
`action-pins`-labelled issue — *Re-pin GitHub Actions to newer SHAs* —
carrying the exact old → new SHA and `# vX.Y.Z` comment to write.
Everything-current is a clean no-op run, no issue. Change `*/3` to `*/4`
in the cron for a four-monthly cadence instead of quarterly.

When the issue shows up: re-resolve each SHA independently first (the
issue body includes the `git ls-remote --tags` line), skim that
release's notes for anything that touches this kind of workflow, bump
the pins, close the issue.

---

## Booking links — done (2026-09-18)

Raised 2026-09-17, scoped 2026-09-18 (see the update that was here), built
and verified live the same day. Full design and verification record moved
to `PLAN.md`'s Phase 2 section rather than duplicated here.

`trs`/`marker` came from the user's own Travelpayouts dashboard (walked
through live this session — new Project "Flight Alerts", ID 575278) and
are in `config/sweep.yaml`'s `booking_links` block, not invented or
assumed. Real API round-trip confirmed against 3 real flagged fares before
wiring into `sweep.py`; one resulting link followed in-browser and
confirmed it lands on a genuine Aviasales search page with the right
marker attached.

**Not yet true of a real sent digest** — today's sweep already ran before
this landed, so the earliest a real flag gets a link is tomorrow's sweep,
and the earliest a recipient sees one is the next Friday digest.

---

## Personal website: land the project page that's already built

Raised 2026-09-17. A case-study writeup already exists
(`uk-flight-deal-scanner.md`, handed over that session) — first person,
matched to the site's existing voice, built for `rohit-nair.com`'s Astro
content collection at `src/content/experiments/` (a separate repo from
this one). The site's chrome (back link, date line, footer) comes from
its own layout, not from the file's content, so the file is meant to
drop in as-is, frontmatter keys adjusted to match whatever an existing
entry (`credit-watchlist-experiment.md`) actually uses.

**Status as of the last check:** `rohit-nair.com/experiments/
uk-flight-deal-scanner` still 404s — written, not yet landed in the site
repo. This is a "finish wiring in something already built" task, not a
"write it" task if picked up again — check whether the file still exists
wherever it was saved before rebuilding it.

## Website signup form for the weekly digest

Raised 2026-09-17, not scoped or started. The idea: let a visitor to the
personal-site page above add themselves to the digest's recipient list
directly, instead of the current manual process (edit `.env`'s
`NOTIFY_RECIPIENTS` line by hand, then `gh secret set` the whole updated
list — GitHub Secrets are write-only, so `.env` is the only place the
real current list is ever readable again).

**The real constraint to design against, not the mechanism:** the
personal site is a static Astro site with no described backend (checked
while building the page above), and this whole project runs under a hard
zero-cost rule (`Brief.md`). Whatever collects a signup has to clear
both. Not designed yet — worth checking what's actually available before
picking an approach, the same way every other provider choice in this
project got settled (e.g. whether Resend's already-verified domain could
plausibly receive inbound mail too, before assuming a whole separate
service is needed).

## Check GitHub status of this project

Raised 2026-09-17, scope not given — recorded as-is rather than guessed
at. Plausible readings worth checking before starting, not assumed:
repo presentability (description, topics, README polish) ahead of
linking it publicly from the personal site above; GitHub Actions/CI
health specifically (though `data/heartbeat.jsonl` and `data/
notify_heartbeat.jsonl` already cover the pipeline's own health); or
something else entirely. Ask which before acting.
