import random

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pragma_sdk.common.utils import str_to_felt

from validator_publisher import deployments, feed
from validator_publisher.chain import OracleSpotEntry, decode_spot_entries
from validator_publisher.deployments import PAIR_SOURCES, pair_sources
from validator_publisher.feed import (
    FeedStatus,
    WithheldReason,
    read_feed,
    read_pilot_feed,
)

NOW = 1_800_000_000
BTC = str_to_felt("BTC/USD")
HONEST = (1, 2, 3)
ATTACKER = 9

BTC_MARKETS = sorted(PAIR_SOURCES["BTC/USD"])
MARKETS = ["BINANCE", "OKX", "BYBIT", "KUCOIN", "GATEIO"]
# the registry allow-list of the Sepolia pilot, shared by every pair
REGISTRY_SOURCES = [
    "BINANCE",
    "BITGET",
    "BITSTAMP",
    "BYBIT",
    "GATEIO",
    "HUOBI",
    "KUCOIN",
    "LBANK",
    "OKX",
    "UPBIT",
    "EKUBO",
]


def _entry(source: str, publisher: int, price: int, age: int = 60):
    return OracleSpotEntry(NOW - age, str_to_felt(source), publisher, price)


def _all(sources, publishers=HONEST, price=100, age=60):
    return [_entry(s, p, price, age) for s in sources for p in publishers]


def _read(
    entries,
    decimals=0,
    active=HONEST + (ATTACKER,),
    approved=HONEST + (ATTACKER,),
    allowed=BTC_MARKETS,
    **kwargs,
):
    return read_feed(
        "BTC/USD",
        entries,
        NOW,
        decimals=decimals,
        active_publishers=set(active),
        approved_publishers=frozenset(approved),
        allowed_sources={str_to_felt(s) for s in allowed},
        **kwargs,
    )


def test_three_voters_with_four_markets_each_is_valid():
    reading = _read(_all(MARKETS[:4]))
    assert reading.status == FeedStatus.VALID
    assert reading.price == 100
    assert (reading.voters, reading.markets, reading.non_voting) == (3, 4, 0)


def test_an_operator_votes_only_with_four_markets_of_its_own():
    entries = _all(MARKETS[:4], publishers=(1, 2)) + _all(MARKETS[:3], publishers=(3,))
    reading = _read(entries)
    assert reading.status == FeedStatus.WITHHELD
    assert reading.withheld_reason == WithheldReason.VOTERS
    assert reading.price is None
    assert (reading.voters, reading.non_voting) == (2, 1)


def test_vote_is_the_median_of_the_operator_markets_then_across_votes():
    entries = [
        # votes 100, 102 and 110
        *[_entry(s, 1, p) for s, p in zip(MARKETS[:4], (99, 100, 100, 101))],
        *[_entry(s, 2, p) for s, p in zip(MARKETS[:4], (101, 102, 102, 400))],
        *[_entry(s, 3, p) for s, p in zip(MARKETS[:5], (1, 110, 110, 110, 111))],
    ]
    assert _read(entries).price == 102


def test_newest_entry_per_operator_and_market_counts():
    entries = _all(MARKETS[:4], price=100, age=600) + _all(MARKETS[:4], price=200)
    assert _read(entries).price == 200


def test_price_uses_the_pair_decimals():
    assert _read(_all(MARKETS[:4], price=10**8), decimals=8).price == 1.0


def test_stale_entries_do_not_vote():
    entries = _all(MARKETS[:4], publishers=(1, 2)) + _all(
        MARKETS[:4], publishers=(3,), age=feed.MAX_ENTRY_AGE_S + 1
    )
    reading = _read(entries)
    assert reading.status == FeedStatus.WITHHELD
    assert reading.voters == 2


def test_no_fresh_entry_is_stale():
    reading = _read(_all(MARKETS[:4], age=feed.MAX_ENTRY_AGE_S + 1))
    assert reading.status == FeedStatus.STALE
    assert reading.newest_age_s == feed.MAX_ENTRY_AGE_S + 1


def test_no_entry_at_all_is_stale():
    reading = _read([])
    assert reading.status == FeedStatus.STALE
    assert reading.newest_age_s is None


def test_entry_stamped_in_the_future_has_age_zero():
    assert _read(_all(MARKETS[:4], age=-120)).newest_age_s == 0


def test_revoked_operator_entries_stop_counting_at_once():
    reading = _read(_all(MARKETS[:4]), active=(1, 2))
    assert reading.status == FeedStatus.WITHHELD
    assert (reading.voters, reading.excluded) == (2, 4)


def test_sources_removed_from_the_registry_stop_counting_at_once():
    reading = _read(_all(MARKETS[:4]), allowed=MARKETS[:3])
    assert reading.status == FeedStatus.WITHHELD
    assert reading.non_voting == 3


def test_unapproved_operators_do_not_vote():
    entries = _all(MARKETS[:4]) + _all(BTC_MARKETS, publishers=(7, 8), price=1000)
    reading = _read(entries, active=HONEST + (7, 8), approved=HONEST)
    assert reading.status == FeedStatus.VALID
    assert reading.price == 100
    assert (reading.voters, reading.unapproved) == (3, 2 * len(BTC_MARKETS))


