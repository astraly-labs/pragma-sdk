"""
The price-pusher pipeline, set up for a validator: its own node for every
chain read and write, its own entries to decide when to push, the pilot
contracts, and the staker address as publisher id.
"""

import asyncio
import hashlib
import logging

from typing import Awaitable, Callable, Iterable, List, Optional, Set, Tuple

from prometheus_client import Counter, Gauge, Info

from pragma_sdk.common.fetchers.fetcher_client import FetcherClient
from pragma_sdk.common.fetchers.interface import FetcherInterfaceT, set_shared_client
from pragma_sdk.common.types.entry import Entry
from pragma_sdk.common.types.pair import Pair
from pragma_sdk.onchain.client import PragmaOnChainClient
from pragma_sdk.onchain.types.execution_config import ExecutionConfig
from pragma_utils.cli import load_private_key_from_cli_arg
from starknet_py.transaction_errors import (
    TransactionNotReceivedError,
    TransactionRevertedError,
)

from price_pusher.configs.fetchers import ALL_SPOT_FETCHERS
from price_pusher.configs.price_config import get_unique_spot_pairs_from_config_list
from price_pusher.core.fetchers import _add_one_fetcher
from price_pusher.core.listener import PriceListener
from price_pusher.core.poller import PricePoller
from price_pusher.core.pusher import PricePusher
from price_pusher.core.request_handlers.publisher import PublisherRequestHandler
from price_pusher.fastapi_health_server import FastAPIHealthServer
from price_pusher.main import (
    _create_health_server,
    _default_max_seconds_without_push,
    _install_signal_handlers,
)

from validator_publisher import __version__
from validator_publisher.chain import PilotChain
from validator_publisher.config import ValidatorConfig
from validator_publisher.deployments import PAIR_SOURCES
from validator_publisher.feed import STATUS_ACTIVE
from validator_publisher.source_coverage import CoverageOrchestrator

logger = logging.getLogger(__name__)

LISTENER_POLLING_S = 20
POLLER_REFRESH_S = 5
STATUS_REFRESH_S = 60
MAX_SECONDS_WITHOUT_POLL = 300
FEE_READ_TIMEOUT_S = 10
STATUS_READ_TIMEOUT_S = 10


def build_onchain_client(config: ValidatorConfig) -> PragmaOnChainClient:
    return PragmaOnChainClient(
        network=config.rpc_url,
        chain_name=config.network,
        account_contract_address=config.oracle_signer_address,
        account_private_key=load_private_key_from_cli_arg(config.private_key),
        contract_addresses_config=config.deployment().contract_addresses(),
        execution_config=ExecutionConfig(auto_estimate=True),
    )


def build_chain(config: ValidatorConfig) -> PilotChain:
    deployment = config.deployment()
    return PilotChain(
        config.rpc_url,
        config.network,
        registry=deployment.validator_registry,
        oracle=deployment.oracle,
    )


def pilot_fetchers(
    pairs: Iterable[Pair],
) -> List[Tuple[FetcherInterfaceT, Set[Pair]]]:
    """
    Each market fetcher with the pairs the feed counts it for. Aggregators
    (DefiLlama), oracles and venues outside the pilot get no fetcher: their
    entries would be dropped or ignored anyway.
    """
    selected = []
    for fetcher in ALL_SPOT_FETCHERS:
        source = getattr(fetcher, "SOURCE", None)
        counted = {p for p in pairs if source in PAIR_SOURCES.get(str(p), ())}
        if counted:
            selected.append((fetcher, counted))
    return selected


async def build_fetcher_client(config: ValidatorConfig) -> FetcherClient:
    if config.network == "mainnet":
        # on-chain fetchers (Ekubo) read mainnet through the validator's node
        set_shared_client(
            "mainnet", PragmaOnChainClient(network=config.rpc_url, chain_name="mainnet")
        )
    fetcher_client = FetcherClient()
    pairs = get_unique_spot_pairs_from_config_list([config.price_config()])
    await asyncio.gather(
        *(
            _add_one_fetcher(
                fetcher=fetcher,
                fetcher_client=fetcher_client,
                pairs=counted,
                publisher_name=config.staker_address,
                evm_rpc_urls=None,
            )
            for fetcher, counted in pilot_fetchers(pairs)
        )
    )
    return fetcher_client


def failure_reason(error: Optional[BaseException]) -> str:
    """`submit` when the transaction never reached the chain."""
    if error is None:
        return "submit"
    if isinstance(error, TransactionRevertedError):
        return "reverted"
    if isinstance(error, TransactionNotReceivedError):
        return "not_received"
    return "acceptance"


