---
name: sim-parity-check
description: Bring one firmware behaviour into the simulator model with a switch that defaults to the current behaviour, a hand-computed RED test and a default-run identity check. Use when asked to model a firmware rule, port a firmware change, or check sim/firmware parity for one behaviour.
---

# Bring a firmware behaviour into the model

Read the firmware at `file:line`, not from memory. Keep the new behaviour off (or at the current
behaviour) by default, and prove the default run did not move.

1. Read the firmware source and its release:

   ```bash
   R=/home/user/MeshtasticFirmware-wt/<firmware-wt>
   git -C "$R" rev-parse HEAD
   rg -n "<function_or_constant>" "$R/src"
   git -C "$R" show <sha>:src/mesh/<File>.cpp | sed -n '<start>,<end>p'
   ```

2. Add the switch in the model, defaulting to today's behaviour. A `Config` field is reached with
   `--conf`; a `Profile` rule with `--profile-flag`; a campaign option is its own flag. Record the
   firmware file and line in the code comment, one or two lines.

3. Write the test by hand from the firmware arithmetic, not by copying the model's answer. Show it
   RED on the parent worktree, then GREEN on the branch:

   ```bash
   git -C /home/user/Meshtasticatom worktree add --detach \
       /home/user/Meshtasticatom-wt/parent-<sha> <parent-sha>
   cp sfpp/test_<module>.py /home/user/Meshtasticatom-wt/parent-<sha>/sfpp/
   cd /home/user/Meshtasticatom-wt/parent-<sha> && python3 -m unittest sfpp.test_<module> -v
   cd /home/user/Meshtasticatom-wt/<branch> && python3 -m unittest sfpp.test_<module> -v
   ```

4. Prove the default is unchanged. Run one short default campaign at the parent and at the tip with
   the same seed, then diff the reports after removing `sim_version`, the stamp times and the new
   (unset) keys:

   ```bash
   python3 -m sfpp.campaign --hours 1 --nodes 20 --seed 3 --no-charts --allow-dirty \
       --out /home/user/Meshtasticatom-sim-results/parity-<rev>.json
   jq 'del(.sim_version, .wall_seconds, .stamp_start, .stamp_end, .stamp, .transport, .decoder,
          .setup)' /home/user/Meshtasticatom-sim-results/parity-<rev>.json > /tmp/parity-<rev>.json
   diff /tmp/parity-parent.json /tmp/parity-tip.json
   ```

   If `--mvp` or an SF++ arm is involved, also compare that arm's default numbers, because the
   protocol path can move where the plain flood does not.

5. Add the flag to `sfpp/README.md` (CI's
   `test_every_command_line_flag_is_documented` reads it), and run the modules you touched.
