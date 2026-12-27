"""`update` of the public package (cb_corpus/library/refresh.py)."""
import hashlib
import json

import pytest
import requests

from cb_corpus.library import listfile, refresh
from tests.test_library_list import WHEN, row, write

SHA = "d" * 40
API = "https://api.github.com/repos/MyOpenFund/central-bank-corpus"
RAW = "https://raw.githubusercontent.com/MyOpenFund/central-bank-corpus"
DATA = {"ecb.jsonl": (json.dumps(row(title="é")) + "\n").encode(),
        "us.jsonl": (json.dumps(row(source_code="us", doc_id="1" * 16)) + "\n").encode()}


def blob(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class GitHub:
    def __init__(self, **change):
        self.headers, self.urls = {}, []
        self.change = change

    def get(self, url, params=None, timeout=None):
        assert timeout
        self.urls.append(url)
        r = requests.Response()
        r.status_code, r.url = 200, url
        if url == f"{API}/commits":
            assert params == {"sha": "master", "path": "data/manifest", "per_page": 1}
            body = [{"sha": SHA, "commit": {"committer": {"date": "2026-12-28T00:50:06Z"}}}]
        elif url == f"{API}/contents/data/manifest":
            assert params == {"ref": SHA}
            body = [{"name": n, "type": "file", "sha": blob(d)} for n, d in DATA.items()]
        else:
            body = DATA[url.removeprefix(f"{RAW}/{SHA}/data/manifest/")]
        for part, new in self.change.items():
            if part in url:
                if isinstance(new, Exception):
                    raise new
                if isinstance(new, int):
                    r.status_code = new
                else:
                    body = new
        r._content = body if isinstance(body, bytes) else json.dumps(body).encode()
        return r


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(listfile, "SHIPPED", tmp_path / "shipped.gz")
    write(tmp_path, [row()], "shipped.gz")
    return tmp_path / "home"


def test_update(home):
    gh = GitHub()
    new = refresh.update(home, session=gh)
    assert (new.origin, new.revision, len(new.documents)) == ("refreshed", SHA, 2)
    assert new.documents[0].title == "é"
    assert listfile.load_list(home) == new
    assert len([u for u in gh.urls if u.startswith(API)]) == 2 and len(gh.urls) == 4
    assert "someone" not in gh.headers["User-Agent"] and "myopenfund" in gh.headers["User-Agent"]


def test_nothing_new_downloads_nothing(home):
    refresh.update(home, session=GitHub())
    gh = GitHub()
    assert refresh.update(home, session=gh).revision == SHA
    assert gh.urls == [f"{API}/commits"]


def test_a_damaged_list_is_made_again(home):
    refresh.update(home, session=GitHub())
    (home / listfile.FILE_NAME).write_bytes(b"no")
    assert refresh.update(home, session=GitHub()).revision == SHA


def test_the_home_from_the_environment(home, monkeypatch):
    monkeypatch.setenv("CB_CORPUS_HOME", str(home))
    refresh.update(session=GitHub())
    assert (home / listfile.FILE_NAME).exists()


@pytest.mark.parametrize("change, says", [
    ({"us.jsonl": b"other bytes"}, "us.jsonl"),
    ({"us.jsonl": 404}, "404"),
    ({"/commits": 403}, "403.*hour"),
    ({"/commits": []}, "commit"),
    ({"/commits": {"message": "x"}}, "commit"),
    ({"/commits": b"<html>"}, "commit"),
    ({"/commits": [{"sha": "../x", "commit": {"committer": {"date": "2026-12-28T00:50:06Z"}}}]}, "commit"),
    ({"/contents": []}, "no manifest"),
    ({"/contents": [{"name": "README.md", "type": "file", "sha": "x"}]}, "no manifest"),
    ({"/contents": [{"name": "../ecb.jsonl", "type": "file", "sha": "x"}]}, "no manifest"),
    ({"/contents": {"message": "x"}}, "listing"),
    ({"us.jsonl": requests.ConnectionError("down")}, "down")])
def test_a_failed_update_changes_nothing(home, change, says):
    write(home.parent, [row()], "before.gz")
    home.mkdir()
    before = home / listfile.FILE_NAME
    before.write_bytes((home.parent / "before.gz").read_bytes())
    old = before.read_bytes()
    with pytest.raises(listfile.ListError, match=says):
        refresh.update(home, session=GitHub(**change))
    assert before.read_bytes() == old and list(home.iterdir()) == [before]


def test_a_row_this_version_cannot_read_changes_nothing(home, monkeypatch):
    monkeypatch.setitem(DATA, "us.jsonl", b'{"corpus": "central-bank"}\n')
    with pytest.raises(listfile.ListError, match="us.jsonl, line 1"):
        refresh.update(home, session=GitHub())
    assert listfile.load_list(home).revision_date == WHEN
