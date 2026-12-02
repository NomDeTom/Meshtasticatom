---
name: sim-review-branch
description: Review a simulator branch before merge; use when asked to review a sim branch or PR.
---

# Review a sim branch

`git diff origin/sfpp-sr...HEAD -- sfpp/ lib/ docs/`, then check, with evidence:

1. Each firmware claim at its file:line (see `sim-parity-check`), and new behaviour opt-in or defaulted.
2. New tests RED on the parent, GREEN on the tip; run only the modules touched.
3. A default run unchanged (base vs tip, same seed); for SF++ changes, say which `--mvp` numbers move and why.
4. A new switch actually changes a run (identical outputs = not wired).
5. Every flag in `sfpp/README.md`: a CI failure only in the docs test is an undocumented flag. Report the CI run id.
