# How to release

`myopenfund-central-bank-corpus` goes to PyPI from `.github/workflows/release.yml`. Nothing is
published without an approval, and no PyPI token exists: PyPI trusts the workflow.

## Once, before the first release

1. **PyPI**, a pending trusted publisher: project `myopenfund-central-bank-corpus`, owner
   `MyOpenFund`, repository `central-bank-corpus`, workflow `release.yml`, environment `pypi`.
2. **GitHub, environment `pypi`**: a required reviewer, *Prevent self-review* off (else
   whoever starts a release cannot approve it); administrators may not bypass; deployments from the branch `master` and the tags `v*`. The workflow stops before building without a reviewer.
3. **GitHub, repository secret `RELEASE_TOKEN`**: a fine-grained token with Contents and Workflows
   read/write. **This repository must be in the token's own list of repositories too**, else the
   build stops. It pushes the tag and creates the GitHub Release.

## Each release

1. A pull request sets `__version__` in `cb_corpus/__init__.py` and renames `## Unreleased` in
   `CHANGELOG.md` to that version (a test compares the two). Other pull requests leave the version
   alone. The first release needs no bump: the version is 0.1.0 already.
2. *Actions → release → Run workflow*, branch `master`, target `pypi`. The build takes the list of
   documents from the manifests of that commit, so a release also ships a fresher list.
3. Approve the job `publish`. The workflow then creates the tag and the GitHub Release. The tag
   starts a second run in which every job is skipped: expected.

`target: testpypi` is a rehearsal, without tag or release. It needs its own settings first: a
trusted publisher on TestPyPI and a GitHub environment `testpypi` with a required reviewer.

The nightly job is not concerned: the NAS runs the Docker image, not the package.
