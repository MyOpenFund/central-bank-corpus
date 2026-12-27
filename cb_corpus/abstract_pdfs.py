"""TASK-175 `abstract-pdfs`: plan how each abstract-page row of one bank gets
its paper (spec §5). Read-only on the corpus: it writes only under
`reports/abstract_pdfs/` (plan CSV, evidence JSONL, byte cache).

Per in-scope row (`mime_type` in `--mimes`, default text/html), in order:

1. the row's stored file must hash to its `sha256` (else `row-file-mismatch`
   / `row-file-missing`): the write later checks the same pair;
2. duplicate (abstract_dupes): `retire duplicate-of:<owner>`, nothing fetched;
3. resolver (abstract_resolvers): candidate PDF URLs and URL forms, or a
   page to render, or a reason;
4. oldest version (§5.5): the Wayback captures of every URL form, oldest
   first over all forms, each run through the paper check; the first that
   passes wins. A CDX failure makes the row `wayback-unavailable` (never a
   silent live file). When the index answered but no capture passed, the
   live candidates are tried (`--live-fallback index-answered`, the default;
   `never` leaves the row `no-capture`);
5. a winner whose sha256 belongs to another row is a duplicate (`sha`);
6. when every PDF candidate was dead and nothing passed, the resolver's
   render fallback (old RBA section pages) is planned; a PDF that was read
   and failed the check is never replaced by a rendering;
7. twins (two rows, one PDF) are resolved over the whole plan.

The dates of the row never change; what the sources say about the date goes
to the evidence (`found_date`). Exit status: `degraded` when a row was left
`wayback-unavailable` or `host-stopped` (worth a rerun later).
"""
from __future__ import annotations

import csv
import datetime as _dt
import sys
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .abstract_dupes import DupIndex, resolve_twins
from .abstract_resolvers import resolve
from .abstract_rules import PaperNumber, Rules, paper_number
from .abstract_types import PlanEntry, ResolveCtx
from .config import Config
from .paper_check import CheckOpts, check_paper
from .polite import FetchFailed, FetchRefused, PoliteFetcher
from .sources.wayback import CdxUnavailable, pdf_captures_oldest, raw_url
from .storage import is_stampable_owner, iter_manifest_rows

LIVE_FALLBACKS = ("index-answered", "never")
CA_OLD_FORMS = ("required", "skip")
#: Unresolved reasons worth a rerun later: the run exits 3 when one is left
#: (transient failures, not findings about the data).
DEGRADED_PREFIXES = ("wayback-unavailable", "host-stopped", "fetch-failed", "oai-failed",
                     "challenge", "planner-error")
DEAD_PREFIX = "dead:"


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
PLAN_COLUMNS = ("doc_id", "action", "candidates", "note")


@dataclass
class PlanOpts:
    min_delay: float = 2.0
    stop_after_refusals: int = 5
    title_pages: int = 2
    title_min_tokens: int = 4
    title_min_overlap: float = 0.8
    revision_window_days: int = 365
    live_fallback: str = "index-answered"
    wayback_max_captures: int = 10
    mimes: tuple = ("text/html",)
    cache_dir: Optional[Path] = None
    ca_old_forms: str = "required"
    out_dir: Optional[Path] = None
    progress_every: int = 50

    def __post_init__(self):
        if self.min_delay < 0:
            raise ValueError("--min-delay must be >= 0")
        if self.stop_after_refusals < 1:
            raise ValueError("--stop-after-refusals must be >= 1")
        if self.title_pages < 1 or self.title_min_tokens < 1:
            raise ValueError("--title-pages and --title-min-tokens must be >= 1")
        if not 0 < self.title_min_overlap <= 1:
            raise ValueError("--title-min-overlap must be in (0, 1]")
        if self.revision_window_days < 0:
            raise ValueError("--revision-window-days must be >= 0")
        if self.live_fallback not in LIVE_FALLBACKS:
            raise ValueError(f"--live-fallback must be one of {LIVE_FALLBACKS}")
        if self.wayback_max_captures < 1:
            raise ValueError("--wayback-max-captures must be >= 1")
        if self.ca_old_forms not in CA_OLD_FORMS:
            raise ValueError(f"--ca-old-forms must be one of {CA_OLD_FORMS}")

    def check(self) -> CheckOpts:
        return CheckOpts(self.title_pages, self.title_min_tokens, self.title_min_overlap)


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _iso_ts(ts: str) -> str:
    """Wayback timestamp YYYYMMDDhhmmss -> ISO UTC."""
    ts = (ts + "00000000000000")[:14]
    return f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}T{ts[8:10]}:{ts[10:12]}:{ts[12:14]}Z"


