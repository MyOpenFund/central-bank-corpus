"""`replace-artifact`: put the right bytes behind a known row, or retire a ghost row.

`audit-pdfs` lists stored PDFs that are not the document (truncated files, HTML
error pages, empty files). `Storage.save()` never re-downloads a doc_id it
already knows, so nothing else can fix them. This command runs a reviewed plan,
a CSV with the columns `doc_id, action, candidates, note`:

* `action=replace`: `candidates` is a space-separated list of URLs and/or the
  keyword `wayback` (the HTTP-200 PDF captures of the row's OWN `document_url`,
  newest first, as raw `id_` URLs: `sources.wayback.pdf_captures`, at most
  `wayback_max_captures` of them, one per distinct payload). Each candidate is
  fetched in order with the project's `Fetcher` (throttle, UA, retries) and
  must pass the content check new writes go through
  (`pdfcheck.check_pdf_bytes` with `Config.min_pdf_bytes` /
  `pdf_require_eof`; a PDF is required whatever the server's content type
  says). A passing candidate whose sha256 already belongs to ANOTHER
  manifest row is recorded in `tried` (`duplicate-of:<doc_id>`) and the
  search goes on; the first passing, non-duplicate candidate wins and the
  later ones are not fetched. When no candidate wins but one was a duplicate,
  the outcome is `duplicate-of:<doc_id>` (the first one seen): nothing is
  written, the operator decides (retire the row instead, most likely). With
  `--write`, the bytes replace the row's artifact atomically at the SAME path
  (`storage._atomic_write_bytes`; an `html_path` sibling of a rendered row is
  left alone), then the row is updated under its bank's sidecar lock
  (`storage.merge_rows_locked`): `sha256`, `mime_type` application/pdf,
  `local_sha256` removed (the file is no conversion any more), the
  winning URL moved to the front of `alt_urls` when it is not the row's own
  `document_url` (`save()` always tries `document_url` first: the winning URL becomes the
  FIRST FALLBACK), and one entry appended to the `artifact_replaced` list
  {at, from_url, previous_sha256, note} (history kept; a legacy single dict
  becomes the list's first entry). `doc_id`, `document_url` and `local_path` never
  change. Refused (outcome `error`, nothing fetched): an artifact that is not
  a `.pdf` path (PDF bytes over an `.html` artifact would be a lie about the
  file), a path outside `raw/`, a file another manifest row also points at
  (same resolved `local_path` or `html_path`: overwriting it would change that
  row's bytes too), and a doc_id present more than once in the manifests.
* `action=retire`: `candidates` is `duplicate-of:<owner doc_id>`. The owner must
  be another manifest row, a real PDF owner (`storage.is_stampable_owner`),
  whose file passes the content check on disk AND hashes to the owner row's
  own `sha256`. One exception (TASK-78): an owner rendered from HTML, when the
  retired row's `document_url` is the owner's own after normalize_url (one page
  under two spellings, listed by `url-duplicates`); then its stored HTML must
  hash to its `sha256`, a rendered PDF must pass the content check, and every
  URL of the retired row must already be the owner's, since nothing is ever
  stamped on an HTML owner (`_Run._html_owner_files`). Refused when the retired row's file IS the owner's file
  (`os.path.samefile`: same path or a hard link; moving it would take the
  owner's bytes away) and when either doc_id appears more than once in the
  manifests. With `--write`, in this order (each step is idempotent, so a
  run killed midway is finished by the next one): the retired row's `document_url`
  and `source_url`, and every URL of its own `alt_urls` and `alt_source_urls`, are
  stamped on the owner (`Storage.stamp_duplicates`, the nightly duplicate-content
  machinery: add-only into `alt_urls`, `alt_source_urls`, one line per URL in
  `reports/duplicate_stamps.jsonl`) so discovery never mints the row again from
  any of them; the owner row gets a `retired_duplicates` audit entry {doc_id,
  document_url, source_url, previous_sha256, at, note}, followed by the retired
  row's own `retired_duplicates` entries (a chained retire keeps the audit of
  the earlier one; an entry whose doc_id the owner already lists is not added
  again); the retired row's file (and its
  `html_path` sibling, if any) moves to `raw_orphans/` (mirror tree, never
  deleted: `orphans.move_to_orphans`); the row is removed from its bank's
  manifest under the sidecar lock (`storage.remove_rows_locked`).

* `action=paper` (TASK-175): the row's artifact is an abstract HTML page and
  the planner (`abstract-pdfs`) found the paper. `candidates` is `<url>
  sha256:<hex>`; the evidence JSONL of the planner (`--evidence`, required)
  must name the same url and sha for the row, and the row's sha256 and
  local_path it saw. The bytes come from the planner's cache (`--cache-dir`)
  when they hash to the planned sha256, else from the url (polite fetcher);
  any other bytes are `changed-since-plan`. The PDF is written as a NEW file
  `<dir of local_path>/<doc_id>.pdf` (the abstract page is not overwritten);
  under the sidecar lock the row gets local_path -> the PDF, mime_type
  application/pdf, sha256 -> the PDF's, html_path removed and the abstract
  page kept in `abstract_path` (a real PDF row: a duplicate owner), the
  original URL first in alt_urls, `artifact_origin` paper and the
  evidence's `artifact_url`, `artifact_captured_at`, `capture_lag_days`,
  `revision_possible`, and one `artifact_replaced` entry {at, action,
  from_url, previous_sha256, previous_local_path, previous_html_path,
  previous_mime_type, to_local_path, to_sha256, note}. The merge re-checks the row's
  sha256 and local_path under the lock (`row-changed-since-plan`).
  A paper that may be newer than the row's date is NOT written, in a dry run
  as with `--write`, unless its reasons are allowed (`--allow-newer REASON`,
  repeatable; the plan file is per bank, so a yes is given per bank and per
  reason). The row's date never changes, and a text newer than its date would
  be served as if known then. Outcome `needs-approval:<reason>[+<reason>]`
  (the reasons not allowed), nothing fetched, row untouched, exit code
  unaffected (a line left undone on purpose, like `unresolved`). The reasons:
    `re-upload`        the chosen file's URL has an upload month
                       (UPLOAD_MONTH_PATTERNS) after the row's month, or a
                       revised / re-upload name (`_v2`, `revised`, `_0`);
    `live-file`        no capture passed, the file on the site today was taken
                       (any address but an archive one naming its capture,
                       `/web/<14 digits>`);
    `later-capture`    an older capture was refused by the paper check or was
                       dead (older_capture_rejected, older_capture_dead, or a
                       capture that is not the first: chosen_is_first false);
    `captured-late`    only the capture date: `revision_possible` (more than
                       the planner's window after the date) and none of the
                       above;
    `evidence-missing` the evidence line lacks what the check needs
                       (captured_at, revision_possible, reference_date).
  A row dated to the year only is compared by year, with the planner's
  reference date. A day or month row whose date is no longer the evidence's
  reference date is `row-changed-since-plan`. No evidence line at all stays an
  `error`: its bytes cannot be tied to the row, whatever is allowed. The
  allowed reasons go to the `artifact_replaced` entry (`allowed_newer`).
  A `retire` onto a row held back this way is `needs-approval:owner`.
* `action=render-page` / `render-sections` (TASK-175): `candidates` are the
  page URL(s), rendered by headless Chrome (render guard, PDF check) and, for
  sections, joined in plan order. Same new path; the row follows the
  rendered-row convention: html_path -> the old local_path, sha256 unchanged
  (the HTML's), `local_sha256` the rendering's own hash, `artifact_origin` rendered-page / rendered-sections.
  Dry run: `would-render`, Chrome never launched.
  For the three: the row's local_path must be an .html file in raw/ hashing
  to its sha256 and used by no other row; a file already at the new path that
  no row references is adopted (paper, same sha) or overwritten; a done row
  (local_path is the new path and its last artifact_replaced entry is this
  action's) is `already-fixed`. After the row, the previous html_path file
  (when it is another file and no row references it) moves to raw_orphans/,
  also on an `already-fixed` rerun. `doc_id`, `document_url`, `title` and
  the date fields never change.

The default run is a dry run: candidates ARE fetched (network reads, needed to
say what would win) but nothing under `raw/`, `raw_orphans/` or the manifests
is written. Both modes write the report CSV (`reports/replace_artifact.csv` by
default), one line per plan row as soon as the row is done (flushed), so a
killed run leaves a partial report. Idempotent: a replace whose winning bytes are
already the row's `sha256` and the file on disk is `already-fixed`; a retire
whose row is gone and whose owner carries its `retired_duplicates` entry is
`already-retired` (a rerun only says `already-fixed` when the candidate
still serves the same bytes). The plan is read as UTF-8 with an optional BOM;
doc_ids (and owner ids) are stripped and lowercased. Plan-row problems (unknown doc_id or action, no
candidates, a doc_id repeated in the plan) are per-row `error` outcomes; only
an unusable plan (missing file, missing columns, no rows) raises PlanError.
"""
from __future__ import annotations

