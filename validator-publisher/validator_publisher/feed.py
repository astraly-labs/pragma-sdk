"""
The rules of the pilot feed (SPEC §5.5), shared by `feed-status` and every
series of the comparator (SPEC §7). The pilot Oracle runs the production class
unchanged: it returns a median whatever the number of sources, and only drops
entries an hour older than the newest one. So:

- only entries of operators Pragma approved and the registry holds ACTIVE,
  on sources it allows and that quote the pair (`PAIR_SOURCES`), count: the
  Oracle checks the registry when an entry is published, not when it is
  read, so a revoked operator's last entries would otherwise stay in the
  median for up to an hour;
- only entries younger than MAX_ENTRY_AGE_S count, the newest per operator
  and market. With none the feed is STALE;
- an operator's price is the median of its own markets, when it has at least
  MIN_SOURCES_PER_PAIR of them. The source of an entry is a label its
  publisher writes, which nothing verifies: made-up labels only help reach
  that bar;
- every series is WITHHELD below MIN_OPERATORS_PER_PAIR contributing operators.

`feed-status` checks the feed with the operator-based series. It is the
pilot's health check, not a selected aggregation: the comparator reports the
four series side by side.
"""

import collections
import statistics

from dataclasses import dataclass
from enum import StrEnum
from typing import Dict, FrozenSet, List, Mapping, Optional, Set

from validator_publisher.chain import OracleSpotEntry, PilotChain
from validator_publisher.deployments import approved_operators, pair_sources
from validator_publisher.source_coverage import MIN_SOURCES_PER_PAIR

# Operators push at least every time_difference (1800 s by default); the
# margin covers the listener poll and the transaction inclusion.
MAX_ENTRY_AGE_S = 2400
MIN_OPERATORS_PER_PAIR = 3
MIN_VOTERS_PER_PAIR = MIN_OPERATORS_PER_PAIR
STATUS_ACTIVE = "ACTIVE"
# capped stake-weighted series, SPEC §11
STAKE_CAP = 0.05


class FeedStatus(StrEnum):
    VALID = "VALID"
    WITHHELD = "WITHHELD"
    STALE = "STALE"


class WithheldReason(StrEnum):
    VOTERS = "voters"
    SOURCES = "sources"


class Series(StrEnum):
    PER_SOURCE = "per_source"
    OPERATOR_BASED = "operator_based"
    STAKE_WEIGHTED = "stake_weighted"
    CAPPED_STAKE_WEIGHTED = "capped_stake_weighted"


@dataclass(frozen=True)
class PairSnapshot:
    pair: str
    entries: List[OracleSpotEntry]
    now: int
    decimals: int
    active_publishers: Set[int]
    approved_publishers: FrozenSet[int]
    allowed_sources: Set[int]


@dataclass(frozen=True)
class Selection:
    # newest fresh price per operator and market
    markets: Dict[int, Dict[int, int]]
    newest: Optional[int]
    # entries of operators Pragma has not approved
    unapproved: int
    # entries of inactive operators, disallowed sources or sources off the pair
    excluded: int


def select_entries(
    entries: List[OracleSpotEntry],
    now: int,
    active_publishers: Set[int],
    approved_publishers: FrozenSet[int],
    allowed_sources: Set[int],
    max_age_s: int = MAX_ENTRY_AGE_S,
) -> Selection:
    approved = [e for e in entries if e.publisher in approved_publishers]
    eligible = [
        e
        for e in approved
        if e.publisher in active_publishers and e.source in allowed_sources
    ]
    markets: Dict[int, Dict[int, int]] = collections.defaultdict(dict)
    for entry in sorted(eligible, key=lambda e: e.timestamp):
        if now - entry.timestamp <= max_age_s:
            markets[entry.publisher][entry.source] = entry.price
    return Selection(
        markets=dict(markets),
        newest=max((e.timestamp for e in eligible), default=None),
        unapproved=len(entries) - len(approved),
        excluded=len(approved) - len(eligible),
    )


def operator_prices(
    markets: Mapping[int, Mapping[int, int]], min_markets: int = MIN_SOURCES_PER_PAIR
) -> Dict[int, float]:
    return {
        operator: statistics.median(prices.values())
        for operator, prices in markets.items()
        if len(prices) >= min_markets
    }


def weighted_median(values: Mapping[int, float], weights: Mapping[int, float]) -> float:
    """Median of `values` where each key counts for its weight; with the
    cumulative weight exactly at half, the two middle values are averaged, as
    an unweighted median does."""
    ranked = sorted((values[k], weights[k]) for k in values)
    half = sum(w for _, w in ranked) / 2
    cumulative = 0.0
    for i, (value, weight) in enumerate(ranked):
        cumulative += weight
        if cumulative == half:
            return (value + ranked[i + 1][0]) / 2
        if cumulative > half:
            return value
    raise ValueError("no positive weight")


@dataclass(frozen=True)
class SeriesValue:
    series: Series
    status: FeedStatus
    # raw, in 10**decimals units
    value: Optional[float]
    operators: int
    sources: int
    withheld_reason: Optional[WithheldReason] = None


def _value(
    series: Series,
    selection: Selection,
    value: Optional[float],
    operators: int,
    sources: int,
    min_operators: int,
    min_sources: int = 0,
) -> SeriesValue:
    if not selection.markets:
        return SeriesValue(series, FeedStatus.STALE, None, operators, sources)
    if operators < min_operators:
        reason = WithheldReason.VOTERS
    elif sources < min_sources:
        reason = WithheldReason.SOURCES
    else:
        return SeriesValue(series, FeedStatus.VALID, value, operators, sources)
    return SeriesValue(series, FeedStatus.WITHHELD, None, operators, sources, reason)


