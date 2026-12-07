import asyncio
import calendar
import logging
import os
import sqlite3

from datetime import datetime

import click

from prometheus_client import CollectorRegistry, start_http_server

from pragma_sdk.common.fetchers.handlers.reference_price import (
    get_reference_price_provider,
)

import validator_publisher

from validator_publisher.chain import PilotChain
from validator_publisher.deployments import PILOT_LISTS, get_deployment

from validator_comparator import __version__
from validator_comparator.chain import ComparatorChain
from validator_comparator.metrics import ComparatorMetrics
from validator_comparator.report import build_report, to_csv, to_markdown
from validator_comparator.sampler import Sampler
from validator_comparator.store import Store


@click.group()
def cli() -> None:
    """Aggregation comparison of the validator publishing pilot (SPEC §7)."""


@cli.command()
@click.option("--network", type=click.Choice(["sepolia", "mainnet"]), required=True)
@click.option(
    "--rpc-url",
    envvar="PILOT_RPC_URL",
    required=True,
    help="RPC of the pilot network (env PILOT_RPC_URL).",
)
@click.option(
    "--mainnet-rpc-url",
    envvar="MAINNET_RPC_URL",
    required=True,
    help="Mainnet RPC, for the production median (env MAINNET_RPC_URL).",
)
@click.option("--db", "db_path", required=True, help="SQLite file.")
@click.option("--interval", type=click.IntRange(min=10), default=60, show_default=True)
@click.option("--metrics-port", type=int, default=9110, show_default=True)
@click.option("--once", is_flag=True, help="Take one sample and exit.")
def run(
    network: str,
    rpc_url: str,
    mainnet_rpc_url: str,
    db_path: str,
    interval: int,
    metrics_port: int,
    once: bool,
) -> None:
    """Sample the four series of every pilot pair."""
    logging.basicConfig(level=logging.INFO)
    deployment = get_deployment(network)
    pilot = PilotChain(
        rpc_url, network, deployment.validator_registry, deployment.oracle
    )
    registry = CollectorRegistry()
    metrics = ComparatorMetrics(registry)
    metrics.build.info(
        {
            "version": __version__,
            "publisher_version": validator_publisher.__version__,
            "network": network,
            "approved_operators": str(
                len(PILOT_LISTS["approved_operators"].get(network, []))
            ),
        }
    )
    store = Store(db_path)
    sampler = Sampler(
        ComparatorChain(pilot, mainnet_rpc_url),
        store,
        metrics,
        get_reference_price_provider().get_price,
    )
    try:
        if once:
            asyncio.run(sampler.run_once())
        else:
            start_http_server(metrics_port, registry=registry)
            asyncio.run(sampler.run(interval))
    finally:
        store.close()


def _unix(day: datetime) -> int:
    return calendar.timegm(day.timetuple())


@cli.command()
@click.option("--db", "db_path", required=True, type=click.Path(exists=True))
@click.option(
    "--from", "start", required=True, type=click.DateTime(["%Y-%m-%d"]), help="UTC day"
)
@click.option(
    "--to",
    "end",
    required=True,
    type=click.DateTime(["%Y-%m-%d"]),
    help="UTC day, excluded",
)
@click.option("--out", "out_dir", required=True, type=click.Path(file_okay=False))
def report(db_path: str, start: datetime, end: datetime, out_dir: str) -> None:
    """Write report.md and series.csv for a window."""
    if end <= start:
        raise click.BadParameter("--to must be after --from")
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        result = build_report(db, _unix(start), _unix(end) - 1)
    finally:
        db.close()
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "report.md"), "w") as f:
        f.write(to_markdown(result))
    with open(os.path.join(out_dir, "series.csv"), "w") as f:
        f.write(to_csv(result))
    click.echo(f"{len(result.series)} series over {len(result.pairs)} pairs")


def main() -> None:
    cli()
