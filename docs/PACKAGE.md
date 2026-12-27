# myopenfund-central-bank-corpus

List and download the official documents of 61 central banks: rate decisions, minutes, speeches,
working papers, reports. 40,000 documents since 1969, each with its bank, type, date, title and
link. Part of [MyOpenFund](https://github.com/MyOpenFund).

```bash
pip install myopenfund-central-bank-corpus
```

## Rights

**The documents belong to the institutions that publish them, under their own terms; BIS content is
for non-commercial use. This package gives links and metadata only:** it holds no document, and you
download each one yourself from the site that publishes it. The code is under the MIT license, the
list under [CC BY 4.0](https://github.com/MyOpenFund/central-bank-corpus/blob/master/DATA_LICENSE).

## List

```bash
central-bank-corpus banks                                  # the banks and their codes
central-bank-corpus types                                  # the document types and their codes
central-bank-corpus list --bank ecb,us --type A3 --since 2024-06
central-bank-corpus list --bank gb --format csv > gb.csv   # or jsonl
```

No network: the list is in the package. Each command says how old it is; to refresh it from the
[public repository](https://github.com/MyOpenFund/central-bank-corpus), updated every night:

```bash
central-bank-corpus update
```

**Dates.** Many working papers are known by their month or their year only. They match any period
that overlaps that month or year. A `?` marks a date whose precision the source did not state:
`2015?` is stored as 2015-01-01. In CSV and JSON lines, read `date` with `date_precision`.

**Types of file.** `pdf`, or `html` when the site has a page and no PDF. A working paper (`D1`)
listed as `html` is its abstract page, not the paper.

## Download

```bash
central-bank-corpus download --bank ecb --type A3 --since 2024 --to my-documents --dry-run
central-bank-corpus download --bank ecb --type A3 --since 2024 --to my-documents
```

Stop it when you like: the same command again skips what is there and tries the rest. Use one run
at a time per folder.

```text
my-documents/index.jsonl                          one line per saved document
my-documents/ecb/A3/2024/2024-07-04_monetary-policy-account-2024-07-04_<doc_id>.html
```

In `index.jsonl`, `same_as_listed: false` says the PDF is not the one our harvester stored: the bank
may have revised it. It is `null` when the harvester stored a web page. `redirected: true` says the site
sent the link to another page: check that it is the right one.

### Politeness

One request at a time, 2 seconds between two requests to a site (`--delay`, never below 1), more
when the site's `robots.txt` asks for it (the ECB: 5 seconds). What `robots.txt` forbids is not
read, and there is no option to change that. The user agent names this tool, never you.

**When a site refuses**, the tool does not insist: after 5 failures in a row it leaves the site
alone for the run, says so, and gives the links to open by hand. Known case: the Bank of Canada's
repository of working papers checks for robots, so those abstract pages often fail.

Exit codes: `0` everything is there, `1` fatal error, `2` wrong usage, `3` some documents were not
obtained.

## From Python

```python
from cb_corpus.library import load_list, select, download

docs, undated = select(load_list().documents, banks=["ecb"], types=["A3"], since="2024")
for result in download(docs, "my-documents"):
    print(result.status, result.document.title, result.reason)
```

The import name is `cb_corpus`. `cb_corpus.library` and the command are the public surface, described
in the [changelog](https://github.com/MyOpenFund/central-bank-corpus/blob/master/CHANGELOG.md).
Everything else in `cb_corpus` is the harvester that builds the list: internal, it may change at any
time, and it needs the extra `harvest`.

## Settings

| What | How |
|---|---|
| Folder of the refreshed list | `CB_CORPUS_HOME`, else your system's data folder (`central-bank-corpus info` shows it) |
| Corporate proxy | `HTTPS_PROXY`, as usual |
