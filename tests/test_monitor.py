"""Unit tests for mina-mesa-watch."""

from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import monitor


def _make_daemon(
    ep_id: str,
    operator: str,
    network: str = "mainnet",
    height: int = 585400,
    state_hash: str = "3NKabc",
    commit: str = "c9e2eac5344da621828c1e96c074b8bdce665b51",
    sync_status: str = "SYNCED",
    staking_hash: str = "jwSY1",
    staking_total: str = "1313854946840039233",
    window: dict[str, str] | None = None,
    reachable: bool = True,
) -> dict:
    return {
        "id": ep_id,
        "label": ep_id,
        "operator": operator,
        "network": network,
        "kind": "daemon",
        "url": f"https://{ep_id}.example/graphql",
        "http_status": 200 if reachable else None,
        "latency_ms": 200 if reachable else None,
        "reachable": reachable,
        "graphql_errors": [],
        "sync_status": sync_status if reachable else None,
        "tip_block_height": height if reachable else None,
        "tip_state_hash": state_hash if reachable else None,
        "tip_utc_date": "2026-12-26T09:45:00Z" if reachable else None,
        "commit_id": commit if reachable else None,
        "commit_short": commit[:10] if reachable else None,
        "staking_epoch_ledger_hash": staking_hash if reachable else None,
        "staking_epoch_total_nanomina": staking_total if reachable else None,
        "staking_epoch_total_mina": int(staking_total) / monitor.NANOMINA_PER_MINA if reachable else None,
        "next_epoch_total_mina": 1_314_684_494.84 if reachable else None,
        "total_currency_mina": 1_314_779_879.84 if reachable else None,
        "consensus_time_now": {"epoch": 15, "slot": 2010, "global_slot": 109110, "start_time_ms": 1798278300000, "end_time_ms": 1798278390000} if reachable else None,
        "consensus_config": {"delta": 0, "k": 290, "slots_per_epoch": 7140, "slot_duration_ms": 90000, "epoch_duration_ms": 642600000, "acceptable_network_delay_ms": 90000} if reachable else None,
        "genesis_constants": {"account_creation_fee_mina": 1.0, "coinbase_mina": 360.0, "genesis_timestamp": "2026-09-03T10:00:00-08:00"} if reachable else None,
        "window_hashes": window if window is not None else {str(height): state_hash, str(height - 1): "3NKprev"},
        "error": None if reachable else "TimeoutError",
    }


def _make_archive(ep_id: str, pending: int | None = 585400, canonical: int | None = 585110, reachable: bool = True) -> dict:
    return {
        "id": ep_id,
        "label": ep_id,
        "operator": "Minascan" if "minascan" in ep_id else "Auro Wallet",
        "network": "mainnet",
        "kind": "archive",
        "url": f"https://{ep_id}.example/graphql",
        "http_status": 200 if reachable else None,
        "latency_ms": 300 if reachable else None,
        "reachable": reachable,
        "supports_network_state": pending is not None,
        "events_api_ok": reachable,
        "canonical_max_height": canonical,
        "pending_max_height": pending,
        "lag_blocks": None,
        "graphql_errors": [],
        "error": None if reachable else "HTTPError: 502",
    }


class TestDtThresholds(unittest.TestCase):
    def test_matches_published_test_phase_table(self) -> None:
        # Published in forums.minaprotocol.com/t/7279
        cases = [
            (10_000, 1.25, 52.74),
            (100_000, 2.03, 61.00),
            (500_000, 2.43, 68.27),
            (1_000_000, 2.50, 70.00),
        ]
        for ask, expected_part, expected_app in cases:
            res = monitor.compute_dt_threshold(ask, staking_epoch_total_mina=1_313_854_946.84, mina_usd=0.0366)
            self.assertAlmostEqual(res["required_participation_pct"], expected_part, places=2)
            self.assertAlmostEqual(res["required_approval_pct"], expected_app, places=2)
            self.assertAlmostEqual(res["bond_mina"], ask * 0.01, places=2)

    def test_caps_at_full_treasury(self) -> None:
        res_cap = monitor.compute_dt_threshold(2_500_000)
        res_max = monitor.compute_dt_threshold(1_000_000)
        self.assertEqual(res_cap["required_participation_pct"], res_max["required_participation_pct"])
        self.assertEqual(res_cap["required_approval_pct"], 70.00)
        self.assertEqual(res_cap["share_of_treasury_pct"], 100.00)

    def test_zero_request_floor(self) -> None:
        res = monitor.compute_dt_threshold(0)
        self.assertEqual(res["required_participation_pct"], 1.00)
        self.assertEqual(res["required_approval_pct"], 51.00)


