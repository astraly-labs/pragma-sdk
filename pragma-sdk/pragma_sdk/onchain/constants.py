from typing import Dict, List
from starknet_py.net.models.chains import StarknetChainId

from pragma_sdk.common.utils import str_to_felt
from pragma_sdk.onchain.types import ContractAddresses, Network


CHAIN_IDS: Dict[Network, StarknetChainId] = {
    "devnet": StarknetChainId.MAINNET,
    "mainnet": StarknetChainId.MAINNET,
    "sepolia": StarknetChainId.SEPOLIA,
}

CHAIN_ID_TO_NETWORK = {v: k for k, v in CHAIN_IDS.items()}

STARKSCAN_URLS: Dict[Network, str] = {
    "mainnet": "https://starkscan.co",
    "sepolia": "https://sepolia.starkscan.co",
}

# Fallback RPCs used when the configured one fails (rpc_monitor) and for
# get_rpc_url(). JSON-RPC 0.10: Starknet 0.14.3 (2026-07) deprecated 0.8 and
# 0.15 deprecates 0.9; the 0.8 URLs previously listed here are all dead
# (Blast shut down, Pathfinder removed 0.8, Cartridge no longer serves the
# `pending` tag). Public, keyless endpoints only: put your own keyed
# endpoint in --rpc-url. Measured 2026-09-14 (20 calls): Cartridge 20/20 ~175ms,
# ZAN 20/20 ~270ms, Nethermind free tier intermittently unreachable (kept last).
# Ordered by preference, pick_rpc takes the first healthy one: the Starknet
# Foundation node comes first at SNF's request, after publishers went down on
# unresponsive public RPCs (2026-11).
RPC_URLS: Dict[Network, List[str]] = {
    "mainnet": [
        "https://mainnet.nodes.starknet.org/rpc/v0_10",
        "https://api.cartridge.gg/x/starknet/mainnet/rpc/v0_10",
        "https://api.zan.top/starknet-mainnet/rpc/v0_10",
        "https://free-rpc.nethermind.io/mainnet-juno/v0_10",
    ],
    # Cartridge stopped serving sepolia (410) by 2026-11-03.
    "sepolia": [
        "https://sepolia.nodes.starknet.org/rpc/v0_10",
        "https://api.zan.top/starknet-sepolia/rpc/v0_10",
        "https://starknet-sepolia-rpc.publicnode.com",
        "https://free-rpc.nethermind.io/sepolia-juno/v0_10",
    ],
}

CONTRACT_ADDRESSES = {
    "mainnet": ContractAddresses(
        publisher_registry_address=1035964020232444284030697086969999610062982650901949616270651804992179237909,
        oracle_proxy_addresss=1202089834814778579992154020333959781277480478747022471664051891421849487195,
        summary_stats_address=2090067484320946173645263594661603017833855811144011943422870527090500064765,
    ),
    "sepolia": ContractAddresses(
        publisher_registry_address=764259049439565269590387705502051444787910047543242149334355727309682685773,
        oracle_proxy_addresss=1526899943909931281366530977873767661043021921869578496106478460498705257242,
        summary_stats_address=2384164285657453557205017005077409893704644163574788258484357745200820117852,
    ),
}


RANDOMNESS_REQUEST_EVENT_SELECTOR = (
    "0xe3e1c077138abb6d570b1a7ba425f5479b12f50a78a72be680167d4cf79c48"
)

DERIBIT_MERKLE_FEED_KEY = str_to_felt("DERIBIT_OPTIONS_MERKLE_ROOT")
