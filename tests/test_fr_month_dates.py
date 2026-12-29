"""`fr-month-dates`: stored Banque de France placeholder days become `month`."""
from __future__ import annotations

import csv
import json

import pytest

from cb_corpus import cli, fr_month_dates as fmd
from cb_corpus.config import Config

LEGACY = "https://publications.banque-france.fr"
NEW = "https://www.banque-france.fr"


def _row(n, day, *, suffix="", **over):
    row = {"corpus": "central-bank", "source_code": "fr", "doc_type": "D1", "title": f"WP {n}",
           "document_url": f"{LEGACY}/sites/default/files/working-paper_{n}_2016.pdf",
           "source_url": f"https://ideas.repec.org/p/bfr/banfra/{n}.html", "date": day,
           "language": "en", "provenance": "repec_discovery", "mime_type": "application/pdf",
           "sha256": f"{n:064d}", "local_path": f"raw/fr/D1/{day[:4]}/d{n}{suffix}.pdf",
           "html_path": None, "doc_id": f"d{n}{suffix}", "year": int(day[:4]),
           "date_precision": "day", "date_source": "bank_site"}
    row.update(over)
    return row


#: 2016 as stored: a run of month ends (597 on two rows, 592 absent), real
#: days around two lone month ends, a run of 1sts.
Y2016 = [_row(591, "2016-04-30"), _row(593, "2016-05-31"), _row(597, "2016-06-30"),
         _row(597, "2016-06-30", suffix="b"), _row(600, "2016-09-27"), _row(603, "2016-09-30"),
         _row(604, "2016-10-30"), _row(605, "2016-10-31"), _row(606, "2016-11-01"),
         _row(607, "2016-11-01"), _row(608, "2016-11-01"), _row(611, "2016-12-16")]
MONTH_2016 = {"d591", "d593", "d597", "d597b", "d606", "d607", "d608"}


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = Config(data_dir=tmp_path / "data")
    c.manifest_dir.mkdir(parents=True)
    monkeypatch.setattr(cli, "Config", lambda: c)
    return c


def _store(cfg, rows, bank="fr"):
    cfg.manifest_file(bank).write_text("".join(json.dumps(r) + "\n" for r in rows))


def _read(cfg, bank="fr"):
    return [json.loads(l) for l in cfg.manifest_file(bank).read_text().splitlines()]


def _relabelled(rows, **kw):
    return {x["doc_id"] for x in fmd.plan_relabels(rows, **kw) if x["outcome"] == "would-relabel"}


def test_dry_run_reports_and_writes_nothing_in_the_manifest(cfg, capsys):
    _store(cfg, Y2016)
    before = cfg.manifest_file("fr").read_bytes()
    assert cli.main(["fr-month-dates"]) == 0
    assert cfg.manifest_file("fr").read_bytes() == before
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] and out["counts"] == {"would-relabel": 7, "kept-isolated": 2}
    assert out["by_year"] == {"2016": 7}
    with open(out["csv_path"], newline="") as fh:
        lines = {x["doc_id"]: x for x in csv.DictReader(fh)}
    assert set(lines) == MONTH_2016 | {"d603", "d605"}
    assert (lines["d593"]["old_date"], lines["d593"]["new_date"], lines["d593"]["group"]) == (
        "2016-05-31", "2016-05-01", "run-end")
    assert lines["d606"]["group"] == "run-first"
    assert lines["d603"]["outcome"] == "kept-isolated"


def test_write_touches_date_and_precision_only_and_is_idempotent(cfg, capsys):
    _store(cfg, Y2016)
    assert cli.main(["fr-month-dates", "--write"]) == 0
    for old, new in zip(Y2016, _read(cfg)):
        want = dict(old)
        if old["doc_id"] in MONTH_2016:
            want.update(date=old["date"][:8] + "01", date_precision="month")
        assert new == want and list(new) == list(old)
    after = cfg.manifest_file("fr").read_bytes()
    capsys.readouterr()
    assert cli.main(["fr-month-dates", "--write"]) == 0
    assert json.loads(capsys.readouterr().out)["counts"] == {"kept-isolated": 2}
    assert cfg.manifest_file("fr").read_bytes() == after


def _report(path):
    with open(path, newline="") as fh:
        return {x["doc_id"]: (x["old_date"], x["outcome"]) for x in csv.DictReader(fh)}


def test_the_report_of_the_write_survives_the_check_after_it(cfg, capsys):
    """The documented sequence (dry run, --write, then again): the report with
    the `relabelled` lines is the only list of the old days."""
    _store(cfg, Y2016)
    first = cfg.reports_dir / "fr_month_dates.csv"
    paths = []
    for args in ([], ["--write"], [], ["--write"]):
        assert cli.main(["fr-month-dates", *args]) == 0
        paths.append(json.loads(capsys.readouterr().out)["csv_path"])
    second = cfg.reports_dir / "fr_month_dates-2.csv"
    # the dry run's report is replaced, so is the one of a check
    assert paths == [str(first), str(first), str(second), str(second)]
    old = {r["doc_id"]: r["date"] for r in Y2016}
    lines = _report(first)
    assert {d for d, (_, outcome) in lines.items() if outcome == "relabelled"} == MONTH_2016
    assert all(day == old[d] for d, (day, _) in lines.items())
    assert _report(second) == {d: (old[d], "kept-isolated") for d in ("d603", "d605")}


