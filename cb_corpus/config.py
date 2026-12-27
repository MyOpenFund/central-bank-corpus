"""Runtime configuration."""
from __future__ import annotations

import ipaddress
import math
import os
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Optional

# Crawler contact advertised in the User-Agent of every request. The default
# points to the public repo (standard bot practice) so that a stranger running
# this code never crawls the banks under the maintainer's personal identity —
# operators identify THEMSELVES via the CRAWLER_CONTACT env var (an email or
# URL webmasters can actually reach them at).
_DEFAULT_CONTACT = "https://github.com/MyOpenFund/central-bank-corpus"

# Default of Config.repec_max_pages -- the single source of truth, also used by
# RePEc walkers handed a fetcher without a Config.
REPEC_MAX_PAGES_DEFAULT = 200

# Allowed values of Config.pdf_url_served_html (see there).
PDF_URL_SERVED_HTML_MODES = ("reject", "accept")


def check_max_pages(value: object, name: str = "repec_max_pages") -> int:
    """Validate a RePEc listing-page cap: an int (not a bool) >= 1.

    Raises ValueError naming `name` otherwise (0 or a negative cap would
    silently walk nothing; a float/str/None is a configuration mistake)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be an int >= 1, got {value!r}")
    return value


# -- content-check knobs from the environment (issue #21) ------------------
# The CLI builds Config() with its defaults, so an operator tunes these
# fields through the environment (Dockge compose `environment:`), read when a
# Config is built without an explicit value. An invalid value must never
# crash a night: it prints one loud WARNING on stderr (once per process and
# variable value, not once per Config) and the default applies. An empty or
# unset variable means the default, silently.
_DEFAULT_MIN_PDF_BYTES = 1024
_DEFAULT_PDF_REQUIRE_EOF = True
_DEFAULT_PDF_URL_SERVED_HTML = "reject"
_TRUE_WORDS = ("1", "true", "yes", "on")
_FALSE_WORDS = ("0", "false", "no", "off")
_ENV_WARNED: set[tuple[str, str]] = set()


def _env_warn(name: str, raw: str, expected: str, default: object) -> None:
    if (name, raw) in _ENV_WARNED:
        return
    _ENV_WARNED.add((name, raw))
    print(f"[config] WARNING: invalid {name}={raw!r} (expected {expected}); "
          f"using the default {default!r}", file=sys.stderr, flush=True)


def _env_min_pdf_bytes() -> int:
    raw = os.environ.get("CB_MIN_PDF_BYTES", "")
    if not raw.strip():
        return _DEFAULT_MIN_PDF_BYTES
    try:
        n = int(raw.strip())
    except ValueError:
        n = -1
    if n < 0:
        _env_warn("CB_MIN_PDF_BYTES", raw, "an int >= 0", _DEFAULT_MIN_PDF_BYTES)
        return _DEFAULT_MIN_PDF_BYTES
    return n


def _env_pdf_require_eof() -> bool:
    raw = os.environ.get("CB_PDF_REQUIRE_EOF", "")
    word = raw.strip().lower()
    if not word:
        return _DEFAULT_PDF_REQUIRE_EOF
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    _env_warn("CB_PDF_REQUIRE_EOF", raw, "1/0, true/false, yes/no or on/off",
              _DEFAULT_PDF_REQUIRE_EOF)
    return _DEFAULT_PDF_REQUIRE_EOF


def _env_pdf_url_served_html() -> str:
    raw = os.environ.get("CB_PDF_URL_SERVED_HTML", "")
    word = raw.strip().lower()
    if not word:
        return _DEFAULT_PDF_URL_SERVED_HTML
    if word in PDF_URL_SERVED_HTML_MODES:
        return word
    _env_warn("CB_PDF_URL_SERVED_HTML", raw,
              " or ".join(PDF_URL_SERVED_HTML_MODES), _DEFAULT_PDF_URL_SERVED_HTML)
    return _DEFAULT_PDF_URL_SERVED_HTML


_DEFAULT_SOURCE_MAX_FAILED_FRACTION = 0.2
_DEFAULT_SOURCE_MIN_FAILED = 5


def _env_source_max_failed_fraction() -> float:
    """CB_SOURCE_MAX_FAILED_FRACTION (TASK-72): a number in (0, 1]."""
    raw = os.environ.get("CB_SOURCE_MAX_FAILED_FRACTION", "")
    if not raw.strip():
        return _DEFAULT_SOURCE_MAX_FAILED_FRACTION
    try:
        v = float(raw.strip())
    except ValueError:
        v = -1.0
    if not 0 < v <= 1:
        _env_warn("CB_SOURCE_MAX_FAILED_FRACTION", raw, "a number in (0, 1]",
                  _DEFAULT_SOURCE_MAX_FAILED_FRACTION)
        return _DEFAULT_SOURCE_MAX_FAILED_FRACTION
    return v


def _env_source_min_failed() -> int:
    """CB_SOURCE_MIN_FAILED (TASK-72): an int >= 1."""
    raw = os.environ.get("CB_SOURCE_MIN_FAILED", "")
    if not raw.strip():
        return _DEFAULT_SOURCE_MIN_FAILED
    try:
        n = int(raw.strip())
    except ValueError:
        n = 0
    if n < 1:
        _env_warn("CB_SOURCE_MIN_FAILED", raw, "an int >= 1", _DEFAULT_SOURCE_MIN_FAILED)
        return _DEFAULT_SOURCE_MIN_FAILED
    return n


def _user_agent() -> str:
    contact = os.environ.get("CRAWLER_CONTACT", "").strip() or _DEFAULT_CONTACT
    return f"central-bank-corpus/0.2 (+{contact})"


def _host_delays(raw: object) -> dict[str, float]:
    """`Config.host_min_delay_seconds`, checked: a domain that never matches or
    a delay that is not one would silently leave the site at the short delay."""
    if not isinstance(raw, dict):
        raise ValueError(f"Config.host_min_delay_seconds must be a dict, got {raw!r}")
    out: dict[str, float] = {}
    for domain, seconds in raw.items():
        name = domain.lower().strip(".") if isinstance(domain, str) else ""
        if not name or set(name) & set("/: "):
            raise ValueError(f"Config.host_min_delay_seconds: not a domain: {domain!r}")
        if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                or not math.isfinite(seconds) or seconds < 0):
            raise ValueError(f"Config.host_min_delay_seconds[{domain!r}] must be a number "
                             f"of seconds, 0 or more, got {seconds!r}")
        out[name] = seconds
    return out


@dataclass
class Config:
    data_dir: Path = Path("./data")
    user_agent: str = field(default_factory=_user_agent)
    # Minimal anti-ban throttle per host (NOT politeness — kept low on purpose).
    min_delay_seconds: float = 0.5
    # Domain (subdomains included) -> seconds between two requests to one host,
    # when longer than `min_delay_seconds`. The two sites whose robots.txt asks
    # for `Crawl-delay: 5` (Marc, 2026-12-27, TASK-209); {} = no exception.
    host_min_delay_seconds: dict[str, float] = field(
        default_factory=lambda: {"ecb.europa.eu": 5.0, "bancaditalia.it": 5.0})
    timeout: float = 30.0          # per-request connect/read (inactivity) timeout
    download_timeout: float = 90.0  # TOTAL deadline for a body download (defeats
                                    # slow-trickle hosts that never trip `timeout`)
    max_retries: int = 3
    # HTTP 4xx statuses Fetcher.get/get_bytes still RETRY (with backoff). Any other
    # 4xx fails at once: a 404/410 will not heal in 7 s, and retrying it only burns
    # backoff (issue #30). 403 stays retried (anti-bot blocks can be transient),
    # 408/429 are transient by definition. () = never retry a 4xx. Entries must
    # be 4xx codes (400-499): 5xx are always retried, so listing one would
    # silently do nothing -> rejected with a ValueError.
    retry_http_4xx: tuple[int, ...] = (403, 408, 429)
    # No robots.txt enforcement. No domain guard. We scrape whatever the
    # discovery layer hands us.
    prefer_pdf: bool = True
    accept_html_when_no_pdf: bool = True
    parallel_hosts: int = 10
    # When True, text/html responses are rendered to PDF via headless Chrome
    # so the on-disk corpus stays uniformly PDF for downstream ingestion.
    html_to_pdf: bool = True
    # Max IDEAS listing pages walked per RePEc series (discovery and repec-check).
    # A loop guard, NOT a data limit: the largest IDEAS series had 17 pages on
    # 2026-11-10. Reaching it while the last page still links to the next one
    # is recorded as a truncation (run-report / WARNING), never a clean end.
    repec_max_pages: int = REPEC_MAX_PAGES_DEFAULT
    # Duplicate-content stamping (storage.flush_duplicate_stamps): a record
    # whose bytes another row already owns has its URL (and source page)
    # remembered on that owner row so it is never re-downloaded. By default
    # only when the owner is a real PDF (mime_type application/pdf and no
    # html_path -- storage.is_stampable_owner; a page rendered from HTML is
    # not one): an HTML page can change while serving identical bytes today,
    # so an HTML owner's duplicates stay in-memory for the run and are
    # retried next night. recover-downloads' self-healing follows the same
    # rule (and keeps the dead URL quarantined when it may not stamp).
    # True also stamps HTML (and rendered-HTML) owners.
    stamp_duplicate_html: bool = False
    # Content checks on stored bytes (issue #21, integrity wave 2026-11):
    # an HTTP 200 is not a document. Bytes that claim to be a PDF (server
    # mime application/pdf, or a producer that expects a PDF and a server
    # that does not say HTML) must carry `%PDF` within their first 1,024
    # bytes, be at least `min_pdf_bytes` long and, when `pdf_require_eof`,
    # hold `%%EOF` in their last 2,048 bytes (a truncated download fails).
    # Applied by Storage.save() to every candidate URL before the sha256
    # dedup (an error page must never become a dedup owner), by
    # Storage.reindex() to an on-disk .pdf (`skip:bad-content`) and to the
    # headless-Chrome render output. 0 / False relax the respective rule.
    # Defaults from the environment when not passed: CB_MIN_PDF_BYTES (an
    # int >= 0) and CB_PDF_REQUIRE_EOF (1/0, true/false, yes/no, on/off);
    # an invalid value warns on stderr and keeps the default (see
    # _env_min_pdf_bytes). An explicit argument is validated strictly.
    min_pdf_bytes: int = field(default_factory=_env_min_pdf_bytes)
    pdf_require_eof: bool = field(default_factory=_env_pdf_require_eof)
    # A producer that EXPECTS a PDF (DocRecord.mime_type application/pdf)
    # but gets an HTML response (consent wall, error or "moved" page served
    # with 200): "reject" (default) skips that candidate URL and tries the
    # next fallback; when none passes, save() raises
    # storage.ContentCheckFailed (download error + quarantine like any
    # failed download). "accept" restores the old behaviour: the HTML is
    # stored, and rendered to PDF when html_to_pdf is on.
    # Not the same knob as `accept_html_when_no_pdf` above: that field is a
    # discovery-side preference (may a producer hand over an HTML page when
    # a document has no PDF at all?) and no code path reads it today; such
    # a producer sets mime_type text/html (or leaves it empty), and an HTML
    # producer's response is never judged by this setting. This one only
    # governs the case where the producer said "PDF" and the server
    # answered HTML. Default from CB_PDF_URL_SERVED_HTML (reject / accept)
    # when not passed; an invalid value warns and keeps "reject".
    pdf_url_served_html: str = field(default_factory=_env_pdf_url_served_html)
    # Networks headless Chrome (run with --no-sandbox) must never be pointed
    # at: htmlpdf.render_allowed refuses a render when the URL's host is, or
    # resolves to, an address in one of these (the HTML then stays the
    # canonical artifact). Default: loopback, RFC 1918 private, link-local
    # (incl. the 169.254.169.254 cloud-metadata endpoint), CGNAT 100.64/10
    # (the tailnet), "this network", multicast, reserved, and their IPv6
    # counterparts (loopback, ULA fc00::/7, link-local, unspecified,
    # multicast, deprecated site-local fec0::/10) plus the IPv6 forms that
    # embed an IPv4 address (NAT64 64:ff9b::/96, 6to4 2002::/16,
    # IPv4-compatible ::/96) -- these could smuggle a private IPv4 target.
    # Blocks the private network rather than allowlisting domains, which
    # would not scale to crawlers of many sites. CIDR strings; an invalid
    # entry is rejected with a ValueError.
    # BIS speeches on the 2026 Drupal site (chantier R13). BIS moved every
    # speech from /review/rYYMMDDx.pdf to /speeches/YYYYMMDD-<slug> and
    # re-dated many of them (+0 to 29 days). The C1 corpus keeps the old
    # /review/ URLs (doc_id = sha1(bank|C1|url)), so the Drupal walker
    # never emits a speech whose slug date is before `bis_drupal_floor`:
    # older speeches stay owned by their legacy rows, and a `sync full`
    # (no `since`) cannot mint 17k duplicates. Legacy rows dated on or after
    # `floor - bis_bridge_margin_days` are "bridged" before the walk (their
    # old .htm 301s to the new page, which is stamped on the row as
    # alt_source_urls / alt_urls; see cb_corpus/bis_bridge.py), so a speech
    # BIS re-dated past the floor is still recognised as known.
    bis_drupal_floor: date = date(2026, 6, 1)
    bis_bridge_margin_days: int = 60
    # The Drupal sitemap's newest dated speech must be at most this many
    # days old, or the walk records a truncation (rc 3): BIS publishes every
    # working day, so a month of silence means the layout changed again.
    # Judged on the whole sitemap, not on the run's window.
    bis_fresh_days: int = 30
    # Recognising a speech already held on a Drupal page the URL indexes do
    # not know (bis_bridge.HeldIndex): BIS serves some speeches under two
    # /speeches/ nodes (20260617- and 20260701-new-landscape-...), and some
    # legacy rows cannot be bridged (redirect gone or to another speech).
    # Candidates need the same bank, speaker and title: content words
    # overlapping at least `bis_twin_min_match` (Jaccard, stopwords out,
    # digits kept). A held Drupal page within `bis_twin_days` of the page
    # must ALSO have the same description (speaker, event, place, delivery
    # date: shared by twins, different between same-title speeches) -> a
    # twin, stamped on the row when writing. A legacy row with no page
    # owns a page within `bis_unbridged_match_days` of its date (BIS
    # re-dated speeches by -45..+29 d) -> skipped and listed, never stamped.
    bis_twin_days: int = 60
    bis_unbridged_match_days: int = 45
    # A held Drupal page that cannot be read back (renamed or re-dated by
    # BIS, old URL dead) owns a same-bank, same-speaker, same-title page at
    # most this many days away, as `held_match` (listed, never stamped).
    # 30 d: BIS re-dated speeches by up to 29 d; same-speaker, same-title
    # series (ECB press conferences) recur every 6 weeks.
    bis_held_fallback_days: int = 30
    bis_twin_min_match: float = 0.8
    # BIS redirects some legacy pages to ANOTHER speech (r260730s, Bailey
    # 2026 -> a 2013 page, seen 2026-12-10). A redirect is only stamped when
    # at least this share of the new page's slug words appear in the legacy
    # row's title (real 2026 redirects score 0.8-1.0, the wrong one 0.33)
    # and its slug date is within a year of the row's date; else the row is
    # a `mismatch` (listed, not stamped). This score only validates a
    # redirect target; ownership without a redirect is HeldIndex's job.
    bis_bridge_min_title_match: float = 0.5
    # After this many consecutive bridge errors (BIS throttling or down) no
    # further request is sent in the run; the rest count as errors (rc 3).
    bis_bridge_max_consecutive_errors: int = 20
    # `bis-bridge --write` persists its stamps every N rows, so a stopped
    # run loses at most N requests (it is resumable: bridged rows are skipped).
    bis_bridge_flush_every: int = 500
    # A `bis-sitemap` run whose failures (failed downloads + speech pages
    # that could not be fetched or decided) number at least `bis_min_failed`
    # AND exceed this share of the attempts (pages examined + failed
    # downloads) ends degraded (rc 3), even with new documents
    # (pipeline.mass_failure): on 2026-12-10, 168 of 249 speeches failed
    # and the run read as `ok`. The floor keeps one dead PDF on a quiet
    # night from alarming.
    bis_max_failed_fraction: float = 0.2
    bis_min_failed: int = 5
    # The same rule for every other source (TASK-72, Marc 2026-12-22): a
    # bank whose failed downloads number at least `source_min_failed` AND
    # exceed `source_max_failed_fraction` of its downloads tried (saved +
    # failed) ends the run degraded (rc 3), even with new documents
    # (pipeline.judge_failure_share). Before, one new document hid any
    # number of failures (review 12-21 I5: 1 new + 40 failed = rc 0).
    # Operator overrides: CB_SOURCE_MAX_FAILED_FRACTION / CB_SOURCE_MIN_FAILED
    # (an invalid value warns once and the default applies).
    source_max_failed_fraction: float = field(default_factory=_env_source_max_failed_fraction)
    source_min_failed: int = field(default_factory=_env_source_min_failed)
    # TASK-74.1: an HTML-only BIS speech page is kept as fetched, but its PDF
    # is printed from the text under this selector only
    # (sources/bis_speech_text.py), not the whole page (the site menu was
    # about a third of the words). Fewer than
    # `bis_speech_min_words` words under it (smallest of 163 measured in
    # R13: 199) is a content-check failure, never a silent fallback.
    # The line above that text says who spoke, in what role, where and on
    # which day: the text under `bis_speech_occasion_selector` goes under the
    # title. A page without it prints without it (counted by
    # `bis-speech-text`, never a failure).
    bis_speech_text_selector: str = "article div.text__component"
    bis_speech_occasion_selector: str = "article span.fs-4"
    bis_speech_min_words: int = 100
    render_blocked_networks: tuple[str, ...] = (
        "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        "169.254.0.0/16", "100.64.0.0/10", "0.0.0.0/8", "224.0.0.0/4",
        "240.0.0.0/4",
        "::1/128", "fc00::/7", "fe80::/10", "::/128", "ff00::/8",
        "fec0::/10", "64:ff9b::/96", "2002::/16", "::/96",
    )

    def delay_for(self, host: str) -> float:
        """Seconds between two requests to `host` (a port is ignored): the
        longer of `min_delay_seconds` and the delay of its closest domain."""
        labels = host.lower().rsplit(":", 1)[0].split(".")
        for i in range(len(labels)):
            own = self.host_min_delay_seconds.get(".".join(labels[i:]))
            if own is not None:
                return max(self.min_delay_seconds, own)
        return self.min_delay_seconds

    def __post_init__(self) -> None:
        # Normalize retry_http_4xx (a list from a caller is fine) and reject
        # anything that is not an iterable of ints, with a clear message.
        raw = self.retry_http_4xx
        try:
            codes = tuple(raw)
        except TypeError:
            raise ValueError(
                f"Config.retry_http_4xx must be an iterable of int HTTP status "
                f"codes, got {raw!r}") from None
        if any(isinstance(c, bool) or not isinstance(c, int) for c in codes):
            raise ValueError(
                f"Config.retry_http_4xx must contain only int HTTP status codes, "
                f"got {raw!r}")
        outside = [c for c in codes if not 400 <= c <= 499]
        if outside:
            raise ValueError(
                f"Config.retry_http_4xx must contain only 4xx codes (400-499), "
                f"got {outside!r} in {raw!r}")
        self.retry_http_4xx = codes
        self.host_min_delay_seconds = _host_delays(self.host_min_delay_seconds)
        check_max_pages(self.repec_max_pages, "Config.repec_max_pages")

        nets = self.render_blocked_networks
        if isinstance(nets, str):
            raise ValueError(
                f"Config.render_blocked_networks must be an iterable of CIDR "
                f"strings, not a single string: {nets!r}")
        try:
            nets = tuple(nets)
            for n in nets:
                ipaddress.ip_network(n, strict=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Config.render_blocked_networks: invalid network in "
                f"{self.render_blocked_networks!r}: {exc}") from None
        self.render_blocked_networks = nets

        if not isinstance(self.bis_drupal_floor, date):
            raise ValueError(
                f"Config.bis_drupal_floor must be a date, got {self.bis_drupal_floor!r}")
        for name in ("bis_bridge_margin_days", "bis_fresh_days", "bis_bridge_flush_every",
                     "bis_twin_days", "bis_unbridged_match_days", "bis_held_fallback_days",
                     "bis_bridge_max_consecutive_errors", "bis_min_failed",
                     "source_min_failed", "bis_speech_min_words"):
            v = getattr(self, name)
            low = 0 if name in ("bis_bridge_margin_days", "bis_twin_days",
                                "bis_unbridged_match_days", "bis_held_fallback_days") else 1
            if isinstance(v, bool) or not isinstance(v, int) or v < low:
                raise ValueError(f"Config.{name} must be an int >= {low}, got {v!r}")

        for name in ("bis_bridge_min_title_match", "bis_twin_min_match",
                     "bis_max_failed_fraction", "source_max_failed_fraction"):
            t = getattr(self, name)
            if isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 < t <= 1:
                raise ValueError(f"Config.{name} must be in (0, 1], got {t!r}")

        for name in ("bis_speech_text_selector", "bis_speech_occasion_selector"):
            sel = getattr(self, name)
            if not isinstance(sel, str) or not sel.strip():
                raise ValueError(
                    f"Config.{name} must be a non-empty CSS selector, got {sel!r}")

        m = self.min_pdf_bytes
        if isinstance(m, bool) or not isinstance(m, int) or m < 0:
            raise ValueError(f"Config.min_pdf_bytes must be an int >= 0, got {m!r}")
        if not isinstance(self.pdf_require_eof, bool):
            raise ValueError(
                f"Config.pdf_require_eof must be a bool, got {self.pdf_require_eof!r}")
        if self.pdf_url_served_html not in PDF_URL_SERVED_HTML_MODES:
            raise ValueError(
                f"Config.pdf_url_served_html must be one of "
                f"{PDF_URL_SERVED_HTML_MODES!r}, got {self.pdf_url_served_html!r}")

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    def stored_path(self, path: Path) -> str:
        """The manifest form of a file path (`local_path`, `html_path`): POSIX,
        RELATIVE TO THE DATA ROOT (`data_dir`, the directory holding
        `manifest/`), e.g. `raw/ecb/C1/2023/<doc_id>.pdf` -- the `documents`
        contract's rule, valid wherever the root is mounted (NAS `/app/data`
        or `/cbdata`, a Mac, a VPS); read back with `resolve_stored_path`.
        Raises ValueError for a path outside the data root (never stored)."""
        p = Path(path)
        try:
            rel = p.relative_to(self.data_dir)
        except ValueError:
            try:
                rel = p.resolve().relative_to(self.data_dir.resolve())
            except ValueError:
                raise ValueError(f"{path} is not under the data root "
                                 f"{self.data_dir}") from None
        return rel.as_posix()

    def resolve_stored_path(self, stored: Optional[str]) -> Optional[Path]:
        """On-disk path of a manifest `local_path` / `html_path` (the one
        resolver of the package): the contract form, relative to `data_dir`
        (`raw/...`). None for an empty value. The pre-contract forms -- the
        `data/` prefix (the data root seen from the app directory, stored
        until 2026-11-20) and an absolute path -- are a ValueError naming
        `migrate-contract`, never guessed at (manifest readers already
        refuse such a row: models.check_contract_row)."""
        if not stored:
            return None
        if stored.startswith("/") or stored.startswith("data/"):
            raise ValueError(f"stored path {stored!r} is not relative to the data root "
                             f"(documents contract): run `python -m cb_corpus "
                             f"migrate-contract --write` once on this data root")
        return self.data_dir / stored

    @property
    def manifest_path(self) -> Path:
        """Legacy single-file manifest. Kept as the source for the one-time split
        into per-bank files (see Storage); current storage is per-bank."""
        return self.data_dir / "manifest.jsonl"

    @property
    def manifest_dir(self) -> Path:
        """Directory of per-bank manifests: data/manifest/<bank_code>.jsonl."""
        return self.data_dir / "manifest"

    def manifest_file(self, bank_code: str) -> Path:
        return self.manifest_dir / f"{bank_code}.jsonl"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def orphans_dir(self) -> Path:
        """Quarantine for on-disk files that duplicate an indexed document
        (`sweep-orphans`): mirror tree of raw/, sibling of it, walked by nothing."""
        return self.data_dir / "raw_orphans"
