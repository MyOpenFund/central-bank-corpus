"""The command `central-bank-corpus`: list the documents, download them.

Data goes to stdout, everything else to stderr. Exit codes: 0 all there, 1 fatal,
2 wrong usage, 3 at least one document not obtained.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from collections import Counter
from datetime import date, datetime, timezone
from typing import Optional

from .. import __version__
from ..banks import BIS_63
from ..taxonomy import DocType
from .fetch import Result, download, minimum_seconds, stated_date
from .listfile import (Document, DocumentList, ListError, as_dict, data_home, load_list, period,
                       select)
from .polite import Politeness, PoliteClient, user_agent
from .refresh import update

NAME = "central-bank-corpus"
RIGHTS = ("The documents belong to the institutions that publish them, under their own terms; "
          "BIS content is for non-commercial use. This tool gives links and metadata only.")


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def _clean(text: str) -> str:
    """One line without control characters: a title must not drive the terminal."""
    return "".join(c if c.isprintable() else " " for c in text)


def _count(n: int, noun: str) -> str:
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


def _age(lst: DocumentList) -> str:
    days = max(0, (datetime.now(timezone.utc) - lst.revision_date).days)
    return (f"list of {lst.revision_date.date()} ({lst.revision[:7]}), {_count(days, 'day')} old; "
            f"`{NAME} update` refreshes it")


def _codes(values: Optional[list[str]]) -> Optional[list[str]]:
    if values is None:
        return None
    codes = [c.strip() for v in values for c in v.split(",") if c.strip()]
    if not codes:
        raise ValueError("an empty --bank or --type")
    return codes


def _pick(args) -> tuple[DocumentList, list[Document]]:
    lst = load_list()
    docs, undated = select(lst.documents, _codes(args.bank), _codes(args.type),
                           args.since, args.until)
    docs.sort(key=lambda d: (d.bank, d.type, d.date or date.max, d.doc_id))
    if undated:
        _say(f"{undated} undated left out of the period")
    return lst, docs[:args.limit]


def _date(doc: Document) -> str:
    """As precise as known; `?` when the harvester did not state how precise."""
    span = period(doc)
    guess = doc.date_precision == "unstated" and span and span[0] != span[1]
    return stated_date(doc) + ("?" if guess else "")


# -- commands ---------------------------------------------------------------

def _list(args) -> int:
    lst, docs = _pick(args)
    if args.format == "csv":
        fields = list(Document.__dataclass_fields__)
        out = csv.DictWriter(sys.stdout, fields, lineterminator="\n")
        out.writeheader()
        for d in docs:
            out.writerow({**as_dict(d), "fallback_urls": " ".join(d.fallback_urls)})
    elif args.format == "jsonl":
        for d in docs:
            print(json.dumps(as_dict(d), ensure_ascii=False))
    else:
        for d in docs:
            print(f"{d.bank:<4} {d.type}  {_date(d):<10}  {d.format:<4}  "
                  f"{_clean(d.title) or '(no title)'}  {_clean(d.url)}")
    _say(f"{_count(len(docs), 'document')}; {_age(lst)}")
    return 0


def _download(args) -> int:
    if not args.all and all(v is None for v in (args.bank, args.type, args.since, args.until)):
        raise ValueError("say what to download: --bank, --type, --since, --until, "
                         "or --all for everything")
    client = PoliteClient(Politeness(delay_seconds=args.delay))
    lst, docs = _pick(args)
    minutes = minimum_seconds(docs, client.politeness) / 60
    _say(f"{_count(len(docs), 'document')} into {args.to}, about {minutes:,.0f} minutes or more "
         f"(one request at a time, {client.politeness.delay_seconds:g} s apart; "
         "some sites ask for more)")
    _say(_age(lst))
    abstracts = sum(d.format == "html" and d.type.startswith("D") for d in docs)
    if abstracts:
        _say(f"{_count(abstracts, 'working paper')} listed as a web page: "
             "it is the abstract, not the paper")
    _say(RIGHTS)
    if args.dry_run:
        _say("dry run: nothing downloaded")
        return 0

    done = 0

    def tell(r: Result) -> None:
        nonlocal done
        done += 1
        d = r.document
        if r.status != "present":
            _say(f"[{done}/{len(docs)}] {r.status:<9} {d.bank} {d.type} {_date(d)} {_clean(d.title)}"
                 + (f"\n    {_clean(r.reason)}" if r.reason else ""))

    results = download(docs, args.to, client=client, on_result=tell)
    counts = Counter(r.status for r in results)
    _say(", ".join(f"{n:,} {status}" for status, n in counts.items()) or "nothing to download")
    for host, why in client.stopped.items():
        _say(f"{host} left alone for this run: {why}")
    if set(counts) <= {"saved", "present"}:
        return 0
    _say("Not everything was obtained. The same command again tries the rest; "
         "the links above can be opened by hand.")
    return 3


def _update(args) -> int:
    lst = update()
    _say(f"{_count(len(lst.documents), 'document')}; {_age(lst)}")
    return 0


def _banks(args) -> int:
    lst = load_list()
    counts = Counter(d.bank for d in lst.documents)
    for b in sorted(BIS_63, key=lambda b: b.code):
        if counts[b.code]:
            print(f"{b.code:<4} {counts[b.code]:>6}  {b.name}, {b.country}")
    _say(_age(lst))
    return 0


def _types(args) -> int:
    lst = load_list()
    counts = Counter(d.type for d in lst.documents)
    for t in DocType:
        if counts[t.code]:
            print(f"{t.code} {counts[t.code]:>6}  {t.label}")
    _say(_age(lst))
    return 0


def _info(args) -> int:
    lst = load_list()
    print(f"{NAME} {__version__}\n"
          f"list: {len(lst.documents):,} documents, {_age(lst)}\n"
          f"  revision {lst.revision}, {lst.origin}\n"
          f"  CC BY 4.0, MyOpenFund central-bank-corpus\n"
          f"refreshed list kept in: {data_home()}\n"
          f"user agent: {user_agent()}\n"
          f"{RIGHTS}")
    return 0


# -- arguments --------------------------------------------------------------

def _positive(text: str) -> int:
    n = int(text)
    if n < 1:
        raise ValueError
    return n


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog=NAME, description="Official documents of 61 central banks: "
                                 "list them, download them from the sites that publish them.",
                                 epilog=RIGHTS)
    ap.add_argument("--version", action="version", version=f"{NAME} {__version__}")
    sub = ap.add_subparsers(required=True, metavar="COMMAND")

    chosen = argparse.ArgumentParser(add_help=False)
    chosen.add_argument("--bank", action="append", metavar="CODE",
                        help="bank codes, repeated or separated by commas (see `banks`)")
    chosen.add_argument("--type", action="append", metavar="CODE",
                        help="document types, the same way (see `types`)")
    chosen.add_argument("--since", metavar="DATE", help="YYYY, YYYY-MM or YYYY-MM-DD, included")
    chosen.add_argument("--until", metavar="DATE", help="the same, included")
    chosen.add_argument("--limit", type=_positive, metavar="N", help="only the first N")

    def command(name, run, text, **kw):
        p = sub.add_parser(name, help=text, description=text, **kw)
        p.set_defaults(run=run)
        return p

    p = command("list", _list, "List the documents. No network.", parents=[chosen])
    p.add_argument("--format", choices=("table", "csv", "jsonl"), default="table")
    p = command("download", _download, "Download documents, politely. The same command again "
                "continues where it stopped.", parents=[chosen])
    p.add_argument("--to", default="central-bank-documents", metavar="FOLDER",
                   help="default: ./central-bank-documents")
    p.add_argument("--delay", type=float, default=Politeness.delay_seconds, metavar="SECONDS",
                   help="between two requests to a site, 1 or more (default 2); "
                        "a site that asks for more gets it")
    p.add_argument("--all", action="store_true", help="allow a download without any choice")
    p.add_argument("--dry-run", action="store_true", help="say what would be downloaded. No network")
    command("update", _update, "Get a newer list from the public repository.")
    command("banks", _banks, "The banks, with their codes. No network.")
    command("types", _types, "The document types, with their codes. No network.")
    command("info", _info, "Version, age of the list, folders, rights. No network.")
    return ap


def main(argv: Optional[list[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # Titles are in every script: never fail on a terminal that lacks one,
        # and write UTF-8 to a file or a pipe on every system.
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace", **({} if stream.isatty() else {"encoding": "utf-8"}))
    args = _parser().parse_args(argv)
    try:
        code = args.run(args)
        sys.stdout.flush()
        return code
    except BrokenPipeError:
        # `| head`: the reader has enough. Keep the interpreter's last flush quiet.
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except (OSError, ValueError):
            pass
        return 0
    except KeyboardInterrupt:
        _say("stopped; the same command again continues")
        return 130
    except ValueError as exc:
        _say(f"{NAME}: {exc}")
        return 2
    except (ListError, OSError) as exc:
        _say(f"{NAME}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