def test_a_later_write_keeps_every_earlier_report(cfg, tmp_path):
    """Also with --csv: a row relabelled by a second --write (another one had
    changed it in between) gets its own report."""
    out = tmp_path / "mine.csv"
    for days in (["2016-01-31"] * 3, ["2015-05-31"] * 3):
        _store(cfg, [_row(n, day) for n, day in enumerate(days, 1)])
        fmd.run_fr_month_dates(cfg, write=True, csv_path=str(out))
    assert _report(out)["d1"] == ("2016-01-31", "relabelled")
    assert _report(tmp_path / "mine-2.csv")["d1"] == ("2015-05-31", "relabelled")
    assert fmd.run_fr_month_dates(cfg, csv_path=str(out))["csv_path"] == str(
        tmp_path / "mine-3.csv")


def test_second_run_does_not_extend_a_relabelled_run(cfg):
    """A lone 1st after a run of month ends: once the run is on the 1st too,
    the lone paper must not join it."""
    _store(cfg, [_row(1, "2016-03-31"), _row(2, "2016-03-31"), _row(3, "2016-04-30"),
                 _row(4, "2016-05-01"), _row(5, "2016-05-12")])
    for _ in range(2):
        fmd.run_fr_month_dates(cfg, write=True)
        assert [(r["date"], r["date_precision"]) for r in _read(cfg)] == [
            ("2016-03-01", "month"), ("2016-03-01", "month"), ("2016-04-01", "month"),
            ("2016-05-01", "day"), ("2016-05-12", "day")]


def test_year_with_two_kinds_of_placeholder_and_no_real_day():
    rows = [_row(437, "2013-07-31"), _row(438, "2013-08-01"), _row(465, "2013-12-31")]
    assert _relabelled(rows) == {"d437", "d438", "d465"}
    # each year is its own page: a real day of 2014 says nothing about 2013
    assert _relabelled([*rows, _row(470, "2014-01-15")]) == {"d437", "d438", "d465"}


def test_rows_dated_by_another_source_are_left_alone():
    first = "2020-07-01"
    for over in ({"date_source": "pdf_meta"}, {"date_source": "repec"}, {"doc_type": "D2"},
                 {"source_code": "se"}, {"date_precision": "month"},
                 {"alt_source_urls": [f"{NEW}/en/publications-and-statistics/publications/x"]},
                 {"alt_urls": [f"{NEW}/system/files/2023-01/wp772.pdf"]},
                 {"document_url": f"{NEW}/system/files/2023-01/wp772.pdf"}):
        assert fmd.plan_relabels([_row(772, first, **over)]) == [], over


def test_a_new_site_day_is_a_real_day_for_the_rule():
    """It proves days are stated that year, and it ends a run."""
    new = _row(3, "2020-07-01", alt_urls=[f"{NEW}/system/files/2020-07/wp3.pdf"])
    assert _relabelled([_row(1, "2020-06-01"), _row(2, "2020-06-01"), new,
                        _row(4, "2020-07-01"), _row(5, "2020-07-01")]) == set()


def test_number_comes_from_the_repec_page_first():
    """A file name starting with another number must not misplace the paper."""
    odd = _row(607, "2016-11-01", document_url=f"{LEGACY}/sites/default/files/2016_wp607.pdf")
    assert _relabelled([_row(606, "2016-11-01"), odd, _row(608, "2016-11-01"),
                        _row(611, "2016-12-16")]) == {"d606", "d607", "d608"}


def test_min_run_option(cfg, capsys):
    _store(cfg, Y2016)
    assert cli.main(["fr-month-dates", "--min-run", "4"]) == 0
    assert "would-relabel" not in json.loads(capsys.readouterr().out)["counts"]
    assert cli.main(["fr-month-dates", "--min-run", "1"]) == 1


@pytest.mark.parametrize("change", [{"date": "2016-04-12"}, {"date_precision": "month"},
                                    {"date_source": "pdf_meta"}])
def test_row_changed_during_the_run_is_left_and_exits_3(cfg, monkeypatch, capsys, change):
    _store(cfg, Y2016)
    real = fmd.merge_rows_locked

    def late(cfg_, merges):
        rows = _read(cfg)
        rows[0].update(change)
        _store(cfg, rows)
        return real(cfg_, merges)
    monkeypatch.setattr(fmd, "merge_rows_locked", late)
    assert cli.main(["fr-month-dates", "--write"]) == 3
    assert json.loads(capsys.readouterr().out)["counts"]["row-changed"] == 1
    assert _read(cfg)[0] == {**Y2016[0], **change}
