"""One-off, read-only capture of the TASK-175 test fixtures (run by hand, not
collected by pytest). Project UA, 2 s per host. Writes one file per response
under this folder and `index.json`: url -> {status, headers, final_url, file,
redirect}. A redirect is recorded as its own entry (allow_redirects=False) so
tests can replay both the 302 and its target. PDFs are cut to their first two
pages (pypdf) to keep the fixtures small.

    python tests/fixtures/abstract_pdfs/capture.py
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

HERE = Path(__file__).resolve().parent
UA = "central-bank-corpus/0.2 (+https://github.com/MyOpenFund/central-bank-corpus)"
KEEP_HEADERS = ("content-type", "location", "x-amzn-waf-action", "content-length")
CDX = "https://web.archive.org/cdx/search/cdx"

URLS = [
    # Fed
    "http://www.federalreserve.gov/pubs/feds/2005/200533/200533abs.html",
    "http://www.federalreserve.gov/pubs/ifdp/2010/1004/default.htm",
    "http://www.federalreserve.gov/econresdata/feds/2015/index.htm",
    "https://www.federalreserve.gov/pubs/feds/2005/200533/200533pap.pdf",
    # FRASER (a 1995 item, a year-less item)
    "https://fraser.stlouisfed.org/title/finance-economics-discussion-series-1491/analysis-time-series-estimates-capacity-utilization-717934",
    "https://fraser.stlouisfed.org/title/finance-economics-discussion-series-1491/rational-addiction-learning-regret-717818",
    # Bank of Canada: doi redirect, OAI records, file redirect, challenge
    "https://doi.org/10.34989/swp-2003-34",
    "https://doi.org/10.34989/swp-2006-2",
    "https://www.oar-rao.bank-banque-canada.ca/oai2d?verb=GetRecord&metadataPrefix=marcxml&identifier=oai:www.oar-rao.bank-banque-canada.ca:1295",
    "https://www.oar-rao.bank-banque-canada.ca/oai2d?verb=GetRecord&metadataPrefix=marcxml&identifier=oai:www.oar-rao.bank-banque-canada.ca:1352",
    "https://www.oar-rao.bank-banque-canada.ca/record/1352/files/wp06-2.pdf",
    "https://www.oar-rao.bank-banque-canada.ca/record/1352",
    "https://www.oar-rao.bank-banque-canada.ca/robots.txt",
    # SNB
    "https://www.snb.ch/en/publications/research/working-papers/2013/working_paper_2013_06",
    # RBA new and old
    "https://www.rba.gov.au/publications/rdp/1985/8502.html",
    "https://www.rba.gov.au/publications/rdp/1979/7903.html",
    "https://www.rba.gov.au/publications/rdp/1979/7903/",
    # BdF live and dead
    "https://publications.banque-france.fr/prevision-de-la-circulation-des-billets-en-euros-laide-de-modeles-structurels-de-series-temporelles",
    "https://www.banque-france.fr/sites/default/files/medias/documents/dt625.pdf",
    # BoE, BoJ, ECB
    "https://www.bankofengland.co.uk/working-paper/2017/volatility-in-equity-markets-and-monetary-policy-rate-uncertainty",
    "https://www.boj.or.jp/en/research/wps_rev/wps_1998/cwp98e05.htm",
    "https://www.ecb.europa.eu/press/accounts/2026/html/ecb.mg261126~ccf28c8071.en.html",
    # Wayback CDX: one Fed paper under its two URL forms; one ca file; one ca prefix slice
    f"{CDX}?url=www.federalreserve.gov/pubs/feds/2005/200533/200533pap.pdf&filter=statuscode:200&filter=mimetype:application/pdf&output=json&fl=timestamp,digest",
    f"{CDX}?url=www.federalreserve.gov/econres/feds/files/200533pap.pdf&filter=statuscode:200&filter=mimetype:application/pdf&output=json&fl=timestamp,digest",
    f"{CDX}?url=www.bankofcanada.ca/wp-content/uploads/2010/02/wp03-34.pdf&filter=statuscode:200&filter=mimetype:application/pdf&output=json&fl=timestamp,digest",
    f"{CDX}?url=www.bankofcanada.ca/wp-content/uploads/2010/02/&matchType=prefix&filter=statuscode:200&filter=mimetype:application/pdf&output=json&fl=original,timestamp,digest&limit=40",
]

_last: dict[str, float] = {}


def _get(session: requests.Session, url: str) -> requests.Response:
    host = urlsplit(url).netloc
    wait = 2.0 - (time.monotonic() - _last.get(host, 0.0))
    if wait > 0:
        time.sleep(wait)
    _last[host] = time.monotonic()
    return session.get(url, timeout=60, allow_redirects=False)


def _cut_pdf(body: bytes, pages: int = 2) -> bytes:
    from pypdf import PdfReader, PdfWriter
    reader = PdfReader(io.BytesIO(body))
    writer = PdfWriter()
    for page in reader.pages[:pages]:
        writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def main(extra: list[str]) -> None:
    session = requests.Session()
    session.headers["User-Agent"] = UA
    index_path = HERE / "index.json"
    index = json.loads(index_path.read_text()) if index_path.exists() else {}
    queue = list(URLS) + extra
    while queue:
        url = queue.pop(0)
        if url in index:
            continue
        resp = _get(session, url)
        headers = {k: v for k, v in resp.headers.items() if k.lower() in KEEP_HEADERS}
        body = resp.content
        if body[:5] == b"%PDF-":
            body = _cut_pdf(body)
        name = hashlib.sha256(url.encode()).hexdigest()[:16]
        ext = ".pdf" if body[:5] == b"%PDF-" else ".json" if url.startswith(CDX) else ".html"
        (HERE / "bodies").mkdir(exist_ok=True)
        (HERE / "bodies" / f"{name}{ext}").write_bytes(body)
        index[url] = {"status": resp.status_code, "headers": headers,
                      "file": f"bodies/{name}{ext}"}
        print(resp.status_code, len(body), url, flush=True)
        loc = resp.headers.get("location")
        if resp.is_redirect and loc and not url.startswith("https://doi.org/"):
            queue.insert(0, requests.compat.urljoin(url, loc))
        index_path.write_text(json.dumps(index, indent=1, sort_keys=True))


if __name__ == "__main__":
    main(sys.argv[1:])
