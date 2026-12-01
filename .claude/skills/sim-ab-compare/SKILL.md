---
name: sim-ab-compare
description: Run a same-seed A/B of one setting from a simulator snapshot and check the pair is a real pair. Use when asked to compare two settings, measure one switch, or run a paired control and arm.
---

# Same-seed A/B of one setting

Detail: [`docs/sim-user-guide.md`](../../../docs/sim-user-guide.md) "Recipes". Check identity before
reading any difference.

1. Snapshot and build once, so the two runs share a code stamp:

   ```bash
   git -C /home/user/Meshtasticatom worktree add --detach \
       /home/user/Meshtasticatom-wt/sim-snap-<sha> <sha>
   cd /home/user/Meshtasticatom-wt/sim-snap-<sha>
   python3 -m sfpp.native_sketch --build
   ```

2. Run the control and the arm with the same seed, world and options; change one thing. For an
   SF++ switch use its own flag (`--protocol`, `--capacity`, `--resolve`, `--hole-ledger`,
   `--serve-once`, `--reply-hop-limit`, `--advert-cadence`, ...); for a radio/config setting use a
   setup switch or `--conf`. Keep the decoder fixed and say which one the pair used:

   ```bash
   systemd-run --user --scope -q -p MemoryMax=2500M -p MemorySwapMax=1G \
       python3 -m sfpp.campaign --protocol none --hours 2 --nodes 40 --seed 7 --no-charts \
       --out /home/user/Meshtasticatom-sim-results/ab-off.json
   systemd-run --user --scope -q -p MemoryMax=2500M -p MemorySwapMax=1G \
       python3 -m sfpp.campaign --protocol none --hours 2 --nodes 40 --seed 7 --no-charts \
       --capture-collision --out /home/user/Meshtasticatom-sim-results/ab-on.json
   ```

   An SF++ pair changes the protocol switch instead:

   ```bash
   python3 -m sfpp.campaign --protocol enum --mvp --hours 2 --nodes 40 --seed 7 --no-charts \
       --out /home/user/Meshtasticatom-sim-results/ab-enum.json
   python3 -m sfpp.campaign --protocol sketch --mvp --hours 2 --nodes 40 --seed 7 --no-charts \
       --out /home/user/Meshtasticatom-sim-results/ab-sketch.json
   ```

3. Check the pair before quoting a difference:

   ```bash
   for f in ab-off ab-on; do
     jq -r '"\(.seed) \(.stamp_ok) \(.invalid) \(.stamp_start.stamp) \(.setup.fingerprint)"' \
         /home/user/Meshtasticatom-sim-results/$f.json
   done
   ```

   The stamps must match. For a radio/config switch the `setup.fingerprint` must differ; for an
   SF++ switch the relevant `opts` field must differ (`jq '.opts.protocol'`) while the setup
   fingerprints may match. Identical arms mean the switch is not wired; different stamps mean the
   tree moved.

4. Summarise, or compare the one metric by hand:

   ```bash
   python3 -m sfpp.scorecard paired /home/user/Meshtasticatom-sim-results
   jq '{reception: .baseline.text_reception_mean, collisions: .traffic.lost_to_collision}' \
       /home/user/Meshtasticatom-sim-results/ab-off.json /home/user/Meshtasticatom-sim-results/ab-on.json
   ```
