# validator-comparator

Aggregation comparison of the validator publishing pilot (pragma-oracle
`docs/validator-publishing/SPEC.md`, §7). Every minute and for every pilot
pair, it computes the four series on the same entries, with the feed rules of
`validator-publisher` (`validator_publisher/feed.py`, lists pinned in
`pilot.json`):

- `per_source`: the production Oracle aggregation, restricted to approved operators;
- `operator_based`: one vote per operator, the series `feed-status` checks;
- `stake_weighted`: weighted by protocol staking power, read once per epoch;
- `capped_stake_weighted`: the same, each operator capped at 5%.

Each sample is stored next to the production median (mainnet Oracle) and the
independent reference (`pragma_sdk` reference provider, direct venue prices),
with the raw entries, registry state, stake and push fees, so every series can
be recomputed.

Each sample also stores the manipulation cost of every series at 1% and 5%:
the fewest operators, and the smallest share of staking power, an attacker
must control to move it that far. The attack pool is every approved ACTIVE
operator; a compromised one publishes on every label the pair allows. Every
subset is tried (pools up to 12 operators).

## Run

```bash
export PILOT_RPC_URL=...    # RPC of the pilot network
export MAINNET_RPC_URL=...  # mainnet RPC, production median
pragma-validator-compare run --network sepolia --db comparator.sqlite
```

`--once` takes one sample and exits. Metrics are served on `:9110/metrics`
(`validator_comparator_*`).

## Report

```bash
pragma-validator-compare report --db comparator.sqlite --from 2027-01-05 --to 2027-02-04 --out report/
```

Writes `report.md` and `series.csv`: per pair and series, status shares,
non-valid intervals, deviation from production and from the reference (p50,
p99), operator and source coverage, manipulation cost; newest entry age per
pair; fees per operator. The database is opened read-only.

Storage is a local SQLite file only: the comparator holds no credential of any
other database.
