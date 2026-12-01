---
name: sim-run
description: Run one simulator job and read its result; use for a single run, a topology-file world, or a setup switch or --conf.
---

# One run

Detail: `docs/sim-user-guide.md`. Switches: `sfpp/README.md` §4.3a and `--help`.

```bash
S=/home/user/Meshtasticatom-wt/sim-snap-<sha>
git -C /home/user/Meshtasticatom worktree add --detach $S <sha> && cd $S
python3 -m sfpp.native_sketch --build
systemd-run --user --scope -q -p MemoryMax=2500M -p MemorySwapMax=1G \
  python3 -m sfpp.campaign --protocol none --hours 1 --nodes 20 --seed 1 --no-charts \
  --out /home/user/Meshtasticatom-sim-results/run.json
jq '{seed, stamp_ok, invalid, setup, models}' /home/user/Meshtasticatom-sim-results/run.json
```

- SF++ is opt-in: `--protocol sketch|enum|chain|coded|detector`, `--mvp` for the shipped mechanics.
- Setup: named switches (e.g. `--capture-collision`) or `--conf NAME=VALUE`; `setup.overrides` shows what took effect.
- Observed world: `--topology-file /home/user/mesh-corpus/uk-mesh-region/derived/topology-uk-mesh-region-observed-v4.json`.
- Quote a result only with `stamp_ok` true and `invalid` false.
