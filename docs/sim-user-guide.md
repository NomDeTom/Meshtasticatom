# Simulator user guide

This is the operating manual for the SF++ simulator, `Meshtasticatom`. It is written for a person
and for an LLM driving the tool. The reference detail lives elsewhere and is linked rather than
repeated: [`configuration.md`](configuration.md) for every modelled switch, [`radio_model.md`](radio_model.md)
for the link budget and propagation, [`metrics.md`](metrics.md) for what a run counts, and
[`../sfpp/README.md`](../sfpp/README.md) for the transport and the campaign options. The automated
campaign runner and its default load-by-preset campaign are described in
[`sim-campaign-runner.md`](sim-campaign-runner.md).

## What it is, and what it is not

The simulator runs the firmware's Meshtastic rules over a synthetic or observed mesh. It models the
radio (path loss, shadowing, noise, interference, collisions and the empirical payload-loss curve),
the MAC and routing rules of a release profile, and the SF++ store-and-forward protocol as a set of
frames on that same air. It is the tool behind the parity batches that compare simulator behaviour
with the firmware line by line.

It is not the firmware. It does not run the C++ and it cannot prove a firmware claim; it measures a
model of one. The known gaps are listed in `../sfpp/README.md` §10 and `../sfpp/TRAPS.md`, and every
result is bounded by them. A run is only quotable when it comes from a committed snapshot, records
its stamp, and uses the same settings as the run it is compared with.

## Worlds

A run needs a world: node positions, links and optionally ground.

- **A generated world (the default).** `--topology uniform|clustered|corridor|hub|chain|line|mixed`
  places `--nodes` nodes in `--area`, with `--min-dist` spacing. `--scenario` puts ground under it:
  a landform (`flat`, `rolling`, `ridge`, `valleys`, `coastal`, `alpine`) or a packaged real place
  (`batumi`). The scenario decides terrain, clutter and any fitted calibration.
- **A topology-file world (`--topology-file PATH`).** A JSON file from `sfpp.topology_real` or
  `sfpp.pairfit3`: node indices, local metres, roles, archive flags and a directed SNR for every
  link. Its geometry decides the node count and its archive flags decide the archives. An unlisted
  pair is no link. `--topology-file` and `--scenario` are alternatives.

The observed uk-mesh-region worlds and the text replay CSVs are **not in this repository**. They live
under `/home/user/mesh-corpus/uk-mesh-region/` (local only, anonymised indices), with generated files under
`/home/user/mesh-corpus/uk-mesh-region/derived/`. They are built from the observatory's raw link and
multi-hop files:

```bash
python3 -m sfpp.topology_real \
    --out ~/mesh-corpus/uk-mesh-region/derived/topology-ne-narrow-slow-cal3.json
python3 -m sfpp.observed_topology \
    --out ~/mesh-corpus/uk-mesh-region/derived/topology-uk-mesh-region-observed-v1.json --summary
```

`topology_real` fits the radio model to measured links and recorded hops; `observed_topology` keeps
only the pairs that carry evidence and cross-checks them against the raw files. The replay CSV is
built by `sfpp.replay_schedule` from a siphon database; `--replay-texts PATH` reads it. Point a run
at either with the file's path:

```bash
python3 -m sfpp.campaign --topology-file ~/mesh-corpus/uk-mesh-region/derived/topology-uk-mesh-region-observed-v1.json \
    --protocol none --hours 2 --seed 1 --no-charts --out /home/user/Meshtasticatom-sim-results/ne-smoke.json
```

`../sfpp/README.md` §5.12 has the full builder commands, the calibrated files and the replay
variants. The runner's [`sim-campaign-runner.md`](sim-campaign-runner.md) is the supported route for
a campaign on one of these worlds.

## Running

The simulator is a Python package run from a tree that can import `sfpp`. A plain run first:

```bash
python3 -m sfpp.campaign --protocol none --hours 1 --nodes 20 --seed 1 --no-charts \
    --out /home/user/Meshtasticatom-sim-results/plain-1h.json
```

SF++ is opt-in. On the branch that merges the reference runner the default protocol is `none`; on
older branches pass `--protocol none` explicitly as above. The shipped firmware's SF++ mechanics are
one more opt-in, `--mvp` (hole ledger, serve-once, listing and serve cooldowns, window-aware
capacity, the over-capacity skip, addressed items):

