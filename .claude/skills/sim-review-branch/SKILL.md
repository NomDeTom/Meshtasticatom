---
name: sim-review-branch
description: Review a simulator branch against its base. Use when asked to review a sim PR or branch, check whether a sim change is safe to merge, or verify a firmware-parity change before merging.
---

# Review a simulator branch

Read the diff, then check the four things a sim change has to hold to: the firmware line it claims,
RED on the parent, a default run that did not move, and a documented flag.

1. See what the branch actually changes:

   ```bash
   cd /home/user/Meshtasticatom-wt/<branch>
   git fetch origin
   git log --oneline origin/sfpp-sr..HEAD
   git diff --stat origin/sfpp-sr...HEAD
   git diff origin/sfpp-sr...HEAD -- sfpp/ lib/ docs/
   ```

2. Check each firmware claim at `file:line` in a firmware worktree, and that the new behaviour is
   opt-in or defaulted to the current behaviour:

   ```bash
   R=/home/user/MeshtasticFirmware-wt/<firmware-wt>
   rg -n "<function_or_constant>" "$R/src"
   git -C "$R" show <sha>:src/mesh/<File>.cpp | sed -n '<start>,<end>p'
   ```

3. Confirm the new or changed test is RED on the parent (copy it into a parent worktree) and GREEN
   on the tip. Run only the modules touched:

   ```bash
   python3 -m unittest sfpp.test_setup sfpp.test_mesh.ToolingContract.test_every_command_line_flag_is_documented
   ```

4. Confirm a default run is unchanged: same seed at the base and the tip, then diff the reports after
   removing `sim_version`, the stamp times and any new unset keys. For an SF++ change, also compare
   the `--mvp` arm, because which `--mvp` numbers move is the point of the branch. Check the run JSON
   has `stamp_ok: true`.

5. Check the docs-flag trap: every new flag must appear in `sfpp/README.md`. A CI failure only in the
   docs test means an undocumented flag, not a flaky run. Confirm one CI run on the pushed tip and
   that it includes the full native suite; report the run id with the review.
