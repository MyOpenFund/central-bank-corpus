# central-bank-corpus

Builder for a corpus of **official central-bank documents** — first-hand sources only,
for downstream RAG / analysis. Part of [MyOpenFund](https://github.com/MyOpenFund).

**39,400+ documents** from **61 of the 63 BIS member central banks** — policy decisions,
minutes, speeches, working papers, reports, statistics — with day-precision dates where the
bank publishes them, honest provenance on every row, and a self-healing nightly pipeline
(dead-URL quarantine, publication-cadence watchdog, automated recovery).

**Scope:** document families A–F (see `taxonomy.py`). **Targets:** the 63 BIS member central banks.
**Rule:** official primary sources only — every document comes from the issuing bank's own
domain, or `*.bis.org` (the official re-host for speeches). No academic-curated datasets,
no machine-translated or model-generated text.

> 📊 Counts: `python -m cb_corpus report` (bank × type × year completeness matrix). Full inventory:
> `python gen_corpus.py` → **`CORPUS.md`** (generated from the per-bank manifests, not committed).
> 🤖 RAG handoff contract (schema, filters, citation): **`INGESTION_RAG.md`**.

## Use the corpus: `pip install myopenfund-central-bank-corpus`

List the documents, then download those of a bank, a type and a period from the sites that
publish them (once the first version is on PyPI):

```bash
central-bank-corpus list --bank ecb --type A3 --since 2024
central-bank-corpus download --bank ecb --type A3 --since 2024 --to my-documents
```

Guide: **[docs/PACKAGE.md](docs/PACKAGE.md)**. The rest of this page is about the harvester that
builds the list; its commands (`python -m cb_corpus`) are internal and may change at any time.

## What's wired up

- **BIS speech index** (`sources/bis_speeches.py`) → speeches (C1) for all 63 banks from the
  BIS Drupal XML sitemap (`/sitemap.xml` → paged `/default/sitemap.xml?page=N`, speeches at
  `/speeches/YYYYMMDD-<slug>`, since mid-2026); keeps the **original PDF** (the page's PDF
  button) or, for the many speeches BIS now publishes without one, the **HTML page** itself
  (`html_path`), printed to PDF from its **speech text only** (`sources/bis_speech_text.py`:
  `Config.bis_speech_text_selector`, `article div.text__component`, footnotes included; the
  site menu, about a third of the page, is left out), offline by a local Chrome print. Under the
  title comes the page's occasion line (`Config.bis_speech_occasion_selector`, `article span.fs-4`:
  who spoke, in what role, where and on which day), then the row's date, labelled
  `Publication date given by BIS: YYYY-MM-DD`; a page without the occasion line is printed without it. A page
  without the speech text (fewer than `Config.bis_speech_min_words`, 100) or a failed print is a
  failed download, never a row holding the menu, and ends the run at rc `3` on the first one
  (a template change); after five nights such a URL is quarantined like any other, so only the
  Sunday sweep shows it again. Speeches stored before this rule are re-printed offline by
  `bis-speech-text --write` (dry run without `--write`: `doc_id words` per row; exit `3` when a
  row has no text, no stored page, a page that no longer matches its `sha256`, or fails to
  print; a row whose artifact `replace-artifact` replaced is skipped as `skip-replaced`; pages
  without the occasion line are counted as `no-occasion`, not a failure), which appends every re-printed `doc_id`
  to `data/reports/bis_speech_text.jsonl` for re-embedding (last line per `doc_id` wins);
  `convert-html` and `retry-html` print such rows the same way, never from the live page.
  More than `Config.bis_max_failed_fraction` (20 %) failed downloads, and at least
  `Config.bis_min_failed` (5), end the run at rc `3`. The walker never
  goes below `Config.bis_drupal_floor` (2026-06-01): older speeches stay under their legacy
  `/review/rYYMMDDx.pdf` rows (BIS 301s those URLs to the new pages, often re-dated), which
  `bis-sitemap` bridges to the new URLs first (`bis_bridge.py`: `alt_source_urls`/`alt_urls`,
  `doc_id` unchanged), so a moved speech never gets a second id. An index that reaches no
  page, a sitemap with no speech, or a newest speech older than `Config.bis_fresh_days` (30)
  is a truncation (rc `3`): the 2026-08 move went unnoticed for four months at rc `0`. Institution attribution is **alias-aware**
  (`banks.py::BIS_ALIASES`, accent/apostrophe-insensitive) so renamed / historical / native
  BIS labels (e.g. "Bank of Latvia" → `lv`, pre-2010 "…US Federal Reserve System" → `us`)
  still map to the right bank instead of being silently dropped.
- **RePEc / IDEAS discovery** (`sources/repec.py`) → working papers (D1/D2) for every bank in
  `SERIES` (13), including those with a native source (second source, deduped).
  **Paginates** the full series back-catalogue and reads the publication month
  from the IDEAS `citation_*` metadata (RePEc is month-only → `date_precision="month"`;
  a page with only `citation_year` is dated 1 January with `date_precision="year"`).
- **Working Papers v3 — native bank-site discovery** (the 5 big banks: ecb, us, jp, gb, de;
  fr and se added 2026-08). Each gets a native scraper with the **exact publication day** from
  the bank's own site (`sources/{ecb_foedb,fed_wp,boj_wp,boe_wp,buba_wp,bdf_wp,riksbank_wp}.py`),
  RePEc stays a second source. Rule: migrate a bank's rows before switching it to native download
  ([docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md)).
  `wp-migrate` rewrites existing rows' dates in place (key→URL→exact-title join, `doc_id`/
  `sha256`/`local_path` untouched, zero re-downloads); `wp-dates` recovers the day for legacy
  rows via PDF `/CreationDate` + Wayback into the **committed** `data/wp_dates_index.jsonl`
  (run-once, replay-forever). See [docs/WP_V3_SUMMARY.md](docs/WP_V3_SUMMARY.md).
- **Policy dates** (`dates.py`, `policy_dates.py`) → for the policy core (A1 A2 A3 B1 E1 F1 of
  ecb, us, gb, au, ca, jp) every row says how precise its date is (`date_precision`: a month or
  a year is stored as the first day of the period, never passed off as a day) and what the date
  is (`date_kind`: `meeting` / `publication` / `period`, decided row by row by
  `dates.policy_date_kind`). One rule table per bank and document type
  (`dates.POLICY_DATE_RULES` / `POLICY_DATE_KIND` and its documented exceptions) is shared by
  the producers of new rows and by the `policy-dates` backfill, so the nightly sync and the
  backfill agree by construction. A producer that states no precision gets `null`, not `day`. Contract and
  per-bank table: `INGESTION_RAG.md` §1a.
- **Per-bank adapters** (`adapters/`) → site-specific listings (A/B/E/F + native D1/D2). Bespoke
  `ECBAdapter`, `FedAdapter`, `BoJAdapter` (jp), `BoEAdapter` (gb), `BubaAdapter` (de),
  `BdfAdapter` (fr), `RiksbankAdapter` (se), `RBAAdapter` (au); TOML-declarative adapters
  (`banks_sources.toml`: ch/ca; a missing/empty/malformed file, an unknown bank code or an
  unknown section prints an `[adapters] WARNING` on stderr — a malformed file only skips the
  declarative adapters, it never breaks the CLI). `GenericAdapter`
  (C1 + RePEc D) is the default. **Rate decisions, policy statements & minutes (A1/A2/A3) are
  wired for the majors.**
- **Bank-of-England official recovery** (`sources/boe_wp.py` + `pipeline.run_boe_wp_recovery` /
  `run_boe_recovery`) → BoE working papers and MPC minutes from the bank's **own sitemaps**
  (`/sitemap/staff-working-paper`, `/sitemap/minutes`), since IDEAS only carries the pre-2017
  dead URLs. Generic over any BoE sitemap section (reports/FSR are a one-line addition).