```bash
python3 -m sfpp.campaign --protocol sr --mvp --hours 2 --nodes 40 --seed 1 --no-charts \
    --out /home/user/Meshtasticatom-sim-results/mvp-2h.json
```

`--protocol sr` is the sketch arm (the old name); `--protocol enum`, `chain`, `coded` and
`detector` are the other arms, and `--baseline` removes servers and observers entirely.

A paired campaign runs the same seed and world with one setting changed. Two direct runs are a
valid pair when everything else matches:

```bash
for arm in off on; do
  extra=""
  [ "$arm" = on ] && extra="--capture-collision"
  python3 -m sfpp.campaign --protocol none --hours 2 --nodes 40 --seed 7 --no-charts \
      $extra --out /home/user/Meshtasticatom-sim-results/capture-$arm.json
done
```

For many cells, seeds and snapshots use the runner
([`sim-campaign-runner.md`](sim-campaign-runner.md)); it handles the pairing, the spec and the
paired analysis.

### Seeds and pairing

`--seed` makes a run reproducible. A pair shares the seed, the world and every option except the one
under test; `--repeats` or a seed base runs the same cell over several seeds. Do not compare a run
that used `--scale-area`, a different `--mirror`, a different topology file or a different
`--hours` against one that did not: those change the world or the exposure, not the setting.

### Setup switches

The radio, channel and mesh model can be changed without editing code. Every switch is applied to
the run's `Config` after `make_config`, and `--conf NAME=VALUE` reaches any `Config` attribute:

```bash
python3 -m sfpp.campaign --protocol none --hours 1 --nodes 20 --seed 1 --no-charts \
    --interference-level 0.15 --noise-floor-dbm -112 \
    --conf MODEL_SHADOWING_STDDEV=9 --conf PHY_LOSS_MODEL_NAME=snr_payload_v1 \
    --out /home/user/Meshtasticatom-sim-results/switches.json
```

The named switches are grouped in `--help`: radio and channel, collisions, PHY loss, noise, links
and shadowing, interference, timing and CAD, world, and SF++ protocol. `--conf` refuses an unknown
name, refuses a dict or a method, and coerces the value to the attribute's own bool/int/float/str
type. `../sfpp/README.md` §4.3a lists every switch with its default; `configuration.md` explains
what each setting does.

The old pre-override flags still work and are the usual route for the main choices: `--preset`,
`--region`, `--tx-power`, `--path-loss-model`, `--noise-model`, `--phy-loss`/`--no-phy-loss` and
`--link-shadowing`/`--no-link-shadowing`. Do not set the same setting twice: `--conf` is applied
last and wins, so a named flag plus a contradicting `--conf` is a run whose report you have to read.

### How a run records and fingerprints its settings

`--out` writes the run JSON; beside it the run writes a text report under `reports/` and, unless
`--no-charts`, its charts. The JSON carries:

- `opts`: every resolved command-line option;
- `models`: the resolved model stack by name;
- `setup.overrides`: exactly the setup switches that were applied, and
  `setup.fingerprint`, a hash of them;
- `stamp_start`, `stamp_end`, `stamp_ok`: the code stamp (commit plus a hash of `sfpp/*.py` and the
  built decoder) at the start and end of the run.

Two runs of the same commit that differ only by a setup switch have the same code stamp but different
`setup.fingerprint`, so they cannot be mistaken for each other. A run whose start and end stamps
differ is `invalid` and must not be pooled.

## Reproducibility rules

1. **Run from a snapshot, never the tree you are editing.** Make one worktree per commit:
   `git -C /home/user/Meshtasticatom worktree add --detach /home/user/Meshtasticatom-wt/sim-snap-<sha> <sha>`.
2. **Build the decoder before the run.** From the snapshot: `python3 -m sfpp.native_sketch --build`.
   The campaign refuses a dirty tree unless `--allow-dirty`, and a dirty run is marked `dirty`.
3. **Never edit a script a running job is reading.** A change to any `sfpp/*.py` changes the content
   stamp and invalidates the run mid-flight.
4. **One sim job at a time on this 6–9 GB machine.** Wrap long runs so the kernel caps them:
   `systemd-run --user --scope -q -p MemoryMax=2500M -p MemorySwapMax=1G python3 -m sfpp.campaign ...`.
   Start it in the background, do not poll it, and read the result line when it finishes.
