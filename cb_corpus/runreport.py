"""Structured run-reports + the exit-code doctrine.

One JSON line per run, appended atomically to data/runs.jsonl (ingested by the
vault). The report is machine-readable on purpose: per-source counters, capped
error samples and an explicit `truncated` flag — a discovery that stopped on a
fetch failure must never look like a completed listing.

Doctrine: a run that did no useful work must never exit 0.
  0 = clean (nothing-new counts as clean iff zero errors)
  1 = fatal
  3 = degraded = any truncation, OR zero useful work (zero new documents)
      while errors occurred (save errors and/or fetch errors) —
      recovered transient errors alongside actual new documents do NOT degrade.
      Callers add two degrading rules through `truncated` and `degrade()`
      (TASK-72): a native walk whose every listing request failed is
      truncated; a source whose failed downloads exceed
      Config.source_max_failed_fraction (with at least source_min_failed of
      them) degrades the run (pipeline.judge_failure_share).
Skips (`SourceStats.record_skip`) are counted for visibility only and never
affect the exit code.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

_SAMPLE_CAP = 5
_SAMPLE_CHARS = 300
_FATAL_CHARS = 500


def clip(text: object, limit: int) -> str:
    """`text` when it fits in `limit` characters, else its first whole words and " …".

    Never the start of a word: an error often ends with the host, address or
    path it could not reach, and half of one is still a detail, but no longer
    one that a scan of the report can recognise. A text whose first word does
    not fit gives "…"."""
    text = str(text)
    if len(text) <= limit:
        return text
    words = re.match(r"(.*)[ \t\r\n]", text[:limit - 1], re.DOTALL)
    return f"{words.group(1).rstrip()} …".lstrip() if words else "…"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class SourceStats:
    source_code: str
    docs_seen: int = 0
    docs_new: int = 0
    docs_failed: int = 0
    fetch_errors: int = 0
    # Documents among docs_failed whose every candidate URL answered with
    # the wrong bytes (storage.ContentCheckFailed: an HTML wall or error page
    # for a PDF, a stub, a truncated PDF), as opposed to a dead URL. A
    # sub-count of docs_failed, visibility only: finish() ignores it.
    bad_content: int = 0
    truncated: bool = False
    error_samples: list = field(default_factory=list)
    # Items deliberately passed over, tallied by reason (e.g. a RePEc paper
    # page that 404s or carries no PDF), with up to _SAMPLE_CAP samples PER
    # reason (so a flood of one reason never hides another). Visibility only:
    # finish() ignores them, a skip is never an error and never changes the
    # exit code.
    skipped: dict = field(default_factory=dict)        # reason -> count
    skip_samples: dict = field(default_factory=dict)   # reason -> [sample, ...]

    def record_fetch_error(self, msg: str, truncated: bool = False) -> None:
        self.fetch_errors += 1
        if truncated:
            self.truncated = True
        if len(self.error_samples) < _SAMPLE_CAP:
            self.error_samples.append(clip(msg, _SAMPLE_CHARS))

    def record_skip(self, reason: str, sample: str) -> None:
        """Count one skipped item under `reason`; keep a sample (capped per reason)."""
        self.skipped[reason] = self.skipped.get(reason, 0) + 1
        samples = self.skip_samples.setdefault(reason, [])
        if len(samples) < _SAMPLE_CAP:
            # Not clip(): the sample is often one long URL, of which clip() keeps nothing.
            samples.append(str(sample)[:_SAMPLE_CHARS])

    def record_saved_counts(self, counts: dict) -> None:
        """Fold a storage.save_many-style {status: count} dict into the stats.

        Its "bad-content" key is a sub-count of "error" (save_many), so it
        feeds `bad_content` and is left out of docs_seen; so is
        "error-quarantined" (failed retries of already-quarantined URLs,
        which only pipeline.judge_failure_share reads)."""
        self.docs_new += counts.get("saved", 0)
        self.docs_failed += counts.get("error", 0)
        self.bad_content += counts.get("bad-content", 0)
        self.docs_seen += sum(v for k, v in counts.items()
                              if k not in ("bad-content", "error-quarantined"))

    def to_dict(self) -> dict:
        return {
            "source_code": self.source_code,
            "docs_seen": self.docs_seen,
            "docs_new": self.docs_new,
            "docs_failed": self.docs_failed,
            "fetch_errors": self.fetch_errors,
            "bad_content": self.bad_content,
            "truncated": self.truncated,
            "error_samples": list(self.error_samples),
            "skipped": dict(self.skipped),
            "skip_samples": {r: list(v) for r, v in self.skip_samples.items()},
        }


class RunReport:
    def __init__(self, tool: str, command: str):
        self.run_id = str(uuid.uuid4())
        self.tool = tool
        self.command = command
        self.started_at = _now()
        self.finished_at: str | None = None
        self.outcome: str | None = None
        self.exit_code: int | None = None
        self._sources: dict[str, SourceStats] = {}
        self._fatal: str | None = None
        self._warnings: list[str] = []

    def degrade(self, reason: str) -> None:
        """A run-level problem that cost no document but must not read as a
        clean run (e.g. vocabulary.json could not be written): the run ends
        degraded (rc 3) unless fatal, and `reason` is listed under
        `warnings` in its report line."""
        self._warnings.append(reason)

    def source(self, code: str) -> SourceStats:
        if code not in self._sources:
            self._sources[code] = SourceStats(code)
        return self._sources[code]

    def finish(self, fatal: str | None = None) -> int:
        self.finished_at = _now()
        self._fatal = fatal
        srcs = self._sources.values()
        total_new = sum(s.docs_new for s in srcs)
        total_failed = sum(s.docs_failed for s in srcs)
        any_fetch_errors = any(s.fetch_errors for s in srcs)
        if fatal is not None:
            self.outcome, self.exit_code = "failed", 1
        elif (
            self._warnings
            or any(s.truncated for s in srcs)
            or (total_new == 0 and (total_failed > 0 or any_fetch_errors))
        ):
            self.outcome, self.exit_code = "degraded", 3
        else:
            self.outcome, self.exit_code = "ok", 0
        return self.exit_code

    def to_dict(self) -> dict:
        d = {
            "run_id": self.run_id,
            "tool": self.tool,
            "command": self.command,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "outcome": self.outcome,
            "exit_code": self.exit_code,
            "totals": {
                "docs_seen": sum(s.docs_seen for s in self._sources.values()),
                "docs_new": sum(s.docs_new for s in self._sources.values()),
                "docs_failed": sum(s.docs_failed for s in self._sources.values()),
                "bad_content": sum(s.bad_content for s in self._sources.values()),
            },
            "sources": [s.to_dict() for s in self._sources.values()],
        }
        if self._fatal:
            d["fatal"] = clip(self._fatal, _FATAL_CHARS)
        if self._warnings:
            d["warnings"] = [clip(w, _FATAL_CHARS) for w in self._warnings]
        return d

    def write(self, path: str) -> None:
        """Append the report as one line, atomically (single O_APPEND write)."""
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        line = (json.dumps(self.to_dict(), ensure_ascii=False) + "\n").encode()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
