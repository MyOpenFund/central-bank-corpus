"""Second-pass HTML -> PDF retry with escalating strategies.

After `convert-html` runs, the manifest still has some entries with
mime_type=text/html — these are the cases where Chrome failed (timeout, page
errored, transient network glitch). This module walks those leftovers and
retries with progressively more patient strategies. URLs that resist all
strategies are written to `data/failed_urls.txt` for manual handling.

Strategies tried in order:
  1. Chrome with 120s timeout (vs default 60s).
  2. Chrome with 120s timeout + --virtual-time-budget (wait for JS to settle).
  3. Chrome with 180s timeout, fresh user-data-dir per attempt.
"""
from __future__ import annotations

import concurrent.futures
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Optional

from .config import Config
from .convert import DEFAULT_SKIP_DOCTYPES
from .htmlpdf import RenderRefused, chrome_print_to_pdf, find_chrome, render_allowed
from .models import SOURCE_KEY, URL_KEY
from .sources.bis_speech_text import SpeechTextMissing
from .storage import (apply_row_updates, file_sha256, is_bis_speech_row, iter_manifest_rows,
                      pdf_file_problem, print_bis_speech, render_pdf_checked)


def _try_strategy(chrome: str, url: str, output: Path,
                  *, timeout: float,
                  virtual_time_budget_ms: Optional[int],
                  user_data_dir: str,
                  cfg: Optional[Config] = None, resolver=None) -> bool:
    """One Chrome attempt through the shared guarded launcher
    (htmlpdf.chrome_print_to_pdf): a private-network URL raises
    RenderRefused, Chrome is never started. `resolver`: the same name
    resolver as retry_failed's pre-check (None = getaddrinfo).

    Rendered through storage.render_pdf_checked (issue #21): Chrome writes a
    temp sibling of `output`, which replaces `output` only once it passes
    the PDF check; a timed-out, failed or rejected attempt returns False
    and leaves no partial PDF behind."""
    extra = ((f"--virtual-time-budget={virtual_time_budget_ms}",)
             if virtual_time_budget_ms is not None else ())
    try:
        render_pdf_checked(
            output, cfg or Config(),
            lambda tmp: chrome_print_to_pdf(chrome, url, tmp, user_data_dir, timeout,
                                            extra_args=extra, cfg=cfg, resolver=resolver),
            url=url, label="retry-html")
    except RenderRefused:
        raise
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError):
        return False
    return True


def _try_all_strategies(chrome: str, url: str, pdf_path: Path,
                        user_data_dir: str, cfg: Optional[Config] = None,
                        resolver=None) -> bool:
    """Run the 3 escalating strategies. Returns True on first success.
    RenderRefused (render guard) propagates: no strategy may launch Chrome."""
    if _try_strategy(chrome, url, pdf_path,
                     timeout=120, virtual_time_budget_ms=None,
                     user_data_dir=user_data_dir, cfg=cfg, resolver=resolver):
        return True
    if _try_strategy(chrome, url, pdf_path,
                     timeout=120, virtual_time_budget_ms=15000,
                     user_data_dir=user_data_dir, cfg=cfg, resolver=resolver):
        return True
    # Strategy 3: fresh profile.
    with tempfile.TemporaryDirectory(prefix="cbc_retry_fresh_") as fresh:
        return _try_strategy(chrome, url, pdf_path,
                             timeout=180, virtual_time_budget_ms=15000,
                             user_data_dir=fresh, cfg=cfg, resolver=resolver)


