"""Build hook: make the list of documents the package ships.

From a git checkout, the list is made from data/manifest at the commit that last
changed it. From a source distribution, which has no data/, the list is already
there and is kept.
"""
from __future__ import annotations

import subprocess
import sys
from datetime import datetime
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


def _git(root: Path, *args: str) -> str:
    try:
        return subprocess.run(["git", "-C", str(root), *args], check=True, text=True,
                              capture_output=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = (getattr(exc, "stderr", "") or str(exc)).strip()
        raise RuntimeError(f"the list of documents needs git to say its revision: {detail}") from exc


def make_list(root: Path) -> None:
    sys.path.insert(0, str(root))
    try:
        from cb_corpus.library.listfile import FILE_NAME, write_list
    finally:
        sys.path.remove(str(root))
    out = root / "cb_corpus" / "library" / FILE_NAME
    manifests = root / "data" / "manifest"
    if not manifests.is_dir():
        if out.exists():
            return
        raise RuntimeError(f"no data/manifest to make the list of documents from, and no {out}")
    if _git(root, "rev-parse", "--is-shallow-repository") != "false":
        # There, `git log -- data/manifest` names the last commit, not the right one.
        raise RuntimeError("this clone is shallow, so the revision of the list would be wrong: "
                           "run `git fetch --unshallow`")
    if _git(root, "status", "--porcelain", "--", "data/manifest"):
        raise RuntimeError("data/manifest has changes that are not committed: "
                           "the list would not match its revision")
    revision, when = _git(root, "log", "-1", "--format=%H %cI", "--", "data/manifest").split()
    files = {p.name: p.read_bytes() for p in manifests.glob("*.jsonl")}
    count = write_list(files, revision, datetime.fromisoformat(when), out)
    print(f"list of documents: {count} documents, revision {revision[:7]}, {when}")


class ListHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict) -> None:
        make_list(Path(self.root))
