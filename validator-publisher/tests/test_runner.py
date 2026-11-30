from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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


async def _push(receipts, response):
    client = SimpleNamespace(
        full_node_client=SimpleNamespace(
            get_transaction_receipt=AsyncMock(side_effect=receipts)
        )
    )
    fees = []
    with patch.object(runner.PricePusher, "__init__", return_value=None):
        pusher = runner.FeeRecordingPusher(on_fee=fees.append)
    pusher.client = client
    with patch.object(
        runner.PricePusher, "update_price_feeds", AsyncMock(return_value=response)
    ):
        assert await pusher.update_price_feeds(["entry"]) is response
    return fees


async def test_records_the_fee_of_each_push_transaction():
    txs = [SimpleNamespace(hash=0x1), SimpleNamespace(hash=0x2)]
    fees = await _push([_receipt(2 * 10**18), _receipt(10**17)], txs)
    assert fees == [2.0, 0.1]


async def test_a_receipt_failure_never_fails_the_push():
    fees = await _push([RuntimeError("rpc down")], [SimpleNamespace(hash=0x1)])
    assert fees == []


async def test_no_fee_when_nothing_was_pushed():
    assert await _push([], None) == []
