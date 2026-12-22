"""Per-bank adapter framework.

A `BankAdapter` knows how to (1) discover official documents for its bank across
doc types A-F and (2) state the *expected* number of a given type in a year
(from the bank's published meeting calendar / archive) for the completeness
matrix.

`GenericAdapter` is the zero-config fallback registered for every BIS-63 bank:
it already yields speeches (C1, via the BIS index) and working papers (D, via
RePEc discovery). Concrete adapters subclass it and add the bank-specific
listings (A1/A2/A3, B, E, F) by implementing `_discover_native`.
"""
from __future__ import annotations

import re
import sys
from abc import ABC
from datetime import date
from typing import Callable, Iterator, Optional

from bs4 import BeautifulSoup

from ..banks import Bank, BIS_63, get_bank
from ..http import Fetcher
from ..models import DocRecord
from ..runreport import clip
from ..sources.bis_speeches import BISSpeechIndex
from ..sources.repec import RePEcDiscovery
from ..taxonomy import DocType, FULL_SCOPE

# Class-based registry: bespoke hand-written adapters (Fed, ECB, ...).
ADAPTERS: dict[str, type["BankAdapter"]] = {}

# Instance-factory registry: declarative TOML-configured adapters.
# Hand-written ADAPTERS take precedence over factories.
INSTANCE_FACTORIES: dict[str, Callable[[Bank, Optional[Fetcher]], "BankAdapter"]] = {}


def register(*bank_codes: str) -> Callable[[type["BankAdapter"]], type["BankAdapter"]]:
    def deco(cls: type["BankAdapter"]) -> type["BankAdapter"]:
        for code in bank_codes:
            ADAPTERS[code] = cls
        return cls
    return deco


# ---- expected counts: a flat int, or eras keyed by first year -------------
#: In `banks_sources.toml` an era count of this string means "no expectation"
#: (TOML has no null); in Python tables the same is written `None`.
TOML_NO_EXPECTATION = "none"

Eras = tuple[tuple[int, Optional[int]], ...]


def _count(value, where: str) -> Optional[int]:
    if value is None or value == TOML_NO_EXPECTATION:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"expected_per_year: {where}: count must be an int >= 0, "
                         f"None or {TOML_NO_EXPECTATION!r}, got {value!r}")
    return value


def normalize_expected(value) -> "Optional[int] | Eras":
    """Validate one `expected_per_year` value and return its canonical form.

    Accepted shapes (issue #23: a cadence changes over a bank's history, and a
    flat constant judged every year by today's rhythm):
      - `None` -- unknown (count the listing at runtime);
      - an `int` >= 0 -- the same expectation for every year;
      - a list of `(from_year, count)` eras -- `count` applies from `from_year`
        until the next era starts; `count` may be `None` (or the TOML string
        `"none"`) for "no expectation" in that era. Returned as a tuple sorted
        by `from_year`.
    A repeated `from_year`, a negative or non-int count, a bool, or an era that
    is not a pair raises ValueError, so a malformed TOML table aborts the load
    (reported by `load_toml`) instead of silently judging with garbage."""
    if value is None or (isinstance(value, int) and not isinstance(value, bool)):
        return _count(value, "flat value")
    if isinstance(value, (list, tuple)) and value:
        eras = []
        for era in value:
            if not isinstance(era, (list, tuple)) or len(era) != 2:
                raise ValueError(f"expected_per_year: era must be (from_year, count), "
                                 f"got {era!r}")
            y, n = era
            if isinstance(y, bool) or not isinstance(y, int):
                raise ValueError(f"expected_per_year: from_year must be an int, got {y!r}")
            eras.append((y, _count(n, f"era {y}")))
        eras.sort(key=lambda e: e[0])
        years = [y for y, _ in eras]
        if len(set(years)) != len(years):
            raise ValueError(f"expected_per_year: repeated from_year in {value!r}")
        return tuple(eras)
    raise ValueError(f"expected_per_year: expected an int, None or a non-empty list "
                     f"of (from_year, count) eras, got {value!r}")


def expected_for_year(value, year: int) -> Optional[int]:
    """The expectation `value` (any shape `normalize_expected` accepts) gives
    for `year`: the flat int, or the count of the last era starting on or
    before `year`. A year BEFORE the first era has no expectation (None): an
    era table starts when the series does (RBA A1: statements only when the
    rate moved before 2008; ECB A1: the ECB from 1999), so earlier years are
    "unknown", never judged against the first era."""
    v = normalize_expected(value)
    if not isinstance(v, tuple):
        return v
    found: Optional[int] = None
    for from_year, count in v:
        if from_year > year:
            break
        found = count
    return found


