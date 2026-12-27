"""wp-migrate date guards (TASK-82).

Fixtures are real rows from the fr/se NAS dry run of 2026-12-27 (1,139
proposed changes, ~70 of them wrong): the doc_id, URLs and dates are copied
from that report. Each test pins one rule: when the right date is not known,
the row keeps its current date (status quo) and the change says why.
"""
import json
from datetime import date

import pytest

from cb_corpus import wp_migrate
from cb_corpus.config import Config
from cb_corpus.models import DocRecord
from cb_corpus.storage import Storage, iter_manifest_rows
from cb_corpus.taxonomy import DocType
from cb_corpus.wp_migrate import MigrateGuards, apply_change, build_report

FR_NEW = "https://www.banque-france.fr/system/files/"
FR_OLD = "https://publications.banque-france.fr/sites/default/files/medias/documents/"
SE = "https://www.riksbank.se/globalassets/media/rapporter/working-papers/"


def _native(bank, url, d, title="", precision="day"):
    return DocRecord(bank_code=bank, doc_type=DocType.D1, title=title, document_url=url,
                     date=d, date_precision=precision, date_source="bank_site")


def _row(bank, doc_id, url, d, handle_num=None, source=None, precision=None, title=""):
    row = {"doc_id": doc_id, "corpus": "central-bank", "source_code": bank,
           "doc_type": "D1", "date": d, "document_url": url, "title": title,
           "sha256": "h-" + doc_id, "local_path": f"raw/{doc_id}.pdf"}
    if handle_num is not None:
        row["source_url"] = (f"https://ideas.repec.org/p/bfr/banfra/{handle_num}.html"
                             if bank == "fr" else
                             f"https://ideas.repec.org/p/hhs/rbnkwp/{handle_num:04d}.html")
    if source:
        row["date_source"] = source
    if precision:
        row["date_precision"] = precision
    return row


def _report(bank, native, rows, guards=None):
    return build_report(bank, fetcher=None, manifest_rows=rows,
                        guards=guards, native_records=native)


def _one(changes):
    assert len(changes) == 1
    return changes[0]


# ---- guards value ----------------------------------------------------

def test_guard_defaults():
    g = MigrateGuards()
    assert g.keep_pdf_meta_day is True
    assert g.max_later_days == 365 and g.max_earlier_days == 31
    assert (g.seq_window, g.seq_min_neighbours, g.seq_max_days) == (6, 4, 150)
    assert g.exclude_doc_ids == frozenset()
    assert g.revised_pattern


def test_native_records_given_skips_discovery(monkeypatch):
    def boom(fetcher):
        raise AssertionError("discovery must not run")
    monkeypatch.setitem(wp_migrate._NATIVE, "fr", boom)
    native = [_native("fr", FR_NEW + "2006-03/WP155.pdf", date(2006, 3, 14))]
    rows = [_row("fr", "fr155", FR_OLD + "working-paper_155_2006.pdf", "2006-03-01", 155)]
    _summary, changes = _report("fr", native, rows)
    c = _one(changes)
    assert c["new_date"] == "2006-03-14" and c["date_guard"] == ""


# ---- rule 1: a pdf_meta day is kept ----------------------------------

def test_pdf_meta_day_is_kept_not_overwritten():
    # da7dd06a38b5ef26, WP1032: pdf_meta 2026-01-23 (day) vs site 2026-01-27
    native = [_native("fr", FR_NEW + "2026-01/WP1032.pdf", date(2026, 1, 27))]
    rows = [_row("fr", "da7dd06a38b5ef26", FR_NEW + "2026-01/WP1032.pdf", "2026-01-23",
                 1032, source="pdf_meta", precision="day")]
    summary, changes = _report("fr", native, rows)
    c = _one(changes)
    assert c["date_guard"] == "pdf-meta-day"
    assert c["new_date"] == "2026-01-23" and c["native_date"] == "2026-01-27"
    assert c["date_from_native"] is False
    assert summary["date_guard"] == {"pdf-meta-day": 1}

    row = dict(rows[0])
    apply_change(row, c)
    assert (row["date"], row["date_precision"], row["date_source"]) == \
        ("2026-01-23", "day", "pdf_meta")
    assert row["repec_handle"] == "RePEc:bfr:banfra:1032"


