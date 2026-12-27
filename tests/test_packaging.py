"""The distribution `myopenfund-central-bank-corpus` (pyproject.toml, hatch_build.py)."""
import importlib.util
import re
import subprocess
import sys
import tomllib
import types
from pathlib import Path

import pytest

import cb_corpus
from cb_corpus.library import listfile

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())
MANIFEST_ROW = ('{"corpus": "central-bank", "source_code": "ecb", "doc_type": "A1", "title": "T", '
                '"document_url": "https://www.ecb.europa.eu/a.pdf", "date": "2024-01-02", '
                '"doc_id": "0123456789abcdef"}\n')


def lines(name):
    out = [ln.split("#")[0].strip() for ln in (ROOT / name).read_text().splitlines()]
    return {ln for ln in out if ln}


def test_requirements_txt_is_the_base_and_the_harvester():
    base = set(PROJECT["project"]["dependencies"])
    only_library = {d for d in base if d.startswith(("protego", "platformdirs"))}
    assert len(only_library) == 2
    harvest = set(PROJECT["project"]["optional-dependencies"]["harvest"])
    assert lines("requirements.txt") == (base - only_library) | harvest
    assert only_library <= lines("requirements-dev.txt")


def test_no_direct_reference():
    # PyPI refuses a distribution that depends on a URL.
    for deps in (PROJECT["project"]["dependencies"],
                 *PROJECT["project"]["optional-dependencies"].values()):
        assert not [d for d in deps if "@" in d]


def test_version_is_read_from_the_package():
    assert PROJECT["tool"]["hatch"]["version"]["path"] == "cb_corpus/__init__.py"
    assert re.fullmatch(r"\d+\.\d+\.\d+", cb_corpus.__version__)


def modules_after(code):
    out = subprocess.run([sys.executable, "-c", f"{code}\nimport sys; print(*sys.modules)"],
                         cwd=ROOT, check=True, capture_output=True, text=True).stdout
    return set(out.split())


def test_the_nightly_job_never_loads_the_library():
    loaded = modules_after("import cb_corpus.cli")
    assert "cb_corpus.pipeline" in loaded
    assert not {m for m in loaded if m.startswith("cb_corpus.library")}
    assert not loaded & {"protego", "platformdirs"}


def test_the_list_code_needs_the_standard_library_only():
    loaded = modules_after("import cb_corpus.library.listfile")
    assert not loaded & {"requests", "protego", "platformdirs", "bs4", "lxml", "pandas"}


def test_the_image_does_not_change():
    text = (ROOT / "deploy" / "Dockerfile").read_text()
    assert [ln for ln in text.splitlines() if ln.startswith("COPY")] == [
        "COPY requirements.txt /app/requirements.txt", "COPY cb_corpus /app/cb_corpus",
        "COPY deploy /app/deploy"]


# -- the build hook --------------------------------------------------------

@pytest.fixture
def hook(monkeypatch):
    # hatchling is a build tool, not a test dependency: only its base class is needed here.
    names = "hatchling.builders.hooks.plugin.interface".split(".")
    for i in range(1, len(names) + 1):
        monkeypatch.setitem(sys.modules, ".".join(names[:i]), types.ModuleType(names[i - 1]))
    sys.modules[".".join(names)].BuildHookInterface = object
    spec = importlib.util.spec_from_file_location("hatch_build", ROOT / "hatch_build.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), "-c", "commit.gpgsign=false",
                           "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "repo"
    (root / "data" / "manifest").mkdir(parents=True)
    (root / "data" / "manifest" / "ecb.jsonl").write_text(MANIFEST_ROW)
    git(tmp_path, "init", "-q", str(root))
    git(root, "add", "-A")
    git(root, "commit", "-qm", "data")
    data = git(root, "rev-parse", "HEAD")
    (root / "code.txt").write_text("x")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "code")
    return root, data


def shipped(root):
    return root / "cb_corpus" / "library" / listfile.FILE_NAME


def test_hook_names_the_commit_of_the_data(hook, checkout):
    root, data = checkout
    hook.make_list(root)
    got = listfile.read_list(shipped(root), "shipped")
    assert (got.revision, len(got.documents)) == (data, 1)


def test_hook_refuses_a_shallow_clone(hook, checkout, tmp_path):
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", "--depth", "1", checkout[0].as_uri(), str(clone))
    with pytest.raises(RuntimeError, match="shallow"):
        hook.make_list(clone)
    assert not shipped(clone).exists()


def test_hook_refuses_uncommitted_manifests(hook, checkout):
    root, _ = checkout
    (root / "data" / "manifest" / "us.jsonl").write_text(MANIFEST_ROW)
    with pytest.raises(RuntimeError, match="not committed"):
        hook.make_list(root)


def test_hook_without_git(hook, checkout, monkeypatch):
    monkeypatch.setenv("PATH", "")
    with pytest.raises(RuntimeError, match="needs git"):
        hook.make_list(checkout[0])


def test_hook_in_a_source_distribution(hook, tmp_path):
    with pytest.raises(RuntimeError, match="no data/manifest"):
        hook.make_list(tmp_path)
    shipped(tmp_path).parent.mkdir(parents=True)
    shipped(tmp_path).write_bytes(b"made before")
    hook.make_list(tmp_path)
    assert shipped(tmp_path).read_bytes() == b"made before"
