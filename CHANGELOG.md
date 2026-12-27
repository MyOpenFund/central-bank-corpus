# Changelog

The public surface is the command `central-bank-corpus` and `cb_corpus.library`.
The harvester (`python -m cb_corpus`) is internal: its changes are not listed here.

## Unreleased

First release, 0.1.0.

- `central-bank-corpus list`: the documents that exist, by bank, type and period, offline.
- `central-bank-corpus download`: those documents from the sites that publish them, into a
  folder of yours; the same command again continues where it stopped.
- `central-bank-corpus update`: a newer list, from the public repository.
- `banks`, `types` and `info`; the same from Python with `cb_corpus.library`.