def test_pdf_meta_day_not_cut_to_month():
    # 0517e22adfd1927c, WP473: pdf_meta 2014-01-02 (day) vs legacy month 2014-01-01
    url = FR_OLD + "document-de-travail_473_2014.pdf"
    native = [_native("fr", url, date(2014, 1, 1), precision="month")]
    rows = [_row("fr", "0517e22adfd1927c", url, "2014-01-02", 473,
                 source="pdf_meta", precision="day")]
    c = _one(_report("fr", native, rows)[1])
    assert c["date_guard"] == "pdf-meta-day" and c["new_date"] == "2014-01-02"


def test_pdf_meta_month_is_still_upgraded():
    url = FR_NEW + "2024-01/WP939.pdf"
    native = [_native("fr", url, date(2024, 1, 24))]
    rows = [_row("fr", "m1", url, "2024-01-01", 939, source="pdf_meta", precision="month")]
    c = _one(_report("fr", native, rows)[1])
    assert c["date_guard"] == "" and c["new_date"] == "2024-01-24"


def test_pdf_meta_rule_can_be_turned_off():
    url = FR_NEW + "2026-01/WP1032.pdf"
    native = [_native("fr", url, date(2026, 1, 27))]
    rows = [_row("fr", "x", url, "2026-01-23", 1032, source="pdf_meta", precision="day")]
    c = _one(_report("fr", native, rows, MigrateGuards(keep_pdf_meta_day=False))[1])
    assert c["date_guard"] == "" and c["new_date"] == "2026-01-27"


# ---- rule 2: revised files keep their date ---------------------------

def test_stored_revised_file_is_not_moved_back_to_first_publication():
    # 556b323959af983c: the stored file is the December 2025 revision; the
    # listing dates it 2024-09-24 (first publication) -> look-ahead
    url = SE + "2024/no.-441-bank-fragility-and-risk-management-updated-december-2025.pdf"
    native = [_native("se", url, date(2024, 9, 24))]
    rows = [_row("se", "556b323959af983c", url, "2025-12-01", 441)]
    c = _one(_report("se", native, rows)[1])
    assert c["date_guard"] == "revised-file;earlier>31d" and c["new_date"] == "2025-12-01"


def test_original_file_is_not_moved_to_the_revision_date():
    # 3c1b2ba0a427917e: stored original, the listing now points at the
    # November 2019 revision and dates it 2019-11-18
    old = SE + "2018/no.-357-spread-the-word-international-spillovers-from-central-bank-communication.pdf"
    new = SE + "2019/no.-357-spread-the-word-international-spillovers-from-central-bank-communication-revised-november-2019.pdf"
    native = [_native("se", new, date(2019, 11, 18))]
    rows = [_row("se", "3c1b2ba0a427917e", old, "2018-09-01", 357)]
    c = _one(_report("se", native, rows)[1])
    assert "revised-file" in c["date_guard"].split(";")
    assert c["new_date"] == "2018-09-01"
    assert c["alt_url_added"] == new                     # same paper: URL still registered


def test_revised_marker_in_encoded_legacy_filename():
    # f030fb19a299def5's stored file: WP312%20Updated%20version.pdf
    old = "http://www.riksbank.se/Documents/Rapporter/Working_papers/2017/WP312%20Updated%20version.pdf"
    new = SE + "2019/no.-312-optimal-bank-leverage-and-recapitalization-in-crowded-markets.pdf"
    native = [_native("se", new, date(2018, 1, 10))]
    rows = [_row("se", "f030fb19a299def5", old, "2017-12-01", 312)]
    c = _one(_report("se", native, rows)[1])
    assert c["date_guard"] == "revised-file"


# ---- rule 3a: far later moves look like re-uploads -------------------

def test_move_later_than_a_year_is_kept():
    # 4352444bcb5c49ae, WP592: 2016 paper, new-site card date 2025-09-22
    url = FR_NEW + "2025-09/WP592.pdf"
    native = [_native("fr", url, date(2025, 9, 22))]
    rows = [_row("fr", "4352444bcb5c49ae", url, "2016-01-01", 592)]
    c = _one(_report("fr", native, rows, MigrateGuards(seq_max_days=None))[1])
    assert c["date_guard"] == "later>365d" and c["new_date"] == "2016-01-01"


