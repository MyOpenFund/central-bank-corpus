"""The polite HTTP client of the public package (cb_corpus/library/polite.py)."""
import hashlib
from email.utils import formatdate

import pytest
import requests

import cb_corpus
from cb_corpus.library import polite
from cb_corpus.library.polite import (FetchFailed, Gone, HostStopped, Politeness, PoliteClient,
                                      RobotsForbids)
from tests.fake_web import Reply, Web, moved

A = "https://www.a.org/1.pdf"
OK = Reply(body=b"hello")


def client(pages, **kw):
    web = Web(pages)
    return web, PoliteClient(Politeness(**kw), session=web, clock=web.time, sleep=web.sleep,
                             wall=web.time)


@pytest.fixture
def out(tmp_path):
    return tmp_path / "x.part"


def test_answer(out):
    web, c = client({A: Reply(body=b"hello", mime="Application/PDF; charset=x")})
    a = c.get(A, out)
    assert out.read_bytes() == b"hello"
    assert (a.size, a.mime, a.url, a.asked) == (5, "application/pdf", A, A)
    assert a.sha256 == hashlib.sha256(b"hello").hexdigest()


def test_user_agent_names_the_tool_and_no_person(monkeypatch):
    monkeypatch.setenv("CRAWLER_CONTACT", "someone@example.org")
    web, c = client({})
    assert web.headers["User-Agent"] == (
        f"myopenfund-central-bank-corpus/{cb_corpus.__version__} "
        "(+https://github.com/MyOpenFund/central-bank-corpus)")


# -- spacing ---------------------------------------------------------------

def gaps(web):
    t = [when for when, _ in web.calls]
    return [round(b - a, 3) for a, b in zip(t, t[1:])]


def test_one_clock_per_host_name_robots_included(out):
    pages = {u: OK for u in ("https://www.a.org/1.pdf", "http://www.a.org/2.pdf",
                             "https://www.a.org:443/3.pdf", "https://WWW.A.ORG/4.pdf")}
    web, c = client(pages)
    for u in pages:
        c.get(u, out)
    assert len(web.calls) == 5 and web.calls[0][1] == "https://www.a.org/robots.txt"
    assert gaps(web) == [2, 2, 2, 2]


def test_two_hosts_do_not_wait_for_each_other(out):
    web, c = client({A: OK, "https://b.org/1.pdf": OK})
    c.get(A, out)
    before = web.now
    c.get("https://b.org/1.pdf", out)
    assert web.now - before == 2       # only between b's robots.txt and b's document


@pytest.mark.parametrize("asked, gap", [("5", 5), ("1", 2)])
def test_the_longer_delay_wins(out, asked, gap):
    web, c = client({"https://www.a.org/robots.txt":
                     Reply(body=f"User-agent: *\nCrawl-delay: {asked}".encode()), A: OK})
    c.get(A, out)
    c.get(A, out)
    assert gaps(web) == [gap, gap]


def test_a_site_that_asks_for_a_day_is_left_alone(out):
    web, c = client({"https://www.a.org/robots.txt":
                     Reply(body=b"User-agent: *\nCrawl-delay: 86400"), A: OK})
    start = web.now
    for _ in range(3):
        with pytest.raises(HostStopped, match="86400"):
            c.get(A, out)
    assert web.now == start and len(web.calls) == 1


@pytest.mark.parametrize("bad", [dict(delay_seconds=0.5), dict(delay_seconds=float("nan")),
                                 dict(delay_seconds=True), dict(retries=-1), dict(retries=1.5),
                                 dict(max_consecutive_failures=0), dict(timeout=0)])
def test_settings_are_checked(bad):
    with pytest.raises(ValueError, match=next(iter(bad))):
        Politeness(**bad)


# -- robots.txt ------------------------------------------------------------

def robots(reply):
    return {"https://www.a.org/robots.txt": reply, A: OK}


def test_a_forbidden_link_is_never_requested(out):
    web, c = client(robots(Reply(body=b"User-agent: *\nDisallow: /*.pdf$")))
    with pytest.raises(RobotsForbids):
        c.get(A, out)
    assert web.urls() == [] and c.stopped == {}


