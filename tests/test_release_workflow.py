"""The release and package workflows: what must hold before anything is published."""
import re
from pathlib import Path

import pytest
import yaml

import cb_corpus

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text("utf-8"))


JOBS = load("release.yml")["jobs"]


def names(job):
    return [s.get("name") or s.get("uses", "") for s in JOBS[job]["steps"]]


def test_nothing_is_built_before_the_approval_and_token_checks():
    steps = names("build")
    build = steps.index("Build")
    assert steps.index("Check the approval gate") < build
    assert steps.index("Check the release token") < build
    gate = JOBS["build"]["steps"][steps.index("Check the approval gate")]
    assert "required_reviewers" in gate["run"] and "exit 1" in gate["run"] and "if" not in gate


def test_publishing_needs_the_build_and_the_environment():
    publish = JOBS["publish"]
    assert publish["needs"] == "build" and "'pypi'" in publish["environment"]
    assert publish["permissions"] == {"id-token": "write"}
    assert JOBS["github-release"]["needs"] == ["build", "publish"]
    assert JOBS["build"]["needs"] == "trigger"


def test_only_a_person_starts_a_release():
    # YAML reads the key `on` as true.
    assert set(load("release.yml")[True]) == {"push", "workflow_dispatch"}
    assert load("release.yml")[True]["push"] == {"tags": ["v*"]}


def test_the_tag_is_never_pushed_with_the_job_token():
    text = str(JOBS["github-release"])
    assert "secrets.RELEASE_TOKEN" in text
    assert "github.token" not in text and "GITHUB_TOKEN" not in text


def test_this_repository_not_the_one_it_was_copied_from():
    text = (WORKFLOWS / "release.yml").read_text("utf-8")
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert not re.search(r"\bmain\b|company|market", code)
    assert code.count("master") >= 4 and "myopenfund-central-bank-corpus" in code


@pytest.mark.parametrize("name, job", [("release.yml", "build"), ("package.yml", "build")])
def test_the_whole_history_is_fetched(name, job):
    # The list of documents names the last commit of data/manifest.
    [checkout] = [s for s in load(name)["jobs"][job]["steps"]
                  if s.get("uses", "").startswith("actions/checkout@")]
    assert checkout["with"]["fetch-depth"] == 0


@pytest.mark.parametrize("name", ["release.yml", "package.yml"])
def test_actions_are_pinned_by_commit(name):
    uses = [s["uses"] for j in load(name)["jobs"].values() for s in j["steps"] if "uses" in s]
    assert uses and all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u) for u in uses)


def test_the_changelog_has_the_version():
    headings = re.findall(r"^## (\S+)", (ROOT / "CHANGELOG.md").read_text("utf-8"), re.M)
    assert headings[0] in ("Unreleased", cb_corpus.__version__)
    assert cb_corpus.__version__ in headings
