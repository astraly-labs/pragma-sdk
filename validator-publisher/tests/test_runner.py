import asyncio

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from prometheus_client import CollectorRegistry
from starknet_py.transaction_errors import (
    TransactionNotReceivedError,
    TransactionRevertedError,
)

from pragma_sdk.common.types.pair import Pair

from validator_publisher import runner
from validator_publisher.deployments import PAIR_SOURCES

PAIRS = {Pair.from_tickers(*pair.split("/")) for pair in PAIR_SOURCES}


def _selected():
    return {
        f.SOURCE: {str(p) for p in pairs} for f, pairs in runner.pilot_fetchers(PAIRS)
    }


def test_only_the_markets_the_feed_counts_are_fetched():
    selected = _selected()
    assert "DEFILLAMA" not in selected
    for source, pairs in selected.items():
        for pair in pairs:
            assert source in PAIR_SOURCES[pair]


def test_every_counted_market_has_a_fetcher():
    selected = _selected()
    for pair, sources in PAIR_SOURCES.items():
        assert {s for s in sources if pair in selected.get(s, ())} == sources


def test_a_market_only_fetches_the_pairs_it_is_counted_for():
    assert _selected()["UPBIT"] == {"USDT/USD"}
    assert "BTC/USD" not in _selected()["EKUBO"]


def _receipt(fri):
    return SimpleNamespace(actual_fee=SimpleNamespace(amount=fri))


def _pusher(receipts=()):
    recorded = SimpleNamespace(fees=[], unread=0, failures=[])

    def unread():
        recorded.unread += 1

    with patch.object(runner.PricePusher, "__init__", return_value=None):
        pusher = runner.RecordingPusher(
            on_fee=recorded.fees.append,
            on_fee_unread=unread,
            on_failure=recorded.failures.append,
        )
    pusher.client = SimpleNamespace(
        full_node_client=SimpleNamespace(
            get_transaction_receipt=AsyncMock(side_effect=list(receipts))
        )
    )
    pusher.consecutive_push_error = 0
    pusher._acceptance_error = None
    pusher._fee_reads = set()
    return pusher, recorded


async def _push(pusher, base):
    with patch.object(runner.PricePusher, "update_price_feeds", base):
        response = await pusher.update_price_feeds(["entry"])
    await asyncio.gather(*pusher._fee_reads)
    return response


async def test_records_the_fee_of_each_push_transaction():
    txs = [SimpleNamespace(hash=0x1), SimpleNamespace(hash=0x2)]
    pusher, recorded = _pusher([_receipt(2 * 10**18), _receipt(10**17)])
    assert await _push(pusher, AsyncMock(return_value=txs)) is txs
    assert recorded.fees == [2.0, 0.1]


async def test_a_receipt_failure_is_counted_and_never_fails_the_push():
    pusher, recorded = _pusher([RuntimeError("rpc down")])
    await _push(pusher, AsyncMock(return_value=[SimpleNamespace(hash=0x1)]))
    assert (recorded.fees, recorded.unread) == ([], 1)


async def test_a_slow_receipt_does_not_delay_the_push():
    async def never(_):
        await asyncio.Event().wait()

    pusher, recorded = _pusher()
    pusher.client.full_node_client.get_transaction_receipt = never
    with patch.object(runner, "FEE_READ_TIMEOUT_S", 0.01):
        await _push(pusher, AsyncMock(return_value=[SimpleNamespace(hash=0x1)]))
    assert recorded.unread == 1


async def test_no_fee_when_nothing_was_pushed():
    pusher, recorded = _pusher()
    await _push(pusher, AsyncMock(return_value=None))
    assert (recorded.fees, recorded.failures) == ([], [])


def _failing(pusher, acceptance_error=None):
    async def base(_self, entries):
        if acceptance_error is not None:
            try:
                await runner.RecordingPusher.wait_for_publishing_acceptance(pusher, [])
            except Exception:
                pass
        pusher.consecutive_push_error += 1
        return None

    return base


@pytest.mark.parametrize(
    "error, reason",
    [
        (None, "submit"),
        (TransactionRevertedError(message="reverted"), "reverted"),
        (TransactionNotReceivedError(), "not_received"),
        (TimeoutError(), "acceptance"),
    ],
)
async def test_failed_push_is_counted_by_reason(error, reason):
    pusher, recorded = _pusher()
    with patch.object(
        runner.PricePusher,
        "wait_for_publishing_acceptance",
        AsyncMock(side_effect=error),
    ):
        await _push(pusher, _failing(pusher, error))
    assert recorded.failures == [reason]


async def test_push_that_crashes_the_publisher_is_counted():
    pusher, recorded = _pusher()
    with pytest.raises(ValueError):
        await _push(pusher, AsyncMock(side_effect=ValueError("10 in a row")))
    assert recorded.failures == ["submit"]


def test_balance_is_not_exported_before_the_first_read():
    registry = CollectorRegistry()
    server = SimpleNamespace(metrics=SimpleNamespace(registry=registry))
    config = SimpleNamespace(model_dump=lambda exclude: {"network": "sepolia"})
    metrics = runner.ValidatorMetrics(server, config)
    assert registry.get_sample_value("validator_publisher_signer_balance_strk") is None
    metrics.record_balance(42.0)
    assert registry.get_sample_value("validator_publisher_signer_balance_strk") == 42.0
    metrics.record_tx_fee(2.5)
    metrics.record_tx_fee(1.5)
    assert registry.get_sample_value("validator_publisher_tx_fee_strk_total") == 4.0
    metrics.record_tx_failure("reverted")
    assert (
        registry.get_sample_value(
            "validator_publisher_tx_failures_total", {"reason": "reverted"}
        )
        == 1.0
    )


def _gated(statuses):
    pusher, _ = _pusher()
    pusher.publisher_name = "0x1"
    pusher._status = None
    pusher.registry_status = AsyncMock(side_effect=statuses)
    return pusher


async def test_a_staker_that_is_not_active_publishes_nothing_and_logs_once(caplog):
    pusher = _gated(["NOT_BOUND", "NOT_BOUND"])
    base = AsyncMock(return_value=None)
    await _push(pusher, base)
    await _push(pusher, base)
    base.assert_not_awaited()
    assert caplog.text.count("Registry status NOT_BOUND") == 1


async def test_publishing_resumes_when_the_staker_is_active_again(caplog):
    pusher = _gated(["NOT_BOUND", "ACTIVE"])
    base = AsyncMock(return_value=None)
    await _push(pusher, base)
    await _push(pusher, base)
    base.assert_awaited_once()
    assert "publishing resumes" in caplog.text


async def test_an_unreadable_status_does_not_stop_publishing():
    pusher = _gated([TimeoutError("rpc down")])
    base = AsyncMock(return_value=None)
    await _push(pusher, base)
    base.assert_awaited_once()


async def test_a_hanging_status_read_does_not_block_publishing():
    async def never():
        await asyncio.Event().wait()

    pusher = _gated([])
    pusher.registry_status = never
    base = AsyncMock(return_value=None)
    with patch.object(runner, "STATUS_READ_TIMEOUT_S", 0.01):
        await _push(pusher, base)
    base.assert_awaited_once()