- **Wayback recovery** (`sources/wayback.py`) → official PDFs a bank has taken offline, fetched
  from archive.org's raw snapshot (`provenance="wayback"`, fully audited). Used for the Riksbank.
  CDX queries carry the target URL percent-encoded, so query strings (`?la=en&hash=…` on every
  Bank of England media URL) reach archive.org intact; a `#fragment` is dropped from the CDX
  query (archive.org indexes URLs without it).
- **HTML→PDF** (`htmlpdf.py`) → HTML-only documents (e.g. ECB monetary-policy accounts) are
  rendered to PDF via headless Chrome; the **raw HTML is also kept** (`html_path`; `sha256` is
  the HTML's, `local_sha256` the PDF's). Chrome runs
  with `--no-sandbox`, so **every** launch of a URL (Storage, `convert-html`, `retry-html`) goes
  through one guard (`htmlpdf.render_allowed`; the one exception is the local print of a BIS
  speech text, `htmlpdf.render_local_html_to_pdf`: only our own sanitised document, with a CSP
  forbidding every sub-resource, no host-name resolution and a fresh profile): a render is **refused** when the URL is not http(s), contains a
  backslash/whitespace/control character, or its host is, or resolves to, an address in
  `Config.render_blocked_networks` (default: loopback, RFC 1918, link-local incl. cloud metadata,
  CGNAT `100.64.0.0/10` = the tailnet, multicast/reserved, the IPv6 equivalents, and IPv6 forms
  that embed an IPv4 address: NAT64, 6to4, IPv4-compatible). The HTML then stays the artifact;
  each refusal prints a `render refused` stderr line and is counted (`render refused: N` per
  `save_many` batch, `refused` in the `convert-html` / `retry-html` summaries).
  **Residual limits:** only the top-level URL is checked — Chrome follows redirects, loads
  sub-resources and re-resolves DNS itself, none of which is inspected; a full guarantee needs
  an egress proxy (Backlog follow-up).
- **Storage / dedup** (`storage.py`) → **per-bank manifests** `data/manifest/<bank>.jsonl`
  (a legacy single `data/manifest.jsonl` is auto-split on first use); committed to git for
  replayability. Every append and every rewrite is fsynced before it counts; an append first
  makes sure the file ends with a newline, so a row never welds onto the fragment of a torn append (a fragment
  left by a crash or a full disk in the same run is cut and kept as `<file>.torn`, a later
  different one as `<file>.torn.<hash>`, never overwritten). Dedup on `doc_id` (stable hash of bank+type+**url** — date-independent, so
  correcting a date is a pure metadata update, no id churn), persisted `alt_urls`, and content
  `sha256`. **No domain guard** — discovery owns URL quality. A record whose bytes another
  row already owns (`skip:duplicate-content`) is remembered on that owning row (its URL into
  `alt_urls`, its source page into the optional `alt_source_urls`), so the next run skips it
  before any fetch instead of re-downloading it every night. Only when the owner row is a
  **real PDF owner (no `html_path`)**: an HTML owner — including a page rendered to PDF by
  `html_to_pdf`, `convert-html` or `retry-html`, whose `sha256` is still the HTML's — keeps the
  URL for the current run only (retried next night), unless `Config.stamp_duplicate_html=True`.
  `recover-downloads` applies the same rule to its duplicate self-healing (log label `recover`):
  a dead URL whose owner is not a real PDF is neither stamped nor released from quarantine, and
  is re-evaluated by the next recover pass. The stamp is an add-only merge done under the bank's
  manifest lock on a fresh read of the owner row. Every duplicate is logged in
  `data/reports/duplicate_stamps.jsonl` (`persisted` = owner eligible and found; an
  `error` field when the stamping itself failed), with one
  `duplicate-content: N (stamped U urls on R rows)` stderr line per batch when N > 0.
  **Content check** (`pdfcheck.py`): an HTTP 200 is not a document. Each candidate URL's bytes
  are checked **before** the sha256 dedup, so an error page is never stored nor becomes a dedup
  owner. Bytes that claim to be a PDF (server mime `application/pdf`, or an expected PDF not
  served as HTML) must hold `%PDF` in their first 1,024 bytes, be at least
  `Config.min_pdf_bytes` (default 1,024) and, with `Config.pdf_require_eof` (default true), hold
  `%%EOF` in their last 2,048 bytes (the three fields default from the environment variables
  `CB_MIN_PDF_BYTES`, `CB_PDF_REQUIRE_EOF`, `CB_PDF_URL_SERVED_HTML`; an invalid value warns on
  stderr and keeps the default — see deploy/README.md). Bytes holding `%PDF` in their first
  1,024 bytes are judged as a PDF even when the server says `text/html`: they pass that check
  and are stored as a PDF, or fail it and are refused for their PDF reason (truncated, too
  small), whatever the producer and `pdf_url_served_html`. A producer that expects a PDF but gets HTML (consent wall,
  error or "moved" page) is refused with `Config.pdf_url_served_html="reject"` (default;
  `"accept"` = the old behaviour, the HTML is stored and rendered). A failing candidate is
  skipped and the next fallback URL tried; when none passes, `save()` raises
  `ContentCheckFailed`: the record is a download error (`download_errors.jsonl`, quarantine,
  `error` in the counts, plus a `bad-content` sub-count and the run-report's `bad_content`
  counter) and one `bad-content: N` stderr line per `save_many` batch. HTML
  producers are untouched. Artifacts are written atomically (hidden `.part` temp file in the
  same directory, created under the umask, `fsync`, `os.replace`); Chrome renders to a temp
  path and its output must pass the same PDF check before it replaces the HTML as the
  artifact — in `save()`, `convert-html` and `retry-html` alike (`retry-html` adopts a PDF
  already on disk only if it passes the check). Rows already bound to bad bytes before this
  check are not detected (it guards new writes).
  **Quarantine** (`quarantine.py`): parallel discover workers share
  `data/download_quarantine.jsonl`; every write takes its sidecar `flock` and first replays the
  lines other processes appended, so no worker regresses another's night count or resurrects
  a released URL (`flock` is advisory; on a network filesystem it depends on the server).
- **Reindex from disk** (`pipeline.reindex_native_from_disk` / `reindex_bis_from_disk`, CLI
  `reindex-from-disk`) → rebuild manifest rows for PDFs that are **on disk but missing from the
  manifest** (e.g. the manifest was reset/lost while downloads kept accumulating). Replays
  discovery — native per-bank adapters (`--source native`, default; covers C1/A/B/E/F) or BIS
  sitemaps (`--source bis-sitemap`; C1: replays the pre-2026 yearly sitemaps, which BIS no
  longer serves: when the index lists no yearly sitemap it stops with one `error:` line, exit 1) — to recover each document's exact **date** and **title**,
  then writes the row **without re-downloading the PDF**, matched to the on-disk file by the
  stable `doc_id`. Dry-run by default (`--write` to persist); idempotent. An on-disk `.pdf`
  that fails the PDF content check (truncated, too small, an error page) returns
  `skip:bad-content` with one stderr line naming the file: it is never indexed, is left in
  place, and is tallied as `bad-content` (`bad_content=N` in the summary line, dry run too).
- **Completeness matrix** (`completeness.py`) → expected-vs-downloaded per (bank × type × year):
  `ok / partial / missing / unknown`.
