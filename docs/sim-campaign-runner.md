# The campaign runner

`python -m sfpp.runner <spec>` runs a campaign from one JSON or YAML file. It takes a frozen
snapshot of a named commit, builds the decoder there, runs every arm over every cell and seed
under a memory-capped systemd scope, resumes past finished outputs, pools paired differences,
applies an optional pre-registered rule, and writes a manifest and a summary beside the results.

`python -m sfpp.runner` with no argument runs `sfpp/campaigns/default.json`, the load-by-preset
sweep. The shell campaigns (`sfpp/run-d1-arms.sh`, `sfpp/run-hop-limits.sh`) are kept as the thin
historical wrappers; `sfpp/campaigns/d1-arms.json` and `sfpp/campaigns/hop-limits.json` are the
maintained specs.

```
python -m sfpp.runner sfpp/campaigns/default.json --plan
python -m sfpp.runner sfpp/campaigns/default.json --dry-run
python -m sfpp.runner sfpp/campaigns/default.json
```

## The spec

Everything is optional except `arms` and `cells`. Unknown keys are ignored, so a spec can carry
its own notes and stay readable.

| key | meaning |
|---|---|
| `name`, `question` | what the campaign is called and the question it answers |
| `tool` | `bench` (the T2/T6/T7/T16/T17 scenarios) or `campaign` (a plain run) |
| `commit` | a commit-ish; `HEAD` by default. The runner resolves it and snapshots it |
| `base` | the argument list shared by every run |
| `arms` | name → extra flags. For a bench spec this is usually `--arm` or a protocol flag |
| `cells` | name → extra flags. The load levels, the damaged/standard worlds, the scenarios |
| `seeds` | a list, a `1-10` range, or a comma/space list |
| `parallel` | how many runs at once |
| `memory_max`, `memory_swap_max` | the systemd scope's `MemoryMax` and `MemorySwapMax` |
| `timeout_s` | per-run wall clock |
| `output` | where results go; `{sha}` and `{commit}` expand, and `$VARS` expand |
| `paired` | run one SF++-off control per cell and seed and pool through `sfpp.scorecard paired` |
| `no_absence` | also run a no-absence control per on arm |
| `rule` | a pre-registered decision over named metrics (below) |
| `world` | `reference` (the default), `none`, or `{topology_file, replay_texts, scenario}` |
| `schedule` | with `world: reference`, also pass its text schedule to a T2 bench cell |
| `charts` | draw the headline charts (on by default for `tool: campaign`) |
| `events` | a log path; one line is appended on finish or failure |
| `allow_dirty`, `allow_python_decoder` | the two escape hatches |

A spec that names `--topology-file` or `--scenario` in `base` keeps that world and the runner
does not add one. A bench `--scenario T2` is the cell, not a place, so only `--topology-file`
counts there.

### The default campaign

`sfpp/campaigns/default.json` steps the offered load over six named levels and runs four presets
against each: `LONG_FAST`, `MEDIUM_SLOW`, `MEDIUM_FAST` and `SHORT_FAST`, five paired seeds,
SF++ off, on the reference world.

The levels move the human text rate and the device broadcast intervals together:

| level | text/h | position | telemetry | NodeInfo |
|---|---|---|---|---|
| quiet | 0.3 | 7200 s | 7200 s | 21600 s |
| light | 1.2 | 900 s | 1800 s | 10800 s |
| steady | 3 | 600 s | 900 s | 10800 s |
| busy | 8 | 300 s | 600 s | 10800 s |
| heavy | 20 | 120 s | 300 s | 5400 s |
| saturated | 60 | 60 s | 120 s | 3600 s |

`light` is the simulator's existing mix and the firmware's realistic default. The traffic survey
found every class the load axis needs already in `sfpp/traffic.py`: text, position, telemetry,
NodeInfo and (opt-in) DMs, sized and rated in `DEFAULT_MIX`. The campaign's `MIX` keeps NodeInfo at
0.33 per hour (three hours, the firmware default) and position at 4 per hour and telemetry at 2.
No class was missing, so none was added. `--text-per-hour` and `--position-interval-s`,
`--telemetry-interval-s`, `--nodeinfo-interval-s` set one class each; without them the mix is
unchanged, and every existing run keeps the rates it was measured with.

The summary carries delivery ratio, reach per text, delivery latency p50/p90, channel utilisation
and the busiest node's, collisions, relays and airtime per class. `figures/<metric>.svg` draws one
headline metric with the load levels on x and a line per preset:

![Example load-by-preset chart, illustrative shape](figures/default-load-example.svg)

The picture above is an illustrative shape, not a measurement. A real run writes its own
`figures/` directory beside `summary.json`.

### A worked example: the reply hop limit

`sfpp/campaigns/hop-limits.json` is the port of the reply-hop-limit campaign. Its arms are the
operator's fixed hop limit and the request's hops used plus one or two; its cells are the standard
and damaged world; its rule is the one the campaign registered before it ran.

