# Golden runs

Two stored run documents for the lead real-rate cell, packet m 1.25 with every dial off:

- cell `v43m-r1`, arm `v43m-r1-cmp-packet-m125`, seeds 7 and 11
- spec `sfpp/campaigns/v43m-r1-cmp-packet.json`
- golden updated 2026-12-18 from commit `3cc1c472d0602bb0c76a8f239ac87cb7d0d1f2ca`
  on `sim-link-base` (corrected radio and fix-batch A defaults; see the notices below)
- world `sfpp/worlds/290_westcoast-v4-3-relays/topology.json`,
  sha256 `abfc44ff404e59c9809bfdb44f91d82b04c50cfff9345c7856afd522482ba7aa`

`manifest.json` records the base tag, commit, spec sha256, world and replay sha256 and each
document's sha256. `v43m-r1__s07.json` and `v43m-r1__s11.json` are the complete run
documents from the 2026-12-18 update commit.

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

## Golden change notices

- **2026-12-17 — deliberate update (measured profile active-sender list).** The measured
  v4-3 traffic profile now declares the 262-sender capture active set for `--source-fit`
  (previously it fell back to the 258 replay sources and marked 32 senders relay-only).
  Both golden seeds were re-run from `sim-link-base` commit
  `3d133058fc095c37abd4a0aa36bdaf2cf9d5c701` and the documents and manifest hashes
  refreshed. Re-run decision: the lead results at tag `sim-snap-55b9601` used the old
  258-sender set; this and later runs use the 262-sender set.
- **2026-12-18 — deliberate update (bug 14, in-world-only entry-hop replays).** The
  builder now takes per-packet remaining `hop_limit` maxima only from hearings by the
  290 world nodes and omits outside sources with no in-world hearing. All replays were
  rebuilt; the golden cell's run documents were refreshed for seeds 7 and 11 from
  commit `e847e70061ff2e5e519dbbc9c851febfbff4ac61`. Re-run decision: every run on the pre-bug-14 replays is void for
  outside reach; these documents replace the golden anchors.
- **2026-12-18 — deliberate update (corrected defaults).** `--busy-union exact`,
  `--capture-lock consistent` and the fix-batch A corrections (`--position-dedup-order`,
  `--interval-units`, `--prune-overlap`, `--retry-defer-queued`, `--dupe-reack`,
  `--payload-free-texts`) are now defaults, and every resolved value is recorded in
  `opts`. Seeds 7 and 11 were re-run from commit
  `3cc1c472d0602bb0c76a8f239ac87cb7d0d1f2ca`. The old documents are kept gzipped under
  `sfpp/golden/legacy/`; the `legacy` flags reproduce them exactly apart from the newly
  recorded resolved `opts` keys.

- **2026-12-19 — capture length defaults.** The measured v4-4 capture default golden
  uses the invisible-scale 1.0 packet m1.25 cell with seeds 23 and 29, generated
  on Actions from commit `7482f56481607c529241cde5f20bcbe7ffba8192`. `capture-manifest.json`
  anchors the inputs and hashes all deterministic run fields, excluding only
  the same bookkeeping fields as the document comparator. The v4-3 golden
  documents and the earlier legacy checks remain byte-identical, using the
  named legacy length mode. The three capture calibration sets are a new sample.
