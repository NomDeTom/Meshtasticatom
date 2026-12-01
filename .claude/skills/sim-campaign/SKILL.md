---
name: sim-campaign
description: Run, resume, or read an SF++ simulator campaign from a spec with `python -m sfpp.runner` — the default load-by-preset sweep, the hop-limit and D1 specs, a dry run and its identical-arms check, the reference world versus an observed one, paired analysis, the pre-registered rule, and the manifest and summary. Use when asked to run seeds, launch a sweep, resume a campaign, add or change a campaign spec, or read a campaign's results.
---

# Sim campaigns

The full manual is `docs/sim-campaign-runner.md`. The repository's other agent instructions are
`AGENTS.md` and the neighbouring skills; use them by name and don't edit them here.

Run from the `Meshtasticatom` checkout (or a worktree), with its `.venv` Python.

## Write a spec

A spec is JSON or YAML. Only `arms` and `cells` are required; `world` defaults to `reference`.

```json
{
  "name": "my-question",
  "question": "which arm costs least airtime?",
  "tool": "bench",
  "world": "reference",
  "base": ["--scenario", "T2", "--preset", "NARROW_SLOW", "--hours", "12"],
  "arms": {"a": [], "b": ["--reply-hop-limit", "request-plus-1"]},
  "cells": {"standard": [], "damaged": ["--preload-drop", "0.25"]},
  "seeds": "1-10",
  "parallel": 2,
  "memory_max": "1500M",
  "output": "/home/user/Meshtasticatom-sim-results/my-question-{sha}",
  "paired": true
}
```

`tool` is `bench` (T2/T6/T7/T16/T17) or `campaign` (a plain run). `paired` adds one SF++-off
control per cell and seed; `no_absence` adds a no-absence control per arm. An arm that changes
`--arm` gets its own off control. `--topology-file` or `--scenario` in `base` keeps that world;
otherwise the runner uses the committed reference world.

The default campaign is `sfpp/campaigns/default.json`: six load levels (quiet to saturated) against
LONG_FAST, MEDIUM_SLOW, MEDIUM_FAST and SHORT_FAST, five seeds, SF++ off, one chart per headline
metric. Run it with no spec at all:

```bash
python -m sfpp.runner
```

## Dry run first

```bash
python -m sfpp.runner sfpp/campaigns/hop-limits.json --dry-run
```

One seed, one cell, every arm. It **fails if two arms give identical outcomes** — the arm that is
not wired. One cell can genuinely fail to separate two wired arms: the hop-limits standard cell at
its first seed floods the same at all three limits, so that failure names a cell that does not
exercise the flag, not necessarily an unwired arm. The campaign's later cells and seeds are where
they separate. Add `--plan` to print the job list without running anything.

## Launch detached

The runner takes about as long as the runs it schedules, so put it in the background and read the
log later; do not poll it.

```bash
nohup python -m sfpp.runner sfpp/campaigns/default.json \
  > /home/user/Meshtasticatom-sim-results/default-load-run.log 2>&1 &
```

Each run is a memory-capped `systemd-run --user --scope -p MemoryMax=…` in a
`sim-snap-<sha>` worktree of the named commit. A dirty source tree is refused; use a frozen
worktree or the spec's `allow_dirty` for a throwaway test.

## Resume

Run the same command again. Finished outputs are skipped; a job is pending unless its JSON exists,
has a `sim_version`, is not invalid, and has the tool's shape. Nothing is deleted. `summary.json`
and `summary.md` are rewritten from what is on disk, so a resumed campaign reports everything.

## Read the result

```bash
# the answer: decisions, paired changes, the sweep, and the drill-down, in one page
xdg-open OUT/view.html
python -m sfpp.results_view OUT          # rebuild it from the results alone
python -m sfpp.results_view OUT --png    # also PNGs from the same SVGs (pip install resvg-py)
ls OUT/figures/                          # the same figures as standalone SVG
jq '.metrics, .decision, .failures' OUT/summary.json
jq '{commit, world, spec_sha256, host}' OUT/manifest.json
```

`view.html` is the human view: a headline decision per cell, per-seed differences from the baseline
with CIs, percent change, rule thresholds and better-direction, small multiples for a load sweep,
and the per-seed table and manifests one section below. Every chart has a lin/log checkbox: log for
strictly positive quantities, symmetric log for a change chart that crosses zero. `paired.json` in each arm directory is the `sfpp.scorecard paired` summary. The
rule's decision is per cell: the first passing `decisions` step wins, otherwise the rule's `default`.

## Reference world versus observed world

The reference world is committed and reproducible: 132 synthetic nodes shaped like the observed
uk-mesh-region mesh, with a synthetic text schedule. It is the default so every checkout can run the
same campaign.

The observed world stays one flag away, named explicitly in `base`:

```bash
--topology-file /home/user/mesh-corpus/uk-mesh-region/derived/topology-uk-mesh-region-observed-v4.json
--replay-texts /home/user/mesh-corpus/uk-mesh-region/derived/same-day/observed-v4/eastcoast-mesh-replay-busiest24h-unique.csv
```

Every result records `world.name` and `world.sha256`, so the two can never be pooled by accident.
