"""Identity of the nightly data commits pushed by `deploy/autocommit.sh`.

The repo is public: the nightly commits must carry a neutral bot identity,
never a person's address, and the operator can override it through the
environment without editing the script.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "autocommit.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("bash") is None,
    reason="needs git and bash",
)


def _git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _run(tmp_path: Path, extra_env: dict[str, str]) -> Path:
    origin = tmp_path / "origin.git"
    _git("init", "-q", "--bare", "-b", "master", str(origin))
    seed = tmp_path / "seed"
    _git("clone", "-q", str(origin), str(seed))
    (seed / "data" / "manifest").mkdir(parents=True)
    (seed / "data" / "manifest" / "us.jsonl").write_text('{"doc_id":"a"}\n')
    _git("add", "-A", cwd=seed)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", cwd=seed)
    _git("push", "-q", "origin", "master", cwd=seed)

    volume = tmp_path / "volume"
    (volume / "manifest").mkdir(parents=True)
    (volume / "manifest" / "us.jsonl").write_text('{"doc_id":"b"}\n')

    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GIT_", "STATE_GIT_"))
    }
    env.update(
        CB_DATA_DIR=str(volume),
        STATE_REPO_URL=str(origin),
        GIT_SSH_KEY="/dev/null",
        # the script validates manifests with `python`
        PATH=f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}",
        HOME=str(tmp_path),
        GIT_CONFIG_NOSYSTEM="1",
    )
    env.update(extra_env)
    subprocess.run(["bash", str(SCRIPT), "sync"], env=env, check=True,
                   capture_output=True, text=True)

    check = tmp_path / "check"
    _git("clone", "-q", str(origin), str(check))
    return check


def test_default_identity_is_a_neutral_bot(tmp_path):
    check = _run(tmp_path, {})
    ident = _git("log", "-1", "--pretty=%an|%ae|%cn|%ce", cwd=check)
    assert ident == (
        "cb-corpus-nas|cb-corpus-nas@noreply.invalid|"
        "cb-corpus-nas|cb-corpus-nas@noreply.invalid"
    )


def test_identity_can_be_overridden_from_the_environment(tmp_path):
    check = _run(
        tmp_path,
        {"STATE_GIT_NAME": "state-bot", "STATE_GIT_EMAIL": "bot@example.invalid"},
    )
    ident = _git("log", "-1", "--pretty=%an|%ae|%cn|%ce", cwd=check)
    assert ident == "state-bot|bot@example.invalid|state-bot|bot@example.invalid"


# Addresses the deploy files may name: the bot default and the test override.
_ALLOWED_ADDRESSES = {"cb-corpus-nas@noreply.invalid"}


def test_deploy_files_hold_no_personal_address():
    """No email address in deploy/ other than the bot's (the scripts and the
    compose examples ship in the public repo and in the image)."""
    found = {}
    for path in SCRIPT.parent.rglob("*"):
        if path.is_file():
            for addr in re.findall(r"\w[\w.+-]*@[\w-]+\.[\w.-]+", path.read_text(errors="ignore")):
                if addr not in _ALLOWED_ADDRESSES and addr != "git@github.com":  # ssh remote URL
                    found.setdefault(addr, []).append(path.name)
    assert found == {}


def test_ssh_is_bounded_by_connect_and_keepalive_timeouts(tmp_path):
    """TASK-185 (review 12-23, I1): `git clone/pull/push` over ssh had no
    timeout, so a dead link could hold the job lock for days. The ssh command
    git runs carries a connect timeout and keepalives."""
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "ssh").write_text('#!/bin/bash\necho "$@" >> "$SSH_LOG"\nexit 1\n')
    (fake / "ssh").chmod(0o755)
    log = tmp_path / "ssh.log"
    (tmp_path / "volume" / "manifest").mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        CB_DATA_DIR=str(tmp_path / "volume"),
        STATE_REPO_URL="ssh://git@example.invalid/state.git",
        GIT_SSH_KEY="/dev/null",
        PATH=f"{fake}{os.pathsep}{env.get('PATH', '')}",
        HOME=str(tmp_path),
        GIT_CONFIG_NOSYSTEM="1",
        SSH_LOG=str(log),
    )
    r = subprocess.run(["bash", str(SCRIPT), "sync"], env=env,
                       capture_output=True, text=True)
    assert r.returncode != 0
    args = log.read_text()
    assert "ConnectTimeout=" in args
    assert "ServerAliveInterval=" in args
    assert "ServerAliveCountMax=" in args


def test_supercronic_starts_every_tick_so_a_wedged_sync_is_seen():
    """TASK-185 (review 12-23, I1): without -overlapping, supercronic drops
    the ticks of a crontab line whose previous run still goes, so a wedged
    weekday sync never logged SKIPPED and the alert came 8 to 13 days late.
    With it, each tick runs run-job.sh, whose `flock -n` logs the skip."""
    entry = (SCRIPT.parent / "entrypoint.sh").read_text()
    cmd = [ln for ln in entry.splitlines() if ln.startswith("exec supercronic")]
    assert len(cmd) == 1 and " -overlapping" in cmd[0]
