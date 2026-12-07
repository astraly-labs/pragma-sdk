"""
Manipulation cost (SPEC §7): the fewest operators, and the smallest share of
protocol staking power, an attacker must control to move a series by at least
X% from its value.

The attack pool is every approved ACTIVE operator, publishing or not. A
compromised operator publishes an extreme price on every label the pair
allows: that qualifies it to vote and fills the markets others do not reach,
the label filling the per-source series is exposed to. Every subset of the
pool is tried in both directions, so the cost is exact; pools above
MAX_POOL are not evaluated.
"""

import itertools

from dataclasses import dataclass
from typing import Callable, Dict, FrozenSet, List, Mapping, Optional

from validator_publisher.feed import (
    FeedStatus,
    Selection,
    Series,
    SeriesValue,
    STAKE_CAP,
    operator_based,
    per_source,
    stake_weighted,
)

THRESHOLDS = (0.01, 0.05)
MAX_POOL = 12
# far enough that any threshold is crossed
EXTREME = 1000.0

SeriesFn = Callable[[Selection], SeriesValue]


def series_functions(weights: Mapping[int, float]) -> Dict[Series, SeriesFn]:
    return {
        Series.PER_SOURCE: per_source,
        Series.OPERATOR_BASED: operator_based,
        Series.STAKE_WEIGHTED: lambda s: stake_weighted(s, weights),
        Series.CAPPED_STAKE_WEIGHTED: lambda s: stake_weighted(
            s, weights, cap=STAKE_CAP
        ),
    }


@dataclass(frozen=True)
class Cost:
    series: Series
    threshold: float
    # None: not reachable with the whole pool
    operators: Optional[int]
    stake_share: Optional[float]


def _attacked(
    selection: Selection, attackers: FrozenSet[int], labels: FrozenSet[int], price: int
) -> Selection:
    markets = {o: m for o, m in selection.markets.items() if o not in attackers}
    markets.update({a: {label: price for label in labels} for a in attackers})
    return Selection(
        markets, selection.newest, selection.unapproved, selection.excluded
    )


def manipulation_costs(
    selection: Selection,
    pool: FrozenSet[int],
    labels: FrozenSet[int],
    weights: Mapping[int, float],
    thresholds=THRESHOLDS,
) -> List[Cost]:
    functions = series_functions(weights)
    honest = {series: fn(selection) for series, fn in functions.items()}
    targets = {
        series: reading.value
        for series, reading in honest.items()
        if reading.status == FeedStatus.VALID and reading.value
    }
    if not targets or len(pool) > MAX_POOL or not labels:
        return []
    # cheapest (operators, stake) per series and threshold
    best: Dict[tuple, List[Optional[float]]] = {
        (s, t): [None, None] for s in targets for t in thresholds
    }
    operators = sorted(pool)
    for size in range(1, len(operators) + 1):
        for attackers in map(frozenset, itertools.combinations(operators, size)):
            stake = sum(weights.get(a, 0.0) for a in attackers)
            for series, value in targets.items():
                moved = 0.0
                for factor in (EXTREME, 1 / EXTREME):
                    attacked = functions[series](
                        _attacked(selection, attackers, labels, int(value * factor))
                    )
                    if attacked.status == FeedStatus.VALID and attacked.value:
                        moved = max(moved, abs(attacked.value - value) / value)
                for threshold in thresholds:
                    if moved < threshold:
                        continue
                    cost = best[(series, threshold)]
                    if cost[0] is None:
                        cost[0] = size
                    if cost[1] is None or stake < cost[1]:
                        cost[1] = stake
    return [
        Cost(series, threshold, None if ops is None else int(ops), stake)
        for (series, threshold), (ops, stake) in best.items()
    ]