def test_move_later_by_exactly_the_limit_is_applied():
    url = FR_NEW + "2017-01/WP600.pdf"
    native = [_native("fr", url, date(2017, 1, 1))]           # 2016 is a leap year: 366 days
    rows = [_row("fr", "r1", url, "2016-01-02", 600)]          # 365 days
    c = _one(_report("fr", native, rows)[1])
    assert c["date_guard"] == "" and c["new_date"] == "2017-01-01"


# ---- rule 3b: a date out of line with the neighbouring numbers -------

_WP86X = {866: date(2022, 2, 14), 867: date(2022, 2, 15), 868: date(2022, 3, 7),
          870: date(2022, 4, 4), 871: date(2022, 4, 7), 873: date(2022, 5, 23),
          874: date(2022, 12, 12), 875: date(2022, 6, 2), 876: date(2022, 6, 24),
          877: date(2022, 6, 28), 878: date(2022, 7, 7), 879: date(2022, 7, 12),
          880: date(2022, 7, 13)}


def _wp86x_native():
    return [_native("fr", FR_NEW + f"2023-03/wp{n}.pdf", d) for n, d in _WP86X.items()]


def test_out_of_sequence_date_is_kept():
    # 29c467612edb61ff, WP874: card date 2022-12-12 (batch re-upload) while
    # WP873 and WP875 are May/June 2022; only 345 days later than the row
    rows = [_row("fr", "29c467612edb61ff", FR_OLD + "wp874_0.pdf", "2022-01-01", 874)]
    c = _one(_report("fr", _wp86x_native(), rows)[1])
    assert c["date_guard"] == "out-of-sequence" and c["new_date"] == "2022-01-01"


def test_in_sequence_neighbour_is_applied():
    rows = [_row("fr", "917dc2837fb8c6dc", FR_OLD + "wp875.pdf", "2022-01-01", 875)]
    c = _one(_report("fr", _wp86x_native(), rows)[1])
    assert c["date_guard"] == "" and c["new_date"] == "2022-06-02"


def test_sequence_check_needs_enough_neighbours():
    native = [_native("fr", FR_NEW + f"2023-03/wp{n}.pdf", _WP86X[n]) for n in (873, 874, 875)]
    rows = [_row("fr", "x874", FR_OLD + "wp874_0.pdf", "2022-01-01", 874)]
    c = _one(_report("fr", native, rows)[1])
    assert c["date_guard"] == ""                         # 2 neighbours < 4: no check


def test_sequence_check_skips_non_integer_keys(monkeypatch):
    # gb keys are slugs: no number order, no check
    native = [_native("gb", f"https://x/-/media/boe/files/working-paper/2025/s{i}.pdf",
                      date(2025, 1, 1 + i)) for i in range(8)]
    native.append(_native("gb", "https://x/-/media/boe/files/working-paper/2025/late.pdf",
                          date(2025, 12, 20)))
    rows = [{"doc_id": "g", "source_code": "gb", "doc_type": "D1", "date": "2025-12-01",
             "document_url": "https://x/-/media/boe/files/working-paper/2025/late.pdf"}]
    c = _one(_report("gb", native, rows)[1])
    assert c["date_guard"] == ""


# ---- rule 4: far earlier moves are flagged ---------------------------

def test_move_earlier_than_31_days_is_flagged():
    # 4baf01ea50919511, WP47: 1998-01-01 -> 1997-09-01
    url = FR_OLD + "document-de-travail_47_1997.pdf"
    native = [_native("fr", url, date(1997, 9, 1), precision="month")]
    rows = [_row("fr", "4baf01ea50919511", url, "1998-01-01", 47)]
    summary, changes = _report("fr", native, rows)
    c = _one(changes)
    assert c["date_guard"] == "earlier>31d" and c["new_date"] == "1998-01-01"
    assert c["native_date"] == "1997-09-01"
    assert summary["date_guard"] == {"earlier>31d": 1}


def test_move_earlier_by_exactly_31_days_is_applied():
    url = FR_NEW + "2020-01/WP750.pdf"
    native = [_native("fr", url, date(2020, 1, 1))]
    rows = [_row("fr", "e1", url, "2020-02-01", 750)]
    c = _one(_report("fr", native, rows)[1])
    assert c["date_guard"] == "" and c["new_date"] == "2020-01-01"


