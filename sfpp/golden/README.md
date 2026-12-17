# Golden runs

Two stored run documents for the lead real-rate cell, packet m 1.25 with every dial off:

- cell `v43m-r1`, arm `v43m-r1-cmp-packet-m125`, seeds 7 and 11
- spec `sfpp/campaigns/v43m-r1-cmp-packet.json`
- sim tag `sim-snap-55b9601` (`55b96011a371ea89a8b321ce9c96cc49c59b9070`)
- world `sfpp/worlds/290_westcoast-v4-3-relays/topology.json`,
  sha256 `abfc44ff404e59c9809bfdb44f91d82b04c50cfff9345c7856afd522482ba7aa`

`manifest.json` records the tag, commit, spec sha256, world and replay sha256 and each
document's sha256. `v43m-r1__s07.json` and `v43m-r1__s11.json` are the complete run
documents from tag `sim-snap-55b9601`.

The `Golden runs` CI workflow re-runs that cell on every push to a branch, using the
native decoder, and compares each result with its stored document. Only fields that name
when, where or by which code commit a run happened are ignored: `wall_seconds`,
`transport`, `stamp`, `stamp_start`, `stamp_end` and `opts.out`. Any other difference
fails the check.

Local commands:

```sh
python3 sfpp/golden/check_golden.py verify
python3 -m sfpp.native_sketch --build
python3 sfpp/golden/check_golden.py run --seed 7 --out /tmp/golden/seed-7 \
  --snapshot-root /tmp/golden-snapshots
python3 sfpp/golden/check_golden.py check --seed 7 --produced-root /tmp/golden/seed-7
```

## Changing a golden

A golden change is deliberate, never accidental. A named bug fix updates the documents
in the same merge, with a dated notice and the re-run decision recorded beside the
change. An accidental change is reverted rather than accepted. When updating, regenerate
the documents with `check_golden.py run`, refresh the sha256/byte entries in
`manifest.json`, and keep the tag/world/spec anchors accurate.
