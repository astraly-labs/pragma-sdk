"""
On-chain inputs of the comparator besides the pilot entries: the stake
snapshot behind the stake-weighted series, the production Oracle's median on
mainnet, and the fee of each push.
"""

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

from starknet_py.hash.selector import get_selector_from_name
from starknet_py.net.full_node_client import FullNodeClient

from pragma_sdk.common.utils import str_to_felt
from pragma_sdk.onchain.constants import CONTRACT_ADDRESSES

from validator_publisher.chain import OPTION_SOME, SPOT_VARIANT, PilotChain, call
from validator_publisher.deployments import STRK_TOKEN

STAKE_DECIMALS = 18
# SPEC §7: w = 0.75 * strk_i / STRK + 0.25 * btc_i / BTC
STRK_SHARE = 0.75
BTC_SHARE = 0.25
SUBMITTED_SPOT_ENTRY = get_selector_from_name("SubmittedSpotEntry")
# SpotEntry: timestamp, source, publisher, price, pair_id, volume
EVENT_TIMESTAMP = 0
EVENT_PUBLISHER = 2


@dataclass(frozen=True)
class OperatorStake:
    # both normalized to 18 decimals, as the staking contract counts power
    strk: int
    btc: int


@dataclass(frozen=True)
class StakeSnapshot:
    epoch: int
    total_strk: int
    total_btc: int
    operators: Dict[int, OperatorStake]

    def weights(self) -> Dict[int, float]:
        """Each operator's share of the protocol staking power."""

        def share(amount: int, total: int) -> float:
            return amount / total if total else 0.0

        return {
            operator: STRK_SHARE * share(stake.strk, self.total_strk)
            + BTC_SHARE * share(stake.btc, self.total_btc)
            for operator, stake in self.operators.items()
        }


def decode_pools(result: List[int]) -> List[Tuple[int, int]]:
    """`staker_pool_info -> StakerPoolInfoV2`: (token, amount) per pool."""
    idx = 2 if result[0] == OPTION_SOME else 1
    count, idx = result[idx], idx + 1
    # PoolInfo: pool_contract, token_address, amount
    return [(result[idx + 3 * i + 1], result[idx + 3 * i + 2]) for i in range(count)]


@dataclass(frozen=True)
class Push:
    tx_hash: int
    block: int
    timestamp: int
    operator: int


class ComparatorChain:
    def __init__(self, pilot: PilotChain, mainnet_rpc_url: str) -> None:
        self.pilot = pilot
        self.mainnet = FullNodeClient(node_url=mainnet_rpc_url)
        self.production_oracle = CONTRACT_ADDRESSES["mainnet"].oracle_proxy_addresss
        self._token_decimals: Dict[int, int] = {STRK_TOKEN: STAKE_DECIMALS}

    async def _read(self, to: int, entrypoint: str, calldata: List[int]) -> List[int]:
        return await self.pilot.client.call_contract(  # type: ignore[no-any-return]
            call(to, entrypoint, calldata), block_number="latest"
        )

    async def epoch(self) -> int:
        (epoch,) = await self._read(self.pilot.staking, "get_current_epoch", [])
        return epoch

    async def _decimals(self, token: int) -> int:
        if token not in self._token_decimals:
            (decimals,) = await self._read(token, "decimals", [])
            self._token_decimals[token] = decimals
        return self._token_decimals[token]

    async def stake_snapshot(self, operators: Iterable[int]) -> StakeSnapshot:
        staking = self.pilot.staking
        epoch = await self.epoch()
        total_strk, total_btc = await self._read(
            staking, "get_current_total_staking_power", []
        )
        active = await self._read(staking, "get_active_tokens", [])
        btc_tokens = set(active[1 : 1 + active[0]]) - {STRK_TOKEN}
        stakes: Dict[int, OperatorStake] = {}
        for operator in operators:
            info = await self.pilot.staker_info(operator)
            if info is None:
                continue
            strk, btc = info.amount_own, 0
            pools = await self._read(staking, "staker_pool_info", [operator])
            for token, amount in decode_pools(pools):
                if token == STRK_TOKEN:
                    strk += amount
                elif token in btc_tokens:
                    btc += amount * 10 ** (STAKE_DECIMALS - await self._decimals(token))
            stakes[operator] = OperatorStake(strk, btc)
        return StakeSnapshot(epoch, total_strk, total_btc, stakes)

    async def production_price(self, pair: str) -> Optional[float]:
        price, decimals, *_ = await self.mainnet.call_contract(
            call(
                self.production_oracle,
                "get_data_median",
                [SPOT_VARIANT, str_to_felt(pair)],
            ),
            block_number="latest",
        )
        return price / 10**decimals if price else None

    async def latest_block(self) -> int:
        return await self.pilot.client.get_block_number()  # type: ignore[no-any-return]

    async def pushes(self, from_block: int, to_block: int) -> List[Push]:
        """Transactions that published entries on the pilot Oracle."""
        pushes: Dict[int, Push] = {}
        token = None
        while True:
            chunk = await self.pilot.client.get_events(
                address=self.pilot.oracle,
                keys=[[SUBMITTED_SPOT_ENTRY]],
                from_block_number=from_block,
                to_block_number=to_block,
                continuation_token=token,
                chunk_size=1000,
            )
            for event in chunk.events:
                pushes.setdefault(
                    event.transaction_hash,
                    Push(
                        event.transaction_hash,
                        event.block_number,
                        event.data[EVENT_TIMESTAMP],
                        event.data[EVENT_PUBLISHER],
                    ),
                )
            token = chunk.continuation_token
            if token is None:
                return list(pushes.values())

    async def fee(self, tx_hash: int) -> int:
        receipt = await self.pilot.client.get_transaction_receipt(tx_hash)
        return receipt.actual_fee.amount  # type: ignore[no-any-return]