def _reference_date(row: dict, number: Optional[PaperNumber]) -> Optional[_dt.date]:
    """The row date when it is precise (day or month); else 1 January of the
    number's year; else the row date as is."""
    raw = str(row.get("date") or "")
    try:
        row_date = _dt.date.fromisoformat(raw[:10]) if raw else None
    except ValueError:
        row_date = None
    if row.get("date_precision") in ("day", "month") and row_date:
        return row_date
    if number is not None and number.year:
        return _dt.date(number.year, 1, 1)
    return row_date


class _Planner:
    def __init__(self, cfg: Config, bank: str, fetcher: PoliteFetcher, rules: Rules,
                 opts: PlanOpts, now: str):
        self.cfg, self.bank, self.fetcher, self.rules, self.opts = cfg, bank, fetcher, rules, opts
        self.now = now
        self.ctx = ResolveCtx(rules=rules, fetcher=fetcher, ca_old_forms=opts.ca_old_forms)
        rows = list(iter_manifest_rows(cfg))
        self.index = DupIndex.from_rows(rows, rules, cfg)
        self.rows = rows

    # -- one row ------------------------------------------------------------------
    def plan_row(self, row: dict) -> PlanEntry:
        number = paper_number(row, self.rules)
        ev: dict = {"doc_id": row["doc_id"], "bank": self.bank,
                    "number": number.raw if number else None,
                    "row_sha256": row.get("sha256") or "",
                    "row_local_path": row.get("local_path") or "",
                    "tried": [], "review": False}
        entry = PlanEntry(doc_id=row["doc_id"], action="unresolved", number=number,
                          date=str(row.get("date") or ""), evidence=ev)
        problem = self._row_file_problem(row)
        if problem:
            return self._unresolved(entry, problem)
        dup = self.index.duplicate_of(row, number)
        if dup.owner:
            return self._retire(entry, dup.owner, dup.match, dup.review)
        if dup.reason:
            ev["duplicate_note"] = dup.reason
            ev["review"] = True
        res = resolve(row, number, self.ctx)
        ev.update(found_date=res.found_date, found_date_source=res.found_date_source,
                  url_forms=res.url_forms, notes=res.notes)
        if res.kind == "unresolved":
            return self._unresolved(entry, res.reason or "unresolved")
        if res.kind in ("render-page", "render-sections"):
            return self._render(entry, res.kind, res.render_urls)
        return self._choose(entry, row, number, res)

    def _row_file_problem(self, row: dict) -> Optional[str]:
        try:
            path = self.cfg.resolve_stored_path(row.get("local_path") or "")
        except ValueError:
            return "row-file-missing"
        if path is None or not path.is_file():
            return "row-file-missing"
        if _sha(path.read_bytes()) != (row.get("sha256") or ""):
            return "row-file-mismatch"
        return None

    def _unresolved(self, entry: PlanEntry, reason: str) -> PlanEntry:
        entry.action = "unresolved"
        entry.evidence.update(action="unresolved", reason=reason)
        return entry

    def _retire(self, entry: PlanEntry, owner: str, match: str, review: bool) -> PlanEntry:
        entry.action, entry.match = "retire", match
        entry.review = review or entry.evidence.get("review", False)
        entry.candidates = [f"duplicate-of:{owner}"]
        entry.evidence.update(action="retire", owner=owner, match=match, review=entry.review)
        return entry

    def _render(self, entry: PlanEntry, kind: str, urls: list[str]) -> PlanEntry:
        entry.action, entry.candidates = kind, list(urls)
        entry.evidence.update(action=kind, render_urls=list(urls))
        return entry

    def _check(self, body: bytes, url: str, row: dict, number) -> Optional[str]:
        return check_paper(body, title=str(row.get("title") or ""), number=number, url=url,
                           rules=self.rules, cfg=self.cfg, opts=self.opts.check())

    def _get(self, url: str, tried: list) -> Optional[bytes]:
        """Fetch for the check; None (reason in `tried`) when it failed.
        Raises FetchRefused for a stopped host (the whole row stops)."""
        try:
            body, _mime = self.fetcher.get_bytes(url)
            return body
        except FetchRefused as exc:
            tried.append({"url": url, "reason": exc.reason})
            if exc.reason == "host-stopped":
                raise
            return None
        except FetchFailed as exc:
            tried.append({"url": url, "reason": f"dead:{exc.status}" if exc.status in (404, 410)
                          else f"fetch-failed:{exc.status}"})
            return None

    def _choose(self, entry: PlanEntry, row: dict, number, res) -> PlanEntry:
        ev, tried = entry.evidence, entry.evidence["tried"]
        # 1. Wayback, oldest first over every URL form.
        captures: list[tuple[str, str, str]] = []
        try:
            for form in res.url_forms:
                for ts, digest in pdf_captures_oldest(
                        self.fetcher, form, max_captures=self.opts.wayback_max_captures,
                        mime=self.rules.g("wayback_mime", "application/pdf")):
                    captures.append((ts, digest, form))
        except (CdxUnavailable, FetchRefused) as exc:
            ev["wayback_error"] = str(exc)[:300]
            return self._unresolved(entry, "wayback-unavailable")
        captures.sort(key=lambda c: c[0])
        seen, unique = set(), []
        for ts, digest, form in captures:
            if digest and digest in seen:
                continue
            seen.add(digest)
            unique.append((ts, digest, form))
        ev["capture_payloads"] = len(unique)
        winner = None
        rejected_title = False
        read_but_failed = False
        unread_older = False
        try:
            for i, (ts, _digest, form) in enumerate(unique):
                url = raw_url(form, ts)
                body = self._get(url, tried)
                if body is None:
                    if not tried[-1]["reason"].startswith(DEAD_PREFIX):
                        # An older version exists but could not be read: never
                        # fall back to a newer one or the live file silently.
                        ev["wayback_error"] = f"capture unreadable: {tried[-1]['reason']}"
                        return self._unresolved(entry, "wayback-unavailable")
                    unread_older = True
                    continue
                reason = self._check(body, form, row, number)
                tried.append({"url": url, "reason": reason or "ok"})
                if reason is None:
                    winner = (url, form, body, _iso_ts(ts), i == 0)
                    break
                read_but_failed = True
                if reason.startswith("title-mismatch"):
                    rejected_title = True
            # 2. Live candidates, when the index answered and nothing passed.
            if winner is None:
                if self.opts.live_fallback == "never":
                    return self._unresolved(entry, "no-capture")
                for url in res.candidates:
                    body = self._get(url, tried)
                    if body is None:
                        continue
                    reason = self._check(body, url, row, number)
                    tried.append({"url": url, "reason": reason or "ok"})
                    if reason is None:
                        winner = (url, url, body, self.fixed_now or _now_iso(), False)
                        break
                    read_but_failed = True
        except FetchRefused:
            return self._unresolved(entry, "host-stopped")
        if winner is None:
            not_dead = [t["reason"] for t in tried if not t["reason"].startswith(DEAD_PREFIX)
                        and t["reason"] != "ok"]
            if not read_but_failed and not not_dead and res.render_fallback:
                if unread_older:
                    entry.review = True
                    ev.update(older_capture_dead=True, review=True)
                return self._render(entry, "render-sections", res.render_fallback)
            if not read_but_failed:
                if not_dead:
                    return self._unresolved(entry, not_dead[-1])
                return self._unresolved(entry, "dead-no-capture" if tried else "no-candidate")
            transient = [r for r in not_dead if r.startswith(("fetch-failed", "challenge"))]
            if transient:
                # A candidate could not be read: it may be the right file.
                return self._unresolved(entry, transient[-1])
            return self._unresolved(entry, not_dead[-1] if not_dead else "no-match")
        if unread_older:
            ev["older_capture_dead"] = True
        url, original, body, captured_at, first = winner
        sha = _sha(body)
        owner = self.index.sha_owner(sha, entry.doc_id)
        if owner:
            if not is_stampable_owner(self.index.rows[owner], self.cfg):
                return self._unresolved(entry, f"sha-owned-by-rendered-row:{owner}")
            ev.update(sha256=sha, winning_url=url, original_url=original)
            return self._retire(entry, owner, "sha", entry.evidence.get("review", False))
        ref = _reference_date(row, number)
        lag = None
        if ref is not None:
            lag = (_dt.date.fromisoformat(captured_at[:10]) - ref).days
        entry.action, entry.sha256, entry.url = "paper", sha, url
        entry.candidates = [f"{url} sha256:{sha}"]
        entry.review = bool(ev.get("review")) or rejected_title or unread_older
        ev.update(action="paper", winning_url=url, original_url=original, sha256=sha,
                  size=len(body), captured_at=captured_at, chosen_is_first=first,
                  reference_date=ref.isoformat() if ref else None, capture_lag_days=lag,
                  revision_possible=bool(lag is not None and lag > self.opts.revision_window_days),
                  older_capture_rejected=rejected_title, review=entry.review)
        if self.opts.cache_dir is not None:
            self.opts.cache_dir.mkdir(parents=True, exist_ok=True)
            target = self.opts.cache_dir / f"{sha}.pdf"
            if not target.exists():
                tmp = target.with_suffix(".part")
                tmp.write_bytes(body)
                tmp.replace(target)
        return entry


