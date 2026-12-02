---
name: sim-campaign
description: Run, resume or read a simulator campaign from a spec with sfpp.runner; use for sweeps, seeded campaigns, or reading campaign results.
---

# Campaigns

Manual: `docs/sim-campaign-runner.md`. Specs: `sfpp/campaigns/` (`default.json` = load by preset, SF++ off).

```bash
python -m sfpp.runner <spec> --dry-run     # one seed, one cell, every arm; fails on identical arms
python -m sfpp.runner <spec> --plan        # list the jobs only
systemd-run --user --unit=sim-<name> --collect --working-directory="$PWD" \
  "$(command -v python)" -m sfpp.runner <spec>   # launch detached; never nohup
python -m sfpp.runner <spec>               # same command resumes; finished runs are skipped
xdg-open <out>/view.html                   # the answer; rebuild with: python -m sfpp.results_view <out>
```

- One campaign at a time; the runner snapshots the commit and caps each run's memory.
- The reference world is the default; an observed world must be named in the spec's `base` (`--topology-file`, `--replay-texts`), and every result records `world.sha256`.
- A dry-run "identical arms" can mean a cell that doesn't exercise the arm, not only an unwired one: check another cell or seed before concluding.
- Decisions come from the spec's pre-registered rule, per cell (`summary.json` `.decision`).
