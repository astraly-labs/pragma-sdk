"""
The pilot feed as a consumer must read it. The pilot Oracle runs the
production class unchanged: it returns a median whatever the number of
sources, and only drops entries an hour older than the newest one. So the
read path rules (SPEC §5.5) are applied here, the reading the comparator and
any consumer of the pilot use:

- only entries of operators Pragma approved and the registry holds ACTIVE,
  on sources it allows and that quote the pair (`PAIR_SOURCES`), count: the
  Oracle checks the registry when an entry is published, not when it is
  read, so a revoked operator's last entries would otherwise stay in the
  median for up to an hour;
- one vote per operator: the median of its own fresh markets, when it has at
  least MIN_SOURCES_PER_PAIR of them. The source of an entry is a label its
  publisher writes, which nothing verifies: made-up labels only help reach
  that bar and never give a second vote;
- the value is the median of the votes, given only with MIN_VOTERS_PER_PAIR
  voters (WITHHELD otherwise);
- with no fresh entry at all the feed is STALE.
"""

import collections
import statistics

from dataclasses import dataclass
from enum import StrEnum
from typing import Dict, FrozenSet, List, Optional, Set

from validator_publisher.chain import OracleSpotEntry, PilotChain
from validator_publisher.deployments import approved_operators, pair_sources
from validator_publisher.source_coverage import MIN_SOURCES_PER_PAIR

# Operators push at least every time_difference (1800 s by default); the
# margin covers the listener poll and the transaction inclusion.
MAX_ENTRY_AGE_S = 2400
MIN_VOTERS_PER_PAIR = 3
STATUS_ACTIVE = "ACTIVE"


class FeedStatus(StrEnum):
    VALID = "VALID"
    WITHHELD = "WITHHELD"
    STALE = "STALE"


class WithheldReason(StrEnum):
    VOTERS = "voters"


@dataclass(frozen=True)
class FeedReading:
    pair: str
    status: FeedStatus
    price: Optional[float]
    voters: int
    markets: int
    newest_age_s: Optional[int]
    # approved operators with fresh entries on too few markets to vote
    non_voting: int = 0
    # entries of operators Pragma has not approved
    unapproved: int = 0
    # entries of inactive operators, disallowed sources or sources off the pair
    excluded: int = 0
    withheld_reason: Optional[WithheldReason] = None


def read_feed(
    pair: str,
    entries: List[OracleSpotEntry],
    now: int,
    decimals: int,
    active_publishers: Set[int],
    approved_publishers: FrozenSet[int],
    allowed_sources: Set[int],
    max_age_s: int = MAX_ENTRY_AGE_S,
    min_markets: int = MIN_SOURCES_PER_PAIR,
    min_voters: int = MIN_VOTERS_PER_PAIR,
) -> FeedReading:
    approved = [e for e in entries if e.publisher in approved_publishers]
    eligible = [
        e
        for e in approved
        if e.publisher in active_publishers and e.source in allowed_sources
    ]
    fresh = sorted(
        (e for e in eligible if now - e.timestamp <= max_age_s),
        key=lambda e: e.timestamp,
    )
    # one price per operator and market, the newest
    by_operator: Dict[int, Dict[int, int]] = collections.defaultdict(dict)
    for entry in fresh:
        by_operator[entry.publisher][entry.source] = entry.price
    voting = {
        operator: markets
        for operator, markets in by_operator.items()
        if len(markets) >= min_markets
    }
    votes = [statistics.median(markets.values()) for markets in voting.values()]

    reason = None
    if not fresh:
        status = FeedStatus.STALE
    elif len(votes) < min_voters:
        status, reason = FeedStatus.WITHHELD, WithheldReason.VOTERS
    else:
        status = FeedStatus.VALID

    newest = max((e.timestamp for e in eligible), default=None)
    return FeedReading(
        pair=pair,
        status=status,
        price=statistics.median(votes) / 10**decimals
        if status == FeedStatus.VALID
        else None,
        voters=len(votes),
        markets=len({source for markets in voting.values() for source in markets}),
        # an entry stamped in the future is as fresh as it gets
        newest_age_s=None if newest is None else max(0, now - newest),
        non_voting=len(by_operator) - len(voting),
        unapproved=len(entries) - len(approved),
        excluded=len(approved) - len(eligible),
        withheld_reason=reason,
    )


async def read_pilot_feed(
    chain: PilotChain,
    pair: str,
    max_age_s: int = MAX_ENTRY_AGE_S,
    min_voters: int = MIN_VOTERS_PER_PAIR,
) -> FeedReading:
    entries = await chain.spot_entries(pair)
    approved = approved_operators(chain.network)
    active = {
        publisher
        for publisher in {e.publisher for e in entries} & approved
        if await chain.publisher_status(publisher) == STATUS_ACTIVE
    }
    return read_feed(
        pair,
        entries,
        now=await chain.block_timestamp(),
        decimals=await chain.decimals(pair),
        active_publishers=active,
        approved_publishers=approved,
        allowed_sources=set(await chain.allowed_sources()) & pair_sources(pair),
        max_age_s=max_age_s,
        min_voters=min_voters,
    )