- **Fetcher** (`http.py`) → per-host rate limit (0.5s default) + retries with exponential
  backoff (5xx and network errors). A 4xx is retried only if listed in
  `Config.retry_http_4xx` (default 403/408/429); any other 4xx (404, 410, …) fails at once
  without backoff. Deliberately **not** robots-gated; set your own contact via the
  `CRAWLER_CONTACT` env var (defaults to this repo's URL).
- **Reproducible rebuild** (`pipeline.py`) → idempotent re-runs; `run(..., max_rounds=N)`
  re-crawls until a clean round (no new docs, no errors); discovery failures are logged to
  `data/discovery_errors.jsonl` (no silent drops).

## Install / test

```bash
pip install -r requirements-dev.txt      # runtime deps + pytest + pytest-socket + vault-contract
python3.13 -m pytest -q
```
> The suite is network-free by construction: `pytest.ini` sets `--disable-socket`,
> so a test that reaches for the network fails instead of crawling a live bank.
> Use **`python3.13`** — that interpreter has the dependencies in this environment
> (`python3` resolves to 3.14 without them).

## Operations

Every work command (`discover`, `bis-sitemap`, `repec`) writes `data/vocabulary.json` (the
documents-contract vocabulary the vault reads before the manifests; rewritten only when the
code changed it; a failure to write it is logged, listed under `warnings` in the run report
and makes that command degraded, `3`, without stopping its crawl; in `run-job.sh sync` a
persistent failure still ends the nightly sync as failed, because each per-bank `discover` exiting
3 counts as a failed bank: the crawl data is kept, the autocommit is skipped) and appends a structured
run-report line to `data/runs.jsonl` (run id, per-source counters, fetch
errors, `bad_content` — failed documents whose URLs served the wrong bytes —,
an explicit `truncated` flag) and exits honestly: `0` clean, `1`
fatal, `3` degraded — a run that did no useful work never exits 0. Two more rules make a
partly failed run degraded even when other documents were new (TASK-72): a native bank/type
whose **every** listing request failed (a block, or every listing URL gone) is a truncation,
whatever other banks found (one failed listing among good ones is only logged, e.g. a year
page not published yet); and a bank (or a RePEc series) whose failed downloads number at
least `Config.source_min_failed` (5) **and** exceed `Config.source_max_failed_fraction`
(20 %) of its downloads tried ends the run at `3` (the BIS rule of `bis-sitemap`, for every
source; before, one new document hid any number of failures). The operator sets both through
`CB_SOURCE_MAX_FAILED_FRACTION` / `CB_SOURCE_MIN_FAILED` (an invalid value warns once and the
default applies). With `--rounds` > 1 both rules judge the last round, so a failure a later
round recovered does not degrade the run. A failed retry of a URL already in the quarantine
(the Sunday sweep, `QUARANTINE_RETRY=1`) is left out of both shares, BIS and per source: it is
counted apart (`error-quarantined`, a sub-count of `error`), so 44 dead URLs retried every
Sunday do not degrade it; a URL failing its first nights still counts. An HTTP 404
on an IDEAS listing page after the last one (not linked from the previous page)
ends the RePEc walk cleanly (no truncation; the run can still be degraded for
other reasons); a 404 on page 1, or on a page the previous one links to, stays a
truncation (`3`). IDEAS listings are walked up to `Config.repec_max_pages`
pages per series (default 200): a loop guard, not a data limit (the largest
series had 17 pages in November 2026). Reaching it is a clean end when the last
page read advertises no next page, and a truncation when it does. Each source
in the run-report also carries `skipped` (reason → count) and `skip_samples`
(reason → up to 5 samples) for the RePEc paper pages a walk passes over:
`paper_gone` (HTTP 404/410), `paper_fetch_failed` (any other fetch failure) and
`paper_no_pdf` (no PDF link on the page). They are counted for visibility and
never affect the exit code. The maintenance commands follow the same rule (TASK-86): `reindex-from-disk`,
`convert-html`, `retry-html`, `sweep-orphans`, `replace-artifact` and `recover-downloads`
exit `3` when an operation failed (a render or save, a move or hash, a bank whose discovery
crashed, a discovery error, a yearly BIS sitemap that could not be read), and `0` otherwise.
Known leftovers of the data are findings, not failures: orphans found, rows unmatched, a URL
the render guard refuses, a speech page without its text, an unresolved plan row. Under
`run-job.sh` a one-shot that exits `3` ends FAILED with ntfy and skips the autocommit; its
manifest changes stay on the volume and the next clean run commits them. The NAS
wrapper pushes an ntfy notification on non-zero exits when `NTFY_URL` is set
(absent = no-op).

### Maintenance: policy-dates backfill

`policy-dates` gives every existing policy-core row the best date its own title or URL
carries, with its precision and its kind. No network, no file moved; it writes the keys `date`,
`year`, `date_precision`, `date_source`, `date_kind` and nothing else (`doc_id`, `sha256`,
`local_path`, URLs and titles are never touched). New rows need no backfill: run it once, and
again whenever the summary of a dry-run shows something other than `unchanged`.

```bash
python -m cb_corpus policy-dates                       # dry-run: summary + data/reports/policy_dates.csv
python -m cb_corpus policy-dates --banks gb --types A3 # restrict the scope
python -m cb_corpus policy-dates --write               # apply (idempotent: a second run writes nothing)
```

The CSV has one line per row in scope: `old_date`, `old_precision`, `new_date`,
`new_precision`, `kind`, `action`, `rule`, `evidence` (the title or URL fragment the date was
read from), `fields_changed`, then `title` and `document_url` to check against. Actions:

| `action` | Meaning | Written |
|---|---|---|
| `to-day` / `to-month` / `to-year` | the date and/or its precision label changes | yes |
| `day-confirmed` | the URL or title names the very day the row holds (first-of-month included): the date stays, `date_precision: day` and `date_kind` are written | yes |
| `kind-only` | date and label already right; `date_kind` is added | yes |
| `misfiled` | not a document of its series (an Inflation Report or a press-briefing transcript filed as Bank of England minutes): dated like its page, **no** `date_kind`. Reported on every run, so the list stays visible | date keys, first run |
| `unchanged` | nothing to do | no |
| `not-a-report` | an index page under a report path: never dated (only a false precision label on its null date is cleared) | label only |
| `no-evidence` | neither title nor URL names a date | no |
| `conflict` | the title and the URL name different periods | no |
| `mismatch` | the evidence falls outside the period the stored date asserts: its explicit `date_precision` when it has one (a date labelled `day` is never moved, a `month` stays in its month, a `year` in its year), else its shape (an unlabelled 1 January may become any day of that year, an unlabelled 1st any day of that month, nothing else moves) | no |

`new_date` and `new_precision` are what the row holds after the write, key for key (an empty
`new_precision` = the row keeps no label: its day is plausible but not confirmed). The `note`
column flags rows to know about whatever their action: `stub: …` (page captured before
publication), `individual projections: …` (Federal Reserve `SEPcompilation` files, released
about five years after the meeting they are dated at), `misfiled: …`.

`--allow-moves` also applies the `mismatch` rows. It is a deliberate, scoped action: it refuses
to run without `--banks` and/or `--types`. Files are never moved, so a date moved to another
year leaves `local_path` under the old year folder (`data/raw/<bank>/<type>/<old year>/…`).

**On the NAS** (the volume owns the manifests; the write goes through the job lock, see
[deploy/README.md](deploy/README.md) §4):

1. `cb-campaign` with `command: ["/app/deploy/run-job.sh", "campaign", "policy-dates"]` — the
   dry-run. It changes nothing and commits nothing.
2. Read `reports/policy_dates.csv` on the volume: filter `action`, check `evidence` against
   `title` / `document_url`. Rows in `conflict`, `mismatch` or `no-evidence` are yours to judge; they
   are never written.
3. Same stack with `"policy-dates", "--write"`. The autocommit pushes the manifests.
4. Re-run the dry-run: every dated row must read `unchanged`.
5. **Cadence watchdog.** The next weekly run (Sunday 06:30) sees the new dates:
   - `gb A3` and `gb E1` get real intervals, about 46 and 92 days instead of 366 (every row
     used to sit on 1 January). No alert.
   - **One new series is reported overdue: `jp A3`** (`NEW OVERDUE jp A3` in `nas_runs.log`,
     once; with `NTFY_URL` set and a failing push it is logged again on every run until a push
     is delivered). It had too few dated rows to be judged before. It is not a silence: BoJ minutes are
     dated at their meeting and released after the *following* meeting, so the series is
     structurally "late" by one interval and will alert again after each recovery. Either
     leave it (the state file remembers a known-overdue series: one line, once per silence) or
     mute it before that run by appending this line to `cadence_state.jsonl` on the volume:
     `{"bank_code": "jp", "doc_type": "A3", "muted": true, "reason": "minutes dated at the meeting, released after the following one"}`
     (end the line with a newline, or the next automatic append is glued to it and the mute
     is lost; a muted series stays in `cadence.jsonl`, it is only never alerted; delete the
     line to lift the mute).
6. **Stub pages.** Seven Bank of England rows (five `gb A3`, two `gb E1`, all 2026) were
   captured before the document was published: their title ends in "(to be published at
   12pm)" and the stored file is the placeholder page. They get the month of their title — one
   of them (`December 2026`) lies in the future until the document appears, and is `gb A3`'s
   latest date for the watchdog meanwhile. The stub is stored under the real URL, so the real
   document is never fetched. Their `doc_id`s are the CSV lines whose `note` starts with
   `stub:`; to get the real documents, delete those rows and their files, then re-run the Bank
   of England recovery (`pipeline.run_boe_recovery`). `policy-dates` does not do it.
