# AGENTS.md

`Meshtasticatom`: the Meshtastic mesh simulator and the SF++ campaigns. Manual: `docs/sim-user-guide.md`; campaigns: `docs/sim-campaign-runner.md`; flags: `sfpp/README.md`. Skills in `.claude/skills/`: `sim-run`, `sim-ab-compare`, `sim-parity-check`, `sim-review-branch`, `sim-campaign`.

Rules:
- Run from a committed `sim-snap-<sha>` worktree, never a tree being edited.
- One sim job at a time, memory-capped; results under `/home/user/Meshtasticatom-sim-results/`, never `/tmp`.
- Quote a result only with `stamp_ok` true, `invalid` false, and the same seed and world as its control.
- SF++ is off by default; say whether you ran `--protocol`/`--mvp`.
- Document every new flag in `sfpp/README.md` (CI checks it).
