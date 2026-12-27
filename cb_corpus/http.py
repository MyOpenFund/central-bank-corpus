"""HTTP fetcher: retries, identifying UA, minimal per-host throttle.

This layer is intentionally NOT polite: robots.txt is ignored, the per-host
delay is set low (0.5s default) just to avoid getting hard-banned. The only
purpose is to scrape reliably. Exception: the sites of
`Config.host_min_delay_seconds` get the 5 s their robots.txt asks for.
"""
from __future__ import annotations

import codecs
import re
import sys
import time
from typing import Optional
from urllib.parse import urlparse

import requests

from .config import Config


def host_of(url: str) -> str:
    return urlparse(url).netloc.lower()


def host_matches(url: str, domain: str) -> bool:
    """True if url's host is `domain` or a subdomain of it."""
    h = host_of(url)
    d = domain.lower().lstrip(".")
    return h == d or h.endswith("." + d)


_BOMS = ((b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"))
_XML_ENC_RE = re.compile(rb'^\s*<\?xml[^>]*\bencoding\s*=\s*["\']([A-Za-z0-9._-]+)["\']')
_META_TAG_RE = re.compile(rb'<meta\b[^>]*>', re.I)
_ATTR_RE = re.compile(rb'([A-Za-z][A-Za-z0-9_-]*)\s*=\s*("[^"]*"|\'[^\']*\'|[^\s>]+)')
_CHARSET_IN_CONTENT_RE = re.compile(rb'charset\s*=\s*["\']?([A-Za-z0-9._-]+)', re.I)
_HIGH_BYTES = bytes(range(128, 256))
#: Declared names decoded the way browsers do (WHATWG Encoding): a page that
#: says Latin-1 is read as cp1252, Shift_JIS as cp932, GB2312 as GB18030...
_ALIASES = {
    "iso-8859-1": "cp1252", "latin-1": "cp1252", "latin1": "cp1252", "us-ascii": "cp1252",
    "ascii": "cp1252", "shift_jis": "cp932", "shift-jis": "cp932", "sjis": "cp932",
    "x-sjis": "cp932", "ms_kanji": "cp932", "gb2312": "gb18030", "gbk": "gb18030",
    "x-gbk": "gb18030", "euc-kr": "cp949", "x-euc-jp": "euc_jp", "windows-874": "cp874",
    "iso-8859-8-i": "iso8859_8", "iso-8859-9": "cp1254", "tis-620": "cp874",
}
#: Text codecs Python knows that no web page is written in.
_NOT_PAGE_CODECS = frozenset({
    "utf-7", "unicode-escape", "raw-unicode-escape", "idna", "punycode", "undefined",
})


def _codec(name: bytes) -> Optional[str]:
    """Python codec for a declared encoding name, browser-style; None when
    unknown, or for UTF-16/32 (a declaration without a BOM is not trusted:
    the bytes in hand were not decodable as one already)."""
    try:
        label = name.decode("ascii").strip().lower()
    except UnicodeDecodeError:
        return None
    label = _ALIASES.get(label, label)
    try:
        info = codecs.lookup(label)
    except (LookupError, ValueError):  # ValueError: a NUL in the name
        return None
    codec = info.name
    if codec == "utf-8-sig":
        return "utf-8"
    # Only real text encodings: `hex`, `base64`, `zlib`... are bytes-to-bytes
    # and raise on decode; `utf-7` and the escape codecs rewrite the text
    # (`+ADw-` becomes `<`); `idna`/`punycode` are for host names.
    if (not getattr(info, "_is_text_encoding", True) or codec in _NOT_PAGE_CODECS
            or codec.startswith(("utf-16", "utf-32"))):
        return None
    return codec


def _declared(body: bytes) -> Optional[str]:
    """The encoding a page declares in its first 4 KiB: an XML declaration,
    a `<meta charset>` attribute, or a `<meta http-equiv="Content-Type"
    content="...; charset=...">` (only those: a `charset=` inside any other
    attribute, e.g. a description, is not a declaration)."""
    head = body[:4096]
    m = _XML_ENC_RE.match(head)
    if m:
        return _codec(m.group(1))
    for tag in _META_TAG_RE.findall(head):
        attrs = {k.lower(): v.strip(b"\"'") for k, v in _ATTR_RE.findall(tag)}
        if b"charset" in attrs:
            return _codec(attrs[b"charset"])
        if attrs.get(b"http-equiv", b"").lower() == b"content-type":
            c = _CHARSET_IN_CONTENT_RE.search(attrs.get(b"content", b""))
            if c:
                return _codec(c.group(1))
    return None


def decode_text(body: bytes) -> str:
    """Decode a fetched page (TASK-86; it used to be UTF-8 with replacement
    whatever the page was, so a Latin-1 page read "Z\ufffdrich"). Never raises.

    In order: a BOM; strict UTF-8 (valid UTF-8 wins over a stale meta tag);
    UTF-8 with U+FFFD for the stray bytes when the page looks like UTF-8:
    the stray bytes are at most a quarter of its non-ASCII bytes (whatever it
    declares), or it declares UTF-8 or nothing and holds at least as many
    valid multi-byte sequences as stray bytes (and at least one); the page's own declaration (XML
    `encoding=`, `<meta charset>`, http-equiv Content-Type), read the browser
    way (Latin-1 as cp1252, Shift_JIS as cp932, ...; a name that is not a text
    encoding is ignored); then cp1252."""
    for bom, codec in _BOMS:
        if body.startswith(bom):
            return body[len(bom):].decode(codec, errors="replace")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        pass
    as_utf8 = body.decode("utf-8", errors="replace")
    high = len(body) - len(body.translate(None, _HIGH_BYTES))
    if as_utf8.count("\ufffd") * 4 <= high:
        return as_utf8
    # surrogateescape: one U+DC80..U+DCFF per stray byte, every other
    # non-ASCII character is a valid multi-byte sequence.
    escaped = body.decode("utf-8", errors="surrogateescape")
    stray = sum(1 for ch in escaped if "\udc80" <= ch <= "\udcff")
    valid = sum(1 for ch in escaped if ord(ch) > 127) - stray
    declared = _declared(body)
    if valid and valid >= stray and declared in (None, "utf-8"):
        return as_utf8
    if declared and declared != "utf-8":
        try:
            return body.decode(declared, errors="replace")
        except Exception:  # noqa: BLE001 - any codec failure falls to cp1252
            pass
    return body.decode("cp1252", errors="replace")


def http_status(exc: BaseException | None) -> int | None:
    """HTTP status carried by `exc` or its __cause__/__context__ chain, else None."""
    # Walk BOTH links: `raise X from Y` inside `except HTTPError` puts Y on
    # __cause__ and the HTTPError on __context__. Breadth-first, cycle-safe.
    seen: set[int] = set()
    queue: list[BaseException] = [exc] if exc is not None else []
    while queue:
        cur = queue.pop(0)
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        code = getattr(getattr(cur, "response", None), "status_code", None)
        if isinstance(code, int):
            return code
        queue.extend(e for e in (cur.__cause__, cur.__context__) if e is not None)
    return None


def _close_response(exc: BaseException) -> None:
    """Release the connection held by an error response (best effort)."""
    resp = getattr(exc, "response", None)
    if resp is None:
        return
    try:
        resp.close()
    except Exception:  # noqa: BLE001 - closing is best effort
        pass


class Fetcher:
    def __init__(self, config: Optional[Config] = None):
        self.cfg = config or Config()
        self.session = requests.Session()
        self.session.headers["User-Agent"] = self.cfg.user_agent
        self._last_hit: dict[str, float] = {}

    def _fails_fast(self, code: object) -> bool:
        """A 4xx outside `cfg.retry_http_4xx` will not heal on retry (issue #30)."""
        return (isinstance(code, int) and 400 <= code < 500
                and code not in self.cfg.retry_http_4xx)

    def _throttle(self, host: str) -> None:
        last = self._last_hit.get(host)
        if last is not None:
            wait = self.cfg.delay_for(host) - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
        self._last_hit[host] = time.monotonic()

    def throttle(self, url: str) -> None:
        """Public per-host throttle for work done OUTSIDE this fetcher.

        Headless-Chrome PDF rendering fetches the live URL itself, bypassing
        the throttle on `get()`. Calling this before a render keeps the host's
        rate budget shared between our requests and Chrome's, so a single
        HTML doc (raw fetch + render) doesn't double-hammer the server.
        """
        self._throttle(host_of(url))

    def get(self, url: str, *, allow_redirects: bool = True) -> requests.Response:
        host = host_of(url)
        last_exc: Exception | None = None
        for attempt in range(self.cfg.max_retries):
            self._throttle(host)
            try:
                r = self.session.get(url, timeout=self.cfg.timeout,
                                     allow_redirects=allow_redirects)
                r.raise_for_status()
                return r
            except requests.exceptions.HTTPError as exc:
                # Make rate-limits and blocks visible immediately, even on
                # the first attempt — these are the "are we banned?" signals.
                code = getattr(exc.response, "status_code", "?")
                if code in (429, 403, 503):
                    print(f"!! HTTP {code} on {host} (attempt {attempt + 1}): {url}",
                          file=sys.stderr, flush=True)
                _close_response(exc)
                if self._fails_fast(code):
                    raise RuntimeError(
                        f"GET failed (HTTP {code}, not retried): {url}") from exc
                last_exc = exc
                time.sleep(2 ** attempt)
            except Exception as exc:  # noqa: BLE001 - retried below
                last_exc = exc
                time.sleep(2 ** attempt)
        raise RuntimeError(f"GET failed after retries: {url}") from last_exc

    def get_text(self, url: str) -> str:
        # Route through get_bytes so the TOTAL download deadline applies here too
        # — a slow-trickle listing/detail page must fail fast, not hang forever.
        body, _ = self.get_bytes(url)
        return decode_text(body)

    def get_bytes(self, url: str) -> tuple[bytes, str]:
        """Return (body, mime_type), streaming with a TOTAL download deadline.

        `timeout` only bounds inactivity between bytes, so a slow-trickle host can
        stall a download for minutes/forever without ever tripping it (observed on
        some bank PDF hosts). We stream and abort once `download_timeout` total has
        elapsed, then retry/backoff like `get()`. mime is the bare content-type.
        """
        host = host_of(url)
        last_exc: Exception | None = None
        for attempt in range(self.cfg.max_retries):
            self._throttle(host)
            try:
                r = self.session.get(url, timeout=self.cfg.timeout, stream=True)
                r.raise_for_status()
                deadline = time.monotonic() + self.cfg.download_timeout
                chunks: list[bytes] = []
                for chunk in r.iter_content(chunk_size=65536):
                    chunks.append(chunk)
                    if time.monotonic() > deadline:
                        raise TimeoutError(
                            f"download exceeded {self.cfg.download_timeout}s: {url}")
                mime = (r.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                return b"".join(chunks), mime
            except requests.exceptions.HTTPError as exc:
                code = getattr(exc.response, "status_code", "?")
                if code in (429, 403, 503):
                    print(f"!! HTTP {code} on {host} (attempt {attempt + 1}): {url}",
                          file=sys.stderr, flush=True)
                _close_response(exc)
                if self._fails_fast(code):
                    raise RuntimeError(
                        f"GET bytes failed (HTTP {code}, not retried): {url}") from exc
                last_exc = exc
                time.sleep(2 ** attempt)
            except Exception as exc:  # noqa: BLE001 - retried below
                last_exc = exc
                time.sleep(2 ** attempt)
        raise RuntimeError(f"GET bytes failed after retries: {url}") from last_exc

    def head(self, url: str, *, allow_redirects: bool = True) -> requests.Response:
        """One throttled HEAD (no retry). `allow_redirects=False` returns
        the redirect itself (status + Location), e.g. to learn where BIS
        moved a legacy speech page (bis_bridge.resolve_legacy)."""
        host = host_of(url)
        self._throttle(host)
        return self.session.head(url, timeout=self.cfg.timeout,
                                 allow_redirects=allow_redirects)

    def exists(self, url: str) -> bool:
        try:
            r = self.head(url)
            return r.status_code < 400
        except Exception:
            return False