7. The vault picks the dates up at its next ingestion of the manifests (it upserts `date`,
   `year` and the extra keys on `doc_id`; nothing is re-downloaded or re-embedded). The search
   index (Qdrant payloads) is **not** updated by this command nor by the vault: another tool
   syncs the payload metadata afterwards, so date filters keep the old dates until it has run.

### Maintenance: bis-bridge (one-shot, chantier R13)

BIS moved every speech to its Drupal site and answers each legacy `/review/rYYMMDDx.htm`
**and** `.pdf` with a 301 to the new HTML page, so a legacy C1 row can no longer be
re-downloaded from its `document_url` (with `pdf_url_served_html="reject"` the HTML is
refused, never stored). `python -m cb_corpus bis-bridge [--years …] [--banks …] [--write]`
reads that redirect for every legacy C1 row (one HEAD each, redirects not followed, ~17.8k
requests at the 0.5 s throttle ≈ 2 h 30, once) and stamps the new page (`alt_source_urls`)
and PDF (`alt_urls`) on the row, add-only, `doc_id` unchanged; `save()` then falls back to
the alt URL. Dry-run by default (counts only). Resumable: bridged rows are skipped and
stamps are flushed every `Config.bis_bridge_flush_every` (500) rows. Rows not resolved are
listed in `data/reports/bis_bridge_unresolved.csv` (rewritten each run: `not_found`,
`other_status`, `error`); a failed request (5xx, network) ends the run at rc `3`, and a
re-run finishes it. It writes a `runs.jsonl` row (`command: bis-bridge`). `bis-sitemap`
runs the same bridge itself for the legacy rows dated after
`Config.bis_drupal_floor - Config.bis_bridge_margin_days` (60), so the nightly does not
depend on this command.

### Maintenance: orphan sweep

An *orphan* is a file under `data/raw/` whose name is not a manifest `doc_id`
(left behind by an earlier id scheme, or by a manifest reset). Most orphans are
byte-identical to a document that is indexed under another id.

```bash
python -m cb_corpus sweep-orphans                 # dry-run: classify + report, moves nothing
python -m cb_corpus sweep-orphans --move          # move duplicates to data/raw_orphans/ (mirror tree)
python -m cb_corpus sweep-orphans --banks ecb,us  # restrict the walk
```

Rules: a file whose sha256 is owned by a manifest row is a **duplicate** and is
moved (atomic rename, never overwritten, and only after verifying that the
owning row's own file is still on disk with the same size and sha256 — the
sweep never removes the last good copy of a document); any other orphan is
**unindexed** and stays in place — follow up with `reindex-from-disk` on that
scope. Indexed files are never touched; symlinks are ignored; an unreadable
file is reported (`hash-failed`), never moved. A hidden `.part` temp (an
atomic write in progress) younger than `--temp-min-age-hours` (default 24) is
skipped; an older one, left by a killed process, is reported as `stale-temp`
(`temps_stale`) and moved only with `--move`, counted apart from the duplicates
(`temps_moved` / `temps_move_failed`; `moved` / `move_failed` count duplicates
only); a stale temp that cannot be hashed gets a `hash-failed` row like any
orphan and is never moved. A `kept-owner-missing` row
carries the reason (`error`) and the resolved `owner_path`. Every run writes
`data/reports/orphan_sweep_<ts>.jsonl` (one line per orphan) and
`orphan_sweep_<ts>.summary.json`. Exit 0 when the sweep completed (failed
moves are counted in the summary), 1 on a fatal error.
`data/raw_orphans/` is walked by nothing and pushed by nothing; delete it by hand
once the vault confirms nothing is missing. Run it under the NAS job lock
(`run-job.sh campaign sweep-orphans …`) or outside the nightly sync window.

### Maintenance: replace or retire a bad artifact

`audit-pdfs` lists stored PDFs that are not the document; `save()` never re-downloads
a known `doc_id`, so they are fixed from a reviewed plan CSV
(`doc_id,action,candidates,note`; example: `deploy/plans/2026-11-19-audit-pdfs.csv`):

```bash
python -m cb_corpus replace-artifact --plan deploy/plans/2026-11-19-audit-pdfs.csv          # dry-run
python -m cb_corpus replace-artifact --plan deploy/plans/2026-11-19-audit-pdfs.csv --write
```

- `replace`: `candidates` = space-separated URLs and/or `wayback` (the newest HTTP-200 PDF
  captures of the row's own `document_url`, one per distinct payload, at most
  `--wayback-max-captures`, default 10). The first candidate passing the content check
  (same rule as a download) whose bytes no other row owns wins; a candidate another row
  already owns is noted in `tried` and the search goes on (outcome `duplicate-of:<doc_id>`
  only when nothing else won). `--write` replaces the file atomically at the same path (an
  `html_path` sibling is untouched) and updates the row: `sha256`, `mime_type`, the winning
  URL first in `alt_urls` (a download still tries `document_url` first: the winning URL becomes
  the first fallback), one more entry in the `artifact_replaced` history list. `doc_id`,
  `document_url`, `local_path` never change. Only `.pdf` artifacts can be replaced, and not a
  file another row also points at.
- `retire`: `candidates` = `duplicate-of:<owner doc_id>`, a real PDF owner whose file passes
  the content check and matches its `sha256` (and is not the retired row's file itself, nor
  a hard link of it). `--write` stamps the retired row's `document_url`
  / `source_url`, and all of its own `alt_urls` / `alt_source_urls`, on the owner
  (`alt_urls` / `alt_source_urls`, as duplicate-content stamping does) plus a
  `retired_duplicates` audit entry, followed by the retired row's own
  `retired_duplicates` entries (chained retire), moves the file to
  `data/raw_orphans/` and removes the row from its manifest. The vault soft-deletes it at
  its next full ingest (the row stops being seen). An owner rendered from HTML is accepted
  only when the retired row's `document_url` is the owner's own after normalisation (one
  page under two spellings, see `url-duplicates` below), its stored HTML hashes to its
  `sha256`, a rendered PDF passes the content check, and every URL of the retired row is
  already the owner's: nothing is stamped on it.

