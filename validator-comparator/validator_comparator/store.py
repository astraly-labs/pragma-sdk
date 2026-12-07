"""
SQLite store of the 30-day comparison. Raw entries, the registry state and
the stake are kept next to the series, so every series and the manipulation
cost can be recomputed from the inputs. Amounts above 2**63 (stake, fees) are
stored as decimal text.
"""

import json
import sqlite3

from typing import Iterable, List, Optional

from validator_publisher.chain import OracleSpotEntry
from validator_publisher.feed import SeriesValue

from validator_comparator.chain import Push, StakeSnapshot
from validator_comparator.manipulation import Cost

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    pair TEXT, operator TEXT, source TEXT, timestamp INTEGER, price INTEGER,
    PRIMARY KEY (pair, operator, source, timestamp)
);
CREATE TABLE IF NOT EXISTS pair_samples (
    ts INTEGER, pair TEXT, decimals INTEGER, newest_age_s INTEGER,
    unapproved INTEGER, excluded INTEGER,
    active_operators TEXT, allowed_sources TEXT, stake_epoch INTEGER,
    production REAL, reference REAL,
    PRIMARY KEY (ts, pair)
);
CREATE TABLE IF NOT EXISTS series_samples (
    ts INTEGER, pair TEXT, series TEXT, status TEXT, price REAL,
    operators INTEGER, sources INTEGER, withheld_reason TEXT,
    PRIMARY KEY (ts, pair, series)
);
CREATE TABLE IF NOT EXISTS stake_epochs (
    epoch INTEGER PRIMARY KEY, total_strk TEXT, total_btc TEXT
);
CREATE TABLE IF NOT EXISTS stakes (
    epoch INTEGER, operator TEXT, strk TEXT, btc TEXT, weight REAL,
    PRIMARY KEY (epoch, operator)
);
CREATE TABLE IF NOT EXISTS fees (
    tx_hash TEXT PRIMARY KEY, block INTEGER, ts INTEGER, operator TEXT, fee_fri TEXT
);
CREATE TABLE IF NOT EXISTS manipulation_samples (
    ts INTEGER, pair TEXT, series TEXT, threshold REAL,
    operators INTEGER, stake_share REAL, pool INTEGER,
    PRIMARY KEY (ts, pair, series, threshold)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def _hex(value: int) -> str:
    return hex(value)


SCHEMA_VERSION = "1"


class Store:
    def __init__(self, path: str) -> None:
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)
        version = self.get_meta("schema_version")
        if version is None:
            self.set_meta("schema_version", SCHEMA_VERSION)
        elif version != SCHEMA_VERSION:
            self.db.close()
            raise RuntimeError(
                f"{path} has schema {version}, this comparator writes {SCHEMA_VERSION}"
            )

    def close(self) -> None:
        self.db.close()

    def get_meta(self, key: str) -> Optional[str]:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))
        self.db.commit()

    def add_entries(self, pair: str, entries: Iterable[OracleSpotEntry]) -> None:
        self.db.executemany(
            "INSERT OR IGNORE INTO entries VALUES (?, ?, ?, ?, ?)",
            [
                (pair, _hex(e.publisher), _hex(e.source), e.timestamp, e.price)
                for e in entries
            ],
        )

    def add_pair_sample(
        self,
        ts: int,
        pair: str,
        decimals: int,
        newest_age_s: Optional[int],
        unapproved: int,
        excluded: int,
        active_operators: Iterable[int],
        allowed_sources: Iterable[int],
        stake_epoch: Optional[int],
        production: Optional[float],
        reference: Optional[float],
        series: List[SeriesValue],
    ) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO pair_samples VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ts,
                pair,
                decimals,
                newest_age_s,
                unapproved,
                excluded,
                json.dumps(sorted(_hex(o) for o in active_operators)),
                json.dumps(sorted(_hex(s) for s in allowed_sources)),
                stake_epoch,
                production,
                reference,
            ),
        )
        self.db.executemany(
            "INSERT OR REPLACE INTO series_samples VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    ts,
                    pair,
                    s.series.value,
                    s.status.value,
                    None if s.value is None else s.value / 10**decimals,
                    s.operators,
                    s.sources,
                    None if s.withheld_reason is None else s.withheld_reason.value,
                )
                for s in series
            ],
        )
        self.db.commit()

    def add_costs(self, ts: int, pair: str, pool: int, costs: List[Cost]) -> None:
        self.db.executemany(
            "INSERT OR REPLACE INTO manipulation_samples VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    ts,
                    pair,
                    c.series.value,
                    c.threshold,
                    c.operators,
                    c.stake_share,
                    pool,
                )
                for c in costs
            ],
        )
        self.db.commit()

    def add_stake(self, snapshot: StakeSnapshot) -> None:
        weights = snapshot.weights()
        self.db.execute(
            "INSERT OR REPLACE INTO stake_epochs VALUES (?, ?, ?)",
            (snapshot.epoch, str(snapshot.total_strk), str(snapshot.total_btc)),
        )
        self.db.executemany(
            "INSERT OR REPLACE INTO stakes VALUES (?, ?, ?, ?, ?)",
            [
                (snapshot.epoch, _hex(o), str(s.strk), str(s.btc), weights[o])
                for o, s in snapshot.operators.items()
            ],
        )
        self.db.commit()

    def add_fee(self, push: Push, fee: int) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO fees VALUES (?, ?, ?, ?, ?)",
            (
                _hex(push.tx_hash),
                push.block,
                push.timestamp,
                _hex(push.operator),
                str(fee),
            ),
        )
        self.db.commit()

    def has_fee(self, tx_hash: int) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM fees WHERE tx_hash = ?", (_hex(tx_hash),)
        ).fetchone()
        return row is not None