def test_thresholds_are_parameters():
    url = FR_OLD + "document-de-travail_47_1997.pdf"
    native = [_native("fr", url, date(1997, 9, 1), precision="month")]
    rows = [_row("fr", "w47", url, "1998-01-01", 47)]
    c = _one(_report("fr", native, rows, MigrateGuards(max_earlier_days=None))[1])
    assert c["date_guard"] == "" and c["new_date"] == "1997-09-01"


# ---- rule 5: title matches need the paper number ----------------------

def test_title_match_with_another_number_is_refused():
    # aa3572f4e9a91344: wp869 "Forecasting Inflation in France: an Update of
    # MAPI" matched dt-637 by title
    native = [_native("fr", FR_OLD + "dt-637.pdf", date(2022, 3, 31),
                      title="Forecasting Inflation in France: an Update of MAPI")]
    rows = [_row("fr", "aa3572f4e9a91344", FR_OLD + "wp869.pdf", "2022-01-01", 869,
                 title="Forecasting Inflation in France: an Update of MAPI")]
    summary, changes = _report("fr", native, rows)
    assert changes == []
    assert summary["matched_title"] == 0 and summary["title_number_mismatch"] == 1


def test_title_match_off_by_one_number_is_refused():
    # 02dd9fa9bc3968a5: wp_789_0 matched wp788_0 by title
    t = "Lower Bank Capital Requirements as a Policy Tool to Support Credit to SMEs"
    native = [_native("fr", FR_NEW + "2023-03/wp788_0.pdf", date(2020, 12, 15), title=t)]
    rows = [_row("fr", "02dd9fa9bc3968a5", FR_OLD + "wp_789_0.pdf", "2020-01-01", 789, title=t)]
    summary, changes = _report("fr", native, rows)
    assert changes == [] and summary["title_number_mismatch"] == 1


def test_title_match_with_unverifiable_number_is_refused():
    # 1c6da0b495507aa1: the row is WP814 (by its handle); the native PDF name
    # carries no number, so the match cannot be checked
    t = "Good Connections: Bank Specialization and the Tariff Elasticity of Exports"
    slug = "good_connections_bank_specialization_and_the_tariff_elasticity_of_exports.pdf"
    native = [_native("fr", FR_NEW + "2023-03/" + slug, date(2021, 5, 19), title=t)]
    rows = [_row("fr", "1c6da0b495507aa1", FR_OLD + slug, "2021-01-01", 814, title=t)]
    summary, changes = _report("fr", native, rows)
    assert changes == [] and summary["title_number_mismatch"] == 1


def test_title_match_without_any_number_still_works():
    # de EconStor copy: no number on the row side -> title-only rule as before
    t = "Some Bundesbank Discussion Paper"
    native = [_native("de", "https://www.bundesbank.de/resource/blob/1/a/B/2024-03-05-dkp-07-data.pdf",
                      date(2024, 3, 5), title=t)]
    rows = [{"doc_id": "d1", "source_code": "de", "doc_type": "D1", "date": "2024-03-01",
             "document_url": "https://www.econstor.eu/bitstream/10419/123/1/dp.pdf",
             "source_url": "https://ideas.repec.org/p/zbw/bubdps/337465.html", "title": t}]
    summary, changes = _report("de", native, rows)
    assert summary["matched_title"] == 1 and _one(changes)["new_date"] == "2024-03-05"


# ---- rule 6: per-row exclude list -------------------------------------

def test_excluded_row_gets_no_change():
    url = FR_NEW + "2006-03/WP155.pdf"
    native = [_native("fr", url, date(2006, 3, 14))]
    rows = [_row("fr", "fr155", url, "2006-03-01", 155)]
    summary, changes = _report("fr", native, rows,
                               MigrateGuards(exclude_doc_ids=frozenset({"fr155"})))
    assert changes == [] and summary["excluded"] == 1


def test_read_exclude_file(tmp_path):
    p = tmp_path / "exclude.txt"
    p.write_text("# wrong title matches\naa3572f4e9a91344\n\n  02dd9fa9bc3968a5  # wp788\n")
    assert wp_migrate.read_exclude_file(str(p)) == frozenset(
        {"aa3572f4e9a91344", "02dd9fa9bc3968a5"})


