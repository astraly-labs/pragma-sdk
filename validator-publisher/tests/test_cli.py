import os
import stat
import warnings

from unittest.mock import AsyncMock, patch

import pytest

from click.testing import CliRunner
from starknet_py.net.http_client import IncompatibleRPCVersionWarning

from validator_publisher import cli, feed

FEED_ARGS = [
    "feed-status",
    "--network",
    "sepolia",
    "--rpc-url",
    "http://node",
    "--pair",
    "BTC/USD",
]
INIT_ARGS = [
    "--network",
    "sepolia",
    "--rpc-url",
    "http://node",
    "--staker-address",
    "0x1",
    "--oracle-signer-address",
    "0x2",
]


def _reading(status):
    return feed.FeedReading("BTC/USD", status, 100.0, 3, 4, 10)


@pytest.fixture(autouse=True)
def no_backoff():
    with patch.object(cli.asyncio, "sleep", AsyncMock()):
        yield


def _feed_status(side_effect):
    read = AsyncMock(side_effect=side_effect)
    with patch.object(cli.feed, "read_pilot_feed", read):
        result = CliRunner().invoke(cli.cli, FEED_ARGS)
    return result, read


@pytest.mark.parametrize(
    "status, code", [(feed.FeedStatus.VALID, 0), (feed.FeedStatus.STALE, 1)]
)
def test_feed_status_exit_code(status, code):
    result, _ = _feed_status([_reading(status)])
    assert result.exit_code == code


def test_feed_status_retries_rpc_errors():
    result, read = _feed_status([TimeoutError(), _reading(feed.FeedStatus.VALID)])
    assert result.exit_code == 0
    assert read.await_count == 2


def test_feed_status_exits_2_when_the_feed_cannot_be_read():
    result, read = _feed_status(TimeoutError("timed out"))
    assert result.exit_code == cli.EXIT_READ_ERROR
    assert read.await_count == cli.FEED_READ_ATTEMPTS
    assert "ERROR" in result.output


def test_init_explains_a_config_dir_it_cannot_write(tmp_path):
    with patch.object(cli.os, "open", side_effect=PermissionError(13, "denied")):
        result = CliRunner().invoke(
            cli.cli, ["init", "-o", str(tmp_path / "c.yaml"), *INIT_ARGS]
        )
    assert result.exit_code == 1
    assert "chown 10001:10001" in result.output


def test_init_does_not_overwrite(tmp_path):
    output = tmp_path / "c.yaml"
    output.write_text("")
    result = CliRunner().invoke(cli.cli, ["init", "-o", str(output), *INIT_ARGS])
    assert result.exit_code == 1
    assert "already exists" in result.output


def test_init_writes_a_config_only_the_owner_reads(tmp_path):
    output = tmp_path / "c.yaml"
    result = CliRunner().invoke(cli.cli, ["init", "-o", str(output), *INIT_ARGS])
    assert result.exit_code == 0, result.output
    assert stat.S_IMODE(os.stat(output).st_mode) == 0o600


def test_invalid_config_never_echoes_its_values(tmp_path):
    secret = "plainsecretvalue0123456789abcdef"
    path = tmp_path / "c.yaml"
    path.write_text(
        "schema_version: 1\nnetwork: sepolia\nrpc_url: http://node\n"
        "staker_address: 0x1\noracle_signer_address: 0x2\n"
        f"private_key: {secret}\n"
    )
    result = CliRunner().invoke(cli.cli, ["status", "-c", str(path)])
    assert result.exit_code == 1
    assert "private_key" in result.output
    assert secret[:6] not in result.output


def test_invalid_yaml_never_echoes_its_lines(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("private_key: plain:abc: [unclosed\n")
    result = CliRunner().invoke(cli.cli, ["status", "-c", str(path)])
    assert result.exit_code == 1
    assert "invalid YAML" in result.output
    assert "abc" not in result.output


def test_feed_status_test_mode_is_never_valid():
    read = AsyncMock(return_value=_reading(feed.FeedStatus.VALID))
    with patch.object(cli.feed, "read_pilot_feed", read):
        result = CliRunner().invoke(cli.cli, [*FEED_ARGS, "--min-voters", "1"])
    assert result.exit_code == cli.EXIT_NOT_VALID
    assert "TEST MODE" in result.output


@pytest.mark.parametrize(
    "option", [["--min-voters", "0"], ["--max-age", "59"], ["--max-age", "3600"]]
)
def test_feed_status_refuses_out_of_range_options(option):
    result = CliRunner().invoke(cli.cli, [*FEED_ARGS, *option])
    assert result.exit_code == 2
    assert "Invalid value" in result.output


def _warn_with(version):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with patch.object(
            cli.feed,
            "read_pilot_feed",
            AsyncMock(return_value=_reading(feed.FeedStatus.VALID)),
        ):
            CliRunner().invoke(cli.cli, FEED_ARGS)
        warnings.warn(
            f"RPC node with the url http://node uses incompatible version {version}. "
            "Expected version: 0.10.2",
            IncompatibleRPCVersionWarning,
        )
    return caught


def test_rpc_patch_version_warning_is_silenced():
    assert _warn_with("0.10.3") == []


def test_other_rpc_versions_still_warn():
    assert len(_warn_with("0.9.0")) == 1


@pytest.mark.parametrize(
    "state, next_step",
    [
        ({"status": "NOT_BOUND", "bound": 0}, "run `pragma-validator register`"),
        (
            {"status": "NOT_BOUND", "bound": 0, "declared": 0x1},
            "waiting for the staker",
        ),
        ({"status": "ACTIVE", "bound": 0x9}, "or rotate"),
        ({"status": "SUSPENDED", "bound": 0x2}, "contact Pragma"),
        ({"status": "PAUSED", "bound": 0}, "paused by Pragma"),
        ({"status": "ACTIVE", "bound": 0x2}, None),
    ],
)
def test_status_prints_the_next_registration_step(tmp_path, state, next_step):
    from tests.test_preflight import FakeChain

    path = tmp_path / "c.yaml"
    CliRunner().invoke(cli.cli, ["init", "-o", str(path), *INIT_ARGS])
    with patch.object(cli.runner, "build_chain", return_value=FakeChain(**state)):
        result = CliRunner().invoke(cli.cli, ["status", "-c", str(path)])
    assert result.exit_code == 0, result.output
    if next_step is None:
        assert "next:" not in result.output
    else:
        assert next_step in result.output
