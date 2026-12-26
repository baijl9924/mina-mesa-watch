# mina-mesa-watch

Zero-dependency multi-endpoint monitor for Mina Protocol (Mesa) mainnet and devnet GraphQL infrastructure, plus a live Decentralized Treasury (DT) Test Phase adaptive threshold calculator.

Live dashboard: https://baijl9924.github.io/mina-mesa-watch/

## What it monitors

Every hour via GitHub Actions (and on demand via CLI), `monitor.py` polls independent public Mina endpoints from two operators (Minascan and Auro Wallet) using only the Python standard library:

- `https://api.minascan.io/node/mainnet/v1/graphql` (mainnet daemon)
- `https://mina-mainnet-graphql.aurowallet.com/graphql` (mainnet daemon)
- `https://api.minascan.io/archive/mainnet/v1/graphql` (mainnet archive, `networkState.maxBlockHeight` lag tracking)
- `https://mina-mainnet-archive.aurowallet.com/graphql` (mainnet archive, o1js `events` liveness probe)
- `https://api.minascan.io/node/devnet/v1/graphql` (devnet daemon)
- `https://mina-devnet-graphql.aurowallet.com/graphql` (devnet daemon)
- CoinGecko spot MINA/USD price for USD equivalents (non-fatal if rate-limited)

Checks performed on each snapshot:

- Cross-endpoint mainnet `stateHash` conflicts across overlapping heights inside a 5-block window, avoiding false fork alerts when two nodes straddle a single block boundary.
- Height skew between synced mainnet daemons, `syncStatus` regressions (such as `BOOTSTRAP`), and daemon `commitId` drift across operators.
- `stakingEpochData.ledger` hash and `totalCurrency` consistency between operators.
- Archive `pendingMaxBlockHeight` lag against the live mainnet daemon tip.
- Live Mesa epoch/slot progression and slot-derived projections for upcoming epochs.
- DT Test Phase adaptive participation and approval thresholds computed directly from live `stakingEpochData.ledger.totalCurrency`, using the formula and schedule published in Mina Research Forum threads [t/7123](https://forums.minaprotocol.com/t/7123) and [t/7279](https://forums.minaprotocol.com/t/7279).

## Public CC0 data feeds

All files written to `data/` are dedicated to the public domain under CC0 1.0 (`DATA_LICENSE`) and published hourly to GitHub Pages:

- `https://baijl9924.github.io/mina-mesa-watch/data/latest.json`
- `https://baijl9924.github.io/mina-mesa-watch/data/history.csv`
- `https://baijl9924.github.io/mina-mesa-watch/data/history.jsonl`
- `https://baijl9924.github.io/mina-mesa-watch/data/metrics.prom`

## CLI usage

No pip install is required (Python 3.11+ standard library only).

```bash
python3 monitor.py
python3 monitor.py --format json
python3 monitor.py --format prom
python3 monitor.py --dt-ask 120000
python3 monitor.py --out-dir data --strict
```

With `--strict`, the CLI exits `2` if the snapshot status is `degraded` or `critical`.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

Code is licensed under MIT (`LICENSE`). Published datasets under `data/` are CC0 1.0 (`DATA_LICENSE`).
