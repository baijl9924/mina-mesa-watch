#!/usr/bin/env python3
"""Zero-dependency Mina Protocol (Mesa) multi-endpoint health monitor.

Polls independent public Mina mainnet/devnet GraphQL daemon and archive nodes,
checks cross-endpoint tip agreement, commit drift, archive lag, and Mesa epoch
progress, and calculates live Decentralized Treasury (DT) Test Phase adaptive
thresholds using on-chain stakingEpochData.ledger.totalCurrency.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import math
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

NANOMINA_PER_MINA = 1_000_000_000
MAX_HISTORY_ROWS = 2000
USER_AGENT = "mina-mesa-watch/1.0 (+https://github.com/baijl9924/mina-mesa-watch)"
COINGECKO_URL = (
    "https://api.coingecko.com/api/v3/simple/price"
    "?ids=mina-protocol&vs_currencies=usd&include_24hr_change=true"
)

# Public DT Test Phase constants from Mina Research Forum t/7123 & t/7279.
DT_TEST_PHASE = {
    "name": "Test Phase",
    "treasury_mina": 1_000_000,
    "modifier_bp": 500,  # 5% of base required participation curve
    "bond_rate_bp": 100,  # 1% refundable-on-execution bond
    "p_min_bp": 2000,
    "p_max_bp": 5000,
    "p_curve_c": 0.05,
    "a_min_bp": 5100,
    "a_max_bp": 7000,
    "a_curve_c": 0.10,
    "min_vote_slots": 5,
    "source_threads": [
        "https://forums.minaprotocol.com/t/7123",
        "https://forums.minaprotocol.com/t/7279",
        "https://forums.minaprotocol.com/t/7280",
    ],
    "schedule": [
        {"stage": "Submission", "start": "2027-01-11", "end": "2027-01-15", "note": "Opens partway through Mesa epoch 17"},
        {"stage": "Exploration", "start": "2027-01-15", "end": "2027-01-23", "note": "Community review and Blockpass KYC start"},
        {"stage": "Voting", "start": "2027-01-23", "end": "2027-01-30", "note": "Votes must land in at least 5 distinct slots"},
        {"stage": "Cooldown", "start": "2027-01-30", "end": "2027-02-06", "note": "Final epoch before execution"},
        {"stage": "Execution", "start": "2027-02-06", "end": None, "note": "Passed proposals disburse on-chain with 1% bond"},
    ],
}

DT_PRESET_AMOUNTS_MINA = [10_000, 50_000, 100_000, 120_000, 250_000, 500_000, 1_000_000]

DAEMON_QUERY = """
{
  networkID
  bestChain(maxLength: 5) {
    stateHash
    protocolState {
      consensusState {
        blockHeight
        slotSinceGenesis
        slot
        epoch
        totalCurrency
        stakingEpochData {
          ledger { hash totalCurrency }
          epochLength
        }
        nextEpochData {
          ledger { hash totalCurrency }
          epochLength
        }
      }
      blockchainState {
        date
        utcDate
        snarkedLedgerHash
        stagedLedgerHash
      }
    }
    transactions {
      userCommands { hash fee kind }
      zkappCommands { hash }
    }
    snarkJobs { fee }
  }
  daemonStatus {
    syncStatus
    blockchainLength
    highestBlockLengthReceived
    commitId
    stateHash
    peers { host }
    consensusTimeNow { epoch slot globalSlot startTime endTime }
    consensusConfiguration {
      delta
      k
      slotsPerEpoch
      slotDuration
      epochDuration
      acceptableNetworkDelay
    }
    snarkWorkFee
    uptimeSecs
  }
  genesisConstants {
    accountCreationFee
    coinbase
    genesisTimestamp
  }
  pooledUserCommands { hash }
  pooledZkappCommands { hash }
}
""".strip()

ARCHIVE_NETWORK_STATE_QUERY = """
{
  networkState {
    maxBlockHeight {
      canonicalMaxBlockHeight
      pendingMaxBlockHeight
    }
  }
}
""".strip()

# Used when archive introspection and networkState are disabled (o1js events schema).
ARCHIVE_EVENTS_PROBE_QUERY = """
{
  events(input: { address: "B62qiy32p8kAKnny8ZFwoMhYpBppM1DWVCqAPBYNcXnsAHhnfAAuXgg", from: 1, to: 2 }) {
    blockInfo { height }
  }
}
""".strip()


@dataclass(frozen=True)
class EndpointConfig:
    id: str
    label: str
    operator: str
    network: str
    kind: str  # "daemon" or "archive"
    url: str
    supports_network_state: bool = False


DEFAULT_ENDPOINTS: tuple[EndpointConfig, ...] = (
    EndpointConfig(
        id="minascan-mainnet-node",
        label="Minascan Mainnet Node",
        operator="Minascan",
        network="mainnet",
        kind="daemon",
        url="https://api.minascan.io/node/mainnet/v1/graphql",
    ),
    EndpointConfig(
        id="auro-mainnet-node",
        label="Auro Wallet Mainnet Node",
        operator="Auro Wallet",
        network="mainnet",
        kind="daemon",
        url="https://mina-mainnet-graphql.aurowallet.com/graphql",
    ),
    EndpointConfig(
        id="minascan-mainnet-archive",
        label="Minascan Mainnet Archive",
        operator="Minascan",
        network="mainnet",
        kind="archive",
        url="https://api.minascan.io/archive/mainnet/v1/graphql",
        supports_network_state=True,
    ),
    EndpointConfig(
        id="auro-mainnet-archive",
        label="Auro Wallet Mainnet Archive",
        operator="Auro Wallet",
        network="mainnet",
        kind="archive",
        url="https://mina-mainnet-archive.aurowallet.com/graphql",
        supports_network_state=False,
    ),
    EndpointConfig(
        id="minascan-devnet-node",
        label="Minascan Devnet Node",
        operator="Minascan",
        network="devnet",
        kind="daemon",
        url="https://api.minascan.io/node/devnet/v1/graphql",
    ),
    EndpointConfig(
        id="auro-devnet-node",
        label="Auro Wallet Devnet Node",
        operator="Auro Wallet",
        network="devnet",
        kind="daemon",
        url="https://mina-devnet-graphql.aurowallet.com/graphql",
    ),
)

HISTORY_CSV_FIELDS = [
    "collected_at",
    "overall_status",
    "mainnet_height",
    "mainnet_epoch",
    "mainnet_slot",
    "mainnet_global_slot",
    "mainnet_state_hash",
    "mainnet_staking_total_mina",
    "mainnet_next_epoch_total_mina",
    "mainnet_nodes_synced",
    "mainnet_nodes_total",
    "mainnet_height_skew_blocks",
    "mainnet_hash_conflict",
    "mainnet_commit_drift",
    "minascan_archive_pending_height",
    "minascan_archive_canonical_height",
    "minascan_archive_lag_blocks",
    "minascan_node_latency_ms",
    "auro_node_latency_ms",
    "devnet_height",
    "devnet_nodes_synced",
    "mina_usd",
]


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def nanomina_to_mina(nanomina: int | str | None) -> float | None:
    raw = _to_int(nanomina)
    if raw is None:
        return None
    return raw / NANOMINA_PER_MINA


def dt_curve(x: float, c: float) -> float:
    clamped = max(0.0, min(1.0, x))
    if clamped == 0.0:
        return 0.0
    if clamped == 1.0:
        return 1.0
    return clamped / (clamped + c * (1.0 - clamped))


def compute_dt_threshold(
    proposal_mina: float,
    staking_epoch_total_mina: float | None = None,
    mina_usd: float | None = None,
    treasury_mina: float = DT_TEST_PHASE["treasury_mina"],
    modifier_bp: int = DT_TEST_PHASE["modifier_bp"],
    bond_rate_bp: int = DT_TEST_PHASE["bond_rate_bp"],
) -> dict[str, Any]:
    """Compute Mina DT Test Phase adaptive thresholds from t/7123 & t/7279."""
    if treasury_mina <= 0:
        raise ValueError("treasury_mina must be positive")
    ask = max(0.0, float(proposal_mina))
    ratio = min(ask / float(treasury_mina), 1.0)
    part_bp_base = 2000 + (5000 - 2000) * dt_curve(ratio, 0.05)
    app_bp = 5100 + (7000 - 5100) * dt_curve(ratio, 0.10)
    part_pct_base = part_bp_base / 100.0
    part_pct_effective = (part_bp_base / 10_000.0) * (modifier_bp / 10_000.0) * 100.0
    app_pct = app_bp / 100.0
    bond_mina = ask * (bond_rate_bp / 10_000.0)

    required_participation_mina = None
    if staking_epoch_total_mina is not None:
        required_participation_mina = staking_epoch_total_mina * (part_pct_effective / 100.0)

    return {
        "proposal_mina": round(ask, 2),
        "share_of_treasury_pct": round(ratio * 100.0, 2),
        "proposal_usd": round(ask * mina_usd, 2) if mina_usd is not None else None,
        "bond_mina": round(bond_mina, 2),
        "bond_usd": round(bond_mina * mina_usd, 2) if mina_usd is not None else None,
        "required_participation_base_pct": round(part_pct_base, 2),
        "required_participation_pct": round(part_pct_effective, 2),
        "required_participation_mina": round(required_participation_mina, 2) if required_participation_mina is not None else None,
        "required_approval_pct": round(app_pct, 2),
    }


def project_epoch_schedule(consensus_time: dict[str, Any] | None, consensus_cfg: dict[str, Any] | None, count: int = 6) -> list[dict[str, Any]]:
    """Project upcoming Mesa epoch start timestamps from live slot timing."""
    if not consensus_time or not consensus_cfg:
        return []
    epoch = _to_int(consensus_time.get("epoch"))
    slot = _to_int(consensus_time.get("slot"))
    slot_start_ms = _to_int(consensus_time.get("start_time_ms"))
    slots_per_epoch = _to_int(consensus_cfg.get("slots_per_epoch"))
    slot_duration_ms = _to_int(consensus_cfg.get("slot_duration_ms"))
    if None in (epoch, slot, slot_start_ms, slots_per_epoch, slot_duration_ms):
        return []
    if slots_per_epoch <= 0 or slot_duration_ms <= 0:
        return []

    epoch_duration_ms = slots_per_epoch * slot_duration_ms
    current_epoch_start_ms = slot_start_ms - slot * slot_duration_ms
    rows = []
    for offset in range(count):
        target_epoch = epoch + offset
        start_ms = current_epoch_start_ms + offset * epoch_duration_ms
        end_ms = start_ms + epoch_duration_ms
        rows.append({
            "epoch": target_epoch,
            "start_utc": dt.datetime.fromtimestamp(start_ms / 1000.0, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_utc": dt.datetime.fromtimestamp(end_ms / 1000.0, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
    return rows


def _http_post_json(url: str, payload: dict[str, Any], timeout: float = 12.0) -> tuple[int, int, dict[str, Any]]:
    ctx = ssl.create_default_context()
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        latency_ms = int((time.monotonic() - t0) * 1000)
        body = resp.read().decode("utf-8", errors="replace")
        return resp.status, latency_ms, json.loads(body)


def _http_get_json(url: str, timeout: float = 8.0) -> tuple[int, int, dict[str, Any]]:
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="GET")
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        latency_ms = int((time.monotonic() - t0) * 1000)
        body = resp.read().decode("utf-8", errors="replace")
        return resp.status, latency_ms, json.loads(body)


def fetch_mina_price(timeout: float = 8.0) -> dict[str, Any]:
    try:
        status, latency_ms, payload = _http_get_json(COINGECKO_URL, timeout=timeout)
        entry = payload.get("mina-protocol") or {}
        usd = _to_float(entry.get("usd"))
        change_24h = _to_float(entry.get("usd_24h_change"))
        return {
            "ok": status == 200 and usd is not None,
            "source": "CoinGecko",
            "mina_usd": usd,
            "change_24h_pct": round(change_24h, 2) if change_24h is not None else None,
            "latency_ms": latency_ms,
            "error": None if usd is not None else "Missing mina-protocol.usd field",
        }
    except Exception as exc:
        return {
            "ok": False,
            "source": "CoinGecko",
            "mina_usd": None,
            "change_24h_pct": None,
            "latency_ms": None,
            "error": f"{type(exc).__name__}: {exc}",
        }


def parse_daemon_response(cfg: EndpointConfig, status_code: int, latency_ms: int, payload: dict[str, Any]) -> dict[str, Any]:
    base = {
        "id": cfg.id,
        "label": cfg.label,
        "operator": cfg.operator,
        "network": cfg.network,
        "kind": cfg.kind,
        "url": cfg.url,
        "http_status": status_code,
        "latency_ms": latency_ms,
        "reachable": True,
        "graphql_errors": [],
    }
    errors = payload.get("errors") or []
    if errors:
        base["graphql_errors"] = [str(e.get("message", e))[:200] for e in errors[:5]]

    data = payload.get("data") or {}
    ds = data.get("daemonStatus") or {}
    gc = data.get("genesisConstants") or {}
    chain = data.get("bestChain") or []
    window: dict[str, str] = {}
    tip: dict[str, Any] | None = None
    best_height = -1
    for blk in chain:
        cs = ((blk.get("protocolState") or {}).get("consensusState")) or {}
        h = _to_int(cs.get("blockHeight"))
        sh = blk.get("stateHash")
        if h is not None and sh:
            window[str(h)] = sh
            if h > best_height:
                best_height = h
                tip = blk

    tip_cs = (((tip or {}).get("protocolState") or {}).get("consensusState")) or {}
    tip_bs = (((tip or {}).get("protocolState") or {}).get("blockchainState")) or {}
    tip_tx = (tip or {}).get("transactions") or {}
    snark_jobs = (tip or {}).get("snarkJobs") or []
    staking_epoch = (tip_cs.get("stakingEpochData") or {}).get("ledger") or {}
    next_epoch = (tip_cs.get("nextEpochData") or {}).get("ledger") or {}
    ct = ds.get("consensusTimeNow") or {}
    cc = ds.get("consensusConfiguration") or {}

    tip_date_ms = _to_int(tip_bs.get("utcDate") or tip_bs.get("date"))
    tip_iso = (
        dt.datetime.fromtimestamp(tip_date_ms / 1000.0, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if tip_date_ms is not None
        else None
    )

    user_cmd_fees = [_to_int(u.get("fee")) for u in (tip_tx.get("userCommands") or [])]
    user_cmd_fees_clean = [f for f in user_cmd_fees if f is not None]
    snark_fees_clean = [f for f in (_to_int(j.get("fee")) for j in snark_jobs) if f is not None]

    base.update({
        "network_id": data.get("networkID"),
        "sync_status": ds.get("syncStatus"),
        "blockchain_length": _to_int(ds.get("blockchainLength")) or (best_height if best_height >= 0 else None),
        "highest_block_received": _to_int(ds.get("highestBlockLengthReceived")),
        "commit_id": ds.get("commitId"),
        "commit_short": (ds.get("commitId") or "")[:10] or None,
        "peer_count": len(ds.get("peers") or []),
        "uptime_secs": _to_int(ds.get("uptimeSecs")),
        "snark_work_fee_nanomina": _to_int(ds.get("snarkWorkFee")),
        "snark_work_fee_mina": nanomina_to_mina(ds.get("snarkWorkFee")),
        "tip_state_hash": (tip or {}).get("stateHash") or ds.get("stateHash"),
        "tip_block_height": best_height if best_height >= 0 else None,
        "tip_epoch": _to_int(tip_cs.get("epoch")),
        "tip_slot": _to_int(tip_cs.get("slot")),
        "tip_slot_since_genesis": _to_int(tip_cs.get("slotSinceGenesis")),
        "tip_utc_date": tip_iso,
        "tip_user_commands": len(tip_tx.get("userCommands") or []),
        "tip_zkapp_commands": len(tip_tx.get("zkappCommands") or []),
        "tip_snark_jobs": len(snark_jobs),
        "tip_avg_user_fee_mina": round(sum(user_cmd_fees_clean) / len(user_cmd_fees_clean) / NANOMINA_PER_MINA, 6) if user_cmd_fees_clean else None,
        "tip_avg_snark_fee_mina": round(sum(snark_fees_clean) / len(snark_fees_clean) / NANOMINA_PER_MINA, 6) if snark_fees_clean else None,
        "pooled_user_commands": len(data.get("pooledUserCommands") or []),
        "pooled_zkapp_commands": len(data.get("pooledZkappCommands") or []),
        "snarked_ledger_hash": tip_bs.get("snarkedLedgerHash"),
        "staged_ledger_hash": tip_bs.get("stagedLedgerHash"),
        "total_currency_mina": nanomina_to_mina(tip_cs.get("totalCurrency")),
        "staking_epoch_ledger_hash": staking_epoch.get("hash"),
        "staking_epoch_total_nanomina": str(staking_epoch.get("totalCurrency")) if staking_epoch.get("totalCurrency") is not None else None,
        "staking_epoch_total_mina": nanomina_to_mina(staking_epoch.get("totalCurrency")),
        "next_epoch_ledger_hash": next_epoch.get("hash"),
        "next_epoch_total_mina": nanomina_to_mina(next_epoch.get("totalCurrency")),
        "consensus_time_now": {
            "epoch": _to_int(ct.get("epoch")),
            "slot": _to_int(ct.get("slot")),
            "global_slot": _to_int(ct.get("globalSlot")),
            "start_time_ms": _to_int(ct.get("startTime")),
            "end_time_ms": _to_int(ct.get("endTime")),
        } if ct else None,
        "consensus_config": {
            "delta": _to_int(cc.get("delta")),
            "k": _to_int(cc.get("k")),
            "slots_per_epoch": _to_int(cc.get("slotsPerEpoch")),
            "slot_duration_ms": _to_int(cc.get("slotDuration")),
            "epoch_duration_ms": _to_int(cc.get("epochDuration")),
            "acceptable_network_delay_ms": _to_int(cc.get("acceptableNetworkDelay")),
        } if cc else None,
        "genesis_constants": {
            "account_creation_fee_mina": nanomina_to_mina(gc.get("accountCreationFee")),
            "coinbase_mina": nanomina_to_mina(gc.get("coinbase")),
            "genesis_timestamp": gc.get("genesisTimestamp"),
        } if gc else None,
        "window_hashes": window,
        "error": None,
    })
    return base


def parse_archive_response(cfg: EndpointConfig, status_code: int, latency_ms: int, payload: dict[str, Any]) -> dict[str, Any]:
    errors = payload.get("errors") or []
    data = payload.get("data") or {}
    max_bh = ((data.get("networkState") or {}).get("maxBlockHeight")) or {}
    canonical = _to_int(max_bh.get("canonicalMaxBlockHeight"))
    pending = _to_int(max_bh.get("pendingMaxBlockHeight"))
    ok_events = isinstance(data.get("events"), list)
    return {
        "id": cfg.id,
        "label": cfg.label,
        "operator": cfg.operator,
        "network": cfg.network,
        "kind": cfg.kind,
        "url": cfg.url,
        "http_status": status_code,
        "latency_ms": latency_ms,
        "reachable": True,
        "supports_network_state": cfg.supports_network_state,
        "events_api_ok": True if (ok_events or not errors) else False,
        "canonical_max_height": canonical,
        "pending_max_height": pending,
        "lag_blocks": None,
        "graphql_errors": [str(e.get("message", e))[:200] for e in errors[:5]],
        "error": None,
    }


def probe_endpoint(cfg: EndpointConfig, timeout: float = 12.0) -> dict[str, Any]:
    query = DAEMON_QUERY if cfg.kind == "daemon" else (
        ARCHIVE_NETWORK_STATE_QUERY if cfg.supports_network_state else ARCHIVE_EVENTS_PROBE_QUERY
    )
    try:
        status_code, latency_ms, payload = _http_post_json(cfg.url, {"query": query}, timeout=timeout)
        if cfg.kind == "daemon":
            return parse_daemon_response(cfg, status_code, latency_ms, payload)
        return parse_archive_response(cfg, status_code, latency_ms, payload)
    except urllib.error.HTTPError as exc:
        return {
            "id": cfg.id,
            "label": cfg.label,
            "operator": cfg.operator,
            "network": cfg.network,
            "kind": cfg.kind,
            "url": cfg.url,
            "http_status": exc.code,
            "latency_ms": None,
            "reachable": False,
            "graphql_errors": [],
            "error": f"HTTPError: {exc.code} {exc.reason}",
        }
    except Exception as exc:
        return {
            "id": cfg.id,
            "label": cfg.label,
            "operator": cfg.operator,
            "network": cfg.network,
            "kind": cfg.kind,
            "url": cfg.url,
            "http_status": None,
            "latency_ms": None,
            "reachable": False,
            "graphql_errors": [],
            "error": f"{type(exc).__name__}: {exc}",
        }


def evaluate_consensus(
    results: list[dict[str, Any]],
    archive_warn_lag: int = 50,
    archive_crit_lag: int = 500,
    skew_warn_blocks: int = 2,
    skew_crit_blocks: int = 5,
) -> dict[str, Any]:
    """Compare endpoints for tip agreement, fork conflicts, commit drift, and archive lag."""
    mainnet_daemons = [r for r in results if r["network"] == "mainnet" and r["kind"] == "daemon"]
    mainnet_archives = [r for r in results if r["network"] == "mainnet" and r["kind"] == "archive"]
    devnet_daemons = [r for r in results if r["network"] == "devnet" and r["kind"] == "daemon"]

    synced_main = [r for r in mainnet_daemons if r.get("reachable") and r.get("sync_status") == "SYNCED" and r.get("tip_block_height") is not None]
    synced_dev = [r for r in devnet_daemons if r.get("reachable") and r.get("sync_status") == "SYNCED" and r.get("tip_block_height") is not None]

    findings: list[dict[str, str]] = []
    overall = "healthy"

    def escalate(level: str, code: str, message: str) -> None:
        nonlocal overall
        order = {"healthy": 0, "degraded": 1, "critical": 2}
        if order[level] > order[overall]:
            overall = level
        findings.append({"level": level, "code": code, "message": message})

    # Reference mainnet daemon (highest height, lowest latency tie-break).
    ref_main = None
    if synced_main:
        ref_main = max(synced_main, key=lambda r: (r["tip_block_height"], -(r.get("latency_ms") or 99999)))
    else:
        escalate("critical", "no_synced_mainnet", "Zero mainnet GraphQL daemon endpoints are currently SYNCED.")

    for r in mainnet_daemons:
        if not r.get("reachable"):
            escalate("critical", f"unreachable:{r['id']}", f"{r['label']} is unreachable ({r.get('error')}).")
        elif r.get("sync_status") != "SYNCED":
            escalate("degraded", f"not_synced:{r['id']}", f"{r['label']} reports syncStatus={r.get('sync_status')}.")

    heights = [r["tip_block_height"] for r in synced_main]
    height_skew = (max(heights) - min(heights)) if len(heights) >= 2 else 0
    if height_skew >= skew_crit_blocks:
        escalate("critical", "mainnet_height_skew", f"Mainnet daemon height skew is {height_skew} blocks.")
    elif height_skew >= skew_warn_blocks:
        escalate("degraded", "mainnet_height_skew", f"Mainnet daemon height skew is {height_skew} blocks.")

    # Check overlapping blockHeight -> stateHash pairs to avoid false positives on a 1-block boundary race.
    hash_conflicts: list[dict[str, Any]] = []
    overlapping_checked = 0
    if len(synced_main) >= 2:
        by_height: dict[int, dict[str, str]] = {}
        for r in synced_main:
            for h_str, sh in (r.get("window_hashes") or {}).items():
                h_int = int(h_str)
                by_height.setdefault(h_int, {})[r["id"]] = sh
        for h_int, mapping in sorted(by_height.items()):
            if len(mapping) >= 2:
                overlapping_checked += 1
                unique_hashes = set(mapping.values())
                if len(unique_hashes) > 1:
                    hash_conflicts.append({"height": h_int, "hashes": mapping})
        if hash_conflicts:
            escalate(
                "critical",
                "mainnet_state_hash_conflict",
                f"Mainnet stateHash conflict detected at {len(hash_conflicts)} overlapping block height(s).",
            )

    # Check staking epoch ledger agreement across synced mainnet daemons.
    staking_hashes = {r.get("staking_epoch_ledger_hash") for r in synced_main if r.get("staking_epoch_ledger_hash")}
    staking_totals = {r.get("staking_epoch_total_nanomina") for r in synced_main if r.get("staking_epoch_total_nanomina")}
    staking_ledger_match = len(staking_hashes) <= 1 and len(staking_totals) <= 1
    if not staking_ledger_match:
        escalate("critical", "staking_ledger_mismatch", "Mainnet daemons disagree on stakingEpochData ledger hash or totalCurrency.")

    # Check daemon commit ID drift across synced mainnet operators.
    commits = sorted({r.get("commit_short") for r in synced_main if r.get("commit_short")})
    commit_drift = len(commits) > 1
    if commit_drift:
        pairs = ", ".join(f"{r['operator']}={r.get('commit_short')}" for r in synced_main)
        escalate("degraded", "mainnet_commit_drift", f"Mainnet daemons run different commit IDs ({pairs}).")

    # Archive lag calculation relative to mainnet reference height.
    ref_height = ref_main["tip_block_height"] if ref_main else None
    for arch in mainnet_archives:
        if not arch.get("reachable"):
            escalate("degraded", f"archive_unreachable:{arch['id']}", f"{arch['label']} is unreachable ({arch.get('error')}).")
            continue
        if arch.get("graphql_errors"):
            escalate("degraded", f"archive_error:{arch['id']}", f"{arch['label']} returned GraphQL errors.")
        pending = arch.get("pending_max_height")
        if ref_height is not None and pending is not None:
            lag = max(0, ref_height - pending)
            arch["lag_blocks"] = lag
            if lag >= archive_crit_lag:
                escalate(
                    "critical",
                    f"archive_lag:{arch['id']}",
                    f"{arch['label']} pending height {pending} lags mainnet tip {ref_height} by {lag} blocks.",
                )
            elif lag >= archive_warn_lag:
                escalate(
                    "degraded",
                    f"archive_lag:{arch['id']}",
                    f"{arch['label']} pending height {pending} lags mainnet tip {ref_height} by {lag} blocks.",
                )

    for r in devnet_daemons:
        if not r.get("reachable"):
            escalate("degraded", f"devnet_unreachable:{r['id']}", f"{r['label']} is unreachable ({r.get('error')}).")
        elif r.get("sync_status") != "SYNCED":
            escalate("degraded", f"devnet_not_synced:{r['id']}", f"{r['label']} reports syncStatus={r.get('sync_status')}.")

    exact_tip_match = (
        len(synced_main) >= 2
        and len({(r["tip_block_height"], r.get("tip_state_hash")) for r in synced_main}) == 1
    )

    return {
        "overall_status": overall,
        "mainnet": {
            "nodes_synced": len(synced_main),
            "nodes_total": len(mainnet_daemons),
            "reference_endpoint": ref_main["id"] if ref_main else None,
            "tip_block_height": ref_height,
            "tip_state_hash": ref_main.get("tip_state_hash") if ref_main else None,
            "tip_utc_date": ref_main.get("tip_utc_date") if ref_main else None,
            "exact_tip_match": exact_tip_match,
            "overlapping_heights_checked": overlapping_checked,
            "height_skew_blocks": height_skew,
            "hash_conflicts": hash_conflicts,
            "staking_ledger_match": staking_ledger_match,
            "staking_epoch_ledger_hash": ref_main.get("staking_epoch_ledger_hash") if ref_main else None,
            "staking_epoch_total_nanomina": ref_main.get("staking_epoch_total_nanomina") if ref_main else None,
            "staking_epoch_total_mina": ref_main.get("staking_epoch_total_mina") if ref_main else None,
            "next_epoch_total_mina": ref_main.get("next_epoch_total_mina") if ref_main else None,
            "total_currency_mina": ref_main.get("total_currency_mina") if ref_main else None,
            "commit_ids": commits,
            "commit_drift": commit_drift,
            "consensus_time_now": ref_main.get("consensus_time_now") if ref_main else None,
            "consensus_config": ref_main.get("consensus_config") if ref_main else None,
            "genesis_constants": ref_main.get("genesis_constants") if ref_main else None,
            "epoch_schedule": project_epoch_schedule(
                ref_main.get("consensus_time_now") if ref_main else None,
                ref_main.get("consensus_config") if ref_main else None,
                count=6,
            ),
        },
        "devnet": {
            "nodes_synced": len(synced_dev),
            "nodes_total": len(devnet_daemons),
            "tip_block_height": max((r["tip_block_height"] for r in synced_dev), default=None),
        },
        "findings": findings,
    }


def build_snapshot(
    endpoints: tuple[EndpointConfig, ...] | None = None,
    timeout: float = 12.0,
    include_price: bool = True,
) -> dict[str, Any]:
    if endpoints is None:
        endpoints = DEFAULT_ENDPOINTS
    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    results = [probe_endpoint(ep, timeout=timeout) for ep in endpoints]
    consensus = evaluate_consensus(results)
    market = fetch_mina_price(timeout=min(timeout, 8.0)) if include_price else {
        "ok": False,
        "source": "disabled",
        "mina_usd": None,
        "change_24h_pct": None,
        "latency_ms": None,
        "error": None,
    }

    staking_mina = consensus["mainnet"]["staking_epoch_total_mina"]
    mina_usd = market.get("mina_usd")
    dt_table = [
        compute_dt_threshold(amount, staking_epoch_total_mina=staking_mina, mina_usd=mina_usd)
        for amount in DT_PRESET_AMOUNTS_MINA
    ]

    return {
        "schema_version": 1,
        "collected_at": now_utc,
        "consensus": consensus,
        "market": market,
        "decentralized_treasury": {
            **DT_TEST_PHASE,
            "staking_epoch_total_mina": staking_mina,
            "presets": dt_table,
        },
        "endpoints": results,
    }


def snapshot_to_history_row(snapshot: dict[str, Any]) -> dict[str, Any]:
    cons = snapshot["consensus"]
    main = cons["mainnet"]
    ct = main.get("consensus_time_now") or {}
    by_id = {ep["id"]: ep for ep in snapshot["endpoints"]}
    arch = by_id.get("minascan-mainnet-archive") or {}
    ms_node = by_id.get("minascan-mainnet-node") or {}
    au_node = by_id.get("auro-mainnet-node") or {}
    return {
        "collected_at": snapshot["collected_at"],
        "overall_status": cons["overall_status"],
        "mainnet_height": main.get("tip_block_height"),
        "mainnet_epoch": ct.get("epoch"),
        "mainnet_slot": ct.get("slot"),
        "mainnet_global_slot": ct.get("global_slot"),
        "mainnet_state_hash": main.get("tip_state_hash"),
        "mainnet_staking_total_mina": round(main["staking_epoch_total_mina"], 3) if main.get("staking_epoch_total_mina") is not None else None,
        "mainnet_next_epoch_total_mina": round(main["next_epoch_total_mina"], 3) if main.get("next_epoch_total_mina") is not None else None,
        "mainnet_nodes_synced": main.get("nodes_synced"),
        "mainnet_nodes_total": main.get("nodes_total"),
        "mainnet_height_skew_blocks": main.get("height_skew_blocks"),
        "mainnet_hash_conflict": bool(main.get("hash_conflicts")),
        "mainnet_commit_drift": bool(main.get("commit_drift")),
        "minascan_archive_pending_height": arch.get("pending_max_height"),
        "minascan_archive_canonical_height": arch.get("canonical_max_height"),
        "minascan_archive_lag_blocks": arch.get("lag_blocks"),
        "minascan_node_latency_ms": ms_node.get("latency_ms"),
        "auro_node_latency_ms": au_node.get("latency_ms"),
        "devnet_height": cons["devnet"].get("tip_block_height"),
        "devnet_nodes_synced": cons["devnet"].get("nodes_synced"),
        "mina_usd": snapshot["market"].get("mina_usd"),
    }


def _prom_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def render_prometheus(snapshot: dict[str, Any]) -> str:
    cons = snapshot["consensus"]
    main = cons["mainnet"]
    ct = main.get("consensus_time_now") or {}
    lines = [
        "# HELP mina_mesa_monitor_up 1 if snapshot collection succeeded.",
        "# TYPE mina_mesa_monitor_up gauge",
        "mina_mesa_monitor_up 1",
        "# HELP mina_mesa_mainnet_height Highest SYNCED mainnet block height observed.",
        "# TYPE mina_mesa_mainnet_height gauge",
    ]
    if main.get("tip_block_height") is not None:
        lines.append(f"mina_mesa_mainnet_height {main['tip_block_height']}")
    if ct.get("epoch") is not None:
        lines += [
            "# HELP mina_mesa_mainnet_epoch Current Mesa epoch number.",
            "# TYPE mina_mesa_mainnet_epoch gauge",
            f"mina_mesa_mainnet_epoch {ct['epoch']}",
        ]
    if ct.get("slot") is not None:
        lines += [
            "# HELP mina_mesa_mainnet_slot Current slot within the Mesa epoch.",
            "# TYPE mina_mesa_mainnet_slot gauge",
            f"mina_mesa_mainnet_slot {ct['slot']}",
        ]
    if main.get("staking_epoch_total_mina") is not None:
        lines += [
            "# HELP mina_mesa_staking_epoch_total_mina Total staking epoch currency in MINA.",
            "# TYPE mina_mesa_staking_epoch_total_mina gauge",
            f"mina_mesa_staking_epoch_total_mina {main['staking_epoch_total_mina']:.6f}",
        ]
    lines += [
        "# HELP mina_mesa_mainnet_height_skew_blocks Height delta between fastest and slowest SYNCED mainnet daemons.",
        "# TYPE mina_mesa_mainnet_height_skew_blocks gauge",
        f"mina_mesa_mainnet_height_skew_blocks {main['height_skew_blocks']}",
        "# HELP mina_mesa_mainnet_hash_conflict 1 if any overlapping block height returned conflicting state hashes.",
        "# TYPE mina_mesa_mainnet_hash_conflict gauge",
        f"mina_mesa_mainnet_hash_conflict {1 if main['hash_conflicts'] else 0}",
        "# HELP mina_mesa_mainnet_commit_drift 1 if SYNCED mainnet daemons run different commit IDs.",
        "# TYPE mina_mesa_mainnet_commit_drift gauge",
        f"mina_mesa_mainnet_commit_drift {1 if main['commit_drift'] else 0}",
        "# HELP mina_mesa_endpoint_reachable 1 if endpoint responded over HTTP.",
        "# TYPE mina_mesa_endpoint_reachable gauge",
        "# HELP mina_mesa_endpoint_latency_ms Endpoint GraphQL response latency in milliseconds.",
        "# TYPE mina_mesa_endpoint_latency_ms gauge",
        "# HELP mina_mesa_endpoint_synced 1 if daemon endpoint reports SYNCED status.",
        "# TYPE mina_mesa_endpoint_synced gauge",
        "# HELP mina_mesa_archive_lag_blocks Archive pendingMaxBlockHeight lag behind mainnet tip.",
        "# TYPE mina_mesa_archive_lag_blocks gauge",
    ]
    for ep in snapshot["endpoints"]:
        labels = (
            f'endpoint="{_prom_escape(ep["id"])}",'
            f'operator="{_prom_escape(ep["operator"])}",'
            f'network="{_prom_escape(ep["network"])}",'
            f'kind="{_prom_escape(ep["kind"])}"'
        )
        lines.append(f"mina_mesa_endpoint_reachable{{{labels}}} {1 if ep.get('reachable') else 0}")
        if ep.get("latency_ms") is not None:
            lines.append(f"mina_mesa_endpoint_latency_ms{{{labels}}} {ep['latency_ms']}")
        if ep["kind"] == "daemon":
            lines.append(f"mina_mesa_endpoint_synced{{{labels}}} {1 if ep.get('sync_status') == 'SYNCED' else 0}")
        if ep.get("lag_blocks") is not None:
            lines.append(f"mina_mesa_archive_lag_blocks{{{labels}}} {ep['lag_blocks']}")

    if snapshot["market"].get("mina_usd") is not None:
        lines += [
            "# HELP mina_usd_price Spot MINA price in USD from CoinGecko.",
            "# TYPE mina_usd_price gauge",
            f"mina_usd_price {snapshot['market']['mina_usd']}",
        ]
    return "\n".join(lines) + "\n"


def write_outputs(snapshot: dict[str, Any], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    latest_path = out_dir / "latest.json"
    latest_path.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")

    row = snapshot_to_history_row(snapshot)
    jsonl_path = out_dir / "history.jsonl"
    existing: list[dict[str, Any]] = []
    if jsonl_path.exists():
        for raw_line in jsonl_path.read_text(encoding="utf-8").splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                existing.append(json.loads(raw_line))
            except json.JSONDecodeError:
                continue
    # Deduplicate if re-run with identical collected_at timestamp.
    if existing and existing[-1].get("collected_at") == row["collected_at"]:
        existing[-1] = row
    else:
        existing.append(row)
    existing = existing[-MAX_HISTORY_ROWS:]

    jsonl_path.write_text(
        "\n".join(json.dumps(item, separators=(",", ":")) for item in existing) + "\n",
        encoding="utf-8",
    )

    csv_buf = io.StringIO()
    writer = csv.DictWriter(csv_buf, fieldnames=HISTORY_CSV_FIELDS, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for item in existing:
        writer.writerow(item)
    (out_dir / "history.csv").write_text(csv_buf.getvalue(), encoding="utf-8")

    (out_dir / "metrics.prom").write_text(render_prometheus(snapshot), encoding="utf-8")


def format_text_report(snapshot: dict[str, Any]) -> str:
    cons = snapshot["consensus"]
    main = cons["mainnet"]
    ct = main.get("consensus_time_now") or {}
    out = [
        f"mina-mesa-watch @ {snapshot['collected_at']} | overall={cons['overall_status'].upper()}",
        f"Mainnet: height={main.get('tip_block_height')} epoch={ct.get('epoch')} slot={ct.get('slot')} "
        f"synced={main['nodes_synced']}/{main['nodes_total']} skew={main['height_skew_blocks']} "
        f"conflict={bool(main['hash_conflicts'])} commit_drift={main['commit_drift']}",
    ]
    if main.get("staking_epoch_total_mina") is not None:
        out.append(
            f"Staking epoch ledger total: {main['staking_epoch_total_mina']:,.2f} MINA "
            f"(hash={str(main.get('staking_epoch_ledger_hash'))[:14]}...)"
        )
    if snapshot["market"].get("mina_usd") is not None:
        out.append(f"MINA/USD: ${snapshot['market']['mina_usd']:.5f} ({snapshot['market']['source']})")
    out.append("Endpoints:")
    for ep in snapshot["endpoints"]:
        if ep["kind"] == "daemon":
            out.append(
                f"  - {ep['id']} [{ep['network']}]: reachable={ep['reachable']} sync={ep.get('sync_status')} "
                f"h={ep.get('tip_block_height')} commit={ep.get('commit_short')} latency={ep.get('latency_ms')}ms"
            )
        else:
            out.append(
                f"  - {ep['id']} [{ep['network']} archive]: reachable={ep['reachable']} "
                f"pending={ep.get('pending_max_height')} canonical={ep.get('canonical_max_height')} "
                f"lag={ep.get('lag_blocks')} latency={ep.get('latency_ms')}ms"
            )
    if cons["findings"]:
        out.append("Findings:")
        for f in cons["findings"]:
            out.append(f"  [{f['level'].upper()}] {f['code']}: {f['message']}")
    return "\n".join(out)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Monitor independent Mina Protocol Mesa GraphQL and archive endpoints and compute DT Test Phase thresholds."
    )
    parser.add_argument("--out-dir", type=Path, default=None, help="Write latest.json, history.jsonl, history.csv, metrics.prom to this directory.")
    parser.add_argument("--timeout", type=float, default=12.0, help="Per-endpoint HTTP timeout in seconds (default: 12).")
    parser.add_argument("--format", choices=("text", "json", "prom"), default="text", help="Output format for stdout.")
    parser.add_argument("--no-price", action="store_true", help="Skip CoinGecko MINA/USD lookup.")
    parser.add_argument("--strict", action="store_true", help="Exit 2 when overall status is degraded or critical.")
    parser.add_argument("--dt-ask", type=float, default=None, help="Calculate DT Test Phase threshold for a specific MINA request.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    snapshot = build_snapshot(timeout=args.timeout, include_price=not args.no_price)
    if args.out_dir is not None:
        write_outputs(snapshot, args.out_dir)

    if args.dt_ask is not None:
        res = compute_dt_threshold(
            args.dt_ask,
            staking_epoch_total_mina=snapshot["consensus"]["mainnet"]["staking_epoch_total_mina"],
            mina_usd=snapshot["market"].get("mina_usd"),
        )
        print(json.dumps(res, indent=2))
        return 0

    if args.format == "json":
        print(json.dumps(snapshot, indent=2))
    elif args.format == "prom":
        sys.stdout.write(render_prometheus(snapshot))
    else:
        print(format_text_report(snapshot))

    if args.strict and snapshot["consensus"]["overall_status"] != "healthy":
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
