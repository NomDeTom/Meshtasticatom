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

## v4 rebuild from the first bench bundle (2026-12-02)

Source bundle: `/home/user/mesh-corpus/sfpp-bench/runs/t22/20261130-215436/sim/` (t22 `on1`, 9 named gaps). The old worlds are `3513676`; the new worlds are this branch. Each cell is a one-seed dry run from the same snapshot.

| cell | old τ90 s | new τ90 s | old item frames | new item frames | old pulls | new pulls | old Strict drops | new Strict drops |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| t10c | 791.0 | 768.8 | 68 | 68 | 4 | 4 | 0 | 0 |
| t22-on | 885.0 | 884.2 | 88 | 87 | 10 | 10 | 0 | 0 |
| t22-off | 965.0 | 964.2 | 172 | 172 | 10 | 10 | 0 | 0 |
| t9c | 745.0 | 721.4 | 68 | 68 | 4 | 4 | 0 | 0 |
| t9c-drop | — | — | 0 | 0 | 0 | 0 | 6 | 6 |

Bench comparison is available only for the bundle's `t22 on1` cell. Its `outcomes.json`: catch-up 637 s per follower, `pi` tx item-frame count 28, 4 pulls per follower, recovered 12.

| quantity | sim old | sim new | bench t22 on1 | new−bench | explanation |
| --- | ---: | ---: | ---: | ---: | --- |
| catch-up | 885.0 s | 884.2 s | 637 s | +247 s | Named gap: the bundle records no explicit absence markers or `t0`; the sim uses its synthetic T2 60 s/300 s window. |
| item frames | 88 | 87 | 28 | +59 | Named gap: no host TX records (`tx_records`), so the bench count is the writer's frames only while the sim counts all transmissions, including 43 relay copies. |
| pulls | 10 | 10 | 4 per follower (8 total) | +2 vs 8 | Bench outcome is per follower; the sim counter is global and includes retries. Named gap: no per-node TX handshake in the bundle. |
| recovered | 12 | 12 | 12 | 0 | Match. |
| Strict drops | 0 | 0 | not recorded | — | No Strict counterpart in this bundle. |

### Checks before a bundle is used

| check | result |
| --- | --- |
| Link coverage | **PASS** — all six directed links have 36, 36, 55, 55, 40, 40 attributed samples (>= 30). |
| Ignore list agrees | **PASS** — all `ignore_relays` lists are empty and no decoded record is flagged ignored. |
| Schedule agrees | **PASS for count** — 6 rows and 6 sent texts; **GAP** for reception identity: neither the schedule nor the raw frames carries a text identity to match. |
| Clocks synchronised | **GAP** — `clock_state`: no start/end clock snapshot. |
| Settings stable | **GAP** — `config_snapshot` / `settings_stable`: no start/end config snapshots. |

### Difference explanations

- `t10c` and `t9c` moved because the old line world's `0↔1` placeholder was replaced by the bundle's measured weak link (0.5/2.25 dB) and the new `snr_sd`; this is the intended fidelity change, not a bench mismatch.
- `t22-on` and `t22-off` use the rebuilt direct world; the small τ90 and item-frame changes are the measured direct link/spread replacing the old b1 values, again intended fidelity.
- `t9c-drop` is unchanged: the strict unsigned control never sends item frames in either world.
- All remaining differences against the archived bench are the named bundle gaps above; no difference is attributed to a firmware bug in this comparison.