def test_rules_for_our_name_are_read(out):
    web, c = client(robots(Reply(
        body=b"User-agent: *\nAllow: /\n\nUser-agent: myopenfund-central-bank-corpus\nDisallow: /")))
    with pytest.raises(RobotsForbids):
        c.get(A, out)


@pytest.mark.parametrize("status", [404, 403, 401])
def test_no_robots_file_means_no_rule(out, status):
    web, c = client(robots(Reply(status)))
    c.get(A, out)
    assert web.urls() == [A]


@pytest.mark.parametrize("reply", [Reply(500), Reply(429), requests.Timeout("slow")])
def test_an_unreadable_robots_file_stops_the_host(out, reply):
    web, c = client(robots(reply))
    for _ in range(2):
        with pytest.raises(HostStopped, match="robots.txt"):
            c.get(A, out)
    assert web.urls() == [] and list(c.stopped) == ["www.a.org"]
    assert len(web.calls) == 3         # one try and two retries, then never again


def test_robots_may_be_moved(out):
    web, c = client({"https://www.a.org/robots.txt": moved("https://b.org/r.txt"),
                     "https://b.org/r.txt": Reply(body=b"User-agent: *\nDisallow: /"), A: OK})
    with pytest.raises(RobotsForbids):
        c.get(A, out)


def test_robots_moved_to_a_host_that_refuses(out):
    web, c = client({"https://www.a.org/robots.txt": moved("https://b.org/r.txt"),
                     "https://b.org/r.txt": Reply(503, headers={"retry-after": "9999"}), A: OK})
    for _ in range(3):
        with pytest.raises(HostStopped, match="www.a.org"):
            c.get(A, out)
    assert len(web.calls) == 2


# -- redirects -------------------------------------------------------------

def test_a_redirect_reads_the_rules_of_its_host(out):
    web, c = client({A: moved("https://b.org/x.pdf"), "https://b.org/x.pdf": OK,
                     "https://b.org/robots.txt": Reply(body=b"User-agent: *\nDisallow: /x")})
    with pytest.raises(RobotsForbids):
        c.get(A, out)
    assert web.urls() == [A]


def test_relative_redirect(out):
    web, c = client({A: moved("/2.pdf", 302), "https://www.a.org/2.pdf": OK})
    a = c.get(A, out)
    assert (a.url, a.asked) == ("https://www.a.org/2.pdf", A)
    assert gaps(web) == [2, 2]


@pytest.mark.parametrize("header, target", [
    ("/caf\u00c3\u00a9.pdf", "/caf\u00e9.pdf"),       # raw UTF-8, as http.client reads it
    ("/caf\u00e9.pdf", "/caf\u00e9.pdf"), ("/caf%C3%A9.pdf", "/caf%C3%A9.pdf")])
def test_a_redirect_with_an_accent(out, header, target):
    web, c = client({A: moved(header), f"https://www.a.org{target}": OK})
    assert c.get(A, out).size == 5


@pytest.mark.parametrize("to", ["file:///etc/passwd", "ftp://a.org/x", "https://", ""])
def test_a_redirect_off_the_web_is_refused(out, to):
    web, c = client({A: moved(to)})
    with pytest.raises(FetchFailed):
        c.get(A, out)


def test_a_redirect_loop_ends(out):
    web, c = client({A: moved(A)}, max_redirects=3)
    with pytest.raises(FetchFailed, match="redirects"):
        c.get(A, out)
    assert len(web.urls()) == 4


# -- refusals --------------------------------------------------------------

@pytest.mark.parametrize("status", [429, 503])
def test_retry_after_is_obeyed(out, status):
    web, c = client({A: [Reply(status, headers={"retry-after": "120"}), OK]})
    c.get(A, out)
    assert gaps(web) == [2, 120]


def test_retry_after_as_a_date(out):
    web, c = client({})
    web.pages[A] = [Reply(503, headers={"retry-after": formatdate(web.now + 62, usegmt=True)}), OK]
    c.get(A, out)
    assert gaps(web) == [2, 60]


@pytest.mark.parametrize("value", [None, "soon", "-5", "0"])
def test_no_usable_retry_after_still_waits(out, value):
    web, c = client({A: [Reply(503, headers={"retry-after": value} if value else {}), OK]})
    c.get(A, out)
    assert gaps(web)[1] >= 4