import csv
import datetime as _dt
import hashlib
import json
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import unquote, urlsplit

from .config import Config
from .http import Fetcher
from .models import PATH_KEYS, SOURCE_KEY, URL_KEY
from .orphans import OrphanEntry, _sha256_of, move_to_orphans
from .pdfcheck import check_pdf_bytes
from .storage import render_pdf_checked
from .sources.wayback import pdf_captures, raw_url
from .storage import (Storage, _atomic_write_bytes, is_stampable_owner, iter_manifest_rows,
                      merge_rows_locked, normalize_url, pdf_file_problem, remove_rows_locked)
from .wp_migrate import MigrateGuards

PLAN_COLUMNS = ("doc_id", "action", "candidates", "note")
ACTIONS = ("replace", "retire", "paper", "render-page", "render-sections")
_METHODS = {"replace": "replace", "retire": "retire", "paper": "paper",
            "render-page": "render_page", "render-sections": "render_sections"}
SWAP_ACTIONS = ("paper", "render-page", "render-sections")
SHA_TOKEN = "sha256:"
WAYBACK = "wayback"
DUPLICATE_OF = "duplicate-of:"
LABEL = "replace-artifact"

#: Why a `paper` may be newer than its row's date (--allow-newer; see the
#: module docstring).
RE_UPLOAD, LIVE_FILE, LATER_CAPTURE, CAPTURED_LATE, EVIDENCE_MISSING = NEWER_REASONS = (
    "re-upload", "live-file", "later-capture", "captured-late", "evidence-missing")
#: Path of an archive address that names one capture; without the 14 digits the
#: archive redirects to a capture of its choice.
CAPTURE_PATH = re.compile(r"/web/\d{14}(?:[a-z]{2}_)?/")
NEEDS_APPROVAL = "needs-approval:"
#: A line waiting for its owner's approval (a `retire`): not allowable itself.
OWNER_HELD = "owner"
_GUARDS = MigrateGuards()
#: Upload month (year, month) in a file URL: the wp-migrate folder (fr), the
#: same folder on other Drupal sites, WordPress (Bank of Canada).
UPLOAD_MONTH_PATTERNS = (_GUARDS.upload_folder_pattern,
                         r"/sites/[^/]+/files/(\d{4})-(\d{2})/",
                         r"/uploads/(\d{4})/(\d{2})/")
#: Revised or re-upload file names: the wp-migrate revision markers, and the
#: `_0`, `_1` a CMS adds when a file of that name exists already.
REUPLOAD_NAME_PATTERNS = (_GUARDS.revised_pattern, r"_\d\.pdf$")
#: Default cap on the Wayback captures tried for the `wayback` keyword (the
#: newest distinct payloads). CLI: --wayback-max-captures.
DEFAULT_WAYBACK_MAX_CAPTURES = 10

CSV_FIELDS = ("line", "doc_id", "bank_code", "action", "outcome", "winning_url",
              "old_size", "new_size", "old_sha256", "new_sha256", "owner_doc_id",
              "tried", "note", "error", "artifact_origin", "newer_reasons", "newer_detail")


class PlanError(ValueError):
    """The plan file cannot be used at all (the command exits 1)."""


@dataclass
class PlanRow:
    line: int                 # 1-based line number in the CSV (header = 1)
    doc_id: str
    action: str
    candidates: list[str]
    note: str


@dataclass
class ReplaceSummary:
    dry_run: bool
    plan: str
    csv_path: str
    counts: dict = field(default_factory=dict)     # outcome (duplicate-of collapsed) -> n
    rows: list = field(default_factory=list)       # one result dict per plan row
    #: bank -> {"lines": lines held back, reason: lines held back for it}; a
    #: line with two reasons counts under both.
    needs_approval: dict = field(default_factory=dict)


