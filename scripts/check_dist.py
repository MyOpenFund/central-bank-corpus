"""Check a built distribution before it is installed: python scripts/check_dist.py dist

Exactly one wheel and one source distribution; the list of documents and
banks_sources.toml are in both; tests, manifests and deployment files in neither.
Standard library only.
"""
import sys
import tarfile
import zipfile
from pathlib import Path

NEEDED = ("cb_corpus/library/documents.jsonl.gz", "cb_corpus/banks_sources.toml",
          "cb_corpus/library/cli.py")
REFUSED = ("tests/", "data/", "deploy/", "docs/superpowers/", ".github/")


def main(folder: str) -> int:
    wheels, sdists = (sorted(Path(folder).glob(p)) for p in ("*.whl", "*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        print(f"expected one wheel and one source distribution in {folder}")
        return 1
    with zipfile.ZipFile(wheels[0]) as z:
        names = {wheels[0]: z.namelist()}
        [metadata] = [n for n in z.namelist() if n.endswith(".dist-info/METADATA")]
        requires = [ln for ln in z.read(metadata).decode().splitlines()
                    if ln.startswith("Requires-Dist:")]
    with tarfile.open(sdists[0]) as t:
        names[sdists[0]] = [n.split("/", 1)[1] for n in t.getnames() if "/" in n]
    problems = [f"{p.name}: {n} is missing" for p, ns in names.items() for n in NEEDED if n not in ns]
    problems += [f"{p.name}: {n} should not be there" for p, ns in names.items() for n in ns
                 if n.startswith(REFUSED)]
    problems += [f"PyPI refuses a direct reference: {ln}" for ln in requires if " @ " in ln]
    print("\n".join(problems) or f"{wheels[0].name} and {sdists[0].name}: content as expected")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