5. **Results go under `/home/user/Meshtasticatom-sim-results/`, never `/tmp`.** `/tmp` is cleared and
   a result that is not there cannot be checked.
6. **Quote the commit, the seed and `setup.fingerprint`** with any number, and keep the run JSON.

## Outputs

- **The run JSON** (`--out`): the report described above, plus the mesh (`mesh`), the baseline
  reception (`baseline`), traffic, SF++ counters under `sfpp`, charts' claims and any ground record.
- **The text report** (`reports/<name>.txt`): the same numbers as prose, written by the run.
- **The scorecard.** `python3 -m sfpp.scorecard stored DIR` reads results and traces on disk and
  prints per-cell and seed-spread summaries. `python3 -m sfpp.scorecard paired DIR` prints the paired
  differences against the shared controls with a 95% t-interval and the worst seed.
- **`paired`.** The pairing key is the world and every setting other than the arm; the scorecard
  refuses to pool results with different stamps. `metrics.md` defines each metric and
  `../sfpp/README.md` §7 defines each report block.

## Recipes

**A same-seed A/B of one setting.** Run the control and the arm from one snapshot with the same
seed, world and options, changing only the switch:

```bash
python3 -m sfpp.campaign --protocol none --hours 2 --nodes 40 --seed 7 --no-charts \
    --out /home/user/Meshtasticatom-sim-results/ab-off.json
python3 -m sfpp.campaign --protocol none --hours 2 --nodes 40 --seed 7 --no-charts \
    --capture-collision --out /home/user/Meshtasticatom-sim-results/ab-on.json
python3 -m sfpp.scorecard paired /home/user/Meshtasticatom-sim-results
```

Check first that `setup.fingerprint` differs and the stamps agree; identical arms mean the switch
did not reach the config.

**A capture-model sensitivity check.** Vary the threshold and the payload-overlap loss around the
capture arm, one setting at a time, and read `traffic.lost_to_collision` beside reception:

```bash
for threshold in 3 6 9; do
  python3 -m sfpp.campaign --protocol none --hours 2 --nodes 40 --seed 7 --no-charts \
      --capture-collision --capture-threshold-db "$threshold" \
      --out /home/user/Meshtasticatom-sim-results/capture-$threshold.json
done
```

**A role or in-flight-PR switch comparison.** Change one firmware-behaviour switch and keep the
world fixed, e.g. `--role-mix westcoast-mesh-2026-08` against the default fractions, or
`--client-base-mode pr12545` against `develop`. The report's `proposals` lists any behaviour no
release ships, so a proposal is never read as firmware.

## For an LLM operating this sim

Before claiming a result, check all of these:

- [ ] The tree is a `sim-snap-<sha>` worktree at the commit you will quote, and `git status` is clean
      (or you passed `--allow-dirty` and will say so).
- [ ] The decoder was built with `python3 -m sfpp.native_sketch --build` before the run.
- [ ] The run used `systemd-run ... MemoryMax=2500M` and no other sim job was running.
- [ ] `report["stamp_start"] == report["stamp_end"]` and `report["invalid"]` is false.
- [ ] The control and the arm have the same `stamp`, the same seed, the same world and the same
      options apart from the one setting.
- [ ] `report["setup"]["overrides"]` names the setting you think you changed, and the fingerprints
      differ.
- [ ] Every flag you used appears in `sfpp/README.md`; CI runs
      `test_every_command_line_flag_is_documented`, and a red run only on docs means an undocumented
      flag.
- [ ] You are quoting the run JSON from `/home/user/Meshtasticatom-sim-results/`, not a console line.

Traps:

- **A dry run whose arms are identical means the arm is not wired.** Compare
  `setup.overrides` and `setup.fingerprint` before believing a null result.
- **Do not edit `sfpp/*.py` while a job runs.** The content stamp changes and the run is invalid.
- **Do not use `--hours` or `--area` as an arm.** They change exposure and geometry; use `--stretch`
  or a same-world switch instead.
- **A plain run is not an SF++ run.** Without `--protocol`/`--mvp` on an older branch you get the
  default protocol, which is not the shipped firmware; state which you ran.
- **The uk-mesh-region and replays are not in git.** They are under `/home/user/mesh-corpus/uk-mesh-region/`;
  a run on one names the file by path, size and hash.
- **One sim job at a time.** Two on this box will contend for memory and one may be OOM-killed
  without saying so.
