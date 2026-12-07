"""
Report of a comparison window (SPEC §7), per pair and series: deviation from
the production Oracle and from the independent reference, freshness, operator
and source coverage, withheld intervals, cost per operator and manipulation
cost. Raw figures only: the freshness and deviation limits of the
January–February 2027 run are agreed separately.
"""

import csv
import io
import itertools
import math
import sqlite3
import statistics

from dataclasses import asdict, dataclass, fields
from typing import Dict, List, Optional, Sequence

from validator_comparator.manipulation import THRESHOLDS

STRK = 10**18


def percentile(values: Sequence[float], q: float) -> Optional[float]:
    """Nearest-rank percentile, None without values."""
    if not values:
        return None
    ranked = sorted(values)
    return ranked[max(0, math.ceil(q * len(ranked)) - 1)]


@dataclass
class SeriesRow:
    pair: str
    series: str
    samples: int
    valid_pct: float
    withheld_pct: float
    stale_pct: float
    not_valid_intervals: int
    longest_not_valid_min: float
    dev_production_p50: Optional[float]
    dev_production_p99: Optional[float]
    dev_reference_p50: Optional[float]
    dev_reference_p99: Optional[float]
    operators_p50: Optional[float]
    operators_min: Optional[int]
    sources_p50: Optional[float]
    sources_min: Optional[int]
    manipulation: Dict[float, Dict[str, Optional[float]]]


@dataclass
class PairRow:
    pair: str
    samples: int
    age_p50_s: Optional[float]
    age_p99_s: Optional[float]
    age_max_s: Optional[int]


@dataclass
class FeeRow:
    operator: str
    pushes: int
    total_strk: float
    per_push_strk: float
    per_day_strk: float


@dataclass
class Report:
    start: int
    end: int
    pairs: List[PairRow]
    series: List[SeriesRow]
    fees: List[FeeRow]


def _not_valid_runs(rows, interval_s: int) -> List[float]:
    """Durations in minutes of consecutive non-VALID samples."""
    runs, start, last = [], None, None
    for ts, status in rows:
        if status != "VALID":
            if start is None or ts - last > 2 * interval_s:
                if start is not None:
                    runs.append((last - start + interval_s) / 60)
                start = ts
            last = ts
        elif start is not None:
            runs.append((last - start + interval_s) / 60)
            start = None
    if start is not None:
        runs.append((last - start + interval_s) / 60)
    return runs


def build_report(
    db: sqlite3.Connection, start: int, end: int, interval_s: int = 60
) -> Report:
    window = (start, end)
    series_rows = []
    query = (
        "SELECT s.pair, s.series, s.ts, s.status, s.price, s.operators, s.sources, "
        "p.production, p.reference FROM series_samples s JOIN pair_samples p "
        "ON p.ts = s.ts AND p.pair = s.pair WHERE s.ts BETWEEN ? AND ? "
        "ORDER BY s.pair, s.series, s.ts"
    )
    grouped = itertools.groupby(db.execute(query, window), key=lambda r: r[:2])
    for (pair, series), group in grouped:
        rows = list(group)
        n = len(rows)
        valid = [r for r in rows if r[3] == "VALID"]

        def pct(status: str) -> float:
            return 100 * sum(r[3] == status for r in rows) / n

        def deviations(column: int) -> List[float]:
            return [abs(r[4] - r[column]) / r[column] for r in valid if r[column]]

        runs = _not_valid_runs([(r[2], r[3]) for r in rows], interval_s)
        series_rows.append(
            SeriesRow(
                pair=pair,
                series=series,
                samples=n,
                valid_pct=pct("VALID"),
                withheld_pct=pct("WITHHELD"),
                stale_pct=pct("STALE"),
                not_valid_intervals=len(runs),
                longest_not_valid_min=max(runs, default=0.0),
                dev_production_p50=percentile(deviations(7), 0.5),
                dev_production_p99=percentile(deviations(7), 0.99),
                dev_reference_p50=percentile(deviations(8), 0.5),
                dev_reference_p99=percentile(deviations(8), 0.99),
                operators_p50=percentile([r[5] for r in valid], 0.5),
                operators_min=min((r[5] for r in valid), default=None),
                sources_p50=percentile([r[6] for r in valid], 0.5),
                sources_min=min((r[6] for r in valid), default=None),
                manipulation=_manipulation(db, pair, series, window),
            )
        )

    pairs = []
    for pair, group in itertools.groupby(
        db.execute(
            "SELECT pair, newest_age_s FROM pair_samples WHERE ts BETWEEN ? AND ? "
            "ORDER BY pair",
            window,
        ),
        key=lambda r: r[0],
    ):
        rows = list(group)
        ages = [r[1] for r in rows if r[1] is not None]
        pairs.append(
            PairRow(
                pair,
                len(rows),
                percentile(ages, 0.5),
                percentile(ages, 0.99),
                max(ages, default=None),
            )
        )

    days = max((end - start) / 86400, 1 / 1440)
    fees = []
    by_operator = itertools.groupby(
        db.execute(
            "SELECT operator, fee_fri FROM fees WHERE ts BETWEEN ? AND ? "
            "ORDER BY operator",
            window,
        ),
        key=lambda r: r[0],
    )
    for operator, group in by_operator:
        paid = [int(r[1]) / STRK for r in group]
        fees.append(
            FeeRow(
                operator, len(paid), sum(paid), statistics.mean(paid), sum(paid) / days
            )
        )
    return Report(start, end, pairs, series_rows, fees)


