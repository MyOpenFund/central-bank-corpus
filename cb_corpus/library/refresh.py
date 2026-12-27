"""A newer list of documents, from the public repository."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests

from .listfile import (FILE_NAME, DocumentList, ListError, data_home, read_list, write_list)
from .polite import user_agent

_REPO = "MyOpenFund/central-bank-corpus"
_BRANCH = "master"
_FOLDER = "data/manifest"
_API = f"https://api.github.com/repos/{_REPO}"
_RAW = f"https://raw.githubusercontent.com/{_REPO}"
_TIMEOUT = 60
_NAME = re.compile(r"[a-z0-9_]+\.jsonl")
_SHA1 = re.compile(r"[0-9a-f]{40}")


def _get(session, url: str, **params) -> requests.Response:
    try:
        reply = session.get(url, params=params or None, timeout=_TIMEOUT)
        reply.raise_for_status()
        return reply
    except requests.HTTPError as exc:
        hint = (" (GitHub allows 60 requests an hour without an account: try again later)"
                if exc.response.status_code in (403, 429) else "")
        raise ListError(f"update failed, HTTP {exc.response.status_code}: {url}{hint}") from exc
    except requests.RequestException as exc:
        raise ListError(f"update failed: {exc}") from exc


def update(home: Optional[Path] = None, session=None) -> DocumentList:
    """Fetch the current list into the user's data directory.

    Every file is checked against the hash git gives it. Anything wrong is a
    ListError and the list used before stays as it was."""
    home = home or data_home()
    out = home / FILE_NAME
    session = session if session is not None else requests.Session()
    session.headers["User-Agent"] = user_agent()

    # The last commit that changed the manifests: what the build hook records too.
    reply = _get(session, f"{_API}/commits", sha=_BRANCH, path=_FOLDER, per_page=1)
    try:
        commit = reply.json()[0]
        revision = commit["sha"]
        when = datetime.fromisoformat(commit["commit"]["committer"]["date"])
        if not _SHA1.fullmatch(revision) or when.tzinfo is None:
            raise ValueError
    except (ValueError, LookupError, TypeError) as exc:
        raise ListError("update failed: GitHub's answer names no commit") from exc
    if out.exists():
        try:
            held = read_list(out, "refreshed")
            if held.revision == revision:
                return held
        except ListError:
            pass     # made again below

    reply = _get(session, f"{_API}/contents/{_FOLDER}", ref=revision)
    try:
        wanted = {e["name"]: e["sha"] for e in reply.json()
                  if e["type"] == "file" and _NAME.fullmatch(e["name"])}
    except (ValueError, LookupError, TypeError) as exc:
        raise ListError("update failed: GitHub's listing cannot be read") from exc
    if not wanted:
        raise ListError(f"update failed: no manifest in {_FOLDER} at {revision[:7]}")

    files = {}
    for name, sha in wanted.items():
        data = _get(session, f"{_RAW}/{revision}/{_FOLDER}/{name}").content
        if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() != sha:
            raise ListError(f"update failed: {name} is not the file git knows at {revision[:7]}")
        files[name] = data
    try:
        write_list(files, revision, when, out)
    except OSError as exc:
        raise ListError(f"update failed: {exc}") from exc
    return read_list(out, "refreshed")