Rows whose `document_url` is one URL after normalisation (duplicate slashes, two doc_ids
since `doc_id` hashes the raw URL) are listed by a read-only command, which also writes the
plan that retires them:

```bash
python -m cb_corpus url-duplicates          # reports/url_duplicates.csv + reports/url_duplicates_plan.csv
python -m cb_corpus replace-artifact --plan data/reports/url_duplicates_plan.csv           # dry-run
python -m cb_corpus replace-artifact --plan data/reports/url_duplicates_plan.csv --write
```

Per group it keeps the row whose `document_url` is already normalised (`single-slash`),
else the one found on the bank's own site (`bank-site`); a group no rule decides, or whose
rows differ in bank or doc type, is reported as `undecided` and left out of the plan.
`alt_urls` do not count. With nothing left to retire the plan has no rows, and
`replace-artifact` refuses it ("no rows"): that is the expected end state.

Outcomes per row (JSON on stdout, `data/reports/replace_artifact.csv`): `replaced` /
`would-replace`, `retired` / `would-retire`, `already-fixed` / `already-retired` (a rerun
changes nothing), `unresolved` (every candidate failed, nothing written), `duplicate-of:…`,
`error` (unknown doc_id or action, refused owner, ...); for the TASK-175 actions below,
`swapped` / `would-swap`, `needs-approval:…`, `rendered` / `would-render`, `changed-since-plan`,
`row-changed-since-plan`, `fetch-failed` and `orphan-move-failed` (the row is swapped but
its stale page could not be moved). A rerun says `already-fixed` only
if the winning candidate still serves the same bytes: a live URL whose file changed since
(a revision, a regenerated PDF) is replaced again, with one more history entry. Exit 0 when
the plan ran, 3 when a row ended `error`, `changed-since-plan`, `row-changed-since-plan`,
`fetch-failed` or `orphan-move-failed`, 1 when the plan itself is unusable. The dry run fetches the candidates but
writes only the report, line by line (a killed run leaves a partial report). The plan is
read as UTF-8 (a BOM is accepted); doc_ids are stripped and lowercased.


### Maintenance: abstract pages to papers (TASK-175)

About 3,500 rows (most D1 working papers found through RePEc: Fed FEDS/IFDP, Bank of
Canada, SNB, RBA, ...) store the paper's **abstract page** (`text/html`), not the paper; the
RAG cannot read them. Two steps, per bank, the second one reviewed:

```bash
python -m cb_corpus abstract-pdfs --bank us     # read-only: reports/abstract_pdfs/us_plan.csv,
                                                #   us_evidence.jsonl, cache/<sha256>.pdf
python -m cb_corpus replace-artifact --plan data/reports/abstract_pdfs/us_plan.csv \
    --evidence data/reports/abstract_pdfs/us_evidence.jsonl \
    --cache-dir data/reports/abstract_pdfs/cache          # dry-run, then the same with --write
```

`abstract-pdfs` reads each row's page politely (project User-Agent, `--min-delay` 2 s per
host, robots.txt obeyed, a challenge answer such as AWS WAF's is a failure and never worked
around, a host is stopped after `--stop-after-refusals` 5 refusals in a row) and decides,
per row, with the rules of `cb_corpus/abstract_pdfs_rules.toml` (number shapes and PDF file
names per series, non-paper words, host families, ...):

- **retire** onto the row that already holds the paper: same URL and same paper number;
  same title and same number; or the same bytes. A different number is never a duplicate
  (FEDS 2008-30 and 2010-19 are earlier versions of 2014-24 and keep their own rows);
- **paper**: the PDF the page links to whose file name carries the paper's number (from the
  row's IDEAS `source_url`) and whose first `--title-pages` pages hold the title
  (`--title-min-overlap` of its words within one window, or the whole title as a phrase
  for titles under `--title-min-tokens` words). The **oldest** Wayback capture that passes,
  over every known URL of the file, wins (point-in-time); the live file only when the
  index answered and no capture passed (`--live-fallback`). The capture time and
  `revision_possible` (capture later than the paper's date by more than
  `--revision-window-days`) go to the evidence and then to the row. Bank of Canada: the
  record id comes from the doi.org redirect and the files from the repository's OAI-PMH
  interface (its record pages are behind a bot challenge and are never requested); old
  bankofcanada.ca file URLs come from the Wayback index of their upload year;
- **render-page** / **render-sections**: no PDF at all (BoJ pages, ECB pages, old RBA papers
  whose PDF is dead: their section pages, joined in order);
- **unresolved** (evidence only, with a reason): no matching PDF, no text layer (scans),
  title mismatch, robots, the stored file no longer hashing to the row, ...; and the
  transient ones that make the run exit 3 (rerun later): Wayback unavailable (an index
  that does not answer, or an older capture that cannot be read: a newer version or the
  live file is never taken in its place), a stopped host, a fetch failure, a challenge,
  an error on one row (`planner-error:…`; the other rows are planned).

Redirects are followed hop by hop through the same checks; `--wayback-timeout` (300 s)
bounds one web.archive.org answer (a year of Bank of Canada uploads takes ~100 s). A run
on `--doc-ids` writes `<bank>_subset_plan.csv` / `_evidence.jsonl`, never the bank's own
files. A progress line goes to stderr every 50 rows.