class BankAdapter(ABC):
    #: doc types this adapter can pull directly from the bank's own site
    native_types: tuple[DocType, ...] = ()
    #: expected items per year per native type (from meeting calendar/archive):
    #: an int, or eras `[(from_year, count), ...]` (see `normalize_expected`);
    #: None => "count the listing at runtime"
    expected_per_year: dict[DocType, object] = {}

    def __init__(self, bank: Bank, fetcher: Optional[Fetcher] = None):
        self.bank = bank
        self.fetcher = fetcher or Fetcher()
        self._bis = BISSpeechIndex(self.fetcher)
        self._repec = RePEcDiscovery(self.fetcher)
        #: discovery-time fetch failures recorded during this adapter's life.
        #: A non-empty list means discovery was PARTIAL — the caller should
        #: re-run (discovery is idempotent) rather than trust the result as
        #: complete. This is what stops a transient blip from silently
        #: dropping a whole year/listing.
        self.errors: list[dict] = []

    # ---- discovery -----------------------------------------------------
    def _fetch_text(self, url: str, *, context: str = "") -> Optional[str]:
        """Fetch `url`, or record the failure and return None.

        Use this instead of a bare ``try/except: continue`` so a failed listing
        fetch is visible (logged + appended to ``self.errors``) instead of being
        swallowed silently. Returning None lets the caller skip *this* item while
        the recorded error signals that a re-run is needed for completeness.
        """
        try:
            return self.fetcher.get_text(url)
        except Exception as exc:  # noqa: BLE001 - recorded, not hidden
            self._record_failure(url, context, type(exc).__name__, str(exc))
            return None

    def _record_failure(self, url: str, context: str, kind: str, detail: str) -> None:
        """One failed listing: appended to ``self.errors`` and logged."""
        self.errors.append({
            "bank": self.bank.code,
            "context": context,
            "url": url,
            "error": f"{kind}: {detail}",
        })
        print(f"!! discovery fetch FAILED [{self.bank.code} {context}]: "
              f"{url} -> {kind}", file=sys.stderr, flush=True)

    def _listed_years(self, index_url: str, link_re: str, *, context: str = "") -> list[int]:
        """Years whose page the bank's own index links to, ascending.

        `link_re` is matched against each href; its group 1 is the year. A year
        page is asked for once the bank lists it, never guessed from today's
        date: a page not published yet answers 404, and a 404 is a failure
        (every quiet night from 1 January ended degraded). An index that cannot
        be fetched, or that links to no year at all (redesign, block page
        served with 200), is recorded in ``self.errors``."""
        html = self._fetch_text(index_url, context=context)
        if html is None:
            return []
        rx = re.compile(link_re, re.I)
        years = {int(m.group(1)) for a in BeautifulSoup(html, "lxml").find_all("a", href=True)
                 if (m := rx.search(a["href"]))}
        if not years:
            self._record_failure(index_url, context, "NoYearListed",
                                 f"no link to a year page on {index_url}")
        return sorted(years)

    def supported_types(self) -> tuple[DocType, ...]:
        extra = (DocType.C1, DocType.D1, DocType.D2)
        return tuple(dict.fromkeys(self.native_types + extra))

    def discover(self, doc_type: DocType,
                 since: Optional[date] = None,
                 native_only: bool = False) -> Iterator[DocRecord]:
        if doc_type == DocType.C1:
            # C1 comes from the shared BIS index (no adapter has a native C1
            # route today) — skipped entirely under native_only: the sync
            # job's catalog phase owns that source.
            if native_only:
                return
            # The pipeline's known-URL hook also covers legacy /review/ rows
            # bridged to their Drupal PDF (alt_urls, chantier R13), so a
            # per-bank C1 walk never re-mints a moved speech under a new id.
            yield from self._bis.discover(
                since=since, only_banks={self.bank.code},
                skip_url=getattr(self, "_skip_known_url", None),
                skip_source_url=getattr(self, "_skip_known_source_url", None),
                twin_of=getattr(self, "_bis_twin_of", None))
        elif doc_type in (DocType.D1, DocType.D2):
            # WP v3: a bank that declares D1/D2 in `native_types` discovers them
            # from its own site (precise dates, no RePEc lag); every other bank
            # keeps the RePEc path. A bank must not opt in until its v2 rows have
            # been date-migrated (see docs/IMPLEMENTATION_PLAN.md phase 3) — flipping
            # before migration would re-download papers found under new URLs.
            # fr and se opted in before their migration was applied (see that doc).
            if doc_type in self.native_types:
                recs = self._walk_native(doc_type, since)
                # Zero re-download after migration: a native scraper often finds a
                # paper under a different URL than its v2 RePEc-era row, so its
                # doc_id differs and save() (which dedups by doc_id/sha256, not URL)
                # would re-fetch it. The migration registered the native URL in the
                # row's alt_urls, so is_known_url() recognises it — skip those here,
                # before download. Set by the pipeline (`_skip_known_url`); absent in
                # reindex/test paths, which want every record.
                skip = getattr(self, "_skip_known_url", None)
                if skip is not None:
                    recs = (r for r in recs if not skip(r.document_url))
                yield from recs
            else:
                if native_only:
                    return
                yield from (r for r in self._repec.discover_bank(self.bank.code)
                            if r.doc_type == doc_type)
        else:
            # Every other native type (A/B/D3/E/F) is subject to the SAME
            # already-known-URL skip as D1/D2 above, for the same reason: a
            # native scraper's URL for a given post/release can differ from
            # the one under which it was first indexed (a migration, a site
            # reformat, an old one-off scraper's URL quirk — e.g. the ECB D3
            # double-slash legacy rows, see `data: index normalized URL forms
            # for 15 legacy D3 rows`). doc_id-based dedup in Storage.save()
            # only catches that case if doc_id happens to match; is_known_url()
            # (primary document_url + alt_urls) catches it unconditionally, and
            # doing it here — before download — is what actually stops the
            # nightly re-fetch, since save() only skips by doc_id BEFORE
            # fetching too, not by URL. For every native type whose URL *is*
            # stable across runs this is a no-op optimisation (save()'s
            # doc_id check would have skipped it anyway) — there is no native
            # type/adapter that relies on re-yielding an already-known URL to
            # pick up changed content (audited: no adapter re-fetches a stable
            # URL for that purpose; see fix/silent-series task-1 report).
            recs = self._walk_native(doc_type, since)
            skip = getattr(self, "_skip_known_url", None)
            if skip is not None:
                recs = (r for r in recs if not skip(r.document_url))
            yield from recs

    def _walk_native(self, doc_type: DocType,
                     since: Optional[date]) -> Iterator[DocRecord]:
        """`_discover_native`, with its listing requests tallied (TASK-72,
        Marc 2026-12-22, option B): when EVERY `get_text` of the walk failed
        (the site blocks us, or every listing URL is gone), one error marked
        `blocked` is recorded in ``self.errors`` -- the pipeline turns it into
        a truncation, so the run ends rc 3 whatever other banks found. Some
        failed requests among successful ones are logged only (a missing year
        page, a dead link): they do not change the exit code.

        The tally wraps ``self.fetcher`` for the walk only, so it sees every
        walker (bespoke source modules included) without changing them; a
        walk stopped early (generator closed) is not judged."""
        inner = self.fetcher
        tally = _ListingTally(inner)
        self.fetcher = tally
        try:
            yield from self._discover_native(doc_type, since)
        finally:
            self.fetcher = inner
        context = f"{doc_type.code} listing"
        if tally.asked and tally.failed == tally.asked:
            self.errors.append({
                "bank": self.bank.code, "context": context, "url": tally.last_failed,
                "error": (f"Blocked: every listing request failed ({tally.failed} of "
                          f"{tally.asked}), last: {tally.last_error}"),
                "blocked": True,
            })
            print(f"!! discovery BLOCKED [{self.bank.code} {context}]: every listing "
                  f"request failed ({tally.failed} of {tally.asked})",
                  file=sys.stderr, flush=True)
        elif tally.failed:
            print(f"[{self.bank.code} {context}] {tally.failed} of {tally.asked} "
                  f"listing request(s) failed (logged only; last: {tally.last_failed})",
                  file=sys.stderr, flush=True)

    def discover_all(self, scope: tuple[DocType, ...] = FULL_SCOPE,
                     since: Optional[date] = None,
                     native_only: bool = False) -> Iterator[DocRecord]:
        for dt in scope:
            if dt in self.supported_types():
                yield from self.discover(dt, since=since, native_only=native_only)

    def _discover_native(self, doc_type: DocType,
                         since: Optional[date]) -> Iterator[DocRecord]:
        """Override in concrete adapters for A/B/E/F. Default: nothing."""
        return iter(())

    # ---- completeness --------------------------------------------------
    def expected_count(self, doc_type: DocType, year: int) -> Optional[int]:
        """Expected number of `doc_type` documents in `year`.

        Returns None when unknown (the matrix then falls back to the listing
        count crawled at runtime). The year matters (issue #23): an era table
        gives the count in force that year (`expected_for_year`), so a pre-2015
        ECB year is judged against the monthly-meeting cadence, not today's
        six-weekly one.
        """
        return expected_for_year(self.expected_per_year.get(doc_type), year)


