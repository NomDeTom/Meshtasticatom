---
name: sim-run
description: Run one Meshtastic simulator campaign and read its result. Use when asked for a single sim run, a run on a generated or topology-file world, or to change the radio/channel/mesh setup with a switch or --conf.
---

# One simulator run

Detail and traps: [`docs/sim-user-guide.md`](../../../docs/sim-user-guide.md). Reference:
[`sfpp/README.md`](../../../sfpp/README.md) §4.3a for every setup switch.

1. Pick a committed snapshot and make a worktree (never run from a tree being edited):

   ```bash
   git -C /home/user/Meshtasticatom worktree add --detach \
       /home/user/Meshtasticatom-wt/sim-snap-<sha> <sha>
   cd /home/user/Meshtasticatom-wt/sim-snap-<sha>
   git status --short
   python3 -m sfpp.native_sketch --build
   ```

2. Run one job, capped, in the background. Plain Meshtastic first; SF++ and `--mvp` are opt-in:

   ```bash
   systemd-run --user --scope -q -p MemoryMax=2500M -p MemorySwapMax=1G \
       python3 -m sfpp.campaign --protocol none --hours 1 --nodes 20 --seed 1 --no-charts \
       --out /home/user/Meshtasticatom-sim-results/plain-1h.json
   ```

3. SF++ is opt-in on top of the plain mesh: `--protocol sr|enum|chain|detector|coded` picks an
   arm (none is the plain baseline) and `--mvp` turns on the shipped mechanics. The rest of the
   SF++ switches are grouped under **SF++ protocol** in `--help` and catalogued in the guide
   (`--capacity`, `--resolve`, `--hole-ledger`, `--serve-once`, `--reply-hop-limit`,
   `--advert-cadence`, `--window-*`, the role/PR switches, ...). `--decoder native|python` picks
   the PinSketch decoder; native is the default.

4. Change the radio/channel setup with a named switch or `--conf NAME=VALUE` (repeatable, applied
   after `make_config`):

   ```bash
   python3 -m sfpp.campaign --protocol none --hours 1 --nodes 20 --seed 1 --no-charts \
       --capture-collision --interference-level 0.1 \
       --conf MODEL_SHADOWING_STDDEV=9 \
       --out /home/user/Meshtasticatom-sim-results/switches.json
   ```

   A topology-file world replaces the generated one:

   ```bash
   python3 -m sfpp.campaign --protocol none --hours 1 --seed 1 --no-charts \
       --topology-file ~/mesh-corpus/uk-mesh-region/derived/topology-uk-mesh-region-observed-v1.json \
       --out /home/user/Meshtasticatom-sim-results/ne-1h.json
   ```

5. Read the result, not the console line:

   ```bash
   jq '{seed, stamp_ok, invalid, setup, models, mesh: .mesh.nodes, baseline}' \
       /home/user/Meshtasticatom-sim-results/switches.json
   ```

   `stamp_ok` must be true and `invalid` false. `setup.overrides` is what actually reached the
   config. SF++ off is `--protocol none`; `--mvp` is the shipped mechanics on top.