class TestConsensusEvaluation(unittest.TestCase):
    def test_healthy_agreement(self) -> None:
        res = monitor.evaluate_consensus([
            _make_daemon("minascan-mainnet-node", "Minascan"),
            _make_daemon("auro-mainnet-node", "Auro Wallet"),
            _make_archive("minascan-mainnet-archive", pending=585399, canonical=585110),
            _make_archive("auro-mainnet-archive", pending=None, canonical=None),
            _make_daemon("auro-devnet-node", "Auro Wallet", network="devnet", height=609901),
        ])
        self.assertEqual(res["overall_status"], "healthy")
        self.assertTrue(res["mainnet"]["exact_tip_match"])
        self.assertFalse(res["mainnet"]["commit_drift"])
        self.assertEqual(res["mainnet"]["hash_conflicts"], [])
        self.assertEqual(res["findings"], [])

    def test_boundary_straddle_not_false_fork(self) -> None:
        # Node A advances by 1 block during polling; overlapping block 585400 matches.
        res = monitor.evaluate_consensus([
            _make_daemon("minascan-mainnet-node", "Minascan", height=585401, state_hash="3NKnew",
                         window={"585401": "3NKnew", "585400": "3NKsame"}),
            _make_daemon("auro-mainnet-node", "Auro Wallet", height=585400, state_hash="3NKsame",
                         window={"585400": "3NKsame", "585399": "3NKold"}),
        ])
        self.assertEqual(res["overall_status"], "healthy")
        self.assertEqual(res["mainnet"]["height_skew_blocks"], 1)
        self.assertEqual(res["mainnet"]["overlapping_heights_checked"], 1)
        self.assertEqual(res["mainnet"]["hash_conflicts"], [])

    def test_hash_conflict_triggers_critical(self) -> None:
        res = monitor.evaluate_consensus([
            _make_daemon("minascan-mainnet-node", "Minascan", height=585400, state_hash="3NKaaa",
                         window={"585400": "3NKaaa"}),
            _make_daemon("auro-mainnet-node", "Auro Wallet", height=585400, state_hash="3NKbbb",
                         window={"585400": "3NKbbb"}),
        ])
        self.assertEqual(res["overall_status"], "critical")
        self.assertTrue(any(f["code"] == "mainnet_state_hash_conflict" for f in res["findings"]))

    def test_commit_drift_and_archive_lag(self) -> None:
        arch = _make_archive("minascan-mainnet-archive", pending=548187, canonical=547897)
        res = monitor.evaluate_consensus([
            _make_daemon("minascan-mainnet-node", "Minascan", commit="c9e2eac5344da621828c"),
            _make_daemon("auro-mainnet-node", "Auro Wallet", commit="a58f371aed0000000000"),
            arch,
        ])
        self.assertEqual(res["overall_status"], "critical")
        self.assertTrue(res["mainnet"]["commit_drift"])
        self.assertEqual(arch["lag_blocks"], 585400 - 548187)
        codes = {f["code"] for f in res["findings"]}
        self.assertIn("mainnet_commit_drift", codes)
        self.assertIn("archive_lag:minascan-mainnet-archive", codes)

    def test_staking_ledger_mismatch_critical(self) -> None:
        res = monitor.evaluate_consensus([
            _make_daemon("minascan-mainnet-node", "Minascan", staking_hash="jwA"),
            _make_daemon("auro-mainnet-node", "Auro Wallet", staking_hash="jwB"),
        ])
        self.assertEqual(res["overall_status"], "critical")
        self.assertFalse(res["mainnet"]["staking_ledger_match"])

    def test_bootstrap_node_and_unreachable(self) -> None:
        res = monitor.evaluate_consensus([
            _make_daemon("minascan-mainnet-node", "Minascan"),
            _make_daemon("auro-mainnet-node", "Auro Wallet", reachable=False),
            _make_daemon("minascan-devnet-node", "Minascan", network="devnet", sync_status="BOOTSTRAP"),
        ])
        self.assertEqual(res["overall_status"], "critical")
        codes = {f["code"] for f in res["findings"]}
        self.assertIn("unreachable:auro-mainnet-node", codes)
        self.assertIn("devnet_not_synced:minascan-devnet-node", codes)


