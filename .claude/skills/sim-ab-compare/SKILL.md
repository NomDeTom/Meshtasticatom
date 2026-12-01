---
name: sim-ab-compare
description: Same-seed A/B of one setting from one simulator snapshot; use to compare two settings or measure one switch.
---

# Same-seed A/B

Detail: `docs/sim-user-guide.md` "Recipes". From one `sim-snap-<sha>` worktree (see `sim-run`), run the control and the arm with the same seed, world and options, changing one thing:

```bash
R=/home/user/Meshtasticatom-sim-results
for arm in off on; do
  extra=""; [ $arm = on ] && extra="--capture-collision"
  systemd-run --user --scope -q -p MemoryMax=2500M -p MemorySwapMax=1G \
    python3 -m sfpp.campaign --protocol none --hours 2 --nodes 40 --seed 7 --no-charts $extra \
    --out $R/ab-$arm.json
done
for f in ab-off ab-on; do jq -r '"\(.stamp_ok) \(.invalid) \(.stamp_start.stamp) \(.setup.fingerprint)"' $R/$f.json; done
```

Stamps must match; the setup fingerprint (or, for an SF++ switch, the `opts` field) must differ. **Identical outputs mean the switch is not wired.** Then `python3 -m sfpp.scorecard paired $R`.
