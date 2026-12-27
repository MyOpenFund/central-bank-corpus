"""A fake web for the public package's tests: no socket, a clock that only sleeps move."""
import requests


class Reply:
    def __init__(self, status=200, body=b"", mime="application/pdf", headers=None, breaks=None):
        self.status_code = status
        self.body, self.breaks = body, breaks
        self.headers = requests.structures.CaseInsensitiveDict(
            {"content-type": mime, **(headers or {})})
        self.closed = False

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self.body), chunk_size):
            yield self.body[i:i + chunk_size]
        if self.breaks:
            raise self.breaks

    def close(self):
        self.closed = True


def moved(to, status=301):
    return Reply(status, b"", "text/html", {"location": to})


class Web:
    """`pages`: url -> Reply, exception, or a list used one by one (the last one stays).
    A robots.txt not given is a 404; any other unknown link fails the test."""

    def __init__(self, pages=None):
        self.pages = dict(pages or {})
        self.now = 1000.0
        self.calls = []          # (time, url)
        self.headers = {}

    # the clock
    def time(self):
        return self.now

    def sleep(self, seconds):
        assert seconds >= 0
        self.now += seconds

    # the session
    def get(self, url, *, headers=None, stream=None, allow_redirects=None, timeout=None):
        assert stream and allow_redirects is False and timeout
        self.calls.append((self.now, url))
        if url not in self.pages:
            if url.endswith("/robots.txt"):
                return Reply(404)
            raise AssertionError(f"unexpected request: {url}")
        page = self.pages[url]
        if isinstance(page, list):
            page = page.pop(0) if len(page) > 1 else page[0]
        if isinstance(page, BaseException):
            raise page
        return page

    def urls(self, robots=False):
        return [u for _, u in self.calls if robots or not u.endswith("/robots.txt")]
