import json

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from prometheus_client import CollectorRegistry

from pragma_sdk.common.utils import str_to_felt

from validator_publisher import deployments
from validator_publisher.chain import OracleSpotEntry

from validator_comparator.chain import OperatorStake, Push, StakeSnapshot
from validator_comparator.metrics import ComparatorMetrics
from validator_comparator.sampler import FEES_FROM_BLOCK, Sampler
from validator_comparator.store import Store

NOW = 1_800_000_000
OPERATORS = (1, 2, 3)
OUTSIDER = 9
MARKETS = ["BINANCE", "OKX", "BYBIT", "KUCOIN"]
PAIRS = ("BTC/USD", "ETH/USD")


def _entries(price):
    return [
        OracleSpotEntry(NOW - 60, str_to_felt(s), o, price * 10**8)
        for s in MARKETS
        for o in OPERATORS + (OUTSIDER,)
    ]


class FakeChain:
    def __init__(self):
        self.pilot = SimpleNamespace(
            network="sepolia",
            spot_entries=AsyncMock(
                side_effect=lambda pair: _entries(100 if pair == "BTC/USD" else 10)
            ),
            block_timestamp=AsyncMock(return_value=NOW),
            decimals=AsyncMock(return_value=8),
            publisher_status=AsyncMock(return_value="ACTIVE"),
            allowed_sources=AsyncMock(return_value=[str_to_felt(s) for s in MARKETS]),
        )
        self.epoch = AsyncMock(return_value=7)
        self.stake_snapshot = AsyncMock(
            return_value=StakeSnapshot(
                7, 100, 10, {o: OperatorStake(10, 1) for o in OPERATORS}
            )
        )
        self.production_price = AsyncMock(return_value=101.0)
        self.latest_block = AsyncMock(return_value=500)
        self.pushes = AsyncMock(return_value=[])
        self.fee = AsyncMock(return_value=10**15)


@pytest.fixture
def sampler(tmp_path):
    with patch.dict(deployments.APPROVED_OPERATORS, sepolia=frozenset(OPERATORS)):
        yield Sampler(
            FakeChain(),
            Store(str(tmp_path / "c.sqlite")),
            ComparatorMetrics(CollectorRegistry()),
            AsyncMock(return_value=100.0),
            pairs=PAIRS,
        )


def _rows(sampler, query):
    return sampler.store.db.execute(query).fetchall()


def _metric(sampler, name, **labels):
    return sampler.metrics.registry.get_sample_value(name, labels)


async def test_one_sample_records_the_four_series_per_pair(sampler):
    await sampler.run_once()
    rows = _rows(
        sampler,
        "SELECT pair, series, status, price, operators FROM series_samples "
        "WHERE pair = 'BTC/USD' ORDER BY series",
    )
    assert rows == [
        ("BTC/USD", "capped_stake_weighted", "VALID", 100.0, 3),
        ("BTC/USD", "operator_based", "VALID", 100.0, 3),
        ("BTC/USD", "per_source", "VALID", 100.0, 3),
        ("BTC/USD", "stake_weighted", "VALID", 100.0, 3),
    ]
    (context,) = _rows(
        sampler,
        "SELECT unapproved, active_operators, stake_epoch, production, reference "
        "FROM pair_samples WHERE pair = 'BTC/USD'",
    )
    assert context[0] == len(MARKETS)
    assert json.loads(context[1]) == [hex(o) for o in OPERATORS]
    assert context[2:] == (7, 101.0, 100.0)
    # raw entries kept for recomputation, unapproved included
    assert _rows(sampler, "SELECT COUNT(*) FROM entries") == [(32,)]
    assert _metric(
        sampler,
        "validator_comparator_series_deviation",
        pair="BTC/USD",
        series="per_source",
        against="production",
    ) == pytest.approx(-1 / 101)
    assert _metric(sampler, "validator_comparator_last_sample_timestamp") == NOW
    costs = _rows(
        sampler,
        "SELECT series, threshold, operators, pool FROM manipulation_samples "
        "WHERE pair = 'BTC/USD' AND series = 'operator_based'",
    )
    assert costs == [("operator_based", 0.01, 2, 3), ("operator_based", 0.05, 2, 3)]


async def test_stake_is_read_once_per_epoch(sampler):
    await sampler.run_once()
    await sampler.run_once()
    assert sampler.chain.stake_snapshot.await_count == 1
    sampler.chain.epoch.return_value = 8
    await sampler.run_once()
    assert sampler.chain.stake_snapshot.await_count == 2


async def test_a_failed_input_keeps_the_sample(sampler):
    sampler.chain.production_price.side_effect = RuntimeError("rpc down")
    sampler.reference_price.side_effect = RuntimeError("venues down")
    await sampler.run_once()
    rows = _rows(sampler, "SELECT production, reference FROM pair_samples")
    assert rows == [(None, None), (None, None)]
    assert _rows(sampler, "SELECT COUNT(*) FROM series_samples") == [(8,)]
    assert _metric(sampler, "validator_comparator_errors_total", step="reference") == 2
    assert (
        _metric(
            sampler,
            "validator_comparator_series_deviation",
            pair="BTC/USD",
            series="per_source",
            against="reference",
        )
        is None
    )


async def test_without_stake_the_weighted_series_are_withheld(sampler):
    sampler.chain.stake_snapshot.side_effect = RuntimeError("rpc down")
    await sampler.run_once()
    rows = _rows(
        sampler,
        "SELECT series, status FROM series_samples WHERE pair = 'BTC/USD' "
        "AND series LIKE '%stake%'",
    )
    assert {status for _, status in rows} == {"WITHHELD"}


async def test_a_pair_that_cannot_be_read_holds_the_last_sample_time(sampler):
    sampler.chain.pilot.spot_entries.side_effect = [_entries(100), RuntimeError("rpc")]
    await sampler.run_once()
    assert _metric(sampler, "validator_comparator_last_sample_timestamp") == 0
    assert _rows(sampler, "SELECT COUNT(*) FROM pair_samples") == [(1,)]


async def test_fees_are_read_from_the_first_run_on_for_approved_operators(sampler):
    chain = sampler.chain
    await sampler.collect_fees()
    chain.pushes.assert_awaited_once_with(500, 500)
    chain.latest_block.return_value = 510
    chain.pushes.return_value = [Push(0xA, 505, NOW, 1), Push(0xB, 506, NOW, OUTSIDER)]
    chain.fee.side_effect = [RuntimeError("rpc"), 10**15]
    await sampler.collect_fees()
    # a failed receipt is retried from the same block
    assert sampler.store.get_meta(FEES_FROM_BLOCK) == "501"
    await sampler.collect_fees()
    assert _rows(sampler, "SELECT tx_hash, operator, fee_fri FROM fees") == [
        ("0xa", "0x1", str(10**15))
    ]
    assert sampler.store.get_meta(FEES_FROM_BLOCK) == "511"


def test_a_database_of_another_schema_is_refused(tmp_path):
    path = str(tmp_path / "c.sqlite")
    store = Store(path)
    store.set_meta("schema_version", "0")
    store.close()
    with pytest.raises(RuntimeError, match="schema 0"):
        Store(path)