```json
{
  "tool": "bench",
  "world": "reference",
  "schedule": true,
  "arms": {
    "fixed": [],
    "request-plus-2": ["--reply-hop-limit", "request-plus-2"],
    "request-plus-1": ["--reply-hop-limit", "request-plus-1"]
  },
  "cells": {"standard": [], "damaged": ["--preload-drop", "0.25"]},
  "seeds": "1-10",
  "paired": true,
  "no_absence": true,
  "rule": {
    "baseline": "fixed",
    "default": "fixed",
    "decisions": [
      {"choose": "request-plus-1",
       "when": {"sfpp_airtime_s": {"drop_at_least": 0.20},
                "m13_tau90_s": {"within": 0.10},
                "m16_p90_s": {"within": 0.10},
                "m22_p50_nodes_per_text": {"within": 0.10}}},
      {"choose": "request-plus-2",
       "when": {"no_worse": ["sfpp_airtime_s", "m13_tau90_s", "m16_p90_s",
                             "m22_p50_nodes_per_text",
                             "m11_busiest_node_channel_util_p90"]}}
    ]
  }
}
```

Run it with the observed world instead of the reference one by naming it in `base`:

```
--topology-file /home/user/mesh-corpus/uk-mesh-region/derived/topology-uk-mesh-region-observed-v4.json
--replay-texts /home/user/mesh-corpus/uk-mesh-region/derived/same-day/observed-v4/eastcoast-mesh-replay-busiest24h-unique.csv
```

## The switch-sensitivity check

`sfpp/campaigns/switch-sensitivity.json` runs one arm per named setup switch on the committed
reference world, two hours and two seeds. The `mesh` cell runs them with SF++ off; the `mvp` cell
runs the SF++-block switches against an `--mvp` baseline. A dry run is expected to report identical
arms: that is the list of switches that change nothing on the campaign path. The full run writes
one result per arm and cell; read it with

```bash
python -m sfpp.sensitivity /home/user/Meshtasticatom-sim-results/sim-switch-sensitivity-<sha>
```

which writes `sensitivity.json` and `sensitivity.md`: per switch and cell, the headline metrics that
moved and by how much against `baseline`, and `inert: true` where nothing did.

## The dry run

`--dry-run` keeps one seed and one cell, runs every arm, and **fails when two arms produced
identical outcomes**. That is the hop-limit trap: an arm whose flag is not wired can run and look
finished while measuring exactly the control. The comparison is over `sfpp`, `scorecard`,
`traffic`, `baseline`, `d19`, the delivery latency and the mesh counters, never over the flag
echoes, so two arms are identical only when the simulation is.

One cell and one seed can be genuinely unable to tell two wired arms apart. The hop-limits spec's
standard cell at its first seed is the known case: `fixed`, `+2` and `+1` flood the same way there,
so a dry run names all three even though a direct run reproduces the same equality. The failure is
still the right one to start from - read it as "this cell does not exercise the flag" - and the
campaign's later cells and seeds are where the arms separate. A distinguishing cell can be named in
the spec when one is known.

The identical-arms check is also useful outside a dry run: `identical_arms()` and
`outcome_signature()` in `sfpp/campaign_runner.py` are the same functions the runner uses.

## Snapshots and resume

The runner resolves `commit`, refuses a dirty source tree unless `allow_dirty` is set, and
creates or reuses `/home/user/Meshtasticatom-wt/sim-snap-<sha>` (override with `snapshot_root`).
It builds `sfpp/native_sketch --build` in the snapshot before the first run. Every run happens
there, never in the tree you are editing.

Resume is just the output check: a job is skipped when its JSON exists, carries a `sim_version`,
is not marked invalid, and has the shape the tool writes. Re-run the same command and it picks up
at the first unfinished cell. Completed JSON and `.log` files are never deleted.

Each run is launched as

```
systemd-run --user --scope -q -p MemoryMax=1500M -p MemorySwapMax=512M -- \
  bash -c "cd <snapshot> && exec nice -n 10 timeout -k 30 <timeout> python -m sfpp.bench …"
```

Use `--no-systemd` where systemd-run is unavailable (a container or a test).

## Progress, stalls and failure

Every run is launched with `python -u`, and the simulator prints
`progress sim_s=<reached> of <total>` at the start and every 15 simulated minutes. That is what
turns an empty log into a measured one: a run that is slow and a run that is stuck no longer look
alike.

The runner watches the log's last write. If it does not change for `stall_s` seconds (default
1200, twenty minutes), the run's process group is killed and the outcome is `STALLED`
(status 125), distinct from the wall-clock `TIMEOUT` (124). The **first** `STALLED` or failed run
stops the campaign: no further jobs are submitted, so a broken configuration cannot burn the rest
of the queue. Running jobs finish; queued jobs are dropped. The summary lists the failure and the
reason.

A spec can set `stall_s` explicitly. Keep it comfortably above the slowest legitimate gap between
progress lines, which is one 15-simulated-minute step.

## The manifest and the summary