class _ListingTally:
    """A fetcher proxy counting `get_text` calls and failures (see
    BankAdapter._walk_native); every other attribute is the wrapped one's."""

    def __init__(self, inner):
        self._inner = inner
        self.asked = self.failed = 0
        self.last_failed = ""
        self.last_error = ""

    def get_text(self, url, *args, **kwargs):
        self.asked += 1
        try:
            return self._inner.get_text(url, *args, **kwargs)
        except Exception as exc:
            self.failed += 1
            self.last_failed, self.last_error = url, clip(f"{type(exc).__name__}: {exc}", 200)
            raise

    def __getattr__(self, name):
        return getattr(self._inner, name)


@register(*[b.code for b in BIS_63])
class GenericAdapter(BankAdapter):
    """Fallback: speeches + working papers only, for every bank."""
    native_types = ()


def get_adapter(bank_code: str, fetcher: Optional[Fetcher] = None) -> BankAdapter:
    bank = get_bank(bank_code)
    # 1. Bespoke hand-written class wins.
    cls = ADAPTERS.get(bank_code)
    if cls is not None and cls is not GenericAdapter:
        return cls(bank, fetcher)
    # 2. Declarative TOML factory.
    factory = INSTANCE_FACTORIES.get(bank_code)
    if factory is not None:
        return factory(bank, fetcher)
    # 3. Generic fallback.
    return GenericAdapter(bank, fetcher)