def retry_failed(config: Optional[Config] = None,
                 parallelism: int = 4, resolver=None,
                 skip_doctypes: tuple = DEFAULT_SKIP_DOCTYPES) -> dict[str, int]:
    """Retry every text/html row in the manifest. Update + write failures.

    `parallelism` runs N concurrent Chrome instances (each with its own
    user-data-dir) — roughly N× speedup, bottlenecked by per-domain rate
    limits and disk/CPU.

    Detects rows whose PDF already exists on disk (e.g. recovered by a
    previously-killed retry) and updates the manifest without re-rendering.

    Returns {status: count}. Statuses:
      recovered    - PDF rendered/found; manifest updated.
      already-pdf  - PDF already existed on disk (no Chrome needed).
      still-fail   - all strategies failed; URL added to data/failed_urls.txt.
      refused      - URL refused by the render guard (htmlpdf.render_allowed:
                     private network, non-http scheme, ...); Chrome never
                     launched, row left untouched. Always present in the result.
      skip         - row is no longer text/html (already converted).
      skip-doctype - a doc type in `skip_doctypes` (default D1: abstract pages,
                     TASK-175 `abstract-pdfs` finds their papers).

    `resolver`: name resolver for the render guard (default getaddrinfo).
    """
    cfg = config or Config()
    chrome = find_chrome()
    if chrome is None:
        raise RuntimeError("no Chrome / Chromium binary found")

    counts: dict[str, int] = {"refused": 0}
    counts_lock = threading.Lock()
    failures: list[tuple[str, str]] = []
    failures_lock = threading.Lock()
    updates: dict[str, tuple[str, str, Optional[str], str]] = {}   # last: its count
    updates_lock = threading.Lock()

    rows = list(iter_manifest_rows(cfg))
    if not rows:
        return {"refused": 0}

    # Build worklist of HTML rows + identify already-rendered PDFs.
    worklist: list[tuple[dict, Path, Path]] = []
    for row in rows:
        if row.get("mime_type") != "text/html":
            counts["skip"] = counts.get("skip", 0) + 1
            continue
        if row.get("doc_type") in skip_doctypes:
            counts["skip-doctype"] = counts.get("skip-doctype", 0) + 1
            continue
        # The contract form (`raw/...`), resolved against the data root (never
        # the CWD); the manifest read has already refused any older form.
        html_path = cfg.resolve_stored_path(row.get("local_path"))
        url = row.get(URL_KEY)
        if html_path is None or not url:
            counts["skip"] = counts.get("skip", 0) + 1
            continue
        pdf_path = html_path.with_suffix(".pdf")
        if is_bis_speech_row(row.get("doc_type"), url):
            # TASK-74.1: printed offline from the stored page's speech text,
            # before the "already-pdf" adoption below (an old PDF there may be
            # a live print with the site menu) and without render_allowed (no
            # URL is opened). No escalating strategies: it is not a network
            # problem.
            try:
                print_bis_speech(html_path.read_bytes(), pdf_path, cfg,
                                 title=row.get("title") or "", date_text=row.get("date") or "",
                                 url=url, label="retry-html")
            except SpeechTextMissing as exc:
                counts["no-text"] = counts.get("no-text", 0) + 1
                print(f"[retry-html] no speech text in {html_path}: {exc}",
                      file=sys.stderr, flush=True)
                continue
            except Exception as exc:  # noqa: BLE001 - counted and listed
                failures.append((url, row.get(SOURCE_KEY) or "?"))
                counts["still-fail"] = counts.get("still-fail", 0) + 1
                print(f"[retry-html] BIS speech print failed for {url}: {exc}",
                      file=sys.stderr, flush=True)
                continue
            updates[row["doc_id"]] = ("application/pdf", cfg.stored_path(pdf_path),
                                      cfg.stored_path(html_path), "recovered")
            counts["recovered"] = counts.get("recovered", 0) + 1
            continue
        # Reconcile: if a previously-killed retry already produced the PDF,
        # just update the manifest. Avoids redoing 4+ minutes of Chrome work.
        # Only a PDF that passes the content check is adopted (issue #21):
        # older code rendered straight to this path, so a killed run could
        # leave a partial file there. A bad one is rendered again (and
        # atomically replaced on success).
        if pdf_path.exists():
            problem = pdf_file_problem(pdf_path, cfg)
            if problem is None:
                updates[row["doc_id"]] = ("application/pdf", cfg.stored_path(pdf_path),
                                          cfg.stored_path(html_path)
                                          if html_path.exists() else None, "already-pdf")
                counts["already-pdf"] = counts.get("already-pdf", 0) + 1
                continue
            print(f"[retry-html] existing {pdf_path} not adopted: {problem} "
                  f"(rendering again)", file=sys.stderr, flush=True)
        reason = render_allowed(url, cfg, resolver=resolver)
        if reason:
            counts["refused"] += 1
            print(f"[retry-html] render refused for {url}: {reason}",
                  file=sys.stderr, flush=True)
            continue
        worklist.append((row, html_path, pdf_path))

    print(f"[retry-html] worklist: {len(worklist)} HTMLs need rendering, "
          f"{counts.get('already-pdf', 0)} already had PDFs",
          file=sys.stderr, flush=True)

    # Allocate one user-data-dir per worker thread to avoid Chrome profile lock.
    udds: list[str] = []
    tmpdirs: list[tempfile.TemporaryDirectory] = []
    for _ in range(parallelism):
        td = tempfile.TemporaryDirectory(prefix="cbc_retry_")
        tmpdirs.append(td)
        udds.append(td.name)
    # Each thread sticks to one UDD.
    local_data = threading.local()
    udd_iter = iter(udds)
    assign_lock = threading.Lock()

    def get_udd() -> str:
        if not hasattr(local_data, "udd"):
            with assign_lock:
                local_data.udd = next(udd_iter)
        return local_data.udd

    def process(args: tuple[dict, Path, Path]) -> None:
        row, html_path, pdf_path = args
        udd = get_udd()
        try:
            ok = _try_all_strategies(chrome, row.get(URL_KEY), pdf_path, udd, cfg,
                                     resolver=resolver)
        except RenderRefused as exc:     # DNS changed since the pre-check
            with counts_lock:
                counts["refused"] += 1
            print(f"[retry-html] {exc}", file=sys.stderr, flush=True)
            return
        if ok:
            with updates_lock:
                updates[row["doc_id"]] = ("application/pdf", cfg.stored_path(pdf_path),
                                          cfg.stored_path(html_path)
                                          if html_path.exists() else None, "recovered")
            with counts_lock:
                counts["recovered"] = counts.get("recovered", 0) + 1
        else:
            with failures_lock:
                failures.append((row.get(URL_KEY), row.get(SOURCE_KEY) or "?"))
            with counts_lock:
                counts["still-fail"] = counts.get("still-fail", 0) + 1
        with counts_lock:
            done = (counts.get("recovered", 0) + counts.get("still-fail", 0))
        print(f"[retry-html] {done}/{len(worklist)} {row.get(URL_KEY)[:80]} -> "
              f"{'recovered' if ok else 'FAIL'}",
              file=sys.stderr, flush=True)

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=parallelism) as ex:
            list(ex.map(process, worklist))
    finally:
        for td in tmpdirs:
            td.cleanup()

    # Keyed, lock-protected write-back (storage.apply_row_updates): replaces
    # the manual fresh-re-read merge this code used to do — that pattern
    # narrowed the race window to milliseconds but never closed it (#18).
    row_by_id = {r.get("doc_id"): r for r in rows}
    row_updates: dict[str, dict] = {}
    for did, (mime, local, html_path, counted) in updates.items():
        row = row_by_id[did]
        try:
            pdf_sha = file_sha256(cfg.resolve_stored_path(local))
        except OSError as exc:          # the row stays HTML; the next run adopts the PDF
            failures.append((row.get(URL_KEY), row.get(SOURCE_KEY) or "?"))
            counts[counted] -= 1        # one row, one count
            if not counts[counted]:
                del counts[counted]
            counts["still-fail"] = counts.get("still-fail", 0) + 1
            print(f"[retry-html] {local} cannot be read back: {exc} (row left as HTML)",
                  file=sys.stderr, flush=True)
            continue
        row["mime_type"], row["local_path"] = mime, local
        row["local_sha256"] = pdf_sha     # `sha256` stays the page's
        if html_path:
            row["html_path"] = html_path
        row_updates[did] = row
    if row_updates:
        apply_row_updates(cfg, row_updates)

    # Write failed URLs to a file the user can pick up.
    if failures:
        out = cfg.data_dir / "failed_urls.txt"
        with out.open("w") as fh:
            fh.write("# URLs that failed every Chrome render strategy.\n")
            fh.write("# Format:  <bank_code>\\t<url>\n")
            for url, code in failures:
                fh.write(f"{code}\t{url}\n")
        print(f"[retry-html] wrote {len(failures)} failed URLs to {out}",
              file=sys.stderr, flush=True)

    if counts["refused"]:
        print(f"[retry-html] render refused: {counts['refused']} (private network, "
              f"unresolvable host or non-http URL(s); rows left as HTML)",
              file=sys.stderr, flush=True)
    return counts
