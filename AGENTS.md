# AGENTS.md

This repository is `Meshtasticatom`, the discrete-event Meshtastic mesh simulator and the SF++
set-reconciliation campaign. The operating manual is [`docs/sim-user-guide.md`](docs/sim-user-guide.md);
the transport and campaign reference is [`sfpp/README.md`](sfpp/README.md), with
[`docs/configuration.md`](docs/configuration.md), [`docs/radio_model.md`](docs/radio_model.md) and
[`docs/metrics.md`](docs/metrics.md) for the models and counters. The automated campaign runner is
[`docs/sim-campaign-runner.md`](docs/sim-campaign-runner.md).

Skills for common jobs live in `.claude/skills/`: `sim-run` (one run), `sim-ab-compare` (same-seed
A/B), `sim-parity-check` (bring a firmware behaviour into the model), `sim-review-branch` (review a
sim branch), and the runner worker's `sim-campaign`.

Operating rules:

- Run from a committed `sim-snap-<sha>` snapshot with the decoder built, never the tree being edited.
- One sim job at a time, under `systemd-run ... -p MemoryMax=2500M -p MemorySwapMax=1G`; results
  under `/home/user/Meshtasticatom-sim-results/`, never `/tmp`.
- A result is quotable only with `stamp_start == stamp_end`, `invalid` false, the same seed and world
  as its control, and a recorded `setup.fingerprint`.
- Plain runs have SF++ off; `--protocol`/`--mvp` are opt-in. State which you ran.
- Every command-line flag is documented in `sfpp/README.md`; CI checks it.