def load_plan(path) -> list[PlanRow]:
    """Parse the plan CSV. Raises PlanError when it cannot be used at all:
    unreadable, a required column missing, or no data row. Blank rows are
    skipped; values are stripped; everything else is judged per row later."""
    p = Path(path)
    try:
        with p.open(newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            header = [h.strip() for h in (reader.fieldnames or [])]
            missing = [c for c in PLAN_COLUMNS if c not in header]
            if missing:
                raise PlanError(f"plan {p}: missing column(s) {', '.join(missing)} "
                                f"(expected {', '.join(PLAN_COLUMNS)})")
            reader.fieldnames = header
            rows: list[PlanRow] = []
            for rec in reader:
                vals = {k: (rec.get(k) or "").strip() for k in PLAN_COLUMNS}
                if not any(vals.values()):
                    continue
                rows.append(PlanRow(line=reader.line_num, doc_id=vals["doc_id"].lower(),
                                    action=vals["action"].lower(),
                                    candidates=vals["candidates"].split(),
                                    note=vals["note"]))
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise PlanError(f"plan {p}: {type(exc).__name__}: {exc}") from exc
    if not rows:
        raise PlanError(f"plan {p}: no rows")
    return rows


def _strings(value: Any) -> list[str]:
    """The non-empty strings of an optional manifest list field."""
    return [v for v in value or [] if isinstance(v, str) and v]


def _new_entries(current: list, entries) -> list[dict]:
    """The `retired_duplicates` entries of `entries` whose doc_id is neither
    in `current` nor earlier in `entries` (first one wins)."""
    have = {e.get("doc_id") for e in current if isinstance(e, dict)}
    out = []
    for e in entries:
        if e.get("doc_id") not in have:
            have.add(e.get("doc_id"))
            out.append(e)
    return out


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _disk(path: Optional[Path]) -> tuple[Optional[int], str]:
    """(size, sha256) of the file at `path`, (None, "") when absent/unreadable."""
    if path is None or not path.is_file():
        return None, ""
    try:
        sha, size, _ = _sha256_of(path)
    except OSError:
        return None, ""
    return size, sha


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _date(value: Any) -> Optional[_dt.date]:
    try:
        return _dt.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def newer_reasons(row: dict, ev: dict, url: str) -> list[tuple[str, str]]:
    """(reason, detail) per sign that the chosen paper (`url`, evidence line
    `ev`) may be newer than `row`'s date; see the module docstring."""
    out: list[tuple[str, str]] = []
    precise = row.get("date_precision") in ("day", "month")
    ref = _date(row.get("date")) if precise else _date(ev.get("reference_date"))
    path = unquote(urlsplit(url).path)           # a capture URL ends with the original's path
    signs = []
    uploads = [(int(y), int(m)) for p in UPLOAD_MONTH_PATTERNS for y, m in re.findall(p, path)
               if 1 <= int(m) <= 12]
    if ref is not None and uploads:
        up = max(uploads)
        if up > (ref.year, ref.month) if precise else up[0] > ref.year:
            signs.append(f"uploaded {up[0]}-{up[1]:02d}")
    name = path.rsplit("/", 1)[-1]
    if any(re.search(p, name, re.I) for p in REUPLOAD_NAME_PATTERNS):
        signs.append(f"file name {name}")
    if signs:
        out.append((RE_UPLOAD, ", ".join(signs)))
    is_capture = (urlsplit(url).hostname == "web.archive.org"
                  and CAPTURE_PATH.match(urlsplit(url).path) is not None)
    if not is_capture:
        out.append((LIVE_FILE, "not a dated capture"))
    older = [text for key, text in (("older_capture_rejected", "an older capture was refused"),
                                    ("older_capture_dead", "an older capture was dead"))
             if ev.get(key)]
    if not older and is_capture and ev.get("chosen_is_first") is False:
        older = ["not the oldest capture"]
    if older:
        out.append((LATER_CAPTURE, ", ".join(older)))
    missing = [k for k in ("captured_at", "reference_date") if _date(ev.get(k)) is None]
    if not isinstance(ev.get("revision_possible"), bool):
        missing.append("revision_possible")
    if missing:
        out.append((EVIDENCE_MISSING, "no " + ", ".join(missing)))
    if not out and ev["revision_possible"]:
        out.append((CAPTURED_LATE, f"captured {ev['captured_at'][:10]}, dated {ref}"))
    return out


class _Run:
    def __init__(self, cfg: Config, *, write: bool, fetcher, wayback_max_captures: int,
                 now: Optional[str], polite=None, renderer=None,
                 evidence: Optional[dict] = None, cache_dir: Optional[Path] = None,
                 allow_newer=()):
        self.cfg, self.write, self.fetcher = cfg, write, fetcher
        self.wayback_max = wayback_max_captures
        self.now = now
        self.polite = polite
        self.renderer = renderer
        self.evidence = evidence or {}
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.allow_newer = frozenset(allow_newer)
        self.held: set[str] = set()                     # paper rows waiting for approval
        self.would_swap: set[str] = set()
        self.would_sha: dict[str, str] = {}             # dry run: planned sha -> doc_id
        self.rows: dict[str, dict] = {}
        self.owners_of: dict[str, set[str]] = {}       # sha256 -> doc_ids
        self.copies: Counter = Counter()                 # doc_id -> rows carrying it
        self.users_of: dict[str, set[str]] = {}          # resolved file path -> doc_ids
        for row in iter_manifest_rows(cfg):
            did = row.get("doc_id")
            if not did:
                continue
            self.rows[did] = row
            self.copies[did] += 1
            if row.get("sha256"):
                self.owners_of.setdefault(row["sha256"], set()).add(did)
            for key in PATH_KEYS:
                k = self._path_key(row.get(key) or "")
                if k:
                    self.users_of.setdefault(k, set()).add(did)
        self._storage: Optional[Storage] = None

    # -- helpers -------------------------------------------------------------
    def _path_key(self, local_path: str) -> str:
        p = self.cfg.resolve_stored_path(local_path)
        return str(p.resolve()) if p is not None else ""

    def _single(self, doc_id: str, what: str) -> None:
        n = self.copies.get(doc_id, 0)
        if n > 1:
            raise _RowError(f"{what} {doc_id} duplicated in the manifests ({n} rows with "
                            f"this doc_id): fix the manifest first")

    def storage(self) -> Storage:
        """Built on first need only (a retire with --write): Storage() has
        side effects (directories, Chrome profile sweep) a dry run avoids."""
        if self._storage is None:
            self._storage = Storage(self.cfg, self.fetcher)
        return self._storage

    def at(self) -> str:
        return self.now or _now_iso()

    def _set_sha(self, doc_id: str, old: str, new: str) -> None:
        if old:
            self.owners_of.get(old, set()).discard(doc_id)
        if new:
            self.owners_of.setdefault(new, set()).add(doc_id)

    def _expand(self, row: dict, tokens: list[str], tried: list[dict]) -> Iterator[str]:
        """Candidate URLs in plan order, lazily: the `wayback` CDX query only
        runs when every earlier candidate failed. Notes (CDX result, a token
        that is not a URL) go to `tried` at their place in the order. A URL
        already yielded is not yielded again."""
        seen: set[str] = set()
        for tok in tokens:
            if tok.lower() == WAYBACK:
                target = row.get(URL_KEY) or ""
                try:
                    stamps = pdf_captures(self.fetcher, target, max_captures=self.wayback_max)
                except Exception as exc:  # noqa: BLE001 - reported, never fatal
                    tried.append({"url": WAYBACK, "reason": f"CDX query failed "
                                  f"({type(exc).__name__}: {exc})"[:300]})
                    continue
                tried.append({"url": WAYBACK, "reason": (f"{len(stamps)} capture(s)"
                                                         if stamps else "no PDF capture")})
                urls = [raw_url(target, ts) for ts in stamps]
            elif tok.lower().startswith(("http://", "https://")):
                urls = [tok]
            else:
                tried.append({"url": tok, "reason": "not a URL nor `wayback`: skipped"})
                continue
            for u in urls:
                if u not in seen:
                    seen.add(u)
                    yield u

    # -- actions -------------------------------------------------------------
    def replace(self, plan: PlanRow, res: dict) -> None:
        row = self.rows.get(plan.doc_id)
        if row is None:
            raise _RowError(f"unknown doc_id {plan.doc_id!r} (not in any manifest)")
        res["bank_code"] = row.get(SOURCE_KEY) or ""
        lp = row.get("local_path") or ""
        path = self.cfg.resolve_stored_path(lp)
        if path is None or path.suffix.lower() != ".pdf":
            raise _RowError(f"artifact is not a .pdf path ({lp or 'no local_path'}): "
                            f"only a PDF artifact can be replaced")
        if not _inside(path, self.cfg.raw_dir):
            raise _RowError(f"artifact path {path} is outside {self.cfg.raw_dir}")
        self._single(plan.doc_id, "row")
        sharers = sorted(self.users_of.get(self._path_key(lp), set()) - {plan.doc_id})
        if sharers:
            raise _RowError(f"artifact file {path} is also the file of row(s) "
                            f"{', '.join(sharers)}: replacing it would change their bytes")
        old_size, disk_sha = _disk(path)
        res["old_size"], res["old_sha256"] = old_size, row.get("sha256") or ""

        tried: list[dict] = res["tried"]
        winner: Optional[tuple[str, bytes]] = None
        first_dup: Optional[tuple[str, str, int]] = None     # (owner, sha256, size)
        for url in self._expand(row, plan.candidates, tried):
            try:
                body, _served = self.fetcher.get_bytes(url)
            except Exception as exc:  # noqa: BLE001 - the next candidate is tried
                tried.append({"url": url, "reason": f"fetch failed ({type(exc).__name__}: "
                              f"{exc})"[:300]})
                continue
            problem = check_pdf_bytes(body, min_bytes=self.cfg.min_pdf_bytes,
                                      require_eof=self.cfg.pdf_require_eof)
            if problem:
                tried.append({"url": url, "reason": problem})
                continue
            body_sha = _sha(body)
            others = sorted(self.owners_of.get(body_sha, set()) - {plan.doc_id})
            if others:
                tried.append({"url": url, "reason": f"{DUPLICATE_OF}{others[0]}"})
                if first_dup is None:
                    first_dup = (others[0], body_sha, len(body))
                continue
            tried.append({"url": url, "reason": "ok"})
            winner = (url, body)
            break
        if winner is None:
            if first_dup is not None:
                owner, dsha, dsize = first_dup
                res.update(outcome=f"{DUPLICATE_OF}{owner}", owner_doc_id=owner,
                           new_sha256=dsha, new_size=dsize)
            else:
                res["outcome"] = "unresolved"
            return
        url, body = winner
        new_sha = _sha(body)
        res.update(winning_url=url, new_size=len(body), new_sha256=new_sha)
        if row.get("sha256") == new_sha and disk_sha == new_sha:
            res["outcome"] = "already-fixed"
            return
        if not self.write:
            res["outcome"] = "would-replace"
            return

        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(path, body)
        at = self.at()
        own = normalize_url(row.get(URL_KEY) or "")

        def merge(r: dict) -> bool:
            # previous_sha256 from the row as re-read under the lock.
            history = r.get("artifact_replaced") or []
            if isinstance(history, dict):           # legacy single entry
                history = [history]
            r["artifact_replaced"] = [*history, {"at": at, "from_url": url,
                                                 "previous_sha256": r.get("sha256") or "",
                                                 "note": plan.note}]
            r["sha256"] = new_sha
            r.pop("local_sha256", None)      # no conversion any more: sha256 is the file's
            r["mime_type"] = "application/pdf"
            if normalize_url(url) != own:
                rest = [u for u in (r.get("alt_urls") or [])
                        if normalize_url(u) != normalize_url(url)]
                r["alt_urls"] = [url, *rest]
            return True

        bank = row[SOURCE_KEY]
        n = merge_rows_locked(self.cfg, {bank: {plan.doc_id: merge}})
        if n == 0:
            raise _RowError(f"file replaced, but row {plan.doc_id} was not found in "
                            f"{bank}.jsonl at update time: row not updated")
        if n > 1:
            raise _RowError(f"file replaced, but row {plan.doc_id} is duplicated in "
                            f"{bank}.jsonl: {n} rows updated")
        self._set_sha(plan.doc_id, row.get("sha256") or "", new_sha)
        row["sha256"] = new_sha
        res["outcome"] = "replaced"

    def _html_owner_files(self, row: dict, owner: dict, owner_id: str,
                          pairs: list[tuple[str, str]]) -> list[Path]:
        """The files of an owner rendered from HTML, checked, for a retire.

        Allowed only when the retired row's `document_url` is the owner's own
        after normalize_url (the pre-#14 duplicate-slash rows, TASK-78): one
        page under two spellings, so the reason HTML owners are refused (an
        HTML page can change; a shared error page would absorb unrelated URLs)
        does not apply. The owner's `sha256` is its stored HTML's: that file
        must exist and hash to it; a rendered PDF at `local_path` must pass the
        content check. Nothing new may be stamped on it: every URL and page of
        the retired row must already be the owner's (its own or an alternate,
        after normalize_url), since duplicate-content stamping never writes on
        an HTML owner either."""
        mine = normalize_url(row.get(URL_KEY) or "")
        if not mine or mine != normalize_url(owner.get(URL_KEY) or ""):
            raise _RowError(f"owner {owner_id} is not a real PDF owner (mime_type "
                            f"{owner.get('mime_type')!r}, html_path "
                            f"{'set' if owner.get('html_path') else 'unset'}) and its "
                            f"document_url is not the retired row's")
        hlp = owner.get("html_path") or ""
        hpath = self.cfg.resolve_stored_path(hlp)
        if hpath is None or not hpath.is_file():
            raise _RowError(f"owner {owner_id} has no stored HTML ({hlp!r})")
        if _disk(hpath)[1] != (owner.get("sha256") or ""):
            raise _RowError(f"owner {owner_id} HTML does not hash to its row's sha256")
        files = [hpath]
        lp = self.cfg.resolve_stored_path(owner.get("local_path") or "")
        if lp is not None and lp != hpath:
            if lp.suffix.lower() == ".pdf":
                problem = pdf_file_problem(lp, self.cfg)
                if problem:
                    raise _RowError(f"owner {owner_id} rendered PDF fails the content "
                                    f"check: {problem}")
            files.append(lp)
        urls, srcs = _known(owner, URL_KEY, "alt_urls"), _known(owner, "source_url",
                                                                 "alt_source_urls")
        new = sorted({u for u, _ in pairs if u and normalize_url(u) not in urls}
                     | {s for _, s in pairs if s and normalize_url(s) not in srcs})
        if new:
            raise _RowError(f"owner {owner_id} is rendered from HTML and cannot take the "
                            f"retired row's other URLs: {' '.join(new)}")
        return files

    def retire(self, plan: PlanRow, res: dict) -> None:
        if len(plan.candidates) != 1 or not plan.candidates[0].startswith(DUPLICATE_OF):
            raise _RowError(f"retire needs exactly one `{DUPLICATE_OF}<owner doc_id>` "
                            f"candidate, got {' '.join(plan.candidates)!r}")
        owner_id = plan.candidates[0][len(DUPLICATE_OF):].strip().lower()
        res["owner_doc_id"] = owner_id
        if not owner_id or owner_id == plan.doc_id:
            raise _RowError(f"owner {owner_id!r} must be another doc_id")
        owner = self.rows.get(owner_id)
        if owner is None:
            raise _RowError(f"owner {owner_id!r} is not in any manifest")
        row = self.rows.get(plan.doc_id)
        if owner_id in self.held and row is not None:
            # The owner still holds its abstract page: this line waits with it.
            res["bank_code"] = row.get(SOURCE_KEY) or ""
            res["newer_reasons"], res["newer_detail"] = [OWNER_HELD], f"{owner_id} is held back"
            res["outcome"] = f"{NEEDS_APPROVAL}{OWNER_HELD}"
            return
        if not self.write and owner_id in self.would_swap and row is not None:
            # Twins (TASK-175): the owner is swapped to its paper by an earlier
            # line of this plan; a dry run cannot check it as a PDF owner yet.
            res["bank_code"] = row.get(SOURCE_KEY) or ""
            res["outcome"] = "would-retire"
            return
        if row is None:
            done = any(e.get("doc_id") == plan.doc_id
                       for e in owner.get("retired_duplicates") or [] if isinstance(e, dict))
            if done:
                res["outcome"] = "already-retired"
                return
            raise _RowError(f"unknown doc_id {plan.doc_id!r} (not in any manifest)")
        res["bank_code"] = row.get(SOURCE_KEY) or ""
        self._single(plan.doc_id, "row")
        self._single(owner_id, "owner")
        # The retired row's URLs and alternates, to stamp on the owner (#56).
        pairs = [(row.get(URL_KEY) or "", row.get("source_url") or ""),
                 *((u, "") for u in _strings(row.get("alt_urls"))),
                 *(("", u) for u in _strings(row.get("alt_source_urls")))]
        html_owner = not is_stampable_owner(owner, self.cfg)
        if html_owner:
            owner_files = self._html_owner_files(row, owner, owner_id, pairs)
            res["new_size"], res["new_sha256"] = _disk(owner_files[0])
        else:
            olp = owner.get("local_path") or ""
            opath = self.cfg.resolve_stored_path(olp)
            if opath is None:
                raise _RowError(f"owner {owner_id} has no resolvable local_path ({olp!r})")
            problem = pdf_file_problem(opath, self.cfg)
            if problem:
                raise _RowError(f"owner {owner_id} file fails the content check: {problem}")
            osize, osha = _disk(opath)
            if osha != (owner.get("sha256") or ""):
                raise _RowError(f"owner {owner_id} file does not hash to its row's sha256")
            res["new_size"], res["new_sha256"] = osize, osha
            owner_files = [opath]

        paths: list[Path] = []
        for key in PATH_KEYS:
            lp = row.get(key) or ""
            p = self.cfg.resolve_stored_path(lp)
            if p is not None and p not in paths:
                if not _inside(p, self.cfg.raw_dir):
                    raise _RowError(f"{key} {p} is outside {self.cfg.raw_dir}")
                for opath in owner_files:
                    try:
                        same = p.exists() and os.path.samefile(p, opath)
                    except OSError:
                        same = False
                    if same:
                        raise _RowError(f"{key} {p} is the owner's file ({opath}): moving "
                                        f"it would take the owner's bytes away")
                sharers = sorted(self.users_of.get(self._path_key(lp), set()) - {plan.doc_id})
                if sharers:
                    raise _RowError(f"{key} {p} is also the file of {', '.join(sharers)}: "
                                    f"moving it would take their bytes away")
                paths.append(p)
        size = _disk(paths[0])[0] if paths else None
        if html_owner:
            # Compare like with like in the report: the owner's numbers are its
            # stored HTML's, so the retired row's are too (its sha256 is its HTML's).
            hp = self.cfg.resolve_stored_path(row.get("html_path") or "")
            size = _disk(hp)[0] if hp is not None else None
        res["old_size"], res["old_sha256"] = size, row.get("sha256") or ""
        if not self.write:
            res["outcome"] = "would-retire"
            return

        if not html_owner:
            # The row's own URLs first, then every alternate it carries (stamped
            # by the nightly duplicate machinery or an earlier retire onto it):
            # all of them move to the owner, or discovery would mint the row
            # again from one. One log line per URL: an alternate is not paired
            # with any page. (An HTML owner has nothing new to take: checked by
            # _html_owner_files.)
            _, _, persisted = self.storage().stamp_duplicates(
                [{"url": u, "source_url": s, "owner_doc_id": owner_id}
                 for u, s in pairs if u or s], LABEL)
            if owner_id not in persisted:
                raise _RowError(f"owner {owner_id} could not be stamped (row changed?)")
        entry = {"doc_id": plan.doc_id, "document_url": row.get(URL_KEY) or "",
                 "source_url": row.get("source_url") or "",
                 "previous_sha256": row.get("sha256") or "", "at": self.at(),
                 "note": plan.note}

        # A row retired onto this one earlier keeps its audit entry: it moves to
        # the owner after this row's own entry (chained retire).
        carried = [e for e in row.get("retired_duplicates") or [] if isinstance(e, dict)]

        stamped: dict[str, list] = {}

        audited: list[bool] = []

        def audit(r: dict) -> bool:
            audited.append(True)
            # `r` is the owner as re-read under the lock, already stamped: its
            # alternates refresh the in-memory owner (below), so a later row of
            # the same plan retiring THIS owner carries them on.
            for key in ("alt_urls", "alt_source_urls"):
                if key in r:
                    stamped[key] = list(r[key] or [])
            current = [e for e in r.get("retired_duplicates") or []]
            add = _new_entries(current, (entry, *carried))
            if not add:
                return False
            r["retired_duplicates"] = [*current, *add]
            return True

        merge_rows_locked(self.cfg, {owner[SOURCE_KEY]: {owner_id: audit}})
        if not audited:
            # The owner row left its manifest since the run read it (another
            # writer): stop before any file moves or the row loses its audit.
            raise _RowError(f"owner {owner_id} is no longer in {owner[SOURCE_KEY]}.jsonl "
                            f"(changed since the run started): nothing moved")
        owner.update(stamped)

        for p in paths:
            self._orphan(p, owner_id)
        remove_rows_locked(self.cfg, {row[SOURCE_KEY]: [plan.doc_id]})
        self._set_sha(plan.doc_id, row.get("sha256") or "", "")
        del self.rows[plan.doc_id]
        mem = owner.setdefault("retired_duplicates", [])
        mem.extend(_new_entries(mem, (entry, *carried)))
        res["outcome"] = "retired"


    # -- TASK-175: swap an abstract page for the paper or a rendering ----------
    def _orphan(self, p: Path, matched: str) -> None:
        """Move one file of raw/ to raw_orphans/ (mirror tree, never deleted).
        A file already gone (moved by an earlier, interrupted run) is fine."""
        if not p.exists():
            return
        psize, psha = _disk(p)
        rel = p.resolve().relative_to(self.cfg.raw_dir.resolve()).as_posix()
        e = OrphanEntry(path=str(p), rel=rel, bank="", doc_type="", year_dir="",
                        ext=p.suffix.lower().lstrip("."), size=psize or 0, sha256=psha,
                        valid_pdf=False, matched_doc_id=matched, action="would-move",
                        dest=rel)
        move_to_orphans(e, self.cfg)
        if e.action != "moved":
            raise _RowError(f"could not move {p} to raw_orphans/: {e.error}")

    def _stale_html(self, doc_id: str, stale: str, old_local: str) -> None:
        """Step 3: the row's previous html_path file, when it is another file
        than the old local_path and than every file the row now references
        (compared as resolved paths, not strings), and no other row
        references it, moves to orphans."""
        if not stale:
            return
        key = self._path_key(stale)
        if not key or key == self._path_key(old_local):
            return
        current = self.rows.get(doc_id) or {}
        if key in {self._path_key(current.get(k) or "") for k in PATH_KEYS}:
            return
        p = self.cfg.resolve_stored_path(stale)
        if p is None or not _inside(p, self.cfg.raw_dir):
            return
        if self.users_of.get(key, set()) - {doc_id}:
            return
        if self.write:
            self._orphan(p, doc_id)

    def _finish(self, doc_id: str, stale: str, old_local: str, res: dict, outcome: str) -> None:
        """Step 3 after a done swap: a failed orphan move does not undo the
        swap; it is its own outcome (`orphan-move-failed`, exit 3)."""
        try:
            self._stale_html(doc_id, stale, old_local)
        except _RowError as exc:
            res["error"] = str(exc)
            res["outcome"] = "orphan-move-failed"
            return
        res["outcome"] = outcome

    def _done(self, row: dict, action: str, new_rel: str,
              want_sha: Optional[str] = None) -> Optional[dict]:
        """The row's `artifact_replaced` entry of this swap, when the row is
        already swapped (any entry, not only the last: a later `replace`
        keeps the swap done). For `paper`, the bytes must be the planned ones."""
        if row.get("local_path") != new_rel:
            return None
        if want_sha is not None and row.get("sha256") != want_sha:
            return None
        hist = row.get("artifact_replaced") or []
        if isinstance(hist, dict):
            hist = [hist]
        for e in reversed(hist):
            if isinstance(e, dict) and e.get("action") == action \
                    and e.get("to_local_path") == new_rel:
                return e
        return None

    def _swap_target(self, plan: PlanRow, res: dict, action: str,
                     want_sha: Optional[str] = None) -> tuple[dict, Path, str]:
        """Shared preconditions. Returns (row, new path, new stored path), or
        sets res outcome `already-fixed` (and finishes step 3) and returns
        a None path."""
        row = self.rows.get(plan.doc_id)
        if row is None:
            raise _RowError(f"unknown doc_id {plan.doc_id!r} (not in any manifest)")
        res["bank_code"] = row.get(SOURCE_KEY) or ""
        self._single(plan.doc_id, "row")
        lp = row.get("local_path") or ""
        path = self.cfg.resolve_stored_path(lp)
        if path is None:
            raise _RowError(f"row has no local_path")
        new_path = path.with_name(f"{plan.doc_id}.pdf")
        new_rel = self.cfg.stored_path(new_path)
        done = self._done(row, action, new_rel, want_sha)
        if done is not None:
            self._finish(plan.doc_id, done.get("previous_html_path") or "",
                         done.get("previous_local_path") or "", res, "already-fixed")
            return row, None, new_rel
        if path.suffix.lower() not in (".html", ".htm"):
            raise _RowError(f"artifact is not an .html page ({lp}): nothing to swap")
        if not _inside(path, self.cfg.raw_dir):
            raise _RowError(f"artifact path {path} is outside {self.cfg.raw_dir}")
        size, disk_sha = _disk(path)
        if disk_sha != (row.get("sha256") or ""):
            raise _RowError(f"stored page {lp} does not hash to the row's sha256")
        sharers = sorted(self.users_of.get(self._path_key(lp), set()) - {plan.doc_id})
        if sharers:
            raise _RowError(f"artifact file {path} is also the file of {', '.join(sharers)}")
        users = sorted(self.users_of.get(self._path_key(new_rel), set()) - {plan.doc_id})
        if users:
            raise _RowError(f"new path {new_rel} is the file of {', '.join(users)}")
        res["old_size"], res["old_sha256"] = size, row.get("sha256") or ""
        return row, new_path, new_rel

    def _check_evidence(self, plan: PlanRow, row: dict, ev: Optional[dict],
                        url: str = "", want_sha: str = "") -> None:
        if ev is None:
            if plan.action == "paper":
                raise _RowError("evidence-missing: no evidence line for this row")
            return
        if plan.action == "paper" and (ev.get("sha256") != want_sha
                                       or ev.get("winning_url") != url):
            raise _RowError("evidence-mismatch: the evidence names another url or sha256 "
                            "than the plan line")
        if "row_sha256" not in ev or "row_local_path" not in ev:
            raise _RowError("evidence-mismatch: the evidence line lacks row_sha256 / "
                            "row_local_path (not an abstract-pdfs evidence line?)")
        if (ev.get("row_sha256") != row.get("sha256")
                or ev.get("row_local_path") != row.get("local_path")):
            raise _RowChanged()
        if (plan.action == "paper" and ev.get("reference_date")
                and row.get("date_precision") in ("day", "month")
                and _date(ev["reference_date"]) != _date(row.get("date"))):
            raise _RowChanged()              # the evidence judged another date

    def _merge_swap(self, plan: PlanRow, row: dict, apply) -> None:
        """Run `apply(r)` on the row under its bank's lock, after checking the
        row is still the one the run read."""
        changed: list[bool] = []
        keys = ("sha256", "local_path", "date", "date_precision")
        want = [row.get(k) for k in keys]

        def merge(r: dict) -> bool:
            if [r.get(k) for k in keys] != want:
                changed.append(True)
                return False
            apply(r)
            return True

        n = merge_rows_locked(self.cfg, {row[SOURCE_KEY]: {plan.doc_id: merge}})
        if changed:
            raise _RowChanged()
        if n != 1:
            raise _RowError(f"file written, but row {plan.doc_id} was {'not found' if n == 0 else 'duplicated'} "
                            f"in {row[SOURCE_KEY]}.jsonl at update time")

    def _entry(self, plan: PlanRow, row: dict, from_url: str, new_rel: str,
               to_sha: str) -> dict:
        """Built from the row as re-read under the lock (`row` inside apply)."""
        return {"at": self.at(), "action": plan.action, "from_url": from_url,
                "previous_sha256": row.get("sha256") or "",
                "previous_local_path": row.get("local_path") or "",
                "previous_html_path": row.get("html_path") or "",
                "previous_mime_type": row.get("mime_type") or "",
                "to_local_path": new_rel, "to_sha256": to_sha, "note": plan.note}

    def _merge_or_clean(self, plan: PlanRow, row: dict, apply, new_path: Path,
                        keep: bool) -> dict:
        """_merge_swap; when it fails, the new file is removed unless it was
        adopted (it would otherwise be taken for a rendering by retry-html).
        Returns the row as merged (in memory)."""
        merged: list[dict] = []

        def wrapped(r: dict) -> None:
            apply(r)
            merged.append(dict(r))
        try:
            self._merge_swap(plan, row, wrapped)
        except (_RowChanged, _RowError):
            if not keep:
                new_path.unlink(missing_ok=True)
            raise
        return merged[-1]

    def _after(self, plan: PlanRow, row: dict, updated: dict, new_rel: str,
               res: dict, outcome: str) -> None:
        """In-memory bookkeeping after a write, then step 3."""
        old_local, stale = row.get("local_path") or "", row.get("html_path") or ""
        self._set_sha(plan.doc_id, row.get("sha256") or "", updated.get("sha256") or "")
        for key in PATH_KEYS:
            k = self._path_key(updated.get(key) or "")
            if k:
                self.users_of.setdefault(k, set()).add(plan.doc_id)
        sk = self._path_key(stale)
        if sk and stale not in (updated.get(k2) for k2 in PATH_KEYS):
            self.users_of.get(sk, set()).discard(plan.doc_id)
        self.rows[plan.doc_id] = updated
        self._finish(plan.doc_id, stale, old_local, res, outcome)

    def paper(self, plan: PlanRow, res: dict) -> None:
        res["artifact_origin"] = "paper"
        toks = plan.candidates
        if len(toks) != 2 or not toks[1].startswith(SHA_TOKEN):
            raise _RowError(f"paper needs `<url> {SHA_TOKEN}<hex>`, got {' '.join(toks)!r}")
        url, want = toks[0], toks[1][len(SHA_TOKEN):].strip().lower()
        res["winning_url"], res["new_sha256"] = url, want
        row, new_path, new_rel = self._swap_target(plan, res, "paper", want)
        if new_path is None:
            return
        ev = self.evidence.get(plan.doc_id)
        self._check_evidence(plan, row, ev, url, want)
        others = sorted(self.owners_of.get(want, set()) - {plan.doc_id})
        pending = self.would_sha.get(want)
        if not others and pending and pending != plan.doc_id:
            others = [pending]
        if others:
            res["owner_doc_id"] = others[0]
            res["outcome"] = f"{DUPLICATE_OF}{others[0]}"
            return
        newer = newer_reasons(row, ev, url)
        reasons = [reason for reason, _ in newer]
        res["newer_reasons"] = reasons
        details = [f"{reason}: {detail}" for reason, detail in newer]
        if ev.get("revision_possible") and CAPTURED_LATE not in reasons and ev.get("captured_at"):
            details.append(f"captured {str(ev['captured_at'])[:10]}")
        res["newer_detail"] = "; ".join(details)
        held = [reason for reason in reasons if reason not in self.allow_newer]
        if held:
            self.held.add(plan.doc_id)
            res["outcome"] = NEEDS_APPROVAL + "+".join(held)
            return
        body, adopt = None, False
        if new_path.is_file() and _disk(new_path)[1] == want:
            body, adopt = new_path.read_bytes(), True
        elif self.cache_dir is not None and (self.cache_dir / f"{want}.pdf").is_file():
            cached = (self.cache_dir / f"{want}.pdf").read_bytes()
            body = cached if _sha(cached) == want else None
        if body is None:
            if self.polite is None:
                raise _RowError("no fetcher for the paper bytes")
            try:
                body, _ = self.polite.get_bytes(url)
            except Exception as exc:  # noqa: BLE001
                res["tried"].append({"url": url, "reason": f"fetch failed: {exc}"[:300]})
                res["outcome"] = "fetch-failed"
                return
        problem = check_pdf_bytes(body, min_bytes=self.cfg.min_pdf_bytes,
                                  require_eof=self.cfg.pdf_require_eof)
        if problem or _sha(body) != want:
            res["tried"].append({"url": url, "reason": problem or f"sha256 {_sha(body)}"})
            res["outcome"] = "changed-since-plan"
            return
        res["new_size"] = len(body)
        if not self.write:
            self.would_swap.add(plan.doc_id)
            self.would_sha[want] = plan.doc_id
            res["outcome"] = "would-swap"
            return
        if not adopt:
            _atomic_write_bytes(new_path, body)
        original = (ev or {}).get("original_url") or url
        own = normalize_url(row.get(URL_KEY) or "")

        def apply(r: dict) -> None:
            entry = self._entry(plan, r, url, new_rel, want)
            if reasons:
                entry["allowed_newer"] = reasons
            hist = r.get("artifact_replaced") or []
            if isinstance(hist, dict):
                hist = [hist]
            r["artifact_replaced"] = [*hist, entry]
            r["abstract_path"] = r.get("local_path")
            r.pop("html_path", None)
            r.pop("local_sha256", None)      # stored as fetched: sha256 is the file's
            r["local_path"], r["mime_type"], r["sha256"] = new_rel, "application/pdf", want
            r["artifact_origin"] = "paper"
            r["artifact_url"] = original
            for k_ev, k_row in (("captured_at", "artifact_captured_at"),
                                ("capture_lag_days", "capture_lag_days"),
                                ("revision_possible", "revision_possible")):
                if ev is not None and k_ev in ev:
                    r[k_row] = ev[k_ev]
            if normalize_url(original) != own:
                rest = [u for u in (r.get("alt_urls") or [])
                        if normalize_url(u) != normalize_url(original)]
                r["alt_urls"] = [original, *rest]

        updated = self._merge_or_clean(plan, row, apply, new_path, keep=adopt)
        self._after(plan, row, updated, new_rel, res, "swapped")

    def _render_to(self, plan: PlanRow, urls: list[str], new_path: Path) -> None:
        def one(url: str, out: Path) -> None:
            if self.polite is not None:
                self.polite.before_render(url)
            try:
                self.renderer(url, out)
            finally:
                if self.polite is not None and hasattr(self.polite, "after_render"):
                    self.polite.after_render(url)

        if len(urls) == 1:
            render_pdf_checked(new_path, self.cfg, lambda tmp: one(urls[0], tmp),
                               url=urls[0], label=LABEL, kept="abstract page kept")
            return
        from pypdf import PdfReader, PdfWriter
        parts: list[Path] = []
        try:
            for i, u in enumerate(urls):
                part = new_path.with_name(f".{new_path.name}.section{i}.part")
                parts.append(part)
                one(u, part)
                problem = check_pdf_bytes(part.read_bytes(), min_bytes=self.cfg.min_pdf_bytes,
                                          require_eof=self.cfg.pdf_require_eof)
                if problem:
                    raise RuntimeError(f"section {u} rendered badly: {problem}")
            writer = PdfWriter()
            for part in parts:
                for page in PdfReader(str(part)).pages:
                    writer.add_page(page)

            def join(tmp: Path) -> None:
                with tmp.open("wb") as fh:
                    writer.write(fh)
            render_pdf_checked(new_path, self.cfg, join, url=urls[0], label=LABEL,
                               kept="abstract page kept")
        finally:
            for part in parts:
                part.unlink(missing_ok=True)

    def _render(self, plan: PlanRow, res: dict, origin: str) -> None:
        res["artifact_origin"] = origin
        urls = [u for u in plan.candidates if u.lower().startswith(("http://", "https://"))]
        if not urls or len(urls) != len(plan.candidates):
            raise _RowError(f"{plan.action} needs page URLs, got {' '.join(plan.candidates)!r}")
        if plan.action == "render-page" and len(urls) != 1:
            raise _RowError("render-page takes exactly one URL")
        row, new_path, new_rel = self._swap_target(plan, res, plan.action)
        if new_path is None:
            return
        self._check_evidence(plan, row, self.evidence.get(plan.doc_id))
        res["winning_url"] = urls[0]
        if not self.write:
            res["outcome"] = "would-render"
            return
        if self.renderer is None:
            raise _RowError("no renderer")
        self._render_to(plan, urls, new_path)
        res["new_size"], res["new_sha256"] = _disk(new_path)
        new_sha = res["new_sha256"]

        def apply(r: dict) -> None:
            entry = self._entry(plan, r, urls[0], new_rel, new_sha)
            hist = r.get("artifact_replaced") or []
            if isinstance(hist, dict):
                hist = [hist]
            r["artifact_replaced"] = [*hist, entry]
            r["html_path"] = r.get("local_path")
            r["local_path"], r["mime_type"] = new_rel, "application/pdf"
            if new_sha:
                r["local_sha256"] = new_sha  # the rendering's; sha256 stays the page's
            else:                            # not readable back: no hash rather than a false one
                r.pop("local_sha256", None)
            r["artifact_origin"] = origin

        updated = self._merge_or_clean(plan, row, apply, new_path, keep=False)
        self._after(plan, row, updated, new_rel, res, "rendered")

    def render_page(self, plan: PlanRow, res: dict) -> None:
        self._render(plan, res, "rendered-page")

    def render_sections(self, plan: PlanRow, res: dict) -> None:
        self._render(plan, res, "rendered-sections")


class _RowChanged(Exception):
    """The row is no longer the one the plan (or this run) saw."""


def _known(owner: dict, own_key: str, alt_key: str) -> set[str]:
    return {normalize_url(u) for u in [owner.get(own_key) or "", *_strings(owner.get(alt_key))]
            if u}


class _RowError(Exception):
    """A per-row refusal: outcome `error` with this message, nothing written
    for the row (unless the message says otherwise)."""


def load_evidence(path) -> dict[str, dict]:
    """doc_id -> its last line in an `abstract-pdfs` evidence JSONL."""
    out: dict[str, dict] = {}
    try:
        with Path(path).open(encoding="utf-8") as fh:
            for n, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError as exc:
                    raise PlanError(f"evidence {path}: line {n} is not JSON ({exc})") from exc
                if isinstance(rec, dict) and rec.get("doc_id"):
                    out[str(rec["doc_id"]).strip().lower()] = rec
    except (OSError, UnicodeDecodeError) as exc:
        raise PlanError(f"evidence file unreadable: {exc}") from exc
    return out


def _default_renderer(cfg: Config):
    from .htmlpdf import render_url_to_pdf

    def render(url: str, out: Path) -> None:
        render_url_to_pdf(url, out, cfg=cfg)
    return render


def replace_artifacts(cfg: Config, plan_path, *, write: bool = False, fetcher=None,
                      csv_path=None,
                      wayback_max_captures: int = DEFAULT_WAYBACK_MAX_CAPTURES,
                      now: Optional[str] = None, evidence_path=None, cache_dir=None,
                      polite=None, renderer=None, allow_newer=()) -> ReplaceSummary:
    """Run the plan (see the module docstring). Raises PlanError for an
    unusable plan; every per-row problem is an `error` outcome instead.
    `allow_newer`: the NEWER_REASONS whose `paper` lines may be written.
    `now` (ISO string) pins the audit timestamps (tests)."""
    unknown = sorted(set(allow_newer) - set(NEWER_REASONS))
    if unknown:
        raise PlanError(f"--allow-newer: unknown reason(s) {', '.join(unknown)} "
                        f"(expected {', '.join(NEWER_REASONS)})")
    if wayback_max_captures < 1:
        raise PlanError("--wayback-max-captures must be >= 1")
    plan = load_plan(plan_path)
    evidence = load_evidence(evidence_path) if evidence_path else None
    if evidence is None and any(p.action == "paper" for p in plan):
        raise PlanError("the plan has `paper` rows: --evidence (the abstract-pdfs evidence "
                        "JSONL) is required")
    if renderer is None and any(p.action in ("render-page", "render-sections") for p in plan):
        renderer = _default_renderer(cfg)
    out = Path(csv_path) if csv_path else cfg.reports_dir / "replace_artifact.csv"
    run = _Run(cfg, write=write, fetcher=fetcher or Fetcher(cfg),
               wayback_max_captures=wayback_max_captures, now=now, polite=polite,
               renderer=renderer, evidence=evidence, cache_dir=cache_dir,
               allow_newer=allow_newer)
    summary = ReplaceSummary(dry_run=not write, plan=str(plan_path), csv_path=str(out))
    seen: set[str] = set()
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as report:
        writer = csv.DictWriter(report, fieldnames=CSV_FIELDS)
        writer.writeheader()
        report.flush()
        for p in plan:
            res = _run_row(run, p, seen)
            summary.rows.append(res)
            writer.writerow(_csv_line(res))
            report.flush()
    summary.counts = dict(Counter(r["outcome"].split(":")[0] if r["outcome"].startswith(
        (DUPLICATE_OF, NEEDS_APPROVAL)) else r["outcome"] for r in summary.rows))
    for r in summary.rows:
        if r["outcome"].startswith(NEEDS_APPROVAL):
            bank = summary.needs_approval.setdefault(r["bank_code"], {"lines": 0})
            for key in ("lines", *r["outcome"][len(NEEDS_APPROVAL):].split("+")):
                bank[key] = bank.get(key, 0) + 1
    return summary


def _run_row(run: "_Run", p: PlanRow, seen: set[str]) -> dict:
    """One plan row -> its result dict. Only a BaseException that is not an
    Exception (KeyboardInterrupt, SystemExit) escapes."""
    res: dict[str, Any] = {"line": p.line, "doc_id": p.doc_id, "bank_code": "",
                           "action": p.action, "outcome": "error", "winning_url": "",
                           "old_size": None, "new_size": None, "old_sha256": "",
                           "new_sha256": "", "owner_doc_id": "", "tried": [],
                           "note": p.note, "error": "", "artifact_origin": "",
                           "newer_reasons": [], "newer_detail": ""}
    try:
        if not p.doc_id:
            raise _RowError("empty doc_id")
        if p.action not in ACTIONS:
            raise _RowError(f"unknown action {p.action!r} (expected "
                            f"{' or '.join(ACTIONS)})")
        if not p.candidates:
            raise _RowError("no candidates")
        # The first VALID row of a doc_id runs; any later one is refused
        # (two actions on one row in one run would race each other).
        if p.doc_id in seen:
            raise _RowError(f"doc_id {p.doc_id!r} repeated in the plan (the first "
                            f"valid row ran)")
        seen.add(p.doc_id)
        getattr(run, _METHODS[p.action])(p, res)
    except _RowChanged:
        res["outcome"] = "row-changed-since-plan"
    except _RowError as exc:
        res["outcome"], res["error"] = "error", str(exc)
    except Exception as exc:  # noqa: BLE001 - one row must not stop the plan
        res["outcome"] = "error"
        res["error"] = f"{type(exc).__name__}: {exc}"[:500]
    if res["outcome"] == "error":
        print(f"[{LABEL}] {p.doc_id or '?'} (line {p.line}): {res['error']}",
              file=sys.stderr, flush=True)
    return res


def _csv_line(r: dict) -> dict:
    line = {k: r.get(k) for k in CSV_FIELDS}
    line["tried"] = " | ".join(f"{t['url']}: {t['reason']}" for t in r["tried"])
    line["newer_reasons"] = "+".join(r["newer_reasons"])
    for k in ("old_size", "new_size"):
        line[k] = "" if line[k] is None else line[k]
    return line
