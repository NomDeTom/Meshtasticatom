# Bench-trio cross-check dry run, every cell

Head `1f241a3`, snapshot `sim-snap-1f241a3`. Each cell was run separately with
`python -m sfpp.runner <one-cell spec> --dry-run` (one seed, standard cell, `--no-view`) from
the same snapshot, because the runner's `--dry-run` otherwise keeps only the first cell.

| cell | τ90 s | item frames | pulls | Strict drops |
| --- | --- | ---: | ---: | ---: |
| t10c | 790.8 | 68 | 4 | 0 |
| t22-on | 884.5, 884.5 | 88 | 10 | 0 |
| t22-off | 964.5, 964.5 | 172 | 10 | 0 |
| t9c | 744.8 | 68 | 4 | 0 |
| t9c-drop | — | 0 | 0 | 6 |

`t9c` keeps the bench `t9c.sh` parameters (150 B, default advert capacity and frame body) and a
60 s device broadcast cadence for the NodeInfo warm-up the bench hosts already have; with the
SF++ port signable under Strict (`sfpp/mesh.py` `signable_destination`), the addressed archive
requests are no longer dropped and the follower catches up. `t9c-drop` is the unsigned control:
writer Balanced, receivers Strict, 200 B, which drops the broadcast and records the Strict
counter. The t22 pair keeps the serve-once contrast (on 88 frames, off 172).
