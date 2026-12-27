"""TASK-175 (`abstract-pdfs`): types shared by the resolvers, the duplicate
rules and the planner."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .abstract_rules import Rules


@dataclass
class Resolution:
    """What a resolver found for one row.

    kind: "pdf" (try `candidates`, live, in order, and the Wayback captures
    of every `url_forms` entry), "render-page" / "render-sections" (render
    `render_urls`), or "unresolved" (`reason`). `render_fallback`: section
    pages to render when every PDF candidate is DEAD (404 or gone) and no
    Wayback capture passes (old RBA papers whose PDF link is broken); never
    used when a PDF was read and failed the paper check. `dead`: the row's
    own page or PDF is gone (404, or a redirect to a listing)."""
    kind: str
    candidates: list[str] = field(default_factory=list)
    url_forms: list[str] = field(default_factory=list)
    render_urls: list[str] = field(default_factory=list)
    render_fallback: list[str] = field(default_factory=list)
    reason: Optional[str] = None
    dead: bool = False
    found_date: Optional[str] = None
    found_date_source: Optional[str] = None
    notes: list[str] = field(default_factory=list)


@dataclass
class ResolveCtx:
    """Run-scope state for the resolvers. `ca_old_forms`: "required" (the
    Bank of Canada old-file Wayback index must be read, else the ca rows are
    unresolved `wayback-unavailable`) or "skip". `ca_index`: upload year ->
    [(original, timestamp, digest)], each year read once, on first use;
    `ca_index_errors`: upload year -> why it could not be read."""
    rules: Rules
    fetcher: Any                       # PoliteFetcher
    ca_old_forms: str = "required"
    ca_index: dict = field(default_factory=dict)
    ca_index_errors: dict = field(default_factory=dict)


@dataclass
class PlanEntry:
    """One row's decision in the plan (TASK-175 §5.7)."""
    doc_id: str
    action: str                        # paper | render-page | render-sections | retire | unresolved
    candidates: list[str] = field(default_factory=list)
    note: str = ""
    sha256: str = ""
    url: str = ""                      # winning URL (raw Wayback URL or live URL)
    number: Any = None                 # PaperNumber | None
    date: str = ""
    match: str = ""                    # url | title | sha | twin (retire)
    review: bool = False
    evidence: dict = field(default_factory=dict)