# ---- reasons combine; CSV; write --------------------------------------

def test_reasons_are_all_listed():
    # se 1c8dfd2a47434b8c: revised file AND more than a year later
    old = "https://www.riksbank.se/Documents/Rapporter/Working_papers/2017/rap_wp335_170207.pdf"
    new = SE + "2019/no.-335-quantitative-easing-and-the-price-liquidity-trade-off-revised-april-2020.pdf"
    native = [_native("se", new, date(2020, 4, 6))]
    rows = [_row("se", "1c8dfd2a47434b8c", old, "2017-02-01", 335)]
    c = _one(_report("se", native, rows)[1])
    assert c["date_guard"] == "revised-file;later>365d"


def test_unchanged_date_has_no_guard():
    url = FR_NEW + "2025-07/WP1004_0.pdf"
    native = [_native("fr", url, date(2025, 7, 23))]
    rows = [_row("fr", "s", url, "2025-07-23", 1004)]
    c = _one(_report("fr", native, rows)[1])
    assert c["date_guard"] == ""


def test_write_keeps_guarded_dates_and_csv_says_why(tmp_path, monkeypatch):
    native = [_native("fr", FR_NEW + "2025-09/WP592.pdf", date(2025, 9, 22)),
              _native("fr", FR_NEW + "2006-03/WP155.pdf", date(2006, 3, 14))]
    monkeypatch.setitem(wp_migrate._NATIVE, "fr", lambda fetcher: iter(native))
    cfg = Config(data_dir=tmp_path)
    Storage(cfg)
    rows = [_row("fr", "wp592", FR_OLD + "dt592.pdf", "2016-01-01", 592),
            _row("fr", "wp155", FR_OLD + "working-paper_155_2006.pdf", "2006-03-01", 155)]
    cfg.manifest_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    out = tmp_path / "report.csv"

    wp_migrate.run_wp_migrate(bank_codes=["fr"], csv_path=str(out), write=True, config=cfg,
                              guards=MigrateGuards(seq_max_days=None))
    after = {r["doc_id"]: r for r in iter_manifest_rows(cfg)}
    assert after["wp592"]["date"] == "2016-01-01"                 # guarded
    assert "date_source" not in after["wp592"]
    assert FR_NEW + "2025-09/WP592.pdf" in after["wp592"]["alt_urls"]
    assert after["wp155"]["date"] == "2006-03-14"                 # applied

    import csv
    report = {r["doc_id"]: r for r in csv.DictReader(open(out))}
    assert report["wp592"]["date_guard"] == "later>365d"
    assert report["wp592"]["native_date"] == "2025-09-22"
    assert report["wp592"]["new_date"] == "2016-01-01"
    assert report["wp155"]["date_guard"] == ""
    assert {"old_source", "old_precision"} <= set(report["wp155"])


@pytest.mark.parametrize("raw,expected", [("31", 31), ("0", 0), ("off", None)])
def test_cli_days_option(raw, expected):
    from cb_corpus.cli import _days_or_off
    assert _days_or_off(raw) == expected


def test_cli_wires_guards(tmp_path, monkeypatch):
    from cb_corpus import cli
    seen = {}
    monkeypatch.setattr(wp_migrate, "run_wp_migrate", lambda **kw: seen.update(kw))
    p = tmp_path / "ex.txt"
    p.write_text("abc\n")
    cli.main(["wp-migrate", "--banks", "fr", "--exclude", str(p),
              "--max-earlier-days", "60", "--max-later-days", "off", "--seq-max-days", "120"])
    g = seen["guards"]
    assert (g.max_earlier_days, g.max_later_days, g.seq_max_days) == (60, None, 120)
    assert g.exclude_doc_ids == frozenset({"abc"})


