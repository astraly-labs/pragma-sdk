import csv
import io

import pytest

from click.testing import CliRunner

from validator_publisher.feed import FeedStatus, Series, SeriesValue

from validator_comparator.chain import Push
from validator_comparator.cli import cli
from validator_comparator.manipulation import Cost
from validator_comparator.report import (
    _not_valid_runs,
    build_report,
    percentile,
    to_csv,
    to_markdown,
)
from validator_comparator.store import Store

DAY = 1_798_761_600  # 2027-01-01 UTC


def _series(status, value, operators=3, sources=4):
    return [
        SeriesValue(s, FeedStatus(status), value, operators, sources) for s in Series
    ]


@pytest.fixture
def store(tmp_path):
    store = Store(str(tmp_path / "c.sqlite"))
    samples = [
        (0, "VALID", 100 * 10**8, 101.0, 100.0),
        (60, "VALID", 102 * 10**8, 101.0, None),
        (120, "WITHHELD", None, 101.0, 100.0),
        (180, "WITHHELD", None, 101.0, 100.0),
        (240, "VALID", 100 * 10**8, None, 100.0),
    ]
    for offset, status, value, production, reference in samples:
        store.add_pair_sample(
            ts=DAY + offset,
            pair="BTC/USD",
            decimals=8,
            newest_age_s=offset + 30,
            unapproved=0,
            excluded=0,
            active_operators=[1, 2, 3],
            allowed_sources=[],
            stake_epoch=1,
            production=production,
            reference=reference,
            series=_series(status, value),
        )
        store.add_costs(
            DAY + offset,
            "BTC/USD",
            3,
            [Cost(Series.OPERATOR_BASED, 0.01, 2 if offset else 1, 0.1)],
        )
    store.add_fee(Push(0xA, 1, DAY + 10, 1), 2 * 10**18)
    store.add_fee(Push(0xB, 2, DAY + 70, 1), 4 * 10**18)
    store.add_fee(Push(0xC, 3, DAY - 10, 1), 10**18)
    yield store
    store.close()


def test_percentile_is_nearest_rank():
    assert percentile([], 0.5) is None
    assert percentile([3, 1, 2], 0.5) == 2
    assert percentile(list(range(1, 101)), 0.99) == 99


def test_not_valid_runs_split_on_valid_samples_and_gaps():
    rows = [(0, "WITHHELD"), (60, "STALE"), (120, "VALID"), (180, "WITHHELD")]
    assert _not_valid_runs(rows, 60) == [2.0, 1.0]
    assert _not_valid_runs([(0, "WITHHELD"), (600, "WITHHELD")], 60) == [1.0, 1.0]


def test_report_per_series(store):
    report = build_report(store.db, DAY, DAY + 86399)
    row = next(r for r in report.series if r.series == "operator_based")
    assert (row.samples, row.valid_pct, row.withheld_pct) == (5, 60.0, 40.0)
    assert (row.not_valid_intervals, row.longest_not_valid_min) == (1, 2.0)
    # 100 vs 101 and 102 vs 101; the sample without production is skipped
    assert row.dev_production_p50 == pytest.approx(1 / 101)
    assert row.dev_reference_p99 == 0
    assert (row.operators_min, row.sources_p50) == (3, 4)
    assert row.manipulation[0.01] == {
        "operators_min": 1,
        "operators_p50": 2,
        "stake_share_min": 0.1,
    }
    assert report.pairs[0].age_max_s == 270
    # the fee before the window is left out
    (fee,) = report.fees
    assert (fee.operator, fee.pushes, fee.total_strk) == ("0x1", 2, 6.0)
    assert fee.per_push_strk == 3.0


def test_markdown_and_csv(store):
    report = build_report(store.db, DAY, DAY + 86399)
    text = to_markdown(report)
    assert "### operator_based" in text
    assert "manipulation cost to move it by 1%: 1 operators at least" in text
    rows = list(csv.DictReader(io.StringIO(to_csv(report))))
    assert len(rows) == len(Series)
    assert rows[0]["pair"] == "BTC/USD"
    assert "manipulation_5pct_operators_min" in rows[0]


def test_report_command_reads_the_database_read_only(store, tmp_path):
    db = store.db.execute("PRAGMA database_list").fetchone()[2]
    out = tmp_path / "out"
    result = CliRunner().invoke(
        cli,
        [
            "report",
            "--db",
            db,
            "--from",
            "2027-01-01",
            "--to",
            "2027-01-02",
            "--out",
            str(out),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "4 series over 1 pairs" in result.output
    assert (out / "report.md").exists() and (out / "series.csv").exists()
    bad = CliRunner().invoke(
        cli,
        ["report", "--db", db, "--from", "2027-01-02", "--to", "2027-01-01"]
        + ["--out", str(out)],
    )
    assert bad.exit_code != 0