The dates of a row never change; a date seen on the way (OAI record) is in the evidence.
`replace-artifact` writes the PDF as a new file `<dir>/<doc_id>.pdf` (the abstract page is
kept) and updates the row under the lock: for `paper`, `mime_type` application/pdf,
`sha256` the PDF's, `html_path` removed, the page in `abstract_path`, `artifact_origin`,
`artifact_url`, `artifact_captured_at`, `capture_lag_days`, `revision_possible`; for a
rendering, the rendered-row convention (`html_path` = the page, `sha256` the page's,
`local_sha256` the rendering's). The
previous `html_path` file goes to `raw_orphans/`. It refuses bytes other than the planned
ones (`changed-since-plan`) and a row changed since the plan (`row-changed-since-plan`),
both exit 3. Remove the cache after a clean write.

A paper that **may be newer than its row's date** is not written, in the dry run as with
`--write`, without an explicit yes: the date never changes, so a later version would pass for
the text known at that date. The outcome is `needs-approval:<reason>` (several joined by `+`),
the row keeps its abstract page, and the summary counts these lines per bank and per reason
(`needs_approval`; CSV columns `newer_reasons` and `newer_detail`, with the capture date when
it is late). The reasons:

- `re-upload`: a sign of a real re-upload. The chosen file's URL has an upload month
  (`/system/files/YYYY-MM/`, `/sites/…/files/YYYY-MM/`, `/uploads/YYYY/MM/`) after the row's
  month, or a revised or re-upload name (`_v2`, `revised`, `updated`, `_0`);
- `live-file`: no Wayback capture passed, so the file on the site today was taken (any address
  other than an archive one naming its capture, `/web/<14 digits>`);
- `later-capture`: an older capture exists, but it failed the paper check or was dead, so a later
  one was taken;
- `captured-late`: only the capture is late (`revision_possible`), with none of the signs above.
  Expected for old papers, since the Wayback Machine starts in 1996;
- `evidence-missing`: the evidence line lacks what the check needs. (No evidence line at all
  is an `error`, whatever is allowed.)

The yes is given per reason, for the bank whose plan it is; a line with several reasons needs
each of them:

```bash
python -m cb_corpus replace-artifact --plan data/reports/abstract_pdfs/us_plan.csv \
    --evidence data/reports/abstract_pdfs/us_evidence.jsonl \
    --cache-dir data/reports/abstract_pdfs/cache --allow-newer captured-late    # repeatable
```

What was allowed is kept in the row's `artifact_replaced` entry (`allowed_newer`). A row
dated to the year only is compared by year. If the row's date changed since the plan, the line
is `row-changed-since-plan`: plan again. A `retire` onto a row held back is
`needs-approval:owner` and waits with it. These lines are left undone on purpose, like
`unresolved`: they do not change the exit code (0 when nothing else failed).

`convert-html` and `retry-html` skip D1
rows by default (`--skip-doctypes`): rendering an abstract page would hide that the paper
is missing.

### Maintenance: Banque de France placeholder days (fr-month-dates)

The bank's legacy year pages show the 1st or the last day of the month where they do not know
the day. `sources/bdf_wp.py` labels such dates `month` (dated the 1st): a page whose dates are
all on a 1st or a month end, and, in a page that also has real days, a run of at least
`MIN_PLACEHOLDER_RUN` (3) consecutive papers all on a 1st or all on a month end. A lone 1st or
month end among real days stays `day`. Rows stored before that rule carry a false exact day;
this command applies the same rule to them, from the manifest alone (no network):

```bash
python -m cb_corpus fr-month-dates            # dry-run: JSON counts per year + data/reports/fr_month_dates.csv
python -m cb_corpus fr-month-dates --write    # apply, then re-run: only kept-isolated left
```

It reads the fr D1 rows with `date_source` bank_site and a `day` that comes from the legacy
pages (not from the new site, whose days are stated) and changes `date` and `date_precision`,
nothing else: the year never moves, and `doc_id`, paths and URLs do not depend on the day. The
report also lists the lone 1sts and month ends it keeps (`kept-isolated`). A report that lists
`relabelled` rows, the only list of their old days, is never overwritten: the next run writes
`fr_month_dates-2.csv` beside it (`csv_path` in the JSON). `--min-run` sets the
run length. The manifest is replaced atomically under its lock. Exit 3 when a row changed
during the run (`row-changed`, left alone), 1 on a bad option.

The search does not see the new labels yet. The vault takes them at its next ingestion of the
manifests, but a document already embedded is never offered again, so its points keep the old
day. After that ingestion, bring them in line with
[data-orchestrator](https://github.com/MyOpenFund/data-orchestrator) (date keys only, nothing
is embedded again):

```bash
data-orchestrator sync-metadata --collection central-bank-e5b-v1            # dry run: "documents to write" is about the number of relabelled rows
data-orchestrator sync-metadata --collection central-bank-e5b-v1 --write    # apply, then the dry run again: 0 to write
```

The dry run counts the relabelled rows that are embedded (the manifests of 2026-12-27 have 118
rows to relabel) and any other row whose dates changed since the last `--write`; its CSV names
each one: read it first. 0 at the first dry run means that the vault has not ingested the
manifests yet.

### Maintenance: the hash of a converted file (local-sha256)

A page printed to PDF keeps the page's hash in `sha256` (what the bank served). The PDF's own
hash is `local_sha256`, which a reader such as data-orchestrator's `reembed` compares with the
file at `local_path`. `Storage.save`, `convert-html`, `retry-html`, `bis-speech-text` and
`replace-artifact` (`render-page`, `render-sections`) write it with the PDF; swapping such a
row to a real document (`replace`, `paper`) removes it, `sha256` being the file's again. A file
stored as fetched has no such key. This command fills it on the rows stored before that rule,
from the files on disk (no network):

```bash
python -m cb_corpus local-sha256               # dry-run: JSON counts per bank + data/reports/local_sha256.csv
python -m cb_corpus local-sha256 --write       # apply, then re-run: already-set (and as-fetched) only
python -m cb_corpus local-sha256 --banks gb    # some banks only
```

It reads the PDF rows whose `html_path` is set and is another file (3,358 rows in the
manifests of 2026-12-27), plus any row that already has the key, and adds `local_sha256`,
nothing else. A filled hash records the file as found, after the PDF check only: it does not
prove that the file is the conversion of the page. Exit 3 when a row is left without a sure hash, each listed in the CSV: `missing`,
`empty`, `unreadable` or `bad-pdf` file (the content check of a download); `differs`, a stored
`local_sha256` that is not the file's, never overwritten: find out which is wrong, then render
the page again or restore the file; `damaged`, a document put there by `replace` that no longer
hashes to `sha256`; `other-file`, a file that is not the PDF the last conversion recorded (the
last `artifact_replaced` entry's `to_sha256` or, for a BIS speech, its last `pdf_sha256` in
`reports/bis_speech_text.jsonl`); `row-changed`, changed by another writer during the run (run again).

The vault takes the key at its next ingestion of the manifests. `reembed` reads it there: until
then it refuses a converted file. `sync-metadata` is not needed for this key: it compares the
dates, and the search does not read the hash.

### Maintenance: migrate-document-url (one-shot, 2026-11-19)

The manifest field `pdf_url` was renamed `document_url` (same value, so no `doc_id` moves).
Every reader expects `document_url`: a manifest row still under `pdf_url` stops the command
(`ContractRowError`, naming `migrate-contract`, which renames it too), and a
`download_errors.jsonl` entry under it stops recover-downloads (naming this command). The
NAS data was migrated on 2026-11-19; the one-shot stays for a clone holding older data. It
works on the raw JSON and renames the stored key:

```bash
python -m cb_corpus migrate-document-url            # dry-run: counts per file, writes nothing
python -m cb_corpus migrate-document-url --write    # rename, then re-run: renamed=0 everywhere
```

Per-bank manifests and `data/download_errors.jsonl` (the recover-downloads inventory), each
under its sidecar lock, re-read fresh under it: the key is renamed in place (same position,
every value unchanged; a row already migrated is kept byte-identical; the file is rewritten
only when a row changed, so a rerun does nothing; the rewrite goes through a temp file,
fsynced before `os.replace`, removed on any failure). Per file: `renamed`, `already_new`,
`both` (both names on one row: left untouched, listed by `doc_id`, exit 1, never guessed),
`no_url`, `torn` (a torn final manifest line: dropped on `--write`, fragment saved to
`<file>.torn`, like every manifest rewrite), `unparsed` (a download-error log line that does
not parse: kept verbatim). `--banks` restricts to those manifests (the log is then skipped).
Not migrated: `wp_dates_index.jsonl` and `download_quarantine.jsonl` never stored the key;
CSV reports are rewritten by their command; a recover-downloads `--candidates` file is the
operator's own input: a line still using `dead_pdf_url` is refused, asking for
`dead_document_url`. On the committed data (2026-11-19) the dry run counted 61 manifests,
39,665 rows, all `renamed`.

### Maintenance: migrate-contract (one-shot, 2026-11-20)

Manifest rows now follow the MyOpenFund `documents` contract (vault-contract 1.0.0, the rules
the vault enforces at ingestion; see [`INGESTION_RAG.md`](INGESTION_RAG.md) §1): `corpus:
"central-bank"` first, `source_code` instead of `bank_code`, `local_path` / `html_path`
relative to the data root (`raw/...`, no `data/` prefix, never absolute). New rows are
written that way and every command reads that form only: a row in an older form (no
`corpus`, `bank_code`, `pdf_url`, a `data/`-prefixed or absolute path) stops the command
with `ContractRowError`, naming the file, the `doc_id` and this one-shot, rather than being
filed under the bank `_unknown`; paths resolve against the data root, never the working
directory (`Config.resolve_stored_path`, the one resolver). The NAS manifests were migrated
on 2026-11-20 and the read-time transition removed the same day; the one-shot stays for a
clone holding older data (it works on the raw JSON, no reader involved) and rewrites the
stored rows:

```bash
python -m cb_corpus migrate-contract            # dry-run: counts per file, writes nothing
python -m cb_corpus migrate-contract --write    # rewrite, then re-run: upgraded=0 everywhere
```

Per row, in place (every key keeps its position, every other value is unchanged): `corpus`
added as the first key, `bank_code` renamed `source_code` (`pdf_url` too, if a row still has
it), the `data/` prefix dropped from `local_path` and `html_path` (an absolute path under the
data root is made relative), and on an undated row `date_precision` nulled and `date_kind`
dropped. With `--write`, a pre-split single `data/manifest.jsonl` is first split per bank.
It also writes `vocabulary.json` at the data root (the contract's vocabulary,
generated from `banks.py`, `taxonomy.py` and `models.PROVENANCES`; the nightly sync rewrites
it whenever the code changes it). Per-bank manifests only, each under its sidecar lock,
re-read fresh under it; a row already migrated is kept byte-identical and a file is rewritten
only when a row changed, so a rerun does nothing. Per file: `upgraded`, `unchanged`, `both`
(`bank_code` **and** `source_code` on one row: left untouched, listed by `doc_id`, exit 1,
never guessed), then the rows each change applies to (`corpus`, `source_code`,
`document_url`, `local_path`, `html_path`, `date_precision`, `date_kind`), `bad_path` (an
absolute path outside the data root: left as is, listed, exit 1), `refused` (a row the
readers would still refuse once upgraded -- `pdf_url` **and** `document_url`, an empty
`source_code`, another `corpus`: left as is, listed, exit 1; the file's other rows are still
upgraded) and `torn` (as `migrate-document-url`). A file with refused rows also gets a
`refused reasons:` line (a count per problem) and one `refused <doc_id>: <problems> -> fix by
hand: ...` line per listed row: this command cannot fix them (it would have to guess), the
operator edits them -- `pdf_url` next to `document_url`: remove `pdf_url` once its URL is
checked; an empty `source_code`: fill it with the manifest's bank code; another `corpus`: move
the row out of the manifest, never relabel it -- then runs the dry run again. Each id list,
and the per-row lines, show the first `--show-ids N` (default 20; `0` = all). `--banks`
restricts to those manifests. Not migrated:
`download_errors.jsonl` and the cadence files are not documents rows (their `bank_code` is
read back under that name by recover-downloads and cadence-watch). On the committed data
(2026-11-20) the dry run counted 61 manifests, 39,664 rows, all `upgraded` (`local_path`
39,664, `html_path` 6,714, `date_precision` 7, `both` 0); after `--write` (commit `5fec83a`)
a rerun upgrades 0 and `python -m vault_contract.check data/manifest --corpus central-bank
--vocabulary data/vocabulary.json --no-transition` reports 0 refusals.

## Use

```bash
python -m cb_corpus list-banks

# Speeches (C1) — single pass over the BIS Drupal sitemap, all banks at once
python -m cb_corpus bis-sitemap --download
# Legacy speech rows -> their new BIS URLs (one-shot, resumable; dry-run unless --write)
python -m cb_corpus bis-bridge --write

# Working papers (D1/D2) via RePEc (paginated, dated) — every wired bank, native ones included
python -m cb_corpus repec --download                  # all wired series
python -m cb_corpus repec --banks ecb,us --download

# Working Papers v3 — replace RePEc month-dates with native bank-site day-dates
python -m cb_corpus wp-migrate --banks ecb,us,jp,gb,de            # dry-run report + CSV
python -m cb_corpus wp-migrate --banks ecb,us,jp,gb,de --write    # apply (metadata only)
# Date guards (default on): a row keeps its date when the native one may be wrong for the
# stored text -- pdf_meta day, revised file (revised/updated/_v2/_Rev), re-upload (> --max-later-days
# 365, later than the next paper numbers by > --seq-max-days 150, or a stored /system/files/YYYY-MM/
# upload month > --max-upload-gap-months 1 away), or a move earlier than --max-earlier-days 31.
# The CSV's date_guard column says why. --exclude FILE leaves listed doc_ids alone; "off" disables a limit.
python -m cb_corpus wp-migrate --banks fr,se --exclude exclude.txt --max-earlier-days 31
# Recover the day for legacy / month-precision rows -> committed, replayable index
python -m cb_corpus wp-dates --write

# Policy core: honest dates, precision and kind from each row's own title/URL (no network)
python -m cb_corpus policy-dates                                  # dry-run summary + CSV
python -m cb_corpus policy-dates --write                          # apply (date keys only)

# Per-bank native listings (A/B/E/F + inherited C1/D), with convergence retries
python -m cb_corpus discover --banks us,ecb --types A3,E4 --download --rounds 3

# Reindex: rebuild manifest rows for PDFs on disk but missing from the manifest
# (recovers exact dates/titles, no PDF re-download). Dry-run report unless --write.
python -m cb_corpus reindex-from-disk --source native --banks ecb            # report
python -m cb_corpus reindex-from-disk --source native --banks ecb --write    # persist

# Completeness report -> CSV
python -m cb_corpus report --years 2015-2025 --csv data/reports/matrix.csv
```

Full rebuild from Python:

```python
from cb_corpus.pipeline import run_bis_sitemap, run_repec, run
run_bis_sitemap(dry_run=False)      # C1 speeches (single pass, idempotent)
run_repec(dry_run=False)            # D1/D2 working papers (paginated)
run(dry_run=False, max_rounds=3)    # native A/B/E/F per bank (converges)
```

## Before a real run

1. **Set your contact: `export CRAWLER_CONTACT="you@example.com"`.** It goes into the
   User-Agent of every request — it's how central-bank webmasters reach *you* (not the
   project) about *your* crawls; part of being a polite crawler. Without it, the UA points
   to this repository. Throughput is bounded by politeness
   (`min_delay_seconds`, default 0.5 s/domain; `host_min_delay_seconds`, 5 s for the ECB and
   Banca d'Italia, as their robots.txt asks); the rate limit is **per-host**, so banks on
   different domains crawl in parallel.
2. **Validate on a small window first.** Parsers were written to each site's documented markup,
   not all validated against live HTML. Dry-run one or two banks before a full crawl:
   ```bash
   PYTHONPATH=. python -m cb_corpus discover --banks us,ecb --since 2024-01-01   # no --download
   ```
   If a parser returns nothing / wrong rows: save the live HTML, adjust the pure `parse_*`
   function, and re-run its test in `tests/`.

**Completeness** (`report`) — status per (bank × type × year): `ok` (downloaded ≥ expected),
`partial` (0 < got < expected → re-crawl that bank/type/year), `missing` (expected but 0 → fix the
adapter/selector), `unknown` (no expected count). Add `expected_per_year` to an adapter (from the
bank's published meeting calendar) to turn `unknown` cells into real checks. A value is an int
(every year) or, when the cadence changed, eras `[(from_year, count), ...]`: the count of the
last era started on or before the year applies, `None` means no expectation, and a year before
the first era has none (`unknown`, not `missing`). The ECB tables follow the Governing Council's
switch to six-weekly meetings in 2015 (A1 20 / 11 / 8 from 1999 / 2002 / 2015; accounts A3 from
2015 only), the RBA's the move to eight meetings in 2024. `banks_sources.toml` takes the same form (`"none"` for no
expectation, TOML having no null).

## Reproducibility & reliability

- **Idempotent** — re-running skips already-saved docs (`doc_id` + `sha256`), so a full
  rebuild converges instead of duplicating.
- **Convergence** — `--rounds N` (or `run(max_rounds=N)`) re-crawls until a round adds nothing
  new and reports no errors, filling transient-failure gaps.
- **Visible failures** — discovery fetch failures are appended to `data/discovery_errors.jsonl`
  instead of being swallowed, so an incomplete run is detectable. Every native walk is also
  tallied (`BankAdapter._walk_native`): when all its listing requests fail, it is recorded as
  blocked and the run ends at rc `3` (see Operations).

## Adding a bank adapter

```python
from cb_corpus.adapters.base import BankAdapter, register
from cb_corpus.taxonomy import DocType

@register("gb")                       # overrides GenericAdapter for the Bank of England
class BoEAdapter(BankAdapter):
    native_types = (DocType.A3, DocType.E1, DocType.E2)
    expected_per_year = {DocType.A3: 8}          # MPC minutes/yr (or [(1997, 12), (2016, 8)])
    def _discover_native(self, doc_type, since):
        # fetch the bank's listing page(s) via self._fetch_text (records failures),
        # parse with a pure parse_* function, yield DocRecord(...)
        ...
```
C1 (speeches) and D1/D2 (papers) are inherited — only implement the native listings.
Use `self._fetch_text(url, context=...)` for listing fetches so failures are surfaced.
When a parser misbehaves, save the live HTML and adjust the relevant pure function
(`parse_listing`, `parse_minutes_links`, `parse_index`, `parse_series_page`,
`extract_official_pdf`), then re-run its test in `tests/`.

**Extending coverage** — the adapter build order is in `BANKS.md`; confirm any domain flagged
⚠️ there is reachable before a first crawl. To add working-paper series, extend
`sources/repec.py::SERIES` toward all 63 banks (verify each handle on IDEAS first).

## Layout

```
cb_corpus/
  taxonomy.py        DocType A1..G3, FULL_SCOPE (A–F)
  banks.py           the 63 BIS members + BIS_ALIASES (institution matching)
  models.py          DocRecord
  dates.py           date + precision from a title / URL; policy-core tables (date_kind, date rules)
  policy_dates.py    policy-dates backfill (date, precision, kind of existing policy rows)
  config.py          settings (UA, throttle, html_to_pdf, render_blocked_networks, PDF content check)
  http.py            fetcher (per-host throttle + retry/backoff; throttle() for Chrome)
  storage.py         manifest, dedup (doc_id + sha256), content check, atomic writes, HTML→PDF render, html_path
  pdfcheck.py        PDF shape check (magic, size, %%EOF) shared by save/reindex/render/recover
  filelock.py        sidecar flock shared by the manifests and the quarantine
  htmlpdf.py         headless-Chrome HTML→PDF (shared profile)
  completeness.py    expected-vs-downloaded matrix
  pipeline.py        run() (convergence), run_bis_sitemap(), run_bis_bridge(), run_repec(),
                     reindex_*_from_disk() (manifest recovery, no re-download), run_*_recovery()
  cli.py             command line (`python -m cb_corpus --help` lists every subcommand)
  runreport.py       run reports (data/runs.jsonl) + honest exit codes
  cadence.py         median-gap silence watchdog (cadence-watch)
  quarantine.py      per-URL download quarantine (dead-letter state; one local night per Storage instance = per process run of a command; locked writes, parallel-worker safe)
  recover.py         recover-downloads (inventory-driven Wayback recovery)
  orphans.py         sweep-orphans (quarantine on-disk duplicates)
  pdf_audit.py       audit-pdfs (stored PDFs against the content check, read-only)
  replace_artifact.py  replace-artifact (re-fetch, retire, or swap an abstract page for its paper, from a plan CSV)
  abstract_pdfs.py   abstract-pdfs (TASK-175 planner: abstract pages -> papers, read-only)
  abstract_rules.py, abstract_pdfs_rules.toml, abstract_resolvers.py, abstract_dupes.py,
  abstract_types.py, paper_check.py, polite.py   its rules, resolvers, duplicates, paper check, polite fetcher
  url_duplicates.py    url-duplicates (rows sharing one document URL, and their retire plan)
  document_url_migrate.py  migrate-document-url (one-shot: stored key pdf_url -> document_url)
  contract_migrate.py  migrate-contract (one-shot: stored rows -> documents contract)
  vocabulary.py      vocabulary.json (documents-contract codes, generated from the code)
  convert.py / retry_html.py   HTML -> PDF migration and retries
  wp_migrate.py      WP v3 date migration (native bank-site dates, zero re-download)
  local_sha256.py    local-sha256 (the stored file's own hash, on rows printed from a page)
  fr_month_dates.py  fr-month-dates (stored Banque de France placeholder days -> month)
  wp_dates.py        WP v3 day recovery (PDF /CreationDate + Wayback, committed index)
  repec_check.py     RePEc completeness audit + repec-reconcile
  c2_migrate.py      one-shot ECB C2 enrichment from foedb
  bis_bridge.py      legacy /review/ speech rows -> their BIS Drupal URLs (alt URLs)
  sources/
    bis_speeches.py  BIS speech index (Drupal sitemap) -> C1 (alias-aware attribution)
    repec.py         RePEc discovery          -> D1/D2 (paginated, dated)
    wayback.py       Wayback CDX recovery      -> dead-but-official PDFs/HTML
    recovery.py      uniform recovery-source abstraction
    ecb_pub.py       ECB per-section includes  -> A1/B1/C2/E1-E4/G2 (primary -> CDX fallback)
    ecb_foedb.py     ECB foedb JSON DB         -> D1/D2/C2 native, one walk per bank per round
    fed_wp.py / boj_wp.py / boe_wp.py / buba_wp.py / bdf_wp.py / riksbank_wp.py
                     native working papers (us / jp / gb / de / fr / se); boe_wp also MPC minutes
  adapters/
    base.py          BankAdapter ABC + registry + GenericAdapter + _fetch_text
    fed.py / ecb.py / boj.py / boe.py / buba.py / bdf.py / se.py / rba.py  bespoke adapters
    declarative.py + generic_sitemap.py + listing_crawler.py  TOML-driven adapters
tests/               1,000+ tests at 2026-11-18 (taxonomy, registry, parsers, dedup, matrix,
                     reliability, quarantine, recovery, cadence, dates, ...)
```

## Notes

- Official primary sources only; non-English originals are kept as-is (the BIS speech corpus
  is English-language). No machine translation or model-OCR as a substitute for the original
  PDF (local OCR for indexing is fine if kept separate).
- Respect each site's terms — BIS content is noncommercial-use.
- The corpus is **~99 % complete** against each source's authoritative catalogue (BIS speeches,
  IDEAS working-paper series, bank publication calendars).

## License

- **Code**: [MIT](LICENSE).
- **Data** (the manifest files under `data/` — metadata and links only; the documents
  themselves stay on their issuing banks' servers and keep their own terms):
  [CC BY 4.0](DATA_LICENSE) — attribute "MyOpenFund central-bank-corpus".
- **Data schema change, 2026-11-19:** the manifest field `pdf_url` is renamed
  `document_url` (canonical document URL: PDF preferred, HTML accepted). Same values, same
  `doc_id`s; manifests published before the migration still carry `pdf_url`
  (`migrate-document-url` or `migrate-contract` rewrites them; this code reads only
  `document_url`; schema: [`INGESTION_RAG.md`](INGESTION_RAG.md)).
- **Data schema change, 2026-11-20 (documents contract):** every row starts with
  `corpus: "central-bank"`; `bank_code` is renamed `source_code` (same values); `local_path`
  and `html_path` are relative to the data root (`raw/...` instead of `data/raw/...`); undated
  rows carry no `date_precision` / `date_kind`. Same `doc_id`s; manifests published before
  the migration keep the old form, which this code no longer reads (`migrate-contract
  --write` rewrites them; schema: [`INGESTION_RAG.md`](INGESTION_RAG.md) §1).
