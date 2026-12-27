"""Longer delay for the sites whose robots.txt asks for one (TASK-209)."""
from __future__ import annotations

import pytest

from cb_corpus import http
from cb_corpus.config import Config

ECB = "https://www.ecb.europa.eu/foedb/a.json"
ITALY = "https://www.bancaditalia.it/pubblicazioni/x.pdf"
OTHER = "https://www.federalreserve.gov/a.pdf"


class Clock:
    """time.monotonic and time.sleep, without waiting."""

    def __init__(self):
        self.now, self.slept = 1000.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class Session:
    def get(self, url, **kw):
        r = http.requests.Response()
        r.status_code, r._content, r.url = 200, b"ok", url
        r._content_consumed = True      # so that iter_content serves _content
        return r

    head = get


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(http.time, "monotonic", c.monotonic)
    monkeypatch.setattr(http.time, "sleep", c.sleep)
    return c


def fetcher(**kw):
    f = http.Fetcher(Config(**kw))
    f.session = Session()
    return f


@pytest.mark.parametrize("url, delay", [
    (ECB, 5.0), (ITALY, 5.0), (OTHER, 0.5),
    ("https://ecb.europa.eu/x", 5.0), ("https://data.ecb.europa.eu/x", 5.0),
    ("http://www.ecb.europa.eu:80/x", 5.0), ("https://WWW.ECB.europa.eu/x", 5.0),
    ("https://notecb.europa.eu/x", 0.5), ("https://www.ecb.europa.eu.example.org/x", 0.5),
    ("https://www.bis.org/x", 0.5), ("https://ideas.repec.org/x", 0.5)])
@pytest.mark.parametrize("ask", ["get", "get_bytes", "get_text", "head", "throttle"])
def test_time_between_two_requests(clock, url, delay, ask):
    f = fetcher()
    getattr(f, ask)(url)
    assert clock.slept == []
    getattr(f, ask)(url)
    assert clock.slept == [pytest.approx(delay)]


def test_a_slow_site_does_not_slow_the_others(clock):
    f = fetcher()
    for url in (ECB, ITALY, OTHER):
        f.get(url)
    assert clock.slept == []


def test_only_the_time_left_is_waited(clock):
    f = fetcher()
    f.get(ECB)
    clock.now += 3
    f.get(ECB)
    assert clock.slept == [pytest.approx(2.0)]


def test_the_longer_of_the_two_delays_applies():
    cfg = Config(min_delay_seconds=8.0)
    assert (cfg.delay_for("www.ecb.europa.eu"), cfg.delay_for("x.test")) == (8.0, 8.0)


def test_the_most_precise_domain_wins_and_the_setting_can_be_emptied():
    cfg = Config(host_min_delay_seconds={"europa.eu": 1, ".ECB.europa.eu": 7})
    assert cfg.delay_for("www.ecb.europa.eu") == 7
    assert cfg.delay_for("www.eba.europa.eu") == 1
    assert Config(host_min_delay_seconds={}).delay_for("www.ecb.europa.eu") == 0.5


def test_two_configs_do_not_share_the_setting():
    Config().host_min_delay_seconds["x.test"] = 9.0
    assert Config().delay_for("x.test") == 0.5


@pytest.mark.parametrize("bad", [
    {"ecb.europa.eu": -1}, {"ecb.europa.eu": "5"}, {"ecb.europa.eu": True},
    {"ecb.europa.eu": float("nan")}, {"ecb.europa.eu": float("inf")},
    {"": 5}, {".": 5}, {3: 5}, {"https://ecb.europa.eu/": 5}, [("ecb.europa.eu", 5)], None])
def test_a_wrong_setting_is_refused(bad):
    with pytest.raises(ValueError, match="host_min_delay_seconds"):
        Config(host_min_delay_seconds=bad)
