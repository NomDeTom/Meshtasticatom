---
name: sim-parity-check
description: Bring one firmware behaviour into the simulator behind a switch that defaults to current behaviour; use to model or port a firmware rule.
---

# Firmware parity for one behaviour

1. Read the firmware at file:line (`git -C <fw-worktree> show <sha>:src/<file> | sed -n 'A,Bp'`), never from memory.
2. Add the switch, defaulting to today's model behaviour (`Config` → `--conf`, profile rule → `--profile-flag`, campaign option → its own flag); cite the firmware line in a 1-2 line comment.
3. Hand-compute the test from the firmware arithmetic; show it RED in a worktree of the parent, GREEN on the branch: `python3 -m unittest sfpp.test_<module> -v`.
4. Default runs must not move: the same seeded run at parent and tip, diffed after `jq 'del(.sim_version, .wall_seconds, .stamp_start, .stamp_end, .stamp, .setup)'`, written under `/home/user/Meshtasticatom-sim-results/`, never `/tmp`. For SF++ changes compare the `--mvp` arm too.
5. Document the flag in `sfpp/README.md` (CI checks it).