def test_one_extra_identity_cannot_withhold_the_feed():
    # security review of v0.1.2, M-1: honest operators do not all reach the same
    # markets (US IP blocks on Binance, Bybit, OKX); one entry from a new
    # identity used to raise the market majority and drop those markets
    honest = [
        *_all(["BITSTAMP", "KUCOIN", "GATEIO", "HUOBI"], publishers=(1,)),
        *_all(["BINANCE", "OKX", "BYBIT", "KUCOIN"], publishers=(2,)),
        *_all(["BINANCE", "GATEIO", "HUOBI", "LBANK"], publishers=(3,)),
    ]
    before = _read(honest)
    after = _read(honest + [_entry("KUCOIN", ATTACKER, 100)])
    assert before.status == after.status == FeedStatus.VALID
    assert after.price == before.price == 100
    assert after.non_voting == 1


def test_one_approved_operator_cannot_reach_the_quorum_with_its_own_labels():
    reading = _read(_all(BTC_MARKETS, publishers=(ATTACKER,)))
    assert reading.status == FeedStatus.WITHHELD
    assert reading.voters == 1


def test_labels_off_the_pair_are_not_markets():
    # UPBIT and EKUBO are allowed by the registry but quote no BTC/USD market
    allowed = {str_to_felt(s) for s in REGISTRY_SOURCES} & pair_sources("BTC/USD")
    entries = _all(MARKETS[:3] + ["UPBIT", "EKUBO"])
    reading = read_feed(
        "BTC/USD",
        entries,
        NOW,
        decimals=0,
        active_publishers=set(HONEST),
        approved_publishers=frozenset(HONEST),
        allowed_sources=allowed,
    )
    assert reading.status == FeedStatus.WITHHELD
    assert (reading.non_voting, reading.excluded) == (3, 6)


def test_minority_attacker_does_not_move_the_price():
    entries = _all(MARKETS[:4]) + _all(MARKETS[:4], publishers=(ATTACKER,), price=10**6)
    reading = _read(entries)
    assert reading.status == FeedStatus.VALID
    assert reading.price == 100


def test_minority_attackers_keep_the_price_within_the_honest_votes():
    rng = random.Random(381)
    for _ in range(500):
        honest_count = rng.randint(3, 7)
        attackers = rng.randint(0, honest_count - 1)
        honest_votes = [rng.randint(95, 105) for _ in range(honest_count)]
        entries = []
        for operator, vote in enumerate(honest_votes, start=1):
            entries += _all(MARKETS[:4], publishers=(operator,), price=vote)
        for operator in range(100, 100 + attackers):
            price = rng.choice([1, 10**9, rng.randint(1, 10**6)])
            entries += _all(BTC_MARKETS, publishers=(operator,), price=price)
        operators = tuple(range(1, honest_count + 1)) + tuple(
            range(100, 100 + attackers)
        )
        reading = _read(entries, active=operators, approved=operators)
        assert reading.status == FeedStatus.VALID
        assert min(honest_votes) <= reading.price <= max(honest_votes)


def test_voter_quorum_can_be_lowered_to_test_with_one_operator():
    reading = _read(_all(MARKETS[:4], publishers=(1,)), min_voters=1)
    assert reading.status == FeedStatus.VALID


def test_every_pilot_pair_has_enough_sources_on_the_registry():
    registry = {str_to_felt(s) for s in REGISTRY_SOURCES}
    for pair in PAIR_SOURCES:
        assert len(pair_sources(pair) & registry) >= 4, pair


def test_decode_spot_entries():
    raw = [2]
    raw += [0, NOW, str_to_felt("OKX"), 0xA, 101, BTC, 0]
    raw += [0, NOW - 5, str_to_felt("BYBIT"), 0xB, 102, BTC, 7]
    assert decode_spot_entries(raw) == [
        OracleSpotEntry(NOW, str_to_felt("OKX"), 0xA, 101),
        OracleSpotEntry(NOW - 5, str_to_felt("BYBIT"), 0xB, 102),
    ]


def _chain(entries, allowed=REGISTRY_SOURCES):
    return SimpleNamespace(
        network="sepolia",
        spot_entries=AsyncMock(return_value=entries),
        block_timestamp=AsyncMock(return_value=NOW),
        decimals=AsyncMock(return_value=8),
        publisher_status=AsyncMock(return_value="ACTIVE"),
        allowed_sources=AsyncMock(return_value=[str_to_felt(s) for s in allowed]),
    )


async def test_read_pilot_feed_counts_the_operators_approved_for_the_network():
    chain = _chain(
        _all(["BINANCE", "OKX", "BYBIT", "KUCOIN"], price=10**8)
        + _all(["UPBIT"], price=10**9)
        + _all(MARKETS[:4], publishers=(ATTACKER,), price=10**12)
    )
    with patch.dict(deployments.APPROVED_OPERATORS, sepolia=frozenset(HONEST)):
        reading = await read_pilot_feed(chain, "BTC/USD")
    assert reading.status == FeedStatus.VALID
    assert reading.price == 1.0
    # UPBIT is allowed by the registry but quotes no BTC/USD market
    assert (reading.voters, reading.excluded, reading.unapproved) == (3, 3, 4)
    chain.spot_entries.assert_awaited_once_with("BTC/USD")
    # the registry status is only read for approved operators
    assert chain.publisher_status.await_count == 3


async def test_read_pilot_feed_voter_quorum_can_be_lowered():
    chain = _chain(_all(MARKETS[:4], publishers=(1,), price=10**8), allowed=MARKETS)
    with patch.dict(deployments.APPROVED_OPERATORS, sepolia=frozenset({1})):
        assert (await read_pilot_feed(chain, "BTC/USD")).status == FeedStatus.WITHHELD
        reading = await read_pilot_feed(chain, "BTC/USD", min_voters=1)
    assert reading.status == FeedStatus.VALID
