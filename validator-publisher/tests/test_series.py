import pytest

from pragma_sdk.common.utils import str_to_felt

from validator_publisher import deployments
from validator_publisher.chain import OracleSpotEntry
from validator_publisher.deployments import PAIR_SOURCES, pair_sources
from validator_publisher.feed import (
    FeedStatus,
    Series,
    WithheldReason,
    all_series,
    operator_based,
    per_source,
    select_entries,
    stake_weighted,
    weighted_median,
)

NOW = 1_800_000_000
BTC_MARKETS = sorted(PAIR_SOURCES["BTC/USD"])
SHARED = ["BITSTAMP", "KUCOIN", "GATEIO", "HUOBI"]
UNREACHED = ["BINANCE", "OKX", "BYBIT", "LBANK", "BITGET"]


def _entries(sources, operators, price, age=60):
    return [
        OracleSpotEntry(NOW - age, str_to_felt(s), o, price)
        for s in sources
        for o in operators
    ]


def _select(entries, operators=None):
    operators = operators or {e.publisher for e in entries}
    return select_entries(
        entries,
        NOW,
        active_publishers=set(operators),
        approved_publishers=frozenset(operators),
        allowed_sources=set(pair_sources("BTC/USD")),
    )


def test_per_source_is_the_production_aggregation():
    entries = [
        *_entries(["BINANCE"], [1, 2, 3], 100),
        *_entries(["OKX"], [1, 2], 102),
        *_entries(["OKX"], [3], 90),
        *_entries(["BYBIT", "KUCOIN"], [1], 110),
    ]
    # source medians 100, 102, 110, 110
    reading = per_source(_select(entries))
    assert reading.status == FeedStatus.VALID
    assert reading.value == 106
    assert (reading.operators, reading.sources) == (3, 4)


def test_per_source_needs_four_sources_and_three_operators():
    reading = per_source(_select(_entries(SHARED[:3], [1, 2, 3], 100)))
    assert reading.status == FeedStatus.WITHHELD
    assert reading.withheld_reason == WithheldReason.SOURCES
    reading = per_source(_select(_entries(SHARED, [1, 2], 100)))
    assert reading.withheld_reason == WithheldReason.VOTERS


def test_one_operator_alone_on_the_unreached_markets_sets_the_per_source_value():
    # SPEC §9: the per-source series stays exposed to label filling, the
    # operator-based and stake-weighted series give that operator one price
    entries = _entries(SHARED, [1, 2, 3], 100) + _entries(SHARED + UNREACHED, [9], 1000)
    selection = _select(entries)
    assert per_source(selection).value == 1000
    assert operator_based(selection).value == 100
    weights = {1: 0.02, 2: 0.02, 3: 0.02, 9: 0.02}
    assert stake_weighted(selection, weights).value == 100


def test_stake_weighted_follows_the_stake():
    entries = [
        *_entries(SHARED, [1], 100),
        *_entries(SHARED, [2], 101),
        *_entries(SHARED, [3], 200),
    ]
    selection = _select(entries)
    weights = {1: 0.1, 2: 0.1, 3: 0.5}
    assert stake_weighted(selection, weights).value == 200
    capped = stake_weighted(selection, weights, cap=0.05)
    assert capped.series == Series.CAPPED_STAKE_WEIGHTED
    assert capped.value == 101


def test_splitting_stake_across_identities_adds_no_weight():
    honest = _entries(SHARED, [1], 100) + _entries(SHARED, [2], 102)
    one = _select(honest + _entries(SHARED, [3], 300))
    split = _select(honest + _entries(SHARED, [3, 4], 300))
    assert (
        stake_weighted(one, {1: 0.3, 2: 0.3, 3: 0.2}).value
        == stake_weighted(split, {1: 0.3, 2: 0.3, 3: 0.1, 4: 0.1}).value
        == 102
    )


def test_operators_without_stake_do_not_count():
    selection = _select(_entries(SHARED, [1, 2, 3], 100))
    reading = stake_weighted(selection, {1: 0.1, 2: 0.1})
    assert reading.status == FeedStatus.WITHHELD
    assert reading.operators == 2


def test_stake_weighted_needs_four_markets_per_operator():
    entries = _entries(SHARED, [1, 2], 100) + _entries(SHARED[:3], [3], 100)
    reading = stake_weighted(_select(entries), {1: 0.1, 2: 0.1, 3: 0.1})
    assert reading.status == FeedStatus.WITHHELD
    assert reading.operators == 2


@pytest.mark.parametrize(
    "values, weights, expected",
    [
        ({1: 1, 2: 2, 3: 3}, {1: 1, 2: 1, 3: 1}, 2),
        ({1: 1, 2: 2, 3: 3, 4: 4}, {1: 1, 2: 1, 3: 1, 4: 1}, 2.5),
        ({1: 1, 2: 2, 3: 3}, {1: 0.6, 2: 0.2, 3: 0.2}, 1),
        ({1: 3, 2: 1, 3: 2}, {1: 0.25, 2: 0.25, 3: 0.5}, 2),
    ],
)
def test_weighted_median(values, weights, expected):
    assert weighted_median(values, weights) == expected


def test_every_series_is_stale_without_fresh_entries():
    selection = _select(_entries(SHARED, [1, 2, 3], 100, age=10_000))
    readings = all_series(selection, {1: 0.1, 2: 0.1, 3: 0.1})
    assert [r.series for r in readings] == list(Series)
    assert {r.status for r in readings} == {FeedStatus.STALE}


def test_unapproved_and_inactive_operators_count_in_no_series():
    entries = _entries(BTC_MARKETS, [1, 2, 3], 100) + _entries(BTC_MARKETS, [7, 8], 1)
    selection = select_entries(
        entries,
        NOW,
        active_publishers={1, 2, 3, 8},
        approved_publishers=frozenset({1, 2, 3, 7}),
        allowed_sources=set(pair_sources("BTC/USD")),
    )
    weights = {o: 0.1 for o in (1, 2, 3, 7, 8)}
    for reading in all_series(selection, weights):
        assert reading.value == 100
        assert reading.operators == 3


def test_pinned_lists_load_from_the_release_file():
    lists = deployments.PILOT_LISTS
    assert set(lists["pair_sources"]) == set(PAIR_SOURCES)
    for network, operators in lists["approved_operators"].items():
        assert deployments.approved_operators(network) == {
            int(o["staker"], 16) for o in operators
        }