class RecordingPusher(PricePusher):
    """
    Reports failed pushes and the fee paid by each push transaction. Fees are
    read in the background: a slow receipt never delays the next push.
    """

    def __init__(
        self,
        *args,
        on_fee: Callable[[float], None],
        on_fee_unread: Callable[[], None],
        on_failure: Callable[[str], None],
        registry_status: Optional[Callable[[], Awaitable[str]]] = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.on_fee = on_fee
        self.on_fee_unread = on_fee_unread
        self.on_failure = on_failure
        self.registry_status = registry_status
        self._status: Optional[str] = None
        self._acceptance_error: Optional[BaseException] = None
        self._fee_reads: Set[asyncio.Task] = set()

    async def wait_for_publishing_acceptance(self, invocations):
        try:
            await super().wait_for_publishing_acceptance(invocations)
        except Exception as e:
            self._acceptance_error = e
            raise

    async def _publishing_allowed(self) -> bool:
        """Only an ACTIVE staker publishes; each status change is logged once.
        A failed read never stops publishing."""
        if self.registry_status is None:
            return True
        try:
            status = await asyncio.wait_for(
                self.registry_status(), STATUS_READ_TIMEOUT_S
            )
        except Exception as e:
            logger.warning(
                f"Could not read the registry status, publishing anyway: {e!r}"
            )
            return True
        if status != self._status:
            if status != STATUS_ACTIVE:
                logger.warning(
                    f"Registry status {status} for {self.publisher_name}: not "
                    "publishing until it is ACTIVE again. `pragma-validator status` "
                    "shows the next step."
                )
            else:
                if self._status is not None:
                    logger.info("Registry status ACTIVE again: publishing resumes")
                # a whitelist read while not ACTIVE may be empty: read it again
                self._allowed_sources_at = 0.0
            self._status = status
        return status == STATUS_ACTIVE

    async def update_price_feeds(self, entries: List[Entry]):
        if entries and not await self._publishing_allowed():
            return None
        errors = self.consecutive_push_error
        self._acceptance_error = None
        try:
            response = await super().update_price_feeds(entries)
        except Exception:
            self.on_failure(failure_reason(self._acceptance_error))
            raise
        if self.consecutive_push_error > errors:
            self.on_failure(failure_reason(self._acceptance_error))
        for invocation in response or []:
            task = asyncio.create_task(self._record_fee(invocation.hash))
            self._fee_reads.add(task)
            task.add_done_callback(self._fee_reads.discard)
        return response

    async def _record_fee(self, tx_hash: int) -> None:
        try:
            receipt = await asyncio.wait_for(
                self.client.full_node_client.get_transaction_receipt(tx_hash),
                FEE_READ_TIMEOUT_S,
            )
            self.on_fee(receipt.actual_fee.amount / 10**18)
        except Exception as e:
            logger.warning(f"Could not read the fee of {hex(tx_hash)}: {e!r}")
            self.on_fee_unread()


class ValidatorMetrics:
    def __init__(
        self, health_server: Optional[FastAPIHealthServer], config: ValidatorConfig
    ):
        registry = health_server.metrics.registry if health_server else None
        self.enabled = registry is not None
        if not self.enabled:
            return
        build = Info(
            "validator_publisher_build",
            "Release and config of this publisher",
            registry=registry,
        )
        build.info({"version": __version__, "config_hash": config_hash(config)})
        self.status = Gauge(
            "validator_publisher_registry_status",
            "1 for the current ValidatorRegistry status of this publisher",
            ["status"],
            registry=registry,
        )
        self.registry = registry
        # created on the first read: a 0 before it would fire the balance alerts
        self.balance: Optional[Gauge] = None
        self.last_tx_fee = Gauge(
            "validator_publisher_last_tx_fee_strk",
            "STRK paid by the last push transaction",
            registry=registry,
        )
        self.tx_fee_total = Counter(
            "validator_publisher_tx_fee_strk",
            "STRK paid by push transactions",
            registry=registry,
        )
        self.fee_unread = Counter(
            "validator_publisher_tx_fee_unread",
            "Push transactions whose fee could not be read",
            registry=registry,
        )
        self.tx_failures = Counter(
            "validator_publisher_tx_failures",
            "Failed pushes, by reason",
            ["reason"],
            registry=registry,
        )
        self.refresh_failures = Counter(
            "validator_publisher_status_refresh_failures",
            "Failed reads of the registry status or the signer balance",
            registry=registry,
        )
        self.pair_sources = Gauge(
            "validator_publisher_pair_sources",
            "Allowed sources that answered in the last poll for this pair",
            ["pair"],
            registry=registry,
        )

    def record_tx_fee(self, strk: float) -> None:
        if self.enabled:
            self.last_tx_fee.set(strk)
            self.tx_fee_total.inc(strk)

    def record_fee_unread(self) -> None:
        if self.enabled:
            self.fee_unread.inc()

    def record_tx_failure(self, reason: str) -> None:
        if self.enabled:
            self.tx_failures.labels(reason=reason).inc()

    def record_balance(self, strk: float) -> None:
        if not self.enabled:
            return
        if self.balance is None:
            self.balance = Gauge(
                "validator_publisher_signer_balance_strk",
                "STRK left on the oracle signer account",
                registry=self.registry,
            )
        self.balance.set(strk)

    def record_sources(self, pair: str, count: int) -> None:
        if self.enabled:
            self.pair_sources.labels(pair=pair).set(count)

    async def refresh_forever(self, config: ValidatorConfig, chain: PilotChain) -> None:
        if not self.enabled:
            return
        staker = int(config.staker_address, 16)
        signer = int(config.oracle_signer_address, 16)
        while True:
            try:
                status = await chain.publisher_status(staker)
                self.status.clear()
                self.status.labels(status=status).set(1)
                self.record_balance(await chain.strk_balance(signer) / 10**18)
            except Exception as e:
                logger.warning(f"Could not refresh the registry status: {e}")
                self.refresh_failures.inc()
            await asyncio.sleep(STATUS_REFRESH_S)


SIGNER_REPLACED = "SIGNER_REPLACED"


def registry_gate(
    chain: PilotChain, config: ValidatorConfig
) -> Callable[[], Awaitable[str]]:
    """The staker's registry status, or SIGNER_REPLACED when the staker is ACTIVE
    with another oracle signer: the Oracle only accepts the bound signer."""
    staker = int(config.staker_address, 16)
    signer = int(config.oracle_signer_address, 16)

    async def read() -> str:
        status = await chain.publisher_status(staker)
        if status == STATUS_ACTIVE and await chain.oracle_signer(staker) != signer:
            return SIGNER_REPLACED
        return status

    return read


def build_pusher(
    config: ValidatorConfig,
    client: PragmaOnChainClient,
    chain: PilotChain,
    metrics: "ValidatorMetrics",
    health_server: Optional[FastAPIHealthServer],
) -> RecordingPusher:
    return RecordingPusher(
        client=client,
        on_fee=metrics.record_tx_fee,
        on_fee_unread=metrics.record_fee_unread,
        on_failure=metrics.record_tx_failure,
        on_successful_push=health_server.update_last_push if health_server else None,
        publisher_name=config.staker_address,
        rpc_urls=[config.rpc_url],
        registry_status=registry_gate(chain, config),
    )


def config_hash(config: ValidatorConfig) -> str:
    """Identifies operators running the same settings, secrets excluded."""
    public = config.model_dump(exclude={"private_key", "rpc_url"})
    return hashlib.sha256(repr(sorted(public.items())).encode()).hexdigest()[:12]


async def run(config: ValidatorConfig) -> None:
    stop = asyncio.Event()
    _install_signal_handlers(stop)
    price_config = config.price_config()
    health_server = _create_health_server(
        health_port=config.health_port,
        health_server_type="fastapi",
        max_seconds_without_push=_default_max_seconds_without_push([price_config]),
        max_seconds_without_poll=MAX_SECONDS_WITHOUT_POLL,
    )
    if health_server:
        await health_server.start()

    try:
        client = build_onchain_client(config)
        chain = build_chain(config)
        metrics = ValidatorMetrics(health_server, config)
        fetcher_client = await build_fetcher_client(config)
        allowed_sources = set(await chain.allowed_sources())
        if stop.is_set():
            return

        pusher = build_pusher(config, client, chain, metrics, health_server)
        listener = PriceListener(
            request_handler=PublisherRequestHandler(client, config.staker_address),
            price_config=price_config,
            polling_frequency_in_s=LISTENER_POLLING_S,
        )
        orchestrator = CoverageOrchestrator(
            pairs=config.pairs,
            allowed_sources=allowed_sources,
            on_coverage=metrics.record_sources,
            poller=PricePoller(fetcher_client=fetcher_client),
            listeners=[listener],
            pusher=pusher,
            poller_refresh_interval=POLLER_REFRESH_S,
            health=health_server.status if health_server else None,
            stop_event=stop,
        )
        background = [
            asyncio.create_task(metrics.refresh_forever(config, chain)),
            asyncio.create_task(orchestrator.refresh_allowed_sources_forever(chain)),
        ]
        try:
            logger.info(
                f"🚀 validator-publisher {__version__} publishing for {config.staker_address}"
            )
            await orchestrator.run_forever()
        finally:
            for task in background:
                task.cancel()
    finally:
        if health_server:
            await health_server.stop()
