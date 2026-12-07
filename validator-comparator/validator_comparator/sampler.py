"""
One sample per interval: for each pilot pair, the four series of SPEC §7 on
the same entries, next to the production median and the independent
reference. A failed input never drops the sample: the series are recorded
and the missing input is left empty.
"""

import asyncio
import logging

from typing import Awaitable, Callable, Optional, Sequence, TypeVar

from validator_publisher.deployments import PILOT_PAIRS, approved_operators
from validator_publisher.feed import (
    STATUS_ACTIVE,
    all_series,
    pair_snapshot,
    select_entries,
)

from validator_comparator.chain import ComparatorChain, StakeSnapshot
from validator_comparator.manipulation import manipulation_costs
from validator_comparator.metrics import ComparatorMetrics
from validator_comparator.store import Store

logger = logging.getLogger(__name__)

T = TypeVar("T")
ReferencePrice = Callable[[str, str], Awaitable[float]]
FEES_FROM_BLOCK = "fees_from_block"
# blocks per getEvents window, so a long outage is caught up in steps
MAX_FEE_BLOCKS = 2000


class Sampler:
    def __init__(
        self,
        chain: ComparatorChain,
        store: Store,
        metrics: ComparatorMetrics,
        reference_price: ReferencePrice,
        pairs: Sequence[str] = PILOT_PAIRS,
    ) -> None:
        self.chain = chain
        self.store = store
        self.metrics = metrics
        self.reference_price = reference_price
        self.pairs = pairs
        self.approved = approved_operators(chain.pilot.network)
        self.stake: Optional[StakeSnapshot] = None
        # approved operators the registry holds ACTIVE: the attack pool
        self.pool: frozenset = frozenset()

    async def _try(self, step: str, read: Awaitable[T]) -> Optional[T]:
        try:
            return await read
        except Exception as e:
            self.metrics.errors.labels(step).inc()
            logger.warning("%s failed: %s: %s", step, type(e).__name__, e)
            return None

    async def refresh_stake(self) -> None:
        """Read the stake once per staking epoch; keep the last on failure."""
        epoch = await self._try("epoch", self.chain.epoch())
        if epoch is None or (self.stake is not None and self.stake.epoch == epoch):
            return
        snapshot = await self._try(
            "stake", self.chain.stake_snapshot(sorted(self.approved))
        )
        if snapshot is not None:
            self.stake = snapshot
            self.store.add_stake(snapshot)

    async def refresh_pool(self) -> None:
        active = set()
        for operator in sorted(self.approved):
            status = await self._try(
                "pool", self.chain.pilot.publisher_status(operator)
            )
            if status is None:
                return
            if status == STATUS_ACTIVE:
                active.add(operator)
        self.pool = frozenset(active)

    async def sample_pair(self, pair: str) -> Optional[int]:
        snapshot = await self._try("pilot", pair_snapshot(self.chain.pilot, pair))
        if snapshot is None:
            return None
        selection = select_entries(
            snapshot.entries,
            snapshot.now,
            snapshot.active_publishers,
            snapshot.approved_publishers,
            snapshot.allowed_sources,
        )
        weights = {} if self.stake is None else self.stake.weights()
        series = all_series(selection, weights)
        base, quote = pair.split("/")
        production, reference = await asyncio.gather(
            self._try("production", self.chain.production_price(pair)),
            self._try("reference", self.reference_price(base, quote)),
        )
        self.store.add_entries(pair, snapshot.entries)
        self.store.add_pair_sample(
            ts=snapshot.now,
            pair=pair,
            decimals=snapshot.decimals,
            newest_age_s=None
            if selection.newest is None
            else max(0, snapshot.now - selection.newest),
            unapproved=selection.unapproved,
            excluded=selection.excluded,
            active_operators=snapshot.active_publishers,
            allowed_sources=snapshot.allowed_sources,
            stake_epoch=None if self.stake is None else self.stake.epoch,
            production=production,
            reference=reference,
            series=series,
        )
        self.store.add_costs(
            snapshot.now,
            pair,
            len(self.pool),
            manipulation_costs(
                selection, self.pool, frozenset(snapshot.allowed_sources), weights
            ),
        )
        self.metrics.record(pair, series, snapshot.decimals, production, reference)
        return snapshot.now

    async def collect_fees(self) -> None:
        latest = await self._try("fees", self.chain.latest_block())
        if latest is None:
            return
        stored = self.store.get_meta(FEES_FROM_BLOCK)
        # the comparator measures fees from its first run on
        start = latest if stored is None else int(stored)
        if start > latest:
            return
        end = min(latest, start + MAX_FEE_BLOCKS)
        pushes = await self._try("fees", self.chain.pushes(start, end))
        if pushes is None:
            return
        for push in pushes:
            if push.operator not in self.approved or self.store.has_fee(push.tx_hash):
                continue
            fee = await self._try("fees", self.chain.fee(push.tx_hash))
            if fee is None:
                # retried from this block on the next round
                return
            self.store.add_fee(push, fee)
        self.store.set_meta(FEES_FROM_BLOCK, str(end + 1))

    async def run_once(self) -> None:
        await self.refresh_stake()
        await self.refresh_pool()
        sampled = [await self.sample_pair(pair) for pair in self.pairs]
        await self.collect_fees()
        timestamps = [ts for ts in sampled if ts is not None]
        if len(timestamps) == len(self.pairs):
            self.metrics.last_sample.set(max(timestamps))

    async def run(self, interval_s: int) -> None:
        while True:
            started = asyncio.get_running_loop().time()
            await self.run_once()
            elapsed = asyncio.get_running_loop().time() - started
            await asyncio.sleep(max(0.0, interval_s - elapsed))