def per_source(
    selection: Selection,
    min_operators: int = MIN_OPERATORS_PER_PAIR,
    min_sources: int = MIN_SOURCES_PER_PAIR,
) -> SeriesValue:
    """The production Oracle's aggregation on the selected entries: a median
    per source across operators, then a median across sources."""
    by_source: Dict[int, List[int]] = collections.defaultdict(list)
    for prices in selection.markets.values():
        for source, price in prices.items():
            by_source[source].append(price)
    medians = [statistics.median(prices) for prices in by_source.values()]
    return _value(
        Series.PER_SOURCE,
        selection,
        statistics.median(medians) if medians else None,
        operators=len(selection.markets),
        sources=len(by_source),
        min_operators=min_operators,
        min_sources=min_sources,
    )


def _sources(selection: Selection, operators) -> int:
    return len({s for o in operators for s in selection.markets[o]})


def operator_based(
    selection: Selection,
    min_operators: int = MIN_OPERATORS_PER_PAIR,
    min_markets: int = MIN_SOURCES_PER_PAIR,
) -> SeriesValue:
    prices = operator_prices(selection.markets, min_markets)
    return _value(
        Series.OPERATOR_BASED,
        selection,
        statistics.median(prices.values()) if prices else None,
        operators=len(prices),
        sources=_sources(selection, prices),
        min_operators=min_operators,
    )


def stake_weighted(
    selection: Selection,
    weights: Mapping[int, float],
    cap: Optional[float] = None,
    min_operators: int = MIN_OPERATORS_PER_PAIR,
    min_markets: int = MIN_SOURCES_PER_PAIR,
) -> SeriesValue:
    """`weights` are shares of the protocol staking power (SPEC §7); with a
    cap, no operator counts for more than `cap` of it."""
    prices = operator_prices(selection.markets, min_markets)
    capped = {
        o: weights.get(o, 0.0) if cap is None else min(weights.get(o, 0.0), cap)
        for o in prices
    }
    weighted = {o: p for o, p in prices.items() if capped[o] > 0}
    return _value(
        Series.STAKE_WEIGHTED if cap is None else Series.CAPPED_STAKE_WEIGHTED,
        selection,
        weighted_median(weighted, capped) if weighted else None,
        operators=len(weighted),
        sources=_sources(selection, weighted),
        min_operators=min_operators,
    )


def all_series(
    selection: Selection, weights: Mapping[int, float], cap: float = STAKE_CAP
) -> List[SeriesValue]:
    return [
        per_source(selection),
        operator_based(selection),
        stake_weighted(selection, weights),
        stake_weighted(selection, weights, cap=cap),
    ]


@dataclass(frozen=True)
class FeedReading:
    pair: str
    status: FeedStatus
    price: Optional[float]
    voters: int
    markets: int
    newest_age_s: Optional[int]
    # approved operators with fresh entries on too few markets to vote
    non_voting: int = 0
    # entries of operators Pragma has not approved
    unapproved: int = 0
    # entries of inactive operators, disallowed sources or sources off the pair
    excluded: int = 0
    withheld_reason: Optional[WithheldReason] = None


def read_feed(
    pair: str,
    entries: List[OracleSpotEntry],
    now: int,
    decimals: int,
    active_publishers: Set[int],
    approved_publishers: FrozenSet[int],
    allowed_sources: Set[int],
    max_age_s: int = MAX_ENTRY_AGE_S,
    min_markets: int = MIN_SOURCES_PER_PAIR,
    min_voters: int = MIN_VOTERS_PER_PAIR,
) -> FeedReading:
    selection = select_entries(
        entries,
        now,
        active_publishers,
        approved_publishers,
        allowed_sources,
        max_age_s,
    )
    reading = operator_based(selection, min_voters, min_markets)
    return FeedReading(
        pair=pair,
        status=reading.status,
        price=None if reading.value is None else reading.value / 10**decimals,
        voters=reading.operators,
        markets=reading.sources,
        # an entry stamped in the future is as fresh as it gets
        newest_age_s=None
        if selection.newest is None
        else max(0, now - selection.newest),
        non_voting=len(selection.markets) - reading.operators,
        unapproved=selection.unapproved,
        excluded=selection.excluded,
        withheld_reason=reading.withheld_reason,
    )


async def pair_snapshot(chain: PilotChain, pair: str) -> PairSnapshot:
    entries = await chain.spot_entries(pair)
    approved = approved_operators(chain.network)
    return PairSnapshot(
        pair=pair,
        entries=entries,
        now=await chain.block_timestamp(),
        decimals=await chain.decimals(pair),
        # the registry status is only read for approved operators
        active_publishers={
            publisher
            for publisher in {e.publisher for e in entries} & approved
            if await chain.publisher_status(publisher) == STATUS_ACTIVE
        },
        approved_publishers=approved,
        allowed_sources=set(await chain.allowed_sources()) & pair_sources(pair),
    )


async def read_pilot_feed(
    chain: PilotChain,
    pair: str,
    max_age_s: int = MAX_ENTRY_AGE_S,
    min_voters: int = MIN_VOTERS_PER_PAIR,
) -> FeedReading:
    snapshot = await pair_snapshot(chain, pair)
    return read_feed(
        pair,
        snapshot.entries,
        now=snapshot.now,
        decimals=snapshot.decimals,
        active_publishers=snapshot.active_publishers,
        approved_publishers=snapshot.approved_publishers,
        allowed_sources=snapshot.allowed_sources,
        max_age_s=max_age_s,
        min_voters=min_voters,
    )