`manifest.json` is written before the first run: campaign name and question, full commit and short
sha, the code content hash (`sfpp/stamp.py`), the world name and sha256, the spec sha256, host,
python, snapshot, parallelism, memory cap, seeds, start time. `summary.json` then carries the
pooled metrics, the paired file paths, the rule's decisions, failures and chart paths; `summary.md`
is the human table.

The rule is applied per cell. `baseline` is the arm everything is quoted against; each `decisions`
step is tried in order and the first whose conditions all pass chooses its arm. A metric is
lower-is-better unless it is in `higher_is_better` (the defaults include delivery, reach and the
overhearing per-text counts). Conditions are `drop_at_least` (fraction better than the baseline),
`within` (no worse than the baseline by more than the fraction) and `no_worse` (a list of metrics
that must not regress). `default` is the fallback.

Every result also records the world's `name` and `sha256` and an `sfpp_enabled` flag, so a report
that used the reference world is distinguishable from one over the observed world. The normalized
spec is copied to `spec.json` beside the results, so the page can be rebuilt from the directory
alone.

## Reading the results

Every finished campaign writes `view.html` and its figures under `figures/`. It is one
self-contained document - no server, no fetch, no second page - and it is regeneratable from the
results directory after the raw runs are pruned:

```
python3 -m sfpp.results_view /home/user/Meshtasticatom-sim-results/sim-load-<sha>
python3 -m sfpp.results_view /home/user/Meshtasticatom-sim-results/sim-load-<sha> --png
```

`--png` renders the same SVG figures to PNG with `resvg-py` (install it with
`python3 -m pip install resvg-py`), so the hand-over screenshots are the page's own figures rather
than a second chart implementation.

The page reads top to bottom in the order the question is asked:

1. **What the campaign decided.** One line per cell: the pre-registered decision and the one or two
   numbers behind it. A sweep with no rule instead answers at the heaviest load.
2. **Changes against the baseline.** One dot-and-interval row per arm, grouped by metric family:
   delivery, latency, airtime and utilisation, collisions and relays, protocol cost. The dot is the
   per-seed mean of arm minus baseline, the bar its 95% CI, zero is marked, and the rule's
   thresholds are dashed. The change as a percent of the baseline is beside each row, the axis
   says which side is better, and each arm keeps its colour across every cell and panel. Units and
   "higher is better"/"lower is better" are in each panel.
3. **By load** (sweeps only). Small multiples, one panel per headline metric, the load levels on x
   and a line per preset; the band is the per-seed min and max.
4. **Drill-down.** The per-seed table and the manifest/spec are `<details>` sections at the bottom,
   never a second document.

Every chart carries a **lin/log** checkbox. Log is offered for strictly positive quantities; a
change panel that crosses zero uses a symmetric log, so the zero and threshold lines stay in the
same place in either scale. The toggle is inline JavaScript, with no network and no second file.
The page uses CSS variables and honours `prefers-color-scheme: dark`; the palette is Okabe-Ito.
`--no-view` suppresses it for a run that will only be read as JSON. The runner writes it after
`summary.json`, and a failed campaign still gets a page for whatever finished.

This replaces the per-campaign `analysis.txt`, the per-arm `paired.txt` and `decision.md` as the
human view; those stay as inputs and machine-readable records. `sfpp.report` remains the single
run's statistics text, and `sfpp.explorer` remains the archive-wide page across nights - the view
answers a different question from either, and is not another page in that chain.

## CI

The runner is one spec format for both the local harness and the CI sweeps. The existing workflows
(`sim_sweep_matrix.yml`, `sim_sweep_blocks.yml`, `sim_collate.yml`) still drive their own grids;
a spec can carry the same base arguments and the same cell names, and a runner job is just the
same `python -m sfpp.bench`/`sfpp.campaign` invocation the workflows make. For a CI run:

1. Check out the commit and use `--repo` to point at it (CI has no `sim-snap` tree).
2. Set `snapshot_root` to a temporary directory, or pass `--allow-dirty` only when the checkout is
   clean.
3. The systemd scope is local; CI runs the commands directly.

The runner refuses to pool results with different code stamps, through
`sfpp/scorecard.py`, so a resumed campaign cannot mix two commits.

## The campaign results file and the local browser

A finished campaign writes `campaign-results.json` (schema `sfpp-campaign-results-v1`) beside its
results. The file carries the campaign, question, commit, world name and sha256, the rule, the arm
roles (`no_sfpp`, `sfpp`, `test`), and for every cell and metric the arm means with 95% CIs and n,
the two deltas (test vs the SF++ baseline, with the rule threshold and better direction; SF++ vs
the no-SF++ control), the decision, and the per-seed rows. On Actions the collate job uploads it as
`results-<campaign>-<sha>`.

Open `sfpp/results_browser.html` from disk, choose a results folder or drop the files, and it
renders the comparison per cell with an inline SVG and a per-seed drill-down. It is one static
file: no network, no external libraries, and it refuses a file whose `schema` it does not know.
`view.html` generation has stopped; old results folders keep the pages they already have.