class TestOutputsAndParsing(unittest.TestCase):
    def test_parse_daemon_selects_highest_block(self) -> None:
        cfg = monitor.DEFAULT_ENDPOINTS[0]
        payload = {
            "data": {
                "networkID": "mina:mainnet",
                "bestChain": [
                    {"stateHash": "3NKold", "protocolState": {"consensusState": {"blockHeight": "10"}, "blockchainState": {}}},
                    {"stateHash": "3NKtip", "protocolState": {"consensusState": {"blockHeight": "12", "epoch": "15", "slot": "100", "stakingEpochData": {"ledger": {"hash": "jwX", "totalCurrency": "1000000000000"}}}, "blockchainState": {"utcDate": "1798278300000"}}},
                    {"stateHash": "3NKmid", "protocolState": {"consensusState": {"blockHeight": "11"}, "blockchainState": {}}},
                ],
                "daemonStatus": {"syncStatus": "SYNCED", "blockchainLength": 12, "commitId": "abcdef123456", "peers": [{"host": "1.2.3.4"}]},
                "pooledUserCommands": [{"hash": "u1"}],
                "pooledZkappCommands": [],
            }
        }
        parsed = monitor.parse_daemon_response(cfg, 200, 123, payload)
        self.assertEqual(parsed["tip_block_height"], 12)
        self.assertEqual(parsed["tip_state_hash"], "3NKtip")
        self.assertEqual(parsed["commit_short"], "abcdef1234")
        self.assertEqual(parsed["staking_epoch_total_mina"], 1000.0)
        self.assertEqual(parsed["peer_count"], 1)

    def test_epoch_schedule_projection(self) -> None:
        sched = monitor.project_epoch_schedule(
            {"epoch": 15, "slot": 2010, "start_time_ms": 1798278300000},
            {"slots_per_epoch": 7140, "slot_duration_ms": 90000},
            count=3,
        )
        self.assertEqual([r["epoch"] for r in sched], [15, 16, 17])
        # Epoch 17 should start in early January 2027, matching t/7279!
        self.assertTrue(sched[2]["start_utc"].startswith("2027-01-08"))

    def test_write_outputs_dedup_and_prometheus_format(self) -> None:
        fake_ep = [
            _make_daemon("minascan-mainnet-node", "Minascan"),
            _make_daemon("auro-mainnet-node", "Auro Wallet"),
            _make_archive("minascan-mainnet-archive", pending=548187, canonical=547897),
        ]
        with mock.patch.object(monitor, "probe_endpoint", side_effect=fake_ep), \
             mock.patch.object(monitor, "fetch_mina_price", return_value={"ok": True, "source": "CoinGecko", "mina_usd": 0.0366, "change_24h_pct": -1.2, "latency_ms": 50, "error": None}):
            snap = monitor.build_snapshot(endpoints=monitor.DEFAULT_ENDPOINTS[:3])

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            monitor.write_outputs(snap, out)
            # Re-writing identical timestamp should deduplicate rather than duplicate.
            monitor.write_outputs(snap, out)
            latest = json.loads((out / "latest.json").read_text())
            self.assertEqual(latest["consensus"]["mainnet"]["tip_block_height"], 585400)
            lines = (out / "history.jsonl").read_text().strip().splitlines()
            self.assertEqual(len(lines), 1)
            with (out / "history.csv").open() as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["minascan_archive_lag_blocks"], str(585400 - 548187))
            prom = (out / "metrics.prom").read_text()
            self.assertIn("# TYPE mina_mesa_mainnet_height gauge", prom)
            self.assertIn("mina_mesa_mainnet_height 585400", prom)
            self.assertIn("mina_mesa_archive_lag_blocks{", prom)

    def test_strict_cli_exit_code(self) -> None:
        fake_results = [
            _make_daemon("minascan-mainnet-node", "Minascan", commit="aaaa1111"),
            _make_daemon("auro-mainnet-node", "Auro Wallet", commit="bbbb2222"),
        ]
        with mock.patch.object(monitor, "DEFAULT_ENDPOINTS", monitor.DEFAULT_ENDPOINTS[:2]), \
             mock.patch.object(monitor, "probe_endpoint", side_effect=fake_results), \
             mock.patch.object(monitor, "fetch_mina_price", return_value={"ok": False, "source": "disabled", "mina_usd": None, "change_24h_pct": None, "latency_ms": None, "error": None}):
            code = monitor.main(["--strict", "--no-price", "--format", "prom"])
            self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