def test_sequence_check_tolerates_bunched_numbers():
    # 5ffdaffb6597b9f3, WP113: 2004-09-01 is right (WP115 is 2004-09 too); a
    # two-sided window would see Feb-Apr papers before it and keep the date
    months = {107: 2, 108: 2, 109: 2, 110: 3, 111: 4, 112: 4, 113: 9, 115: 9,
              116: 10, 117: 10, 118: 12, 119: 12}
    native = [_native("fr", FR_OLD + f"document-de-travail_{n}_2004.pdf", date(2004, m, 1),
                      precision="month") for n, m in months.items()]
    rows = [_row("fr", "5ffdaffb6597b9f3", FR_OLD + "document-de-travail_113_2004_0.pdf",
                 "2004-01-01", 113)]
    c = _one(_report("fr", native, rows)[1])
    assert c["date_guard"] == "" and c["new_date"] == "2004-09-01"


# ---- fix wave (final review) ------------------------------------------

def test_stored_file_uploaded_months_after_the_native_date_is_kept():
    # 76bda8cc796a033a: WP1013_0 uploaded 2026-06 (another text than the
    # 2025-10 WP1013.pdf), the native card says 2025-10-03 -> look-ahead
    native = [_native("fr", FR_NEW + "2025-10/WP1013.pdf", date(2025, 10, 3))]
    rows = [_row("fr", "76bda8cc796a033a", FR_NEW + "2026-06/WP1013_0.pdf", "2025-01-01", 1013)]
    c = _one(_report("fr", native, rows)[1])
    assert c["date_guard"] == "upload-month" and c["new_date"] == "2025-01-01"


def test_stored_file_uploaded_months_before_the_native_date_is_kept():
    # a6f73cc9d453d9d5: WP988 stored from /2025-03/, card date 2025-07-28
    # (WP987 is 2025-03-25, WP989 2025-04-29): a re-upload date
    native = [_native("fr", FR_NEW + "2025-07/WP988.pdf", date(2025, 7, 28))]
    rows = [_row("fr", "a6f73cc9d453d9d5", FR_NEW + "2025-03/WP988.pdf", "2025-01-01", 988)]
    c = _one(_report("fr", native, rows)[1])
    assert c["date_guard"] == "upload-month"


def test_upload_month_one_month_off_is_applied():
    native = [_native("fr", FR_NEW + "2025-10/WP1010.pdf", date(2025, 10, 1))]
    rows = [_row("fr", "u1", FR_NEW + "2025-09/WP1010.pdf", "2025-01-01", 1010)]
    c = _one(_report("fr", native, rows)[1])
    assert c["date_guard"] == "" and c["new_date"] == "2025-10-01"
    c = _one(_report("fr", native, rows, MigrateGuards(max_upload_gap_months=0))[1])
    assert c["date_guard"] == "upload-month"


def test_upload_month_needs_a_dated_folder():
    native = [_native("fr", FR_NEW + "2025-10/WP1010.pdf", date(2025, 10, 1))]
    rows = [_row("fr", "u2", FR_OLD + "wp1010.pdf", "2025-01-01", 1010)]
    assert _one(_report("fr", native, rows)[1])["date_guard"] == ""


@pytest.mark.parametrize("name", ["wp779_-_v2.pdf", "WP217_Rev.pdf", "paper-v3.pdf"])
def test_more_revision_markers(name):
    # 334c211fd05483e3: WP779 original, native wp779_-_v2.pdf dated 2020-12-02
    # while a capture of the original exists from 2020-11-05
    native = [_native("fr", FR_OLD + name, date(2020, 12, 2))]
    rows = [_row("fr", "334c211fd05483e3", FR_OLD + "wp-779.pdf", "2020-01-01", 779)]
    if "779" not in name:
        rows[0]["document_url"] = FR_OLD + name.replace(".pdf", "-x.pdf")
        native[0] = _native("fr", FR_OLD + name, date(2020, 12, 2))
    c = _report("fr", native, rows)[1]
    if c:
        assert "revised-file" in c[0]["date_guard"]


@pytest.mark.parametrize("name", ["review-of-banks.pdf", "wp-779.pdf", "dev2-model.pdf"])
def test_revision_pattern_does_not_match_plain_names(name):
    import re
    assert not re.search(MigrateGuards().revised_pattern, name, re.I)