def test_a_wait_too_long_stops_the_host(out):
    web, c = client({A: Reply(503, headers={"retry-after": "301"})})
    with pytest.raises(HostStopped, match="301"):
        c.get(A, out)
    assert len(web.urls()) == 1


def test_429_again_and_again_stops_the_host(out):
    web, c = client({A: Reply(429)})
    with pytest.raises(HostStopped, match="429"):
        c.get(A, out)
    assert len(web.urls()) == 3


@pytest.mark.parametrize("status", [401, 403, 451])
def test_a_refusal_is_not_retried(out, status):
    web, c = client({A: Reply(status)})
    with pytest.raises(FetchFailed, match=str(status)):
        c.get(A, out)
    assert len(web.urls()) == 1


def test_five_failures_in_a_row_stop_the_host(out):
    web, c = client({A: Reply(403)})
    for _ in range(4):
        with pytest.raises(FetchFailed):
            c.get(A, out)
    with pytest.raises(FetchFailed):
        c.get(A, out)
    with pytest.raises(HostStopped, match="403"):
        c.get(A, out)
    assert len(web.urls()) == 5
    assert "403" in c.stopped["www.a.org"]


def test_a_redirector_to_a_stopped_host_is_left_alone_too(out):
    b = "https://b.org/x"
    web, c = client({A: moved(b), b: Reply(202, mime="text/html")}, max_consecutive_failures=3)
    for _ in range(3):
        with pytest.raises(FetchFailed, match="202"):
            c.get(A, out)
    for _ in range(20):
        with pytest.raises(HostStopped):
            c.get(A, out)
    assert web.urls().count(b) == 3 and web.urls().count(A) == 6
    assert "b.org" in c.stopped["www.a.org"]


@pytest.mark.parametrize("between", [Reply(404), Reply(410)])
def test_a_dead_link_resets_the_count(out, between):
    web, c = client({A: [Reply(403)] * 4 + [between] + [Reply(403)] * 4 + [OK]})
    for i in range(9):
        with pytest.raises(Gone if i == 4 else FetchFailed):
            c.get(A, out)
    c.get(A, out)


def test_a_wall_behind_https_counts(out):
    plain = "http://www.a.org/1.pdf"
    web, c = client({plain: moved(A), A: OK})
    for _ in range(5):
        c.judge(c.get(plain, out), good=False)
    with pytest.raises(HostStopped, match="pages sent instead"):
        c.get(plain, out)


def test_wrong_content_counts_unless_the_link_was_moved(out):
    b = "https://www.a.org/2.pdf"
    web, c = client({A: OK, b: moved(A)})
    for _ in range(8):
        c.judge(c.get(b, out), good=False)
    for _ in range(4):
        c.judge(c.get(A, out), good=False)
    c.judge(c.get(A, out), good=True)
    for _ in range(5):
        c.judge(c.get(A, out), good=False)
    with pytest.raises(HostStopped):
        c.get(A, out)


# -- the network and the disk ----------------------------------------------

def test_a_cut_download_starts_again(out):
    cut = Reply(body=b"hel", breaks=requests.exceptions.ChunkedEncodingError("cut"))
    web, c = client({A: [cut, OK]})
    assert c.get(A, out).size == 5
    assert out.read_bytes() == b"hello" and cut.closed


def test_the_network_down(out):
    web, c = client({A: requests.ConnectionError("no route")})
    with pytest.raises(FetchFailed, match="no route"):
        c.get(A, out)
    assert len(web.urls()) == 3


def test_a_body_too_big_or_too_slow_is_left(out):
    web, c = client({A: Reply(body=b"x" * 200_000)}, max_bytes=100_000)
    with pytest.raises(FetchFailed, match="bytes"):
        c.get(A, out)
    assert len(web.urls()) == 1

    class Slow(Reply):
        def iter_content(self, chunk_size=1):
            while True:
                web2.now += 100
                yield b"x"
    web2, c2 = client({A: Slow()}, retries=0)
    with pytest.raises(FetchFailed, match="300"):
        c2.get(A, out)


def test_a_full_disk_is_not_a_web_failure(tmp_path):
    web, c = client({A: OK})
    with pytest.raises(OSError) as e:
        c.get(A, tmp_path / "absent" / "x.part")
    assert not isinstance(e.value, requests.RequestException)
    assert len(web.urls()) == 1