def _note(e: PlanEntry) -> str:
    ev = e.evidence
    bits = [f"TASK-175 {e.action}"]
    if e.match:
        bits.append(f"match={e.match}")
    if ev.get("captured_at"):
        bits.append(f"captured={ev['captured_at'][:10]}")
    if ev.get("revision_possible"):
        bits.append("revision-possible")
    if e.review:
        bits.append("review")
    return " ".join(bits)


def run_abstract_pdfs(cfg: Config, bank: str, *, fetcher: PoliteFetcher, rules: Rules,
                      opts: PlanOpts, doc_ids: Optional[set[str]] = None,
                      now: Optional[str] = None) -> dict:
    """Plan one bank (see the module docstring). Returns the summary dict."""
    fixed = now                      # tests pin the clock; a run uses the fetch time
    now = now or _now_iso()
    planner = _Planner(cfg, bank, fetcher, rules, opts, now)
    planner.fixed_now = fixed
    if not any(r.get("source_code") == bank for r in planner.rows):
        raise ValueError(f"no manifest row of bank {bank!r}")
    scope = [r for r in planner.rows
             if r.get("source_code") == bank and r.get("mime_type") in opts.mimes
             and (doc_ids is None or r.get("doc_id") in doc_ids)]
    entries = []
    for n, r in enumerate(scope, 1):
        try:
            entries.append(planner.plan_row(r))
        except FetchRefused as exc:
            entries.append(planner._unresolved(
                PlanEntry(doc_id=r["doc_id"], action="unresolved",
                          evidence={"doc_id": r["doc_id"], "bank": bank, "tried": []}),
                exc.reason))
        except Exception as exc:  # noqa: BLE001 - one row must not lose a long run
            entries.append(planner._unresolved(
                PlanEntry(doc_id=r["doc_id"], action="unresolved",
                          evidence={"doc_id": r["doc_id"], "bank": bank, "tried": [],
                                    "error": f"{type(exc).__name__}: {exc}"[:300]}),
                f"planner-error:{type(exc).__name__}"))
        if opts.progress_every and n % opts.progress_every == 0:
            print(f"[abstract-pdfs] {bank}: {n}/{len(scope)} rows", file=sys.stderr, flush=True)
    entries = resolve_twins(entries, rules)
    out = Path(opts.out_dir) if opts.out_dir else cfg.reports_dir / "abstract_pdfs"
    out.mkdir(parents=True, exist_ok=True)
    stem = bank if doc_ids is None else f"{bank}_subset"
    plan_path, ev_path = out / f"{stem}_plan.csv", out / f"{stem}_evidence.jsonl"
    counts: dict[str, int] = {}
    reasons: dict[str, int] = {}
    with plan_path.open("w", newline="", encoding="utf-8") as fh, \
            ev_path.open("w", encoding="utf-8") as evf:
        w = csv.writer(fh)
        w.writerow(PLAN_COLUMNS)
        for e in entries:
            counts[e.action] = counts.get(e.action, 0) + 1
            if e.action == "unresolved":
                r = str(e.evidence.get("reason") or "unresolved")
                reasons[r] = reasons.get(r, 0) + 1
            else:
                w.writerow([e.doc_id, e.action, " ".join(e.candidates), _note(e)])
            e.evidence.setdefault("action", e.action)
            evf.write(json.dumps(e.evidence, sort_keys=True, default=str) + "\n")
    degraded = (any(r.startswith(DEGRADED_PREFIXES) for r in reasons)
                or bool(fetcher.stopped_hosts))
    return {"bank": bank, "rows": len(scope), "counts": counts, "unresolved": reasons,
            "review": sum(1 for e in entries if e.review),
            "revision_possible": sum(1 for e in entries if e.evidence.get("revision_possible")),
            "plan": str(plan_path), "evidence": str(ev_path), "degraded": degraded,
            "stopped_hosts": sorted(fetcher.stopped_hosts), "notes": list(fetcher.notes)}
