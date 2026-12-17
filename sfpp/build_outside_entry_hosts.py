#!/usr/bin/env python3
"""Freeze each v4-3 outside replay row's capture entry hosts.

Two modes are frozen, keyed by the stable capture identity
(source_id, capture_packet_id, t):

- hop0: the in-world capture hearer(s) with the highest remaining hop_limit for
  the packet (the bug-11 per-packet maximum over in-world hearings); the entry
  hop_limit is that observed remaining value; rows with no in-world hearing keep
  their replay host and hop_limit.
- direct: the 44 target-gateway world indices whose hearing of the packet was
  direct (MediumFast, hop_start == hop_limit, non-null rx_snr); rows without one
  are dropped and emitted at stored hop_limit - 1.

Only world indices and anonymised ids are written.
"""

import argparse
import collections
import json
import sqlite3
from pathlib import Path


def identity(row):
    return "%s|%s|%s" % (
        row.get("source_id"), row.get("capture_packet_id"), row.get("t"))


def outside(row):
    return bool(row.get("proxy") or row.get("tail") or row.get("synthetic"))


def build(db_path, replay_path, index_path, map_path, mask_path):
    index = {int(k): int(v) for k, v in json.loads(Path(index_path).read_text()).items()}
    inverse = {raw: old for old, raw in index.items()}
    old_to_new = {int(k): int(v) for k, v in
                  json.loads(Path(map_path).read_text())["old_to_new"].items()}
    targets = {int(k) for k in json.loads(Path(mask_path).read_text())["mask"]}
    doc = json.loads(Path(replay_path).read_text())
    rows = [row for row in doc["packets"] if outside(row)]
    packet_ids = sorted({int(row["capture_packet_id"]) for row in rows})
    max_hop = {}
    entry_hosts = collections.defaultdict(set)
    direct_hosts = collections.defaultdict(set)
    db = sqlite3.connect(db_path)
    for start in range(0, len(packet_ids), 500):
        chunk = packet_ids[start:start + 500]
        marks = ",".join("?" * len(chunk))
        query = (
            "SELECT packet_id, node_id, hop_limit, hop_start, rx_snr FROM hearing "
            "WHERE channel='MediumFast' AND packet_id IN (%s)" % marks
        )
        for packet_id, node_id, hop_limit, hop_start, rx_snr in db.execute(query, chunk):
            old = inverse.get(int(node_id))
            host = old_to_new.get(old) if old is not None else None
            if host is None:
                continue
            packet_id = int(packet_id)
            if hop_limit is not None:
                hop = int(hop_limit)
                if packet_id not in max_hop or hop > max_hop[packet_id]:
                    max_hop[packet_id] = hop
                    entry_hosts[packet_id] = {int(host)}
                elif hop == max_hop[packet_id]:
                    entry_hosts[packet_id].add(int(host))
            if (hop_limit is not None and hop_start is not None
                    and rx_snr is not None and int(hop_start) == int(hop_limit)
                    and int(host) in targets):
                direct_hosts[packet_id].add(int(host))
    db.close()
    ids = [identity(row) for row in rows]
    hop0_hosts, hop0_hop = {}, {}
    direct = {}
    for row, key in zip(rows, ids):
        packet_id = int(row["capture_packet_id"])
        hop0_hosts[key] = sorted(entry_hosts.get(packet_id, ()))
        hop0_hop[key] = max_hop.get(packet_id)
        direct[key] = sorted(direct_hosts.get(packet_id, ()))
    host_rows = collections.Counter()
    for values in hop0_hosts.values():
        for host in values:
            host_rows[str(host)] += 1
    direct_rows = collections.Counter()
    for values in direct.values():
        for host in values:
            direct_rows[str(host)] += 1
    hist = collections.Counter(
        str(value) for value in max_hop.values() if value is not None)
    placed = sum(1 for values in hop0_hosts.values() if values)
    direct_placed = sum(1 for values in direct.values() if values)
    return {
        "schema": "sfpp-outside-entry-hosts-v2",
        "world": "290_westcoast-v4-3-relays",
        "replay": Path(replay_path).name,
        "identity": "source_id|capture_packet_id|t",
        "row_count": len(rows),
        "hop0": {
            "rule": ("in-world capture hearers with the highest remaining hop_limit "
                     "(bug-11 per-packet maximum); entry hop_limit is that observed "
                     "remaining value; rows without an in-world hearing keep replay entry"),
            "rows_placed": placed,
            "rows_replay_entry": len(rows) - placed,
            "rows_dropped": 0,
            "host_count": len(host_rows),
            "host_rows": {k: host_rows[k] for k in sorted(host_rows, key=int)},
            "entry_hop_hist": {k: hist[k] for k in sorted(hist, key=int)},
            "entry_hop_limit": {key: hop0_hop[key] for key in sorted(hop0_hop)},
            "hosts": {key: hop0_hosts[key] for key in sorted(hop0_hosts)},
        },
        "direct": {
            "rule": ("target-gateway world indices with a MediumFast direct hop-0 "
                     "capture hearing (hop_start == hop_limit, rx_snr present); rows "
                     "without one are dropped and emitted at stored hop_limit - 1"),
            "rows_placed": direct_placed,
            "rows_replay_entry": 0,
            "rows_dropped": len(rows) - direct_placed,
            "host_count": len(direct_rows),
            "host_rows": {k: direct_rows[k] for k in sorted(direct_rows, key=int)},
            "hosts": {key: direct[key] for key in sorted(direct)},
        },
    }


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--replay", required=True)
    ap.add_argument("--index", required=True)
    ap.add_argument("--map", required=True)
    ap.add_argument("--mask", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    data = build(args.db, args.replay, args.index, args.map, args.mask)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(data, separators=(",", ":")) + "\n")
    print(json.dumps({
        "row_count": data["row_count"],
        "hop0": {k: data["hop0"][k] for k in (
            "rows_placed", "rows_replay_entry", "rows_dropped", "host_count")},
        "direct": {k: data["direct"][k] for k in (
            "rows_placed", "rows_dropped", "host_count")},
    }))


if __name__ == "__main__":
    main()