def _manipulation(db, pair: str, series: str, window) -> Dict:
    out = {}
    for threshold in THRESHOLDS:
        rows = db.execute(
            "SELECT operators, stake_share FROM manipulation_samples "
            "WHERE pair = ? AND series = ? AND threshold = ? AND ts BETWEEN ? AND ?",
            (pair, series, threshold, *window),
        ).fetchall()
        operators = [r[0] for r in rows if r[0] is not None]
        stakes = [r[1] for r in rows if r[1] is not None]
        out[threshold] = {
            "operators_min": min(operators, default=None),
            "operators_p50": percentile(operators, 0.5),
            "stake_share_min": min(stakes, default=None),
        }
    return out


def _fmt(value, pct: bool = False) -> str:
    if value is None:
        return "-"
    if pct:
        return f"{value * 100:.3f}%"
    if isinstance(value, float):
        return f"{value:.4g}"
    return str(value)


def to_markdown(report: Report) -> str:
    out = io.StringIO()
    w = out.write
    w("# Validator publishing pilot: aggregation comparison\n\n")
    w(f"Window: {report.start} to {report.end} (unix seconds, block time).\n\n")
    w("## Freshness\n\n")
    for p in report.pairs:
        w(
            f"- **{p.pair}**: {p.samples} samples, newest entry age p50 "
            f"{_fmt(p.age_p50_s)} s, p99 {_fmt(p.age_p99_s)} s, max {_fmt(p.age_max_s)} s\n"
        )
    for pair, rows in itertools.groupby(report.series, key=lambda r: r.pair):
        w(f"\n## {pair}\n")
        for r in rows:
            w(f"\n### {r.series}\n\n")
            w(
                f"- status: {r.valid_pct:.2f}% valid, {r.withheld_pct:.2f}% withheld, "
                f"{r.stale_pct:.2f}% stale over {r.samples} samples\n"
            )
            w(
                f"- not valid: {r.not_valid_intervals} intervals, longest "
                f"{r.longest_not_valid_min:.0f} min\n"
            )
            w(
                f"- deviation from production: p50 {_fmt(r.dev_production_p50, True)}, "
                f"p99 {_fmt(r.dev_production_p99, True)}\n"
            )
            w(
                f"- deviation from the independent reference: p50 "
                f"{_fmt(r.dev_reference_p50, True)}, p99 {_fmt(r.dev_reference_p99, True)}\n"
            )
            w(
                f"- coverage: operators p50 {_fmt(r.operators_p50)} (min "
                f"{_fmt(r.operators_min)}), sources p50 {_fmt(r.sources_p50)} "
                f"(min {_fmt(r.sources_min)})\n"
            )
            for threshold, cost in r.manipulation.items():
                w(
                    f"- manipulation cost to move it by {threshold * 100:g}%: "
                    f"{_fmt(cost['operators_min'])} operators at least (p50 "
                    f"{_fmt(cost['operators_p50'])}), "
                    f"{_fmt(cost['stake_share_min'], True)} of staking power at least\n"
                )
    w("\n## Cost per operator\n\n")
    if not report.fees:
        w("No push fee recorded.\n")
    for f in report.fees:
        w(
            f"- `{f.operator}`: {f.pushes} pushes, {f.total_strk:.4f} STRK, "
            f"{f.per_push_strk:.4f} STRK per push, {f.per_day_strk:.4f} STRK per day\n"
        )
    return out.getvalue()


def to_csv(report: Report) -> str:
    out = io.StringIO()
    scalar = [f.name for f in fields(SeriesRow) if f.name != "manipulation"]
    extra = [
        f"manipulation_{t * 100:g}pct_{k}"
        for t in THRESHOLDS
        for k in ("operators_min", "operators_p50", "stake_share_min")
    ]
    writer = csv.writer(out)
    writer.writerow(scalar + extra)
    for row in report.series:
        values = asdict(row)
        writer.writerow(
            [values[k] for k in scalar]
            + [
                row.manipulation[t][k]
                for t in THRESHOLDS
                for k in ("operators_min", "operators_p50", "stake_share_min")
            ]
        )
    return out.getvalue()
