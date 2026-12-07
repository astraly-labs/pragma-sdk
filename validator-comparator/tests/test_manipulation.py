import pytest

from pragma_sdk.common.utils import str_to_felt

from validator_publisher.feed import Selection, Series

from validator_comparator.manipulation import MAX_POOL, manipulation_costs

SHARED = [str_to_felt(s) for s in ("BITSTAMP", "KUCOIN", "GATEIO", "HUOBI")]
UNREACHED = [str_to_felt(s) for s in ("BINANCE", "OKX", "BYBIT", "LBANK", "BITGET")]
LABELS = frozenset(SHARED + UNREACHED)
PRICE = 100_000


def _selection(operators, sources=SHARED):
    return Selection(
        markets={o: {s: PRICE for s in sources} for o in operators},
        newest=0,
        unapproved=0,
        excluded=0,
    )


def _costs(selection, pool, weights, labels=LABELS):
    return {
        (c.series, c.threshold): (c.operators, c.stake_share)
        for c in manipulation_costs(selection, frozenset(pool), labels, weights)
    }


def test_one_operator_moves_the_per_source_series_by_filling_unreached_labels():
    operators = range(1, 6)
    costs = _costs(_selection(operators), operators, {o: 0.01 for o in operators})
    assert costs[(Series.PER_SOURCE, 0.05)][0] == 1
    # one vote each: it takes a majority of 5
    assert costs[(Series.OPERATOR_BASED, 0.05)][0] == 3
    assert costs[(Series.STAKE_WEIGHTED, 0.01)][0] == 3


def test_per_source_needs_a_majority_when_every_label_is_covered():
    operators = range(1, 6)
    selection = _selection(operators, sources=list(LABELS))
    costs = _costs(selection, operators, {o: 0.01 for o in operators})
    assert costs[(Series.PER_SOURCE, 0.01)][0] == 3


def test_stake_weighted_cost_follows_the_stake_and_the_cap_spreads_it():
    operators = range(1, 6)
    weights = {1: 0.30, 2: 0.04, 3: 0.04, 4: 0.04, 5: 0.04}
    costs = _costs(_selection(operators), operators, weights)
    operators_needed, stake = costs[(Series.STAKE_WEIGHTED, 0.01)]
    assert operators_needed == 1
    assert stake == pytest.approx(0.30)
    # capped at 5%, the big staker weighs as the others: a majority again
    assert costs[(Series.CAPPED_STAKE_WEIGHTED, 0.01)][0] == 3


def test_half_of_an_even_number_of_voters_moves_the_operator_based_series():
    # SPEC §12: the median averages the two middle votes
    costs = _costs(_selection(range(1, 5)), range(1, 5), {})
    assert costs[(Series.OPERATOR_BASED, 0.05)][0] == 2


def test_an_idle_approved_operator_is_in_the_attack_pool():
    # operators 4 and 5 are approved and active but do not publish: once
    # compromised they vote with made-up labels. Alone they stay a minority;
    # one of them and one voter make half of four votes
    costs = _costs(_selection([1, 2, 3, 6]), [4, 5], {})
    assert costs[(Series.OPERATOR_BASED, 0.05)] == (None, None)
    costs = _costs(_selection([1, 2, 3]), [3, 4, 5], {})
    assert costs[(Series.OPERATOR_BASED, 0.05)][0] == 2


def test_nothing_is_computed_when_no_series_is_valid_or_the_pool_is_too_large():
    assert manipulation_costs(_selection([1, 2]), frozenset({1, 2}), LABELS, {}) == []
    pool = frozenset(range(MAX_POOL + 1))
    assert manipulation_costs(_selection(pool), pool, LABELS, {}) == []