def test_title_match_with_numberless_native_file_allowed_outside_fr_se():
    # us: a FEDS appendix PDF has no number; the title tier stays usable
    t = "Some FEDS Paper"
    native = [_native("us", "https://www.federalreserve.gov/econres/feds/files/2018043ta.pdf",
                      date(2018, 6, 7), title=t)]
    rows = [{"doc_id": "us1", "source_code": "us", "doc_type": "D1", "date": "2018-06-01",
             "document_url": "https://www.federalreserve.gov/econres/feds/files/2018043pap.pdf",
             "source_url": "https://ideas.repec.org/p/fip/fedgfe/2018-43.html", "title": t}]
    from cb_corpus.sources.fed_wp import fed_key_from_url
    if fed_key_from_url(native[0].document_url) is not None:
        pytest.skip("native URL carries a key")
    summary, changes = _report("us", native, rows)
    assert summary["title_number_mismatch"] == 0 and len(changes) == 1


def test_guarded_row_csv_precision_is_the_rows():
    url = FR_NEW + "2025-09/WP592.pdf"
    native = [_native("fr", url, date(2025, 9, 22))]
    rows = [_row("fr", "x592", url, "2016-01-01", 592, precision="month")]
    c = _one(_report("fr", native, rows)[1])
    assert c["date_guard"] and c["date_precision"] == "month"


def test_cli_defaults_come_from_guards(monkeypatch):
    from cb_corpus import cli
    seen = {}
    monkeypatch.setattr(wp_migrate, "run_wp_migrate", lambda **kw: seen.update(kw))
    cli.main(["wp-migrate", "--banks", "fr", "--seq-window", "3", "--max-upload-gap-months", "2"])
    g, d = seen["guards"], MigrateGuards()
    assert (g.max_earlier_days, g.max_later_days, g.seq_max_days) == \
        (d.max_earlier_days, d.max_later_days, d.seq_max_days)
    assert g.seq_window == 3 and g.max_upload_gap_months == 2


# ---- second review ------------------------------------------------------

def test_de_title_match_across_new_year_is_kept():
    # DP 57: RePEc handle says 2018, the Bundesbank file is dated 2019-01-28
    t = "A Year-End Discussion Paper"
    native = [_native("de", "https://www.bundesbank.de/resource/blob/1/a/B/2019-01-28-dkp-57-data.pdf",
                      date(2019, 1, 28), title=t)]
    rows = [{"doc_id": "de57", "source_code": "de", "doc_type": "D1", "date": "2019-01-01",
             "document_url": "https://www.econstor.eu/bitstream/10419/1/1/dp.pdf",
             "source_url": "https://ideas.repec.org/p/zbw/bubdps/572018.html", "title": t}]
    summary, changes = _report("de", native, rows)
    assert summary["title_number_mismatch"] == 0 and _one(changes)["new_date"] == "2019-01-28"


def test_de_title_match_two_years_apart_is_refused():
    t = "Same Title Other Paper"
    native = [_native("de", "https://www.bundesbank.de/resource/blob/1/a/B/2020-03-02-dkp-57-data.pdf",
                      date(2020, 3, 2), title=t)]
    rows = [{"doc_id": "de57b", "source_code": "de", "doc_type": "D1", "date": "2018-01-01",
             "document_url": "https://www.econstor.eu/bitstream/10419/1/1/dp.pdf",
             "source_url": "https://ideas.repec.org/p/zbw/bubdps/572018.html", "title": t}]
    summary, changes = _report("de", native, rows)
    assert changes == [] and summary["title_number_mismatch"] == 1


def test_unknown_excluded_doc_id_stops_a_write(tmp_path, monkeypatch):
    monkeypatch.setitem(wp_migrate._NATIVE, "fr", lambda fetcher: iter([]))
    cfg = Config(data_dir=tmp_path)
    Storage(cfg)
    cfg.manifest_path.write_text(json.dumps(
        _row("fr", "real", FR_OLD + "wp1.pdf", "2001-01-01", 1)) + "\n")
    g = MigrateGuards(exclude_doc_ids=frozenset({"real", "typo"}))
    with pytest.raises(ValueError, match="typo"):
        wp_migrate.run_wp_migrate(bank_codes=["fr"], write=True, config=cfg, guards=g)
    wp_migrate.run_wp_migrate(bank_codes=["fr"], write=False, config=cfg, guards=g)  # dry run: warns


def test_cli_seq_window_must_be_positive():
    from cb_corpus import cli
    with pytest.raises(SystemExit):
        cli.main(["wp-migrate", "--seq-window", "0"])
