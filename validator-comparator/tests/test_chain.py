from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from validator_publisher.chain import StakerInfo
from validator_publisher.deployments import STRK_TOKEN

from validator_comparator.chain import (
    ComparatorChain,
    OperatorStake,
    StakeSnapshot,
    decode_pools,
)

WBTC, SOLVBTC, OLD_BTC = 0xB1, 0xB2, 0xB3
STAKING = 0x5
E18 = 10**18


def test_decode_pools_with_and_without_commission():
    pools = [2, 0xA, STRK_TOKEN, 100, 0xB, WBTC, 7]
    assert decode_pools([0, 500, *pools]) == [(STRK_TOKEN, 100), (WBTC, 7)]
    assert decode_pools([1, *pools]) == [(STRK_TOKEN, 100), (WBTC, 7)]
    assert decode_pools([1, 0]) == []


def test_weights_are_shares_of_the_protocol_staking_power():
    snapshot = StakeSnapshot(
        epoch=1,
        total_strk=1000,
        total_btc=100,
        operators={1: OperatorStake(100, 0), 2: OperatorStake(0, 50)},
    )
    assert snapshot.weights() == pytest.approx({1: 0.075, 2: 0.125})
    no_btc = StakeSnapshot(1, 1000, 0, {1: OperatorStake(100, 0)})
    assert no_btc.weights() == pytest.approx({1: 0.075})


def _chain(reads, staker_infos):
    pilot = SimpleNamespace(
        staking=STAKING,
        client=None,
        staker_info=AsyncMock(side_effect=lambda o: staker_infos.get(o)),
    )
    chain = ComparatorChain.__new__(ComparatorChain)
    chain.pilot = pilot
    chain._token_decimals = {STRK_TOKEN: 18}

    async def read(to, entrypoint, calldata):
        return reads[(to, entrypoint, tuple(calldata))]

    chain._read = read
    return chain


async def test_stake_snapshot_normalizes_btc_and_skips_inactive_tokens():
    reads = {
        (STAKING, "get_current_epoch", ()): [42],
        (STAKING, "get_current_total_staking_power", ()): [1000 * E18, 10 * E18],
        (STAKING, "get_active_tokens", ()): [3, STRK_TOKEN, WBTC, SOLVBTC],
        (STAKING, "staker_pool_info", (1,)): [
            1,
            4,
            *(0xA, STRK_TOKEN, 50 * E18),
            *(0xB, WBTC, 2 * 10**8),
            *(0xC, SOLVBTC, 3 * E18),
            *(0xD, OLD_BTC, 9 * 10**8),
        ],
        (WBTC, "decimals", ()): [8],
        (SOLVBTC, "decimals", ()): [18],
    }
    infos = {1: StakerInfo(0, 0, None, 20 * E18)}
    snapshot = await _chain(reads, infos).stake_snapshot([1, 2])
    assert snapshot.epoch == 42
    # operator 2 is not a staker
    assert snapshot.operators == {1: OperatorStake(70 * E18, 5 * E18)}
    assert snapshot.weights()[1] == pytest.approx(0.75 * 0.07 + 0.25 * 0.5)


async def test_production_price_uses_the_oracle_decimals():
    chain = ComparatorChain.__new__(ComparatorChain)
    chain.production_oracle = 0x1
    chain.mainnet = SimpleNamespace(
        call_contract=AsyncMock(return_value=[9_500_000_000_000, 8, 0, 9, 1])
    )
    assert await chain.production_price("BTC/USD") == 95_000.0
    chain.mainnet.call_contract.return_value = [0, 8, 0, 0, 1]
    assert await chain.production_price("BTC/USD") is None


async def test_pushes_follow_the_continuation_and_count_each_transaction_once():
    def event(tx, publisher):
        return SimpleNamespace(
            transaction_hash=tx, block_number=10, data=[0, 0, publisher, 0, 0, 0]
        )

    chunks = [
        SimpleNamespace(events=[event(0xA, 1), event(0xA, 1)], continuation_token="t"),
        SimpleNamespace(events=[event(0xB, 2)], continuation_token=None),
    ]
    chain = ComparatorChain.__new__(ComparatorChain)
    chain.pilot = SimpleNamespace(
        oracle=0x9, client=SimpleNamespace(get_events=AsyncMock(side_effect=chunks))
    )
    pushes = await chain.pushes(10, 20)
    assert [(p.tx_hash, p.operator) for p in pushes] == [(0xA, 1), (0xB, 2)]
    second = chain.pilot.client.get_events.await_args_list[1]
    assert second.kwargs["continuation_token"] == "t"
