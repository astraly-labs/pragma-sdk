# validator-publisher: operator runbook

`validator-publisher` runs next to your Starknet staking node and publishes
Pragma prices for the validator publishing pilot. It signs with a dedicated
**oracle signer** account bound to your staker address. Pilot prices are
published on-chain in shadow: no protocol reads them, they are compared with
Pragma's production oracle.

Current release: [`validator-publisher-v0.1.3`](https://github.com/astraly-labs/pragma-sdk/releases/tag/validator-publisher-v0.1.3), image
`ghcr.io/astraly-labs/pragma-sdk/validator-publisher@sha256:aae6521bf081612c3faa2b1ef8924473726b42f919199314de8038266189f93c`.
Verify it before the first run (section 8, step 1).

Commands below use the image; `pragma-validator` is its entrypoint:

```bash
alias pragma-validator='docker run --rm -it --env-file ./oracle-signer.env \
  -v "$PWD/validator-publisher:/config" --network pathfinder_net \
  ghcr.io/astraly-labs/pragma-sdk/validator-publisher@sha256:aae6521bf081612c3faa2b1ef8924473726b42f919199314de8038266189f93c'
```

`--network pathfinder_net` puts the container on your node's Docker network, so `rpc_url` can name the node container (`http://pathfinder:9545/rpc/v0_10`). Use your node's network name. If the node is not a container on this host, see [Remote RPC](#remote-rpc).

## 1. Requirements

- A synced Starknet full node serving JSON-RPC 0.10 (Pathfinder or Juno), reachable from the container.
  - **mainnet**: your own node. Every Starknet read, on-chain price sources included, goes through it, and the publisher never falls back to a public RPC. A shared endpoint would make every operator fail or read the same wrong value at once.
  - **Sepolia**: your node, or a public endpoint such as the Starknet Foundation's `https://sepolia.nodes.starknet.org/rpc/v0_10`. Public endpoints rate-limit, so expect occasional timeouts.
- An active staker: not exiting, with a self-stake of at least the pilot minimum:
  - **Sepolia**: 1 STRK. No Sepolia staker yet? See [section 13](#13-sepolia-create-a-test-staker);
  - **mainnet**: 20,000 STRK.
- Docker with the compose plugin.
- STRK on the oracle signer for gas. A publisher spends about **140 STRK per day** on either network: fees are almost all L2 gas, priced the same on Sepolia and mainnet (about 30 gfri per L2 gas in November 2026). Measured on Sepolia from 2026-11-17 to 2026-11-20: 115 to 148 STRK per day, about 2.1 STRK per push of the 5 pairs, 2 pushes per hour on calm markets and up to 7 when prices move. The cost follows the L2 gas price.
  - **Sepolia**: test STRK from the faucet. Fund the test length plus one day, for example 450 STRK for a 2-day test.
  - **mainnet**: keep at least one week of gas, 1,000 STRK, and top up weekly.
  - `preflight` fails below 150 STRK (`min_signer_balance_strk` in the config), about a day of pushes. Alerts: `ValidatorPublisherLowBalance` below 150 STRK, `ValidatorPublisherBalanceCritical` below 35 STRK (about 6 hours), and `ValidatorPublisherBalanceRunningOut` when the balance would reach zero within 12 hours at the current spend.
  - Transaction fees are not capped: a push is never skipped because gas is expensive. `ValidatorPublisherHighTxFee` fires when a push transaction costs over 7 STRK, more than 3 times the usual.
- An accurate clock (NTP). The oracle rejects entries with bad timestamps.

## 2. Keys

Starknet staking separates the staker (cold), reward (cold) and operational (hot, attestation) addresses. The oracle signer is a **fourth, dedicated** hot account:

- Never reuse the staker, reward or operational address. The registry rejects it at registration and revokes it if it is reused later.
- It only needs to sign `publish_data_entries` on the pilot oracle and hold STRK for gas.
- The staker key never goes on the publisher host. Registration only asks the staker to sign one transaction from its usual wallet.

Create the oracle signer as an OpenZeppelin account, with starkli or sncast.

starkli:

```bash
starkli signer keystore new oracle-signer.keystore.json
starkli account oz init oracle-signer.account.json --keystore oracle-signer.keystore.json
# send STRK to the address printed above, then:
starkli account deploy oracle-signer.account.json --keystore oracle-signer.keystore.json --rpc <node rpc>
# oracle-signer.env (step 3), readable by you only; the key is never printed:
(umask 077; printf 'ORACLE_SIGNER_PRIVATE_KEY=%s\n' \
  "$(starkli signer keystore inspect-private oracle-signer.keystore.json --raw)" > oracle-signer.env)
```

sncast:

```bash
sncast account create --type oz --name oracle-signer --url <node rpc>
# send STRK to the address printed above, then:
sncast account deploy --name oracle-signer --url <node rpc>
# oracle-signer.env (step 3), readable by you only; "alpha-mainnet" on mainnet:
(umask 077; printf 'ORACLE_SIGNER_PRIVATE_KEY=%s\n' \
  "$(jq -r '."alpha-sepolia"."oracle-signer".private_key' ~/.starknet_accounts/starknet_open_zeppelin_accounts.json)" > oracle-signer.env)
```

Instead of the raw key, the publisher can also read the starkli keystore (`keystore:PATH:PASSWORD`, step 3).

Accounts with a guardian or a hardware signer cannot be used: the publisher signs every transaction itself with one Stark key. `preflight` checks that the account validates a transaction signed with this key (`signer key`), without sending it. OpenZeppelin accounts are the tested path.

## 3. Configure

The container runs as uid 10001 and writes the config into `./validator-publisher`, so give it that directory:

```bash
sudo install -d -m 700 -o 10001 -g 10001 validator-publisher
pragma-validator init -o /config/validator-publisher.yaml \
  --network sepolia \
  --rpc-url http://pathfinder:9545/rpc/v0_10 \
  --staker-address 0x<your staker address> \
  --oracle-signer-address 0x<oracle signer address>
```

`init` writes the config readable by the container user only. The private key is read from `ORACLE_SIGNER_PRIVATE_KEY` by default, in `oracle-signer.env` (step 2). To type it instead, without echo or shell history:

```bash
(umask 077; read -rsp 'oracle signer private key: ' KEY && printf 'ORACLE_SIGNER_PRIVATE_KEY=%s\n' "$KEY" > oracle-signer.env)
```

Other sources: `keystore:/config/key.json:PASSWORD`, `aws:SECRET_NAME`, `gcp:SECRET_NAME`.

The config is versioned (`schema_version`). Unknown fields are refused and only the pilot pairs are accepted. Contract addresses ship with each release and are not part of the config.

## 4. Preflight

```bash
pragma-validator preflight -c /config/validator-publisher.yaml
```

Every line must be `ok` before you publish. `warn` lines do not block. Preflight checks:

- the node: chain id, RPC version, sync, clock;
- the oracle signer: deployed, balance;
- key separation, self-stake and registration;
- a dry-run fetch: at least 4 allowed sources per pair, within 2% of independent venues, and no fetcher reading Pragma's oracle.

Registration shows as failing until step 5 is done.

## 5. Register

```bash
pragma-validator register -c /config/validator-publisher.yaml
```

1. The command sends `declare_oracle_signer(staker)` from the oracle signer.
2. It prints the call the **staker** must sign: `bind_oracle_signer(<oracle signer>)` on the ValidatorRegistry. ValidatorRegistry addresses:
   - **Sepolia**: `0x056f2c0121bbd89983de8e6a300966115c7b7692a1ba38546d6cc2036b92ab58`;
   - **mainnet**: not deployed yet, published with the mainnet release.

   Sign it from the staker wallet, for example:

   ```bash
   starkli invoke <registry> bind_oracle_signer <oracle signer> \
     --account staker.account.json --keystore staker.keystore.json --rpc <node rpc>
   ```

   or:

   ```bash
   sncast --account staker invoke --url <node rpc> \
     --contract-address <registry> --function bind_oracle_signer --calldata <oracle signer>
   ```

3. Run `preflight` again: registration must be `active`.

## 6. Run

Add `deploy/docker-compose.yaml` to your node's compose file (it pins the current release), then:

```bash
docker compose up -d validator-publisher
curl -s localhost:8080/health   # liveness: the poll loop runs
curl -s localhost:8080/ready    # readiness: pushes succeed
pragma-validator status -c /config/validator-publisher.yaml
```

The first push happens within a minute: a new publisher has no entries yet. Afterwards it pushes when its own entries are older than `time_difference` (1800 s) or deviate more than `price_deviation` (1%).

`/ready` returns 503 with `"state": "warming_up"` until the container's first push. That takes about a minute on a new publisher. After a restart it can take up to `time_difference` (30 minutes): the publisher does not push again while its entries on-chain are fresh. Once it has pushed, `/ready` returns 503 `stale` after 3660 s without a push.

### Remote RPC

When the node is not a container on the same host, drop `--network pathfinder_net` from the alias and the `networks:` blocks from `deploy/docker-compose.yaml`, and set `rpc_url` to the node's URL. Remote RPC is for Sepolia, or for your own node on another host: on mainnet, `rpc_url` must be your node (section 1).

## 7. Monitoring

- Scrape `:8080/metrics` and load `deploy/alerts.rules.yml`.
- Key metrics:
  - `validator_publisher_registry_status{status}`
  - `validator_publisher_signer_balance_strk`
  - `pragma_pusher_last_push_timestamp_seconds`
  - `validator_publisher_build_info{version,config_hash}`
  - `validator_publisher_pair_sources{pair}`: sources that answered in the last poll, among those the feed counts for the pair; below 4, this operator does not vote on the pair
  - `validator_publisher_tx_failures_total{reason}`, `validator_publisher_tx_fee_strk_total`, `validator_publisher_last_tx_fee_strk`
- Read the pilot feed the way a consumer does:

  ```bash
  pragma-validator feed-status --network sepolia --rpc-url <node url>
  ```

  For each pair it prints `VALID` with the price, `WITHHELD (voters)`, or `STALE`, then the counts behind it:
  - `voters`: approved `ACTIVE` operators with fresh entries (under 40 min) on at least 4 markets of the pair. Each votes once, with the median of its own markets; the price is the median of the votes;
  - `markets`: markets the voters publish;
  - `non-voting`: approved operators with fresh entries on fewer than 4 markets;
  - `unapproved`: entries of operators Pragma has not approved yet. Anyone with the minimum self-stake can publish, so during the pilot only operators whose manifest was merged count;
  - `excluded`: entries of operators that are not `ACTIVE`, or on sources the registry does not allow or that do not quote the pair.

  A pair is `VALID` only with at least 3 voters. The source of an entry is a name its operator writes and the chain cannot check: made-up names never give an operator a second vote. A revoked operator drops out at once. `--min-voters 1` reads a test deployment with a single operator; it prints `TEST MODE` and never exits with 0.

  Exit codes: 0 when every pair is `VALID`, 1 when one is not, 2 when the feed cannot be read. From 0.1.2, RPC errors are retried 3 times before exit 2; 0.1.1 exits with 1 on any error. `feed-status` only reads, so any RPC of the network works, for example the Starknet Foundation's `https://mainnet.nodes.starknet.org/rpc/v0_10` or `https://sepolia.nodes.starknet.org/rpc/v0_10`.
- Keep ports 8080 (publisher), 3000, 9090 and the node's RPC off the public internet.

## 8. Upgrade and rollback

Releases are tagged `validator-publisher-vX.Y.Z`. Each image is signed (cosign, keyless), with an SBOM and build provenance. Rollouts are staged: Pragma's validator first, then waves of operators. Upgrade when your wave is announced.

1. Verify the new image's signature against the exact release Pragma announced, `X.Y.Z` below, and the commit its release notes print, `<commit>`. Only install that release, never one older than the one you run: an older image is signed too.

   ```bash
   cosign verify ghcr.io/astraly-labs/pragma-sdk/validator-publisher@<digest> \
     --certificate-identity 'https://github.com/astraly-labs/pragma-sdk/.github/workflows/validator-publisher-release.yml@refs/tags/validator-publisher-vX.Y.Z' \
     --certificate-github-workflow-sha <commit> \
     --certificate-oidc-issuer https://token.actions.githubusercontent.com
   ```

   It prints the verified claims and exits with 0. Without cosign, the GitHub CLI checks the build provenance:

   ```bash
   gh attestation verify oci://ghcr.io/astraly-labs/pragma-sdk/validator-publisher@<digest> --repo astraly-labs/pragma-sdk \
     --cert-identity 'https://github.com/astraly-labs/pragma-sdk/.github/workflows/validator-publisher-release.yml@refs/tags/validator-publisher-vX.Y.Z' \
     --source-digest <commit> && echo verified
   ```

   Releases before 0.1.5 print no commit: drop the commit flag for them.

   Success is exit code 0. Outside an interactive terminal `gh` prints nothing on success, hence the `echo`.
2. Run `preflight` with the new image.
3. Replace the digest in your compose file and run `docker compose up -d validator-publisher`.
4. Check `/ready` and `status`.

Rollback: verify the previous digest against its own release (step 1 with that release's version and commit), put it back and run `docker compose up -d validator-publisher`. Config files stay compatible with the previous release, and no on-chain action is needed.

Changes per release:

- **0.1.1**: `feed-status`, metric `validator_publisher_pair_sources{pair}`, alert `ValidatorPublisherLowSourceCoverage`. Reload `deploy/alerts.rules.yml`. No config change.
- **0.1.2**: `feed-status` counts only the sources that quote each pair, markets published by a strict majority of operators, and requires 3 operators. `validator_publisher_pair_sources{pair}` and `preflight` count the same sources. The publisher only runs the fetchers of those markets, so DefiLlama and other non-market sources are no longer fetched. `feed-status` retries RPC errors and exits with 2 when it cannot read the feed. Metric `validator_publisher_last_tx_fee_strk`, alerts `ValidatorPublisherHighTxFee` and `ValidatorPublisherBalanceRunningOut`, balance alerts at 150 and 35 STRK: reload `deploy/alerts.rules.yml`. Config: `min_signer_balance_strk` now defaults to 150; files written by `init` before 0.1.2 contain `min_signer_balance_strk: 50`, set it to 150.
- **0.1.3**: `feed-status` gives one vote per approved operator (the median of its own markets, with at least 4 of them) and takes the median of the votes, with at least 3 voters; columns `voters`, `non-voting` and `unapproved` replace `operators` and `minority`, and `--min-voters` replaces `--min-operators`. `preflight`, `register` and `rotate` check that the signer account validates this key's signature. `init` writes the config with mode 600. Config errors no longer echo values. Metrics `validator_publisher_tx_failures_total{reason}`, `validator_publisher_tx_fee_strk_total`, `validator_publisher_tx_fee_unread_total`, `validator_publisher_status_refresh_failures_total`; the balance is exported only once read. Alerts `ValidatorPublisherTxFailures`, `ValidatorPublisherTxFeeUnread`, `ValidatorPublisherBalanceUnknown`, `ValidatorPublisherStatusStale`: reload `deploy/alerts.rules.yml`. Config: `evm_rpc_urls` is ignored, remove it; `contracts` is refused on mainnet.
- **0.1.4**: Sepolia only: `feed-status` also counts the four Pragma test operators of the multi-operator run. No config, metric or alert change.
- **0.1.5**: Sepolia only: the four test operators of the multi-operator run are removed again, so the approved list is the one of 0.1.3. Release actions and the base image pinned by digest; signatures are verified against the exact release (section 8, step 1). A staker that is not `ACTIVE` logs its registry status once and publishes nothing, instead of one `source not whitelisted` line per entry; `status` prints the next registration step (section 10). No config, metric or alert change.

## 9. Rotate the oracle signer

1. Create and fund a new account (step 2).
2. Run:

   ```bash
   pragma-validator rotate -c /config/validator-publisher.yaml \
     --new-signer-address 0x<new> --new-private-key env:NEW_ORACLE_SIGNER_PRIVATE_KEY
   ```

3. The staker signs the printed `bind_oracle_signer(<new>)`. This releases the old signer in the same transaction.
4. Update `oracle_signer_address` and the key in the config, restart, run `preflight`.
5. Move the remaining STRK off the old signer.

## 10. Revoke

- **Oracle key suspected compromised:** `pragma-validator revoke -c /config/validator-publisher.yaml` (signed by the oracle signer), or `revoke_oracle_signer(<staker>)` signed by the staker from its wallet. Publishing stops at once. Register a new signer to resume.
- **After a revocation:** the client logs `Registry status NOT_BOUND` once and stops publishing; `pragma-validator status` prints the next step. The previous bind consumed the signer's declaration, so run `pragma-validator register` again before the staker signs `bind_oracle_signer`, otherwise the bind reverts with `Signer not declared` (some wallets only show `Result::unwrap failed`).
  - Same signer again, only if the revocation was not for a compromised key: the client resumes on its own once the bind lands.
  - New signer: put its address and key in the config, run `register`, have the staker bind it, then restart. Until the restart, a client still on the old key logs `Registry status SIGNER_REPLACED` and publishes nothing.
- **Automatic:** the registry stops accepting your entries if the staker:
  - sends an unstake intent;
  - is removed from staking;
  - drops below the minimum self-stake;
  - turns the oracle signer into its operational or reward address.

## 11. Leave the pilot

Run `revoke`, stop the container, and move the STRK left on the oracle signer.

## 12. Troubleshooting

- **`rpc version`**: point `rpc_url` at the node's 0.10 endpoint (`/rpc/v0_10` on Pathfinder, `/v0_10` on Juno).
- **`node sync`**: wait for the node to catch up. The publisher reads and writes through it only.
- **`clock`**: fix NTP on the host.
- **`signer balance`**: send STRK to the oracle signer.
- **`registration: declared, waiting for the staker's bind`**: the staker has not signed `bind_oracle_signer` yet.
- **`registration: staker is bound to another signer`**: the config has the wrong oracle signer. Use the bound one, or rotate.
- **`<pair> sources`**: fewer than 4 allowed sources answered. Check outbound HTTPS from the host.
- **`only N allowed source(s) answered` in the logs, `ValidatorPublisherLowSourceCoverage` alert**: your publisher still publishes the sources that answered. The 4-market quorum applies to the feed, across all operators, not to each publisher. Check outbound HTTPS from the host and the fetcher logs. If the same source is missing for every operator, that is a shared upstream failure: report it to Pragma.
- **`feedback loop`**: never expected. Report it to Pragma with the logs.
- **`init`: `PermissionError`**: the config directory is not writable by uid 10001. Run `sudo chown 10001:10001 validator-publisher` (step 3).
- **`IncompatibleRPCVersionWarning ... Expected version: 0.10.2`** (0.1.1): harmless with any 0.10.x node. 0.1.2 no longer prints it.
- **`whitelist: not allowed by the registry, will not be published: DEFILLAMA`** (0.1.1): harmless. DefiLlama is an aggregator, not a market, so the pilot does not count it. 0.1.2 no longer fetches it.
- **`/ready` 503 `warming_up`**: no push yet since the container started. See section 6.

## 13. Sepolia: create a test staker

To test on Sepolia without a staker, stake test STRK from a new account. That account is the staker, and its address is your `staker_address`. Sepolia staking contract: `0x03745ab04a431fc02871a139be6b93d9260b0ff3e779ad9c8b377183b23109f1`. STRK token: `0x04718f5a0fc34cc1af16a1cdee98ffb20c31f5cd61d6ab07201858f4287c938d`.

1. Create and deploy an OpenZeppelin account for the staker, and another for the operational address (step 2's commands). Neither can be the oracle signer. For a test, the reward address can be the staker itself.
2. Fund the staker with at least the stake plus gas from the faucet.
3. Approve, then stake 1 STRK (`1000000000000000000`, the Sepolia minimum). `stake` takes the reward address, the operational address and the amount:

   ```bash
   sncast --account staker invoke --url <node rpc> \
     --contract-address <STRK token> --function approve \
     --calldata <staking contract> 1000000000000000000 0
   sncast --account staker invoke --url <node rpc> \
     --contract-address <staking contract> --function stake \
     --calldata <reward address> <operational address> 1000000000000000000
   ```

The registry reads the staking contract directly: the staker counts as soon as the `stake` transaction is accepted. There is no waiting period. Then continue with step 3; `preflight` must show `staker` and `self stake` ok.
