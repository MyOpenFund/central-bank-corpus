"""Public library of central-bank-corpus: list the documents, download them.

    from cb_corpus.library import load_list, select, download
    docs, _ = select(load_list().documents, banks=["ecb"], types=["A3"], since="2024")
    download(docs, "central-bank-documents")

Everything else in `cb_corpus` is the harvester that builds the list: internal,
it may change at any time. The names below load on first use, so the build hook
can read the list code without `requests` or `protego` installed.
"""
from __future__ import annotations

from importlib import import_module

_WHERE = {
    "Document": "listfile", "DocumentList": "listfile", "ListError": "listfile",
    "load_list": "listfile", "select": "listfile",
    "Politeness": "polite", "download": "fetch", "Result": "fetch",
    "update": "refresh",
}
__all__ = sorted(_WHERE)


def __getattr__(name: str):
    if name not in _WHERE:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(f"{__name__}.{_WHERE[name]}"), name)


def __dir__() -> list[str]:
    return __all__
