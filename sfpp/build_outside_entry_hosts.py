#!/usr/bin/env python3
"""Freeze each v4-3 outside replay row's direct hop-0 target-gateway hosts.

A hop-0 host is a target-gateway world index (the all44 mask observers) whose capture
hearing of the row's packet was direct: MediumFast, hop_start == hop_limit and a
non-null rx_snr. Rows are keyed by the stable capture identity
(source_id, capture_packet_id, t); only world indices and anonymised ids are written.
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
    hosts_by_packet = collections.defaultdict(set)
    db = sqlite3.connect(db_path)
    for start in range(0, len(packet_ids), 500):
        chunk = packet_ids[start:start + 500]
        marks = ",".join("?" * len(chunk))
        query = (
            "SELECT packet_id, node_id FROM hearing WHERE channel='MediumFast' "
            "AND hop_start IS NOT NULL AND hop_limit IS NOT NULL "
            "AND hop_start = hop_limit AND rx_snr IS NOT NULL "
            "AND packet_id IN (%s)" % marks
        )
        for packet_id, node_id in db.execute(query, chunk):
            old = inverse.get(int(node_id))
            new = old_to_new.get(old) if old is not None else None
            if new in targets:
                hosts_by_packet[int(packet_id)].add(int(new))
    db.close()
    hosts = {}
    for row in rows:
        hosts[identity(row)] = sorted(
            hosts_by_packet.get(int(row["capture_packet_id"]), ()))
    host_rows = collections.Counter()
    for values in hosts.values():
        for host in values:
            host_rows[str(host)] += 1
    return {
        "schema": "sfpp-outside-entry-hop0-hosts-v1",
        "world": "290_westcoast-v4-3-relays",
        "replay": Path(replay_path).name,
        "rule": ("target-gateway world indices with a MediumFast direct hop-0 capture "
                 "hearing (hop_start == hop_limit, rx_snr present) of the row's packet"),
        "identity": "source_id|capture_packet_id|t",
        "row_count": len(rows),
        "rows_with_hosts": sum(1 for values in hosts.values() if values),
        "rows_without_hosts": sum(1 for values in hosts.values() if not values),
        "host_count": len(host_rows),
        "host_rows": {k: host_rows[k] for k in sorted(host_rows, key=int)},
        "hosts": {key: hosts[key] for key in sorted(hosts)},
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
    print(json.dumps({k: data[k] for k in (
        "row_count", "rows_with_hosts", "rows_without_hosts", "host_count")}))


if __name__ == "__main__":
    main()
